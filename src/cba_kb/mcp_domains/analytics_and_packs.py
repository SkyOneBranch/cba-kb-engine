"""Read-only MCP tools for REQ-275 (ENG-275-E2 & E3):
- get_player_form
- get_team_profile
- get_research_pack
- resolve_assertions
"""
from __future__ import annotations

from pathlib import Path

import copy
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..content_envelope import truncate_public_excerpt
from ..evidence_search import classify_evidence_grade_and_badge, tier_can_access_doc
from ..game_analytics import _metric_of, _parse_iso_ymd, compute_player_form, compute_team_profile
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

    def tool_get_player_form(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        uid = self._resolve_person_uid_for_analytics(args.get("person_uid"), args.get("name"))
        if not uid:
            raise ValueError("PLAYER_NOT_FOUND")
        tier = auth_context.effective_tier
        as_of_game = self._resolve_as_of_game(args.get("as_of_game"))
        return compute_player_form(
            uid,
            game_logs=self._visible_game_logs(tier),
            match_results=self.match_results,
            organizations=self.organizations,
            season=args.get("season"),
            as_of=args.get("as_of"),
            as_of_game=as_of_game,
            window_games=int(args.get("window_games") or 5),
        )

    def tool_get_team_profile(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        oid = self._resolve_org_id_for_analytics(args.get("club") or args.get("organization_id"))
        if not oid:
            raise ValueError("ORGANIZATION_NOT_FOUND")
        tier = auth_context.effective_tier
        as_of_game = self._resolve_as_of_game(args.get("as_of_game"))
        return compute_team_profile(
            oid,
            match_results=self.match_results,
            game_logs=self._visible_game_logs(tier),
            organizations=self.organizations,
            season=args.get("season"),
            as_of=args.get("as_of"),
            as_of_game=as_of_game,
        )

    def _build_orthogonal_evidence_pack(
        self,
        *,
        person_uid: Optional[str],
        organization_id: Optional[str],
        tier: str,
    ) -> List[Dict[str, Any]]:
        """Collapse evidence by origin_source_key with tier-enforced usage_rights_stage filtering."""
        allow_internal = tier_allows_internal(tier)
        grouped: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []

        docs_source: List[Mapping[str, Any]] = list(self.evidence_docs or ())
        sq_path = getattr(self, "_runtime_sqlite_path", None)
        if sq_path is not None and Path(sq_path).is_file():
            from ..runtime_sqlite import load_evidence_meta_ro

            seen_sids = {str(d.get("source_id") or d.get("chunk_id") or "").strip() for d in docs_source if isinstance(d, Mapping)}
            for sq_doc in load_evidence_meta_ro(
                Path(sq_path),
                expected_sha256=getattr(self, "_runtime_sqlite_sha256", None),
                allow_internal=allow_internal,
            ):
                sid = str(sq_doc.get("source_id") or sq_doc.get("chunk_id") or "").strip()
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
                if not tier_can_access_doc(doc, tier) and urs not in ("PUBLIC_QUOTE_ALLOWED", "PUBLIC_ALLOWED", "METADATA_LINK_ONLY"):
                    continue

            doc_uids = {str(u).strip() for u in (doc.get("person_uids") or ()) if u}
            doc_orgs = {str(o).strip() for o in (doc.get("organization_ids") or doc.get("club_ids") or ()) if o}
            if person_uid and person_uid not in doc_uids and (not organization_id or organization_id not in doc_orgs):
                continue
            if not person_uid and organization_id and organization_id not in doc_orgs:
                continue

            origin_key = str(doc.get("origin_source_key") or doc.get("source_id") or doc.get("chunk_id") or "").strip()
            if not origin_key:
                continue

            grade, badge, ep_status = classify_evidence_grade_and_badge(doc)
            url = str(doc.get("source_url") or "").strip()

            # Usage-rights stage excerpt policy
            raw_text = str(doc.get("short_excerpt") or doc.get("text") or doc.get("summary") or "").strip()
            if not allow_internal:
                if urs == "METADATA_LINK_ONLY":
                    excerpt: Optional[str] = None
                elif urs == "PUBLIC_QUOTE_ALLOWED" or not urs:
                    excerpt = truncate_public_excerpt(raw_text) if raw_text else None
                else:
                    continue
            else:
                excerpt = raw_text[:240] if raw_text else None

            if origin_key not in grouped:
                order.append(origin_key)
                grouped[origin_key] = {
                    "origin_source_key": origin_key,
                    "source_id": str(doc.get("source_id") or doc.get("chunk_id") or origin_key),
                    "title": str(doc.get("title") or ""),
                    "source_url": url or None,
                    "evidence_grade": grade,
                    "source_badge": badge,
                    "epistemic_status": ep_status,
                    "usage_rights_stage": urs or ("INTERNAL_MODEL_ALLOWED" if vis == "internal_full" else "PUBLIC_QUOTE_ALLOWED"),
                    "short_excerpt": excerpt,
                    "published_at": doc.get("published_at"),
                    "corroborating_repost_count": 0,
                    "repost_urls": [],
                }
            else:
                entry = grouped[origin_key]
                if url and url != entry.get("source_url") and url not in entry["repost_urls"]:
                    entry["repost_urls"].append(url)
                    entry["corroborating_repost_count"] = len(entry["repost_urls"])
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
            cand_bday = bio.get("birth_date") or p.get("birth_date") or master_bday or ppv_bday
            eff_bday: Optional[str] = None
            if isinstance(cand_bday, str) and len(cand_bday.strip()) >= 10:
                b_str = cand_bday.strip()[:10]
                try:
                    yr = int(b_str[:4])
                    if 1940 <= yr <= 2025:
                        eff_bday = b_str
                except ValueError:
                    eff_bday = None

            entity_profile = {
                "entity_kind": "person",
                "person_uid": person_uid,
                "canonical_name": p.get("canonical_name") or bio.get("canonical_name"),
                "organization_id": primary_org,
                "birth_date": eff_bday,  # Youth <18 keeps exact YYYY-MM-DD; legacy/restricted bio stripped for low tiers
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

            advanced_form = compute_player_form(
                person_uid,
                game_logs=self._visible_game_logs(tier),
                match_results=self.match_results,
                organizations=self.organizations,
                season=season,
                as_of=as_of,
                window_games=window_games,
            )
            if advanced_form.get("season_averages", {}).get("pts") is not None:
                claims_whitelist.append(
                    {
                        "claim_id": f"{person_uid}:season_avg_pts",
                        "entity_id": person_uid,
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
                            "metric": cl.get("metric"),
                            "value": cl.get("value"),
                            "source_kind": "FORM_INFLECTION",
                        }
                    )
        elif org_id:
            o = dict(self.by_org_id.get(org_id) or {})
            entity_profile = {
                "entity_kind": "organization",
                "organization_id": org_id,
                "canonical_name": o.get("canonical_name"),
                "short_name": o.get("short_name"),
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
        }

    def tool_resolve_assertions(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        """Deterministic post-baseline FINAL assertion grading (CONFIRMED / REFUTED / PENDING_GAMES / INCONCLUSIVE)."""
        assertions = args.get("assertions")
        if not isinstance(assertions, list):
            raise ValueError("ASSERTIONS_MUST_BE_LIST")
        tier = auth_context.effective_tier
        vis_logs = self._visible_game_logs(tier)
        lookup = build_team_org_resolver(self.organizations)

        all_match_ids = set()
        final_matches: Dict[str, Mapping[str, Any]] = {}
        for mr in self.match_results or ():
            if not isinstance(mr, Mapping):
                continue
            gid = str(mr.get("game_id") or "").strip()
            if not gid:
                continue
            all_match_ids.add(gid)
            if str(mr.get("status") or "").strip().upper() == "FINAL":
                final_matches[gid] = mr
        has_match_table = bool(all_match_ids)

        results: List[Dict[str, Any]] = []
        for idx, item in enumerate(assertions):
            if not isinstance(item, Mapping):
                continue
            aid = str(item.get("assertion_id") or f"assertion-{idx}").strip()
            entity_id = str(item.get("entity_id") or item.get("person_uid") or item.get("organization_id") or "").strip()
            metric = str(item.get("metric") or "").strip().lower()
            operator = str(item.get("operator") or ">=").strip()
            target = item.get("target_value") if "target_value" in item else item.get("threshold")
            season = item.get("season")
            min_games = max(1, int(item.get("min_games") or 1))
            baseline_date = _parse_iso_ymd(item.get("baseline_date"))
            if not baseline_date and item.get("baseline_generation_id"):
                # Fall back to prior_observed_until from changes_ledger if generation matches
                cl = getattr(self, "changes_ledger", {}) or {}
                if str(cl.get("prior_generation_id") or "") == str(item["baseline_generation_id"]):
                    baseline_date = _parse_iso_ymd(cl.get("prior_observed_until"))

            if entity_id.startswith("ORG-"):
                post_matches: List[Tuple[Mapping[str, Any], bool]] = []
                for gid, mr in sorted(final_matches.items(), key=lambda kv: (str(kv[1].get("game_date") or ""), kv[0])):
                    if season and str(mr.get("season") or "").strip() != season:
                        continue
                    gd = _parse_iso_ymd(mr.get("game_date"))
                    if baseline_date and (not gd or gd <= baseline_date):
                        continue
                    h_o = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
                    a_o = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
                    if h_o == entity_id:
                        post_matches.append((mr, True))
                    elif a_o == entity_id:
                        post_matches.append((mr, False))
                eval_gids = [str(m.get("game_id") or "") for m, _ in post_matches]
                if len(eval_gids) < min_games:
                    results.append({"assertion_id": aid, "status": "PENDING_GAMES", "observed_value": None, "evaluated_game_ids": eval_gids})
                    continue
                obs: Optional[float] = None
                if metric == "wins":
                    obs = float(sum(1 for m, ih in post_matches if isinstance(m.get("home_score"), (int, float)) and isinstance(m.get("away_score"), (int, float)) and ((m["home_score"] > m["away_score"]) if ih else (m["away_score"] > m["home_score"]))))
                elif metric == "points_for_avg":
                    vals = [float(m["home_score"] if ih else m["away_score"]) for m, ih in post_matches if isinstance(m.get("home_score"), (int, float)) and isinstance(m.get("away_score"), (int, float))]
                    obs = round(sum(vals) / len(vals), 2) if vals else None
                if obs is None or not isinstance(target, (int, float)):
                    results.append({"assertion_id": aid, "status": "INCONCLUSIVE", "observed_value": obs, "evaluated_game_ids": eval_gids})
                    continue
                passed = _compare_op(obs, operator, float(target))
                status = "INCONCLUSIVE" if passed is None else ("CONFIRMED" if passed else "REFUTED")
                results.append({"assertion_id": aid, "status": status, "observed_value": obs, "evaluated_game_ids": eval_gids})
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
                    if has_match_table:
                        if not gid or gid not in final_matches:
                            continue
                    gd = (_parse_iso_ymd(final_matches[gid].get("game_date")) if gid in final_matches else None) or _parse_iso_ymd(gl.get("game_date"))
                    if baseline_date and (not gd or gd <= baseline_date):
                        continue
                    post_logs.append(gl)
                post_logs.sort(key=lambda r: (str(r.get("game_date") or ""), str(r.get("game_id") or "")))
                eval_gids = [str(r.get("game_id") or "") for r in post_logs if r.get("game_id")]
                if len(eval_gids) < min_games:
                    results.append({"assertion_id": aid, "status": "PENDING_GAMES", "observed_value": None, "evaluated_game_ids": eval_gids})
                    continue

                metric_map = {
                    "points_avg": "points",
                    "pts_avg": "points",
                    "rebounds_avg": "rebounds",
                    "reb_avg": "rebounds",
                    "assists_avg": "assists",
                    "ast_avg": "assists",
                    "minutes_avg": "minutes_played",
                }
                obs = None
                if metric in metric_map:
                    mkey = metric_map[metric]
                    vals = [v for r in post_logs if (v := _metric_of(r, mkey)) is not None]
                    obs = round(sum(vals) / len(vals), 2) if vals else None
                elif metric == "ts_pct":
                    n_pl = len(post_logs)
                    pts_v = [v for r in post_logs if (v := _metric_of(r, "points")) is not None]
                    fga_v = [v for r in post_logs if (v := _metric_of(r, "field_goals_attempted")) is not None]
                    fta_v = [v for r in post_logs if (v := _metric_of(r, "free_throws_attempted")) is not None]
                    if len(pts_v) == n_pl and len(fga_v) == n_pl and len(fta_v) == n_pl:
                        denom = 2.0 * (sum(fga_v) + 0.44 * sum(fta_v))
                        obs = round(sum(pts_v) / denom, 4) if denom > 0 else None

                if obs is None or not isinstance(target, (int, float)):
                    results.append({"assertion_id": aid, "status": "INCONCLUSIVE", "observed_value": obs, "evaluated_game_ids": eval_gids})
                    continue
                passed = _compare_op(obs, operator, float(target))
                status = "INCONCLUSIVE" if passed is None else ("CONFIRMED" if passed else "REFUTED")
                results.append({"assertion_id": aid, "status": status, "observed_value": obs, "evaluated_game_ids": eval_gids})

        return {"results": results}
