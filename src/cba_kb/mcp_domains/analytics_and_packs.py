"""Read-only MCP tools for REQ-275 (ENG-275-E2 & E3):
- get_player_form
- get_team_profile
- get_research_pack
- resolve_assertions
"""
from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..evidence_search import classify_evidence_grade_and_badge, tier_can_access_doc
from ..game_analytics import (
    _metric_of,
    _parse_iso_ymd,
    compute_career_seasons_summary,
    compute_player_form,
    compute_team_profile,
    select_primary_shot_zone_profile,
    validate_calendar_birth_date,
)
from ..game_stats import build_team_org_resolver, resolve_team_org_id
from ..kc_visibility import project_public_bio
from ..mcp_auth import AuthContext, tier_allows_internal
from ..runtime_sqlite import _doc_allowed_for_low_tier
from .rulesets_and_slo import build_active_rulesets_summary
from .tier_guardrails import stat_visible_to_tier

_EXTERNAL_ID_FIELDS = (
    "wikidata_qid",
    "nationality",
    "birth_place",
    "fiba_id",
    "realgm_id",
    "proballers_id",
    "basketball_reference_id",
)

_PCT_METRICS = frozenset({"ts_pct", "efg_pct"})


def _compare_op(observed: float, operator: str, target: float) -> Optional[bool]:
    op = str(operator or "").strip()
    if op == ">=":
        return observed >= target
    if op == ">":
        return observed > target
    if op == "<=":
        return observed <= target
    if op == "<":
        return observed < target
    if op in ("==", "="):
        return abs(observed - target) < 1e-6
    if op == "!=":
        return abs(observed - target) >= 1e-6
    return None


def _parse_target_number(raw: Any) -> Optional[float]:
    """Parse finite numeric target (int/float or numeric string); reject bool and NaN/Inf."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            val = float(s)
        except ValueError:
            return None
        return val if math.isfinite(val) else None
    return None


def _safe_nonneg_int(raw: Any) -> int:
    if isinstance(raw, bool) or raw is None:
        return 0
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, str):
        s = raw.strip()
        if s.isdigit():
            return int(s)
    return 0


def _extract_doc_text(doc: Mapping[str, Any]) -> str:
    for k in ("short_excerpt", "excerpt", "summary", "text", "content"):
        v = doc.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    paras = doc.get("paragraphs")
    if isinstance(paras, (list, tuple)):
        joined = " ".join(p.strip() for p in paras if isinstance(p, str) and p.strip())
        if joined:
            return joined
    return ""


class _AnalyticsAndPacksMixin:
    """Mixin on KnowledgeDataset providing the 4 new REQ-275 read-only MCP tools."""

    def _resolve_person_uid_for_analytics(self, person_uid: Optional[str], name: Optional[str]) -> Optional[str]:
        if person_uid and str(person_uid).strip():
            return str(person_uid).strip()
        if name and str(name).strip():
            q = str(name).strip().casefold()
            for p in self.persons:
                if not isinstance(p, Mapping):
                    continue
                if str(p.get("canonical_name") or "").strip().casefold() == q:
                    return str(p.get("person_uid") or "").strip()
                if any(str(a or "").strip().casefold() == q for a in (p.get("aliases") or ())):
                    return str(p.get("person_uid") or "").strip()
        return None

    def _resolve_org_id_for_analytics(self, club: Optional[str]) -> Optional[str]:
        if not club or not str(club).strip():
            return None
        s = str(club).strip()
        if s in self.by_org_id:
            return s
        lookup = build_team_org_resolver(self.organizations)
        return resolve_team_org_id(s, resolver=lookup) or s

    def _visible_game_logs(self, tier: str) -> List[Dict[str, Any]]:
        return [g for g in self.game_logs if stat_visible_to_tier(g, tier)]

    def _resolve_as_of_game(self, as_of_game_arg: Any) -> Optional[Tuple[str, str]]:
        if not as_of_game_arg or not str(as_of_game_arg).strip():
            return None
        gid = str(as_of_game_arg).strip()
        for mr in self.match_results or ():
            if isinstance(mr, Mapping) and str(mr.get("game_id") or "").strip() == gid:
                gd = _parse_iso_ymd(mr.get("game_date"))
                if gd:
                    return (gd, gid)
        for gl in self.game_logs or ():
            if isinstance(gl, Mapping) and str(gl.get("game_id") or "").strip() == gid:
                gd = _parse_iso_ymd(gl.get("game_date"))
                if gd:
                    return (gd, gid)
        raise ValueError(f"AS_OF_GAME_NOT_FOUND: {gid}")

    def _person_display_name(self, uid: str) -> str:
        p = self.by_person_uid.get(uid)
        if isinstance(p, Mapping):
            nm = str(p.get("canonical_name") or "").strip()
            if nm:
                return nm
        return uid

    def _decorate_player_form(
        self,
        uid: str,
        form: Dict[str, Any],
        *,
        tier: str = "public",
        explicit_season: Optional[str] = None,
        as_of: Any = None,
    ) -> Dict[str, Any]:
        """Attach wire v3.1/v3.2 aliases & tier-aligned shot_zone_profile onto player form."""
        out = dict(form)
        pname = self._person_display_name(uid)
        out["player_name"] = pname
        out["name"] = pname
        out["season_avg"] = out.get("season_averages")
        out["recent_5_avg"] = out.get("rolling_5")
        raw_flags = out.get("form_inflection_flags") or ()
        dec_flags: List[Dict[str, Any]] = []
        for fl in raw_flags:
            if not isinstance(fl, Mapping):
                continue
            fcopy = dict(fl)
            fcopy["entity"] = pname
            fcopy["flag"] = fcopy.get("flag_type")
            fcopy["summary"] = fcopy.get("summary_zh")
            raw_claims = fcopy.get("claims") or ()
            dec_claims: List[Dict[str, Any]] = []
            for cl in raw_claims:
                if isinstance(cl, Mapping):
                    ccopy = dict(cl)
                    ccopy["entity"] = pname
                    dec_claims.append(ccopy)
            fcopy["claims"] = dec_claims
            dec_flags.append(fcopy)
        out["form_inflection_flags"] = dec_flags
        vis_season_stats = [
            s for s in (getattr(self, "season_stats", ()) or ())
            if isinstance(s, Mapping) and str(s.get("person_uid") or "").strip() == uid and stat_visible_to_tier(s, tier)
        ]
        has_exp_s = explicit_season is not None and str(explicit_season).strip() != ""
        out["shot_zone_profile"] = select_primary_shot_zone_profile(
            vis_season_stats,
            season=explicit_season if has_exp_s else out.get("season"),
            explicit_season=has_exp_s,
            as_of=as_of if as_of is not None else out.get("as_of"),
            snapshot_horizon=getattr(self, "observed_until", None),
        )
        return out

    def _club_roster_uids(self, oid: str, season: Optional[str] = None) -> List[str]:
        """Return registered player UIDs for a club (skipping PERS-GRASS-*, preserving <18 youth)."""
        uids: Set[str] = set()
        season_s = str(season or "").strip()
        for p in self.persons or ():
            if not isinstance(p, Mapping):
                continue
            uid = str(p.get("person_uid") or "").strip()
            if not uid or uid.upper().startswith("PERS-GRASS-"):
                continue
            p_org = str(p.get("primary_organization_id") or p.get("organization_id") or "").strip()
            if p_org == oid:
                uids.add(uid)
        for src_rows in (getattr(self, "master_rows", ()) or (), getattr(self, "roster_ledger", ()) or ()):
            for row in src_rows:
                if not isinstance(row, Mapping):
                    continue
                if str(row.get("organization_id") or "").strip() != oid:
                    continue
                if season_s and row.get("season") and str(row.get("season")).strip() != season_s:
                    continue
                uid = str(row.get("person_uid") or "").strip()
                if uid and not uid.upper().startswith("PERS-GRASS-"):
                    uids.add(uid)
        return sorted(uids)

    def tool_get_player_form(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        tier = auth_context.effective_tier
        as_of_game = self._resolve_as_of_game(args.get("as_of_game"))
        season = args.get("season")
        as_of = args.get("as_of")
        window_games = int(args.get("window_games") or 5)
        vis_logs = self._visible_game_logs(tier)

        has_person_arg = bool((args.get("person_uid") and str(args.get("person_uid")).strip()) or (args.get("name") and str(args.get("name")).strip()))
        club_arg = args.get("club") or args.get("organization_id")
        if not has_person_arg and club_arg and str(club_arg).strip():
            oid = self._resolve_org_id_for_analytics(str(club_arg))
            if not oid:
                raise ValueError("ORGANIZATION_NOT_FOUND")
            players: List[Dict[str, Any]] = []
            all_flags: List[Dict[str, Any]] = []
            eff_as_of = as_of or (as_of_game[0] if as_of_game else None)
            for uid in self._club_roster_uids(oid, season):
                pf = self._decorate_player_form(
                    uid,
                    compute_player_form(
                        uid,
                        game_logs=vis_logs,
                        match_results=self.match_results,
                        organizations=self.organizations,
                        season=season,
                        as_of=as_of,
                        as_of_game=as_of_game,
                        window_games=window_games,
                    ),
                    tier=tier,
                    explicit_season=season,
                    as_of=eff_as_of,
                )
                players.append(pf)
                all_flags.extend(pf.get("form_inflection_flags") or ())
            return {
                "club": oid,
                "season": season,
                "players": players,
                "form_inflection_flags": all_flags,
            }

        uid = self._resolve_person_uid_for_analytics(args.get("person_uid"), args.get("name"))
        if not uid:
            raise ValueError("PLAYER_NOT_FOUND")
        raw_form = compute_player_form(
            uid,
            game_logs=vis_logs,
            match_results=self.match_results,
            organizations=self.organizations,
            season=season,
            as_of=as_of,
            as_of_game=as_of_game,
            window_games=window_games,
        )
        return self._decorate_player_form(
            uid,
            raw_form,
            tier=tier,
            explicit_season=season,
            as_of=as_of or (as_of_game[0] if as_of_game else None),
        )

    def tool_get_team_profile(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        oid = self._resolve_org_id_for_analytics(args.get("club") or args.get("organization_id"))
        if not oid:
            raise ValueError("ORGANIZATION_NOT_FOUND")
        tier = auth_context.effective_tier
        season = args.get("season")
        as_of = args.get("as_of")
        as_of_game = self._resolve_as_of_game(args.get("as_of_game"))
        vis_logs = self._visible_game_logs(tier)

        profile = compute_team_profile(
            oid,
            match_results=self.match_results,
            game_logs=vis_logs,
            organizations=self.organizations,
            season=season,
            as_of=as_of,
            as_of_game=as_of_game,
        )
        org_rec = self.by_org_id.get(oid) if isinstance(self.by_org_id, Mapping) else None
        team_name = str(
            (org_rec.get("canonical_name") or org_rec.get("short_name") or oid)
            if isinstance(org_rec, Mapping)
            else oid
        ).strip()

        season_s = str(season or "").strip()
        rce_list = getattr(self, "roster_change_events", []) or []
        matched_rce = [
            dict(ev)
            for ev in rce_list
            if isinstance(ev, Mapping)
            and str(ev.get("organization_id") or "").strip() == oid
            and (not season_s or not ev.get("season") or str(ev.get("season")).strip() == season_s)
        ]
        matched_rce.sort(key=lambda e: str(e.get("event_date") or ""), reverse=True)

        team_flags: List[Dict[str, Any]] = []
        for uid in self._club_roster_uids(oid, season):
            pf = self._decorate_player_form(
                uid,
                compute_player_form(
                    uid,
                    game_logs=vis_logs,
                    match_results=self.match_results,
                    organizations=self.organizations,
                    season=season,
                    as_of=as_of,
                    as_of_game=as_of_game,
                    window_games=5,
                ),
                tier=tier,
                explicit_season=season,
                as_of=as_of or (as_of_game[0] if as_of_game else None),
            )
            team_flags.extend(pf.get("form_inflection_flags") or ())

        profile["club"] = oid
        profile["team_name"] = team_name
        profile["roster_change_events"] = matched_rce
        profile["form_inflection_flags"] = team_flags
        return profile

    def _build_orthogonal_evidence_pack(
        self,
        *,
        person_uid: Optional[str],
        organization_id: Optional[str],
        tier: str,
    ) -> List[Dict[str, Any]]:
        """Collapse evidence across content_envelopes, evidence_docs, and runtime_sqlite by origin_source_key."""
        allow_internal = tier_allows_internal(tier)
        grouped: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        lookup = build_team_org_resolver(self.organizations)
        person_name_cf = self._person_display_name(person_uid).casefold() if person_uid else ""

        docs_source: List[Mapping[str, Any]] = []
        seen_sids: Set[str] = set()
        for src_seq in (getattr(self, "content_envelopes", ()) or (), self.evidence_docs or ()):
            for d in src_seq:
                if not isinstance(d, Mapping):
                    continue
                sid = str(d.get("source_id") or d.get("envelope_id") or d.get("chunk_id") or "").strip()
                if sid and sid in seen_sids:
                    continue
                docs_source.append(d)
                if sid:
                    seen_sids.add(sid)

        sq_path = getattr(self, "_runtime_sqlite_path", None)
        if sq_path is not None and Path(sq_path).is_file():
            from ..runtime_sqlite import load_evidence_meta_ro

            for sq_doc in load_evidence_meta_ro(
                Path(sq_path),
                expected_sha256=getattr(self, "_runtime_sqlite_sha256", None),
                allow_internal=allow_internal,
            ):
                sid = str(sq_doc.get("source_id") or sq_doc.get("envelope_id") or sq_doc.get("chunk_id") or "").strip()
                if not sid or sid not in seen_sids:
                    docs_source.append(sq_doc)
                    if sid:
                        seen_sids.add(sid)

        for doc in docs_source:
            if not isinstance(doc, Mapping):
                continue
            vis = str(doc.get("visibility") or "public_safe").strip().lower()
            urs = str(doc.get("usage_rights_stage") or "").strip().upper()
            if not allow_internal:
                if not _doc_allowed_for_low_tier(doc):
                    continue
                if vis == "internal_full" and urs not in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED", "METADATA_LINK_ONLY"):
                    continue
                if not tier_can_access_doc(doc, tier) and urs not in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED", "METADATA_LINK_ONLY"):
                    continue

            doc_uids = {str(u).strip() for u in (doc.get("person_uids") or ()) if u}
            mentioned_p = {str(m).strip().casefold() for m in (doc.get("mentioned_persons") or ()) if m}
            doc_orgs = {str(o).strip() for o in (doc.get("organization_ids") or ()) if o}
            doc_orgs.update(str(o).strip() for o in (doc.get("club_ids") or ()) if o)
            for mc in (doc.get("mentioned_clubs") or ()):
                resolved_mc = resolve_team_org_id(mc, resolver=lookup)
                if resolved_mc:
                    doc_orgs.add(resolved_mc)
                elif isinstance(mc, str) and mc.strip():
                    doc_orgs.add(mc.strip())

            p_hit = bool(person_uid and (person_uid in doc_uids or (person_name_cf and person_name_cf in mentioned_p)))
            o_hit = bool(organization_id and organization_id in doc_orgs)
            if person_uid and not p_hit and not o_hit:
                continue
            if not person_uid and organization_id and not o_hit:
                continue

            sid_val = str(doc.get("source_id") or doc.get("envelope_id") or doc.get("chunk_id") or "").strip()
            origin_key = str(doc.get("origin_source_key") or sid_val).strip()
            if not origin_key:
                continue

            grade, badge, ep_status = classify_evidence_grade_and_badge(doc)
            url = str(doc.get("source_url") or doc.get("canonical_url") or doc.get("url") or "").strip()

            raw_text = _extract_doc_text(doc)
            if not allow_internal:
                if urs == "METADATA_LINK_ONLY":
                    excerpt: Optional[str] = None
                elif urs in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED") or not urs:
                    from ..content_envelope import truncate_public_excerpt
                    excerpt = truncate_public_excerpt(raw_text) if raw_text else None
                else:
                    continue
            else:
                excerpt = raw_text[:240] if raw_text else None

            init_count = _safe_nonneg_int(doc.get("corroborating_repost_count"))
            raw_reposts = [
                str(u).strip()
                for u in (doc.get("repost_urls") or ())
                if isinstance(u, str) and str(u).strip()
            ]
            auth_tier = str(doc.get("authority_tier") or "").strip() or None

            if origin_key not in grouped:
                order.append(origin_key)
                repost_urls: List[str] = []
                for ru in raw_reposts:
                    if ru != url and ru not in repost_urls:
                        repost_urls.append(ru)
                grouped[origin_key] = {
                    "origin_source_key": origin_key,
                    "evidence_id": sid_val or origin_key,
                    "source_id": sid_val or origin_key,
                    "authority_tier": auth_tier,
                    "title": str(doc.get("title") or ""),
                    "source_url": url or None,
                    "evidence_grade": grade,
                    "source_badge": badge,
                    "epistemic_status": ep_status,
                    "usage_rights_stage": urs or ("INTERNAL_MODEL_ALLOWED" if vis == "internal_full" else "PUBLIC_QUOTE_ALLOWED"),
                    "short_excerpt": excerpt,
                    "summary": excerpt or "",
                    "published_at": doc.get("published_at"),
                    "corroborating_repost_count": max(init_count, len(repost_urls)),
                    "repost_urls": repost_urls,
                }
            else:
                entry = grouped[origin_key]
                if url and url != entry.get("source_url") and url not in entry["repost_urls"]:
                    entry["repost_urls"].append(url)
                for ru in raw_reposts:
                    if ru != entry.get("source_url") and ru not in entry["repost_urls"]:
                        entry["repost_urls"].append(ru)
                entry["corroborating_repost_count"] = max(
                    int(entry.get("corroborating_repost_count") or 0),
                    init_count,
                    len(entry["repost_urls"]),
                )
        return [grouped[k] for k in order]

    def tool_get_research_pack(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        subject = str(args.get("subject") or "").strip()
        if not subject:
            raise ValueError("MISSING_SUBJECT")
        tier = auth_context.effective_tier
        allow_internal = tier_allows_internal(tier)
        season = args.get("season")
        window_games = int(args.get("window_games") or 5)
        as_of = args.get("as_of")

        person_uid: Optional[str] = None
        org_id: Optional[str] = None
        if subject in self.by_person_uid:
            person_uid = subject
        elif subject in self.by_org_id:
            org_id = subject
        else:
            person_uid = self._resolve_person_uid_for_analytics(None, subject)
            if not person_uid:
                org_id = self._resolve_org_id_for_analytics(subject)

        if person_uid and person_uid.upper().startswith("PERS-GRASS-") and not allow_internal:
            raise ValueError("UNBRIDGED_GRASSROOTS_ISOLATED")

        ext_map = getattr(self, "external_entity_ids", {}) or {}
        rce_list = getattr(self, "roster_change_events", []) or []

        entity_profile: Dict[str, Any] = {}
        advanced_form: Dict[str, Any] = {}
        claims_whitelist: List[Dict[str, Any]] = []
        primary_org: Optional[str] = org_id
        career_seasons_summary: Dict[str, Any] = compute_career_seasons_summary(())
        shot_zone_profile: Dict[str, Any] = select_primary_shot_zone_profile(())
        external_ids_block: Dict[str, Any] = {}

        if person_uid:
            p = dict(self.by_person_uid.get(person_uid) or {})
            raw_bio = dict(self.bio_profiles.get(person_uid) or {})
            bio = raw_bio if allow_internal else project_public_bio(raw_bio)
            ext = dict(ext_map.get(person_uid) or {})
            primary_org = str(p.get("primary_organization_id") or p.get("organization_id") or "").strip() or None

            ppv_bday = next(
                (
                    str(pp.get("birth_date") or "").strip()
                    for pp in ((getattr(self, "published_projection_view", None) or {}).get("persons") or ())
                    if isinstance(pp, Mapping) and str(pp.get("person_uid") or "").strip() == person_uid and pp.get("birth_date")
                ),
                None,
            )
            master_bday = next(
                (
                    str(mr.get("birth_date") or "").strip()
                    for mr in (getattr(self, "master_rows", None) or ())
                    if isinstance(mr, Mapping) and str(mr.get("person_uid") or "").strip() == person_uid and mr.get("birth_date")
                ),
                None,
            )
            anoms = [
                a for a in (getattr(self, "withheld_anomalies", ()) or ())
                if isinstance(a, Mapping) and str(a.get("person_uid") or a.get("entity_id") or "").strip() == person_uid
            ]
            bday_withheld = any(str(a.get("field") or "") == "birth_date" for a in anoms)
            cand_bday = None if bday_withheld else (bio.get("birth_date") or p.get("birth_date") or master_bday or ppv_bday)
            ref_horizon = as_of or getattr(self, "observed_until", None)
            eff_bday = validate_calendar_birth_date(cand_bday, reference_date=ref_horizon)

            canon_name = p.get("canonical_name") or bio.get("canonical_name")
            entity_profile = {
                "entity_kind": "person",
                "person_uid": person_uid,
                "canonical_name": canon_name,
                "name": canon_name,
                "organization_id": primary_org,
                "club": primary_org,
                "birth_date": eff_bday,  # Youth <18 keeps exact YYYY-MM-DD; invalid calendar or future dates rejected
                "height_cm": bio.get("height_cm"),
                "weight_kg": bio.get("weight_kg"),
                "native_place": bio.get("native_place"),  # NEVER overwritten by external birth_place!
            }
            for fk in _EXTERNAL_ID_FIELDS:
                entity_profile[fk] = ext.get(fk)
            # Single-person physical_combine_metrics strictly locked to club_scout / owner (INV-17)
            if allow_internal:
                combines = [
                    copy.deepcopy(c)
                    for c in (getattr(self, "physical_combine_metrics", ()) or ())
                    if isinstance(c, Mapping) and str(c.get("person_uid") or "").strip() == person_uid
                ]
                entity_profile["physical_combine_metrics"] = combines

            as_of_game_pack = self._resolve_as_of_game(args.get("as_of_game"))
            eff_as_of = as_of or (as_of_game_pack[0] if as_of_game_pack else None)
            has_exp_season = season is not None and str(season).strip() != ""

            advanced_form = self._decorate_player_form(
                person_uid,
                compute_player_form(
                    person_uid,
                    game_logs=self._visible_game_logs(tier),
                    match_results=self.match_results,
                    organizations=self.organizations,
                    season=season,
                    as_of=as_of,
                    as_of_game=as_of_game_pack,
                    window_games=window_games,
                ),
                tier=tier,
                explicit_season=season,
                as_of=eff_as_of,
            )
            if advanced_form.get("season_averages", {}).get("pts") is not None:
                claims_whitelist.append(
                    {
                        "claim_id": f"{person_uid}:season_avg_pts",
                        "entity_id": person_uid,
                        "entity": canon_name,
                        "metric": "season_avg_pts",
                        "value": advanced_form["season_averages"]["pts"],
                        "source_kind": "OFFICIAL_GAME_LOGS",
                    }
                )
            if entity_profile.get("birth_date"):
                claims_whitelist.append(
                    {
                        "claim_id": f"{person_uid}:birth_date",
                        "entity_id": person_uid,
                        "entity": canon_name,
                        "metric": "birth_date",
                        "value": entity_profile["birth_date"],
                        "source_kind": "OFFICIAL_BIO_REGISTRY",
                    }
                )
            for fl in advanced_form.get("form_inflection_flags") or ():
                for cl in fl.get("claims") or ():
                    claims_whitelist.append(
                        {
                            "claim_id": f"{person_uid}:{cl.get('metric')}",
                            "entity_id": cl.get("entity_id") or person_uid,
                            "entity": cl.get("entity") or canon_name,
                            "metric": cl.get("metric"),
                            "value": cl.get("value"),
                            "source_kind": "FORM_INFLECTION",
                        }
                    )
            person_sstats = [
                s for s in (getattr(self, "season_stats", ()) or ())
                if isinstance(s, Mapping) and str(s.get("person_uid") or "").strip() == person_uid and stat_visible_to_tier(s, tier)
            ]
            _snap_obs = getattr(self, "observed_until", None)
            career_seasons_summary = compute_career_seasons_summary(
                person_sstats, as_of=eff_as_of, snapshot_horizon=_snap_obs,
            )
            shot_zone_profile = select_primary_shot_zone_profile(
                person_sstats,
                season=season,
                explicit_season=has_exp_season,
                as_of=eff_as_of,
                snapshot_horizon=_snap_obs,
            )
            external_ids_block = {fk: ext.get(fk) for fk in _EXTERNAL_ID_FIELDS}
            if ext.get("source_url"):
                external_ids_block["source_url"] = ext.get("source_url")

            has_confirmed_career = int(career_seasons_summary.get("seasons_count") or 0) > 0
            career_claim_candidates = []
            if has_confirmed_career:
                if (
                    career_seasons_summary.get("games_played_complete")
                    and career_seasons_summary.get("points_total_complete")
                    and career_seasons_summary.get("career_points_total") is not None
                ):
                    career_claim_candidates.append(("career_points_total", career_seasons_summary["career_points_total"]))
                if career_seasons_summary.get("games_played_complete") and career_seasons_summary.get("career_games_played") is not None:
                    career_claim_candidates.append(("career_games_played", career_seasons_summary["career_games_played"]))
                career_claim_candidates.append(("seasons_count", career_seasons_summary["seasons_count"]))
            for z_metric, z_val in (
                ("rim_fg_pct", (shot_zone_profile.get("rim") or {}).get("fg_pct")),
                ("mid_range_fg_pct", (shot_zone_profile.get("mid_range") or {}).get("fg_pct")),
                ("three_point_fg_pct", (shot_zone_profile.get("three_point") or {}).get("fg_pct")),
            ):
                if z_val is not None:
                    career_claim_candidates.append((z_metric, z_val))

            for c_metric, c_val in career_claim_candidates:
                claims_whitelist.append(
                    {
                        "claim_id": f"{person_uid}:{c_metric}",
                        "entity_id": person_uid,
                        "entity": canon_name,
                        "metric": c_metric,
                        "value": c_val,
                        "source_kind": "OFFICIAL_CAREER_STATS",
                    }
                )
        elif org_id:
            o = dict(self.by_org_id.get(org_id) or {})
            canon_name = o.get("canonical_name")
            entity_profile = {
                "entity_kind": "organization",
                "organization_id": org_id,
                "canonical_name": canon_name,
                "name": canon_name,
                "short_name": o.get("short_name"),
                "club": org_id,
            }
            advanced_form = compute_team_profile(
                org_id,
                match_results=self.match_results,
                game_logs=self._visible_game_logs(tier),
                organizations=self.organizations,
                season=season,
                as_of=as_of,
            )
            if advanced_form.get("net_rtg_est") is not None:
                claims_whitelist.append(
                    {
                        "claim_id": f"{org_id}:net_rtg_est",
                        "entity_id": org_id,
                        "entity": canon_name or org_id,
                        "metric": "net_rtg_est",
                        "value": advanced_form["net_rtg_est"],
                        "source_kind": "OFFICIAL_MATCH_RESULTS",
                    }
                )
        else:
            raise ValueError(f"SUBJECT_NOT_FOUND: {subject}")

        # Event timeline: roster_change_events + active_rulesets
        matched_rce = [
            dict(ev)
            for ev in rce_list
            if isinstance(ev, Mapping)
            and (
                (person_uid and str(ev.get("person_uid") or "").strip() == person_uid)
                or (not person_uid and primary_org and str(ev.get("organization_id") or "").strip() == primary_org)
            )
        ]
        matched_rce.sort(key=lambda e: str(e.get("event_date") or ""), reverse=True)
        active_rulesets = build_active_rulesets_summary(
            self.rulesets,
            season or "ALL",
            fallback_observed_until=self.observed_until,
        )
        event_timeline = {
            "roster_change_events": matched_rce,
            "active_rulesets": active_rulesets,
        }

        # Matchup context: opponent four factors & head-to-head summary
        opp_oid = self._resolve_org_id_for_analytics(args.get("opponent")) if args.get("opponent") else None
        if opp_oid:
            opp_profile = compute_team_profile(
                opp_oid,
                match_results=self.match_results,
                game_logs=self._visible_game_logs(tier),
                organizations=self.organizations,
                season=season,
                as_of=as_of,
            )
            h2h_wins = 0
            h2h_losses = 0
            h2h_games: List[str] = []
            lookup = build_team_org_resolver(self.organizations)
            for mr in self.match_results or ():
                if str(mr.get("status") or "").strip().upper() != "FINAL":
                    continue
                if season and str(mr.get("season") or "").strip() != season:
                    continue
                h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
                a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
                if primary_org and {h_o, a_o} == {primary_org, opp_oid}:
                    hs, aws = mr.get("home_score"), mr.get("away_score")
                    h2h_games.append(str(mr.get("game_id") or ""))
                    if isinstance(hs, (int, float)) and isinstance(aws, (int, float)) and hs != aws:
                        won = (hs > aws) if h_o == primary_org else (aws > hs)
                        if won:
                            h2h_wins += 1
                        else:
                            h2h_losses += 1
            matchup_context: Dict[str, Any] = {
                "opponent_organization_id": opp_oid,
                "four_factors": opp_profile.get("four_factors"),
                "opponent_record": opp_profile.get("record"),
                "opponent_net_rtg_est": opp_profile.get("net_rtg_est"),
                "head_to_head": {
                    "games_played": len(h2h_games),
                    "wins": h2h_wins,
                    "losses": h2h_losses,
                    "game_ids": h2h_games,
                },
            }
        else:
            matchup_context = {
                "opponent_organization_id": None,
                "four_factors": None,
                "head_to_head": None,
            }

        orthogonal_evidence = self._build_orthogonal_evidence_pack(
            person_uid=person_uid,
            organization_id=primary_org,
            tier=tier,
        )

        return {
            "entity_profile": entity_profile,
            "advanced_form": advanced_form,
            "event_timeline": event_timeline,
            "matchup_context": matchup_context,
            "orthogonal_evidence": orthogonal_evidence,
            "claims_whitelist": claims_whitelist,
            "career_seasons_summary": career_seasons_summary,
            "shot_zone_profile": shot_zone_profile,
            "external_ids": external_ids_block,
        }

    def _resolve_assertion_entity_id(self, item: Mapping[str, Any], lookup: Mapping[str, str]) -> str:
        raw_id = str(item.get("entity_id") or item.get("person_uid") or item.get("organization_id") or "").strip()
        if raw_id:
            if raw_id.startswith("PERS-") or raw_id.startswith("ORG-") or raw_id in self.by_person_uid or raw_id in self.by_org_id:
                return raw_id
            resolved_p = self._resolve_person_uid_for_analytics(None, raw_id)
            if resolved_p:
                return resolved_p
            resolved_o = resolve_team_org_id(raw_id, resolver=lookup)
            if resolved_o:
                return resolved_o
            return raw_id
        for pkey in ("person", "entity"):
            cand = str(item.get(pkey) or "").strip()
            if cand:
                if cand.startswith("PERS-") or cand.startswith("ORG-"):
                    return cand
                rp = self._resolve_person_uid_for_analytics(None, cand)
                if rp:
                    return rp
                ro = resolve_team_org_id(cand, resolver=lookup)
                if ro:
                    return ro
                return cand
        club_cand = str(item.get("club") or "").strip()
        if club_cand:
            if club_cand.startswith("ORG-") or club_cand in self.by_org_id:
                return club_cand
            ro = resolve_team_org_id(club_cand, resolver=lookup)
            return ro or club_cand
        return ""

    def tool_resolve_assertions(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        """Deterministic post-baseline FINAL assertion grading (CONFIRMED / REFUTED / PENDING_GAMES / INCONCLUSIVE)."""
        assertions = args.get("assertions")
        if not isinstance(assertions, list):
            raise ValueError("ASSERTIONS_MUST_BE_LIST")
        tier = auth_context.effective_tier
        vis_logs = self._visible_game_logs(tier)
        lookup = build_team_org_resolver(self.organizations)

        final_matches: Dict[str, Mapping[str, Any]] = {}
        team_wl_all: Dict[str, List[int]] = {}
        team_wl_by_season: Dict[Tuple[str, str], List[int]] = {}
        for mr in self.match_results or ():
            if not isinstance(mr, Mapping):
                continue
            gid = str(mr.get("game_id") or "").strip()
            if not gid or str(mr.get("status") or "").strip().upper() != "FINAL":
                continue
            final_matches[gid] = mr
            h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
            a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
            hs, aws = mr.get("home_score"), mr.get("away_score")
            ms = str(mr.get("season") or "").strip()
            if h_o and a_o and isinstance(hs, (int, float)) and isinstance(aws, (int, float)) and hs != aws:
                for oid, won in ((h_o, hs > aws), (a_o, aws > hs)):
                    rec = team_wl_all.setdefault(oid, [0, 0])
                    rec[0 if won else 1] += 1
                    if ms:
                        srec = team_wl_by_season.setdefault((ms, oid), [0, 0])
                        srec[0 if won else 1] += 1

        def _team_win_pct(oid: Optional[str], season_val: Optional[str]) -> Optional[float]:
            if not oid:
                return None
            rec = team_wl_by_season.get((str(season_val).strip(), oid)) if season_val else None
            if not rec:
                rec = team_wl_all.get(oid)
            if not rec or (rec[0] + rec[1]) <= 0:
                return None
            return rec[0] / float(rec[0] + rec[1])

        def _opp_matches(opp_oid: Optional[str], opp_filter: str, season_val: Optional[str]) -> bool:
            fl = opp_filter.strip().lower()
            if not fl or fl == "all":
                return True
            if fl == "win_pct_gt_050":
                wp = _team_win_pct(opp_oid, season_val)
                return wp is not None and wp > 0.5
            if fl == "win_pct_lte_050":
                wp = _team_win_pct(opp_oid, season_val)
                return wp is not None and wp <= 0.5
            target_opp = resolve_team_org_id(opp_filter, resolver=lookup) or opp_filter.strip()
            return bool(opp_oid and opp_oid == target_opp)

        results: List[Dict[str, Any]] = []
        for idx, item in enumerate(assertions):
            if not isinstance(item, Mapping):
                continue
            aid = str(item.get("assertion_id") or f"assertion-{idx}").strip()
            entity_id = self._resolve_assertion_entity_id(item, lookup)
            metric = str(item.get("metric") or "").strip().lower()
            operator = str(item.get("operator") or ">=").strip()
            raw_target = item.get("target_value") if "target_value" in item else item.get("threshold")
            target_num = _parse_target_number(raw_target)
            season = item.get("season")
            opp_filter = str(item.get("opponent_filter") or "all").strip()
            baseline_gids = {str(g).strip() for g in (item.get("baseline_game_ids") or ()) if str(g).strip()}

            raw_wg = item.get("window_games")
            window_games: Optional[int] = None
            if raw_wg is not None and not isinstance(raw_wg, bool):
                try:
                    wg_i = int(raw_wg)
                    if wg_i > 0:
                        window_games = wg_i
                except (TypeError, ValueError):
                    window_games = None
            min_games = max(1, int(item.get("min_games") or 1)) if window_games is None else window_games

            baseline_date = _parse_iso_ymd(item.get("baseline_date") or item.get("baseline_observed_until"))
            if not baseline_date and item.get("baseline_generation_id"):
                cl = getattr(self, "changes_ledger", {}) or {}
                if str(cl.get("prior_generation_id") or "") == str(item["baseline_generation_id"]):
                    baseline_date = _parse_iso_ymd(cl.get("prior_observed_until"))

            if entity_id.startswith("ORG-"):
                post_matches: List[Tuple[Mapping[str, Any], bool]] = []
                for gid, mr in sorted(final_matches.items(), key=lambda kv: (str(kv[1].get("game_date") or ""), kv[0])):
                    if gid in baseline_gids:
                        continue
                    if season and str(mr.get("season") or "").strip() != season:
                        continue
                    gd = _parse_iso_ymd(mr.get("game_date"))
                    if baseline_date and (not gd or gd <= baseline_date):
                        continue
                    h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
                    a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
                    if h_o == entity_id:
                        if not _opp_matches(a_o, opp_filter, season):
                            continue
                        post_matches.append((mr, True))
                    elif a_o == entity_id:
                        if not _opp_matches(h_o, opp_filter, season):
                            continue
                        post_matches.append((mr, False))
                eval_gids = [str(m.get("game_id") or "") for m, _ in post_matches]
                if len(eval_gids) < min_games:
                    results.append({"assertion_id": aid, "status": "PENDING_GAMES", "observed_value": None, "evaluated_game_ids": eval_gids})
                    continue
                if window_games is not None:
                    post_matches = post_matches[:window_games]
                    eval_gids = eval_gids[:window_games]

                obs: Optional[float] = None
                if metric == "wins":
                    obs = float(sum(1 for m, ih in post_matches if isinstance(m.get("home_score"), (int, float)) and isinstance(m.get("away_score"), (int, float)) and ((m["home_score"] > m["away_score"]) if ih else (m["away_score"] > m["home_score"]))))
                elif metric == "losses":
                    obs = float(sum(1 for m, ih in post_matches if isinstance(m.get("home_score"), (int, float)) and isinstance(m.get("away_score"), (int, float)) and ((m["home_score"] < m["away_score"]) if ih else (m["away_score"] < m["home_score"]))))
                elif metric == "points_for_avg":
                    vals = [float(m["home_score"] if ih else m["away_score"]) for m, ih in post_matches if isinstance(m.get("home_score"), (int, float)) and isinstance(m.get("away_score"), (int, float))]
                    obs = round(sum(vals) / len(vals), 2) if vals else None
                elif metric in _PCT_METRICS:
                    eval_set = set(eval_gids)
                    t_logs = [
                        gl for gl in vis_logs
                        if str(gl.get("game_id") or "").strip() in eval_set
                        and not (gl.get("did_not_play") is True or str(gl.get("dnp_reason") or "").strip())
                        and resolve_team_org_id(gl.get("organization_id"), gl.get("team_name"), gl.get("club_name"), resolver=lookup) == entity_id
                    ]
                    if t_logs:
                        n_t = len(t_logs)
                        fga_v = [v for r in t_logs if (v := _metric_of(r, "field_goals_attempted")) is not None]
                        if metric == "ts_pct":
                            pts_v = [v for r in t_logs if (v := _metric_of(r, "points")) is not None]
                            fta_v = [v for r in t_logs if (v := _metric_of(r, "free_throws_attempted")) is not None]
                            if len(pts_v) == n_t and len(fga_v) == n_t and len(fta_v) == n_t:
                                denom = 2.0 * (sum(fga_v) + 0.44 * sum(fta_v))
                                obs = round(sum(pts_v) / denom, 4) if denom > 0 else None
                        elif metric == "efg_pct":
                            fgm_v = [v for r in t_logs if (v := _metric_of(r, "field_goals_made")) is not None]
                            fg3_v = [v for r in t_logs if (v := _metric_of(r, "three_point_made")) is not None]
                            if len(fgm_v) == n_t and len(fg3_v) == n_t and len(fga_v) == n_t and sum(fga_v) > 0:
                                obs = round((sum(fgm_v) + 0.5 * sum(fg3_v)) / sum(fga_v), 4)
            else:
                post_logs: List[Mapping[str, Any]] = []
                for gl in vis_logs:
                    if str(gl.get("person_uid") or gl.get("player_uid") or "").strip() != entity_id:
                        continue
                    if gl.get("did_not_play") is True or str(gl.get("dnp_reason") or "").strip():
                        continue
                    row_status = str(gl.get("status") or gl.get("game_status") or "").strip().upper()
                    if row_status and row_status != "FINAL":
                        continue
                    if season and str(gl.get("season") or "").strip() != season:
                        continue
                    gid = str(gl.get("game_id") or "").strip()
                    if not gid or gid in baseline_gids or gid not in final_matches:
                        continue
                    mr = final_matches[gid]
                    gd = _parse_iso_ymd(mr.get("game_date")) or _parse_iso_ymd(gl.get("game_date"))
                    if baseline_date and (not gd or gd <= baseline_date):
                        continue
                    if opp_filter and opp_filter.lower() != "all":
                        h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
                        a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
                        p_org = resolve_team_org_id(gl.get("organization_id"), gl.get("team_name"), gl.get("club_name"), resolver=lookup)
                        opp_o = (a_o if p_org == h_o else (h_o if p_org == a_o else resolve_team_org_id(gl.get("opponent_org_id"), gl.get("opponent"), resolver=lookup)))
                        if not _opp_matches(opp_o, opp_filter, season):
                            continue
                    post_logs.append(gl)
                post_logs.sort(key=lambda r: (str(_parse_iso_ymd(final_matches[str(r.get("game_id") or "").strip()].get("game_date")) or r.get("game_date") or ""), str(r.get("game_id") or "")))
                eval_gids = [str(r.get("game_id") or "") for r in post_logs if r.get("game_id")]
                if len(eval_gids) < min_games:
                    results.append({"assertion_id": aid, "status": "PENDING_GAMES", "observed_value": None, "evaluated_game_ids": eval_gids})
                    continue
                if window_games is not None:
                    post_logs = post_logs[:window_games]
                    eval_gids = eval_gids[:window_games]

                avg_map = {
                    "points_avg": "points",
                    "pts_avg": "points",
                    "pts": "points",
                    "rebounds_avg": "rebounds",
                    "reb_avg": "rebounds",
                    "reb": "rebounds",
                    "assists_avg": "assists",
                    "ast_avg": "assists",
                    "ast": "assists",
                    "minutes_avg": "minutes_played",
                    "min_avg": "minutes_played",
                }
                tot_map = {
                    "total_pts": "points",
                    "total_reb": "rebounds",
                    "total_ast": "assists",
                }
                obs = None
                n_pl = len(post_logs)
                if metric in avg_map:
                    mkey = avg_map[metric]
                    vals = [v for r in post_logs if (v := _metric_of(r, mkey)) is not None]
                    obs = round(sum(vals) / len(vals), 2) if vals else None
                elif metric in tot_map:
                    mkey = tot_map[metric]
                    vals = [v for r in post_logs if (v := _metric_of(r, mkey)) is not None]
                    obs = round(sum(vals), 2) if len(vals) == n_pl and vals else None
                elif metric == "ts_pct":
                    pts_v = [v for r in post_logs if (v := _metric_of(r, "points")) is not None]
                    fga_v = [v for r in post_logs if (v := _metric_of(r, "field_goals_attempted")) is not None]
                    fta_v = [v for r in post_logs if (v := _metric_of(r, "free_throws_attempted")) is not None]
                    if len(pts_v) == n_pl and len(fga_v) == n_pl and len(fta_v) == n_pl:
                        denom = 2.0 * (sum(fga_v) + 0.44 * sum(fta_v))
                        obs = round(sum(pts_v) / denom, 4) if denom > 0 else None
                elif metric == "efg_pct":
                    fgm_v = [v for r in post_logs if (v := _metric_of(r, "field_goals_made")) is not None]
                    fg3_v = [v for r in post_logs if (v := _metric_of(r, "three_point_made")) is not None]
                    fga_v = [v for r in post_logs if (v := _metric_of(r, "field_goals_attempted")) is not None]
                    if len(fgm_v) == n_pl and len(fg3_v) == n_pl and len(fga_v) == n_pl and sum(fga_v) > 0:
                        obs = round((sum(fgm_v) + 0.5 * sum(fg3_v)) / sum(fga_v), 4)

            if obs is None or target_num is None:
                results.append({"assertion_id": aid, "status": "INCONCLUSIVE", "observed_value": obs, "evaluated_game_ids": eval_gids})
                continue
            target_cmp = (target_num / 100.0) if (metric in _PCT_METRICS and 0.0 <= obs <= 1.0 and 1.0 < target_num <= 100.0) else target_num
            passed = _compare_op(obs, operator, target_cmp)
            status = "INCONCLUSIVE" if passed is None else ("CONFIRMED" if passed else "REFUTED")
            results.append({"assertion_id": aid, "status": status, "observed_value": obs, "evaluated_game_ids": eval_gids})

        return {"results": results}
