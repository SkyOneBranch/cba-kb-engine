"""Entity resolution, person dossier, and club roster domain handlers (REQ-269 M2)."""
from __future__ import annotations

import copy
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..canonical_projection import display_discrepancy_zh, display_role_zh
from ..demand_ledger import DEMAND_LEDGER_SCHEMA, load_demand_ledger, record_supply_stage
from ..identity_links import SYSTEMS
from ..kc_visibility import project_bio_without_evidence_digests, project_public_bio
from ..known_time import parse_as_of
from ..mcp_auth import AuthContext, tier_allows_internal, tier_allows_quote_spans, tier_visibility
from .definitions import _ALL_DOSSIER_SECTIONS, DEFAULT_PUBLIC_GAME_LOGS_CAP, _SEASON_RE, _YOUTH_STAGE_LABELS_ZH
from .stats_bridge import _ActiveRosterDict, _normalize_text
from .tier_guardrails import (
    _extract_https_urls,
    _sanitize_value_for_tier,
    project_public_stat_row,
    record_visible_to_tier,
    stat_visible_to_tier,
)
from .roster_and_origins import (
    annotate_foreign_identity_tracks,
    attach_player_origins_to_roster,
    build_all_clubs_compact_roster,
    build_available_clubs_catalog,
    build_batch_person_dossiers,
    build_club_alias_metadata,
    build_freshness_envelope,
    collect_club_linked_content,
    compute_contract_distribution,
    format_person_origins,
    resolve_active_foreign_rows,
    resolve_person_primary_club_and_names,
)
from .upstream_health import probe_upstream_collector_health


class _EntityAndRosterMixin:
    """Domain methods for status, entity resolution, person dossiers, and club rosters."""

    def _club_aliases_for(self, club_query: str) -> Set[str]:
        res = self.club_registry.resolve_search(club_query)
        if res.is_resolved and res.organization_id:
            aliases = self.club_registry.all_aliases_for(res.organization_id)
            org = self.by_org_id.get(res.organization_id)
            if org:
                for n in (org.get("organization_id"), org.get("canonical_name"), org.get("short_name"), *(org.get("aliases") or ())):
                    if n:
                        aliases.add(_normalize_text(n))
            return aliases
        q_cf = _normalize_text(club_query)
        return {q_cf} if q_cf else set()

    def _club_matches(self, candidate_club: Any, club_query: str) -> bool:
        if not club_query:
            return True
        c_raw = str(candidate_club or "").strip()
        if not c_raw:
            return False
        q_res = self.club_registry.resolve_search(club_query)
        c_res = self.club_registry.resolve_strict(c_raw)
        if q_res.is_resolved and c_res.is_resolved:
            return q_res.organization_id == c_res.organization_id
        c_cf = _normalize_text(c_raw)
        if q_res.is_resolved and q_res.organization_id:
            return c_cf in self._club_aliases_for(club_query)
        return c_cf == _normalize_text(club_query)

    def _resolve_club_info(self, club_query: str) -> Tuple[str, Optional[str], Set[str]]:
        res = self.club_registry.resolve_search(club_query)
        if res.is_resolved and res.organization_id:
            org = self.by_org_id.get(res.organization_id)
            if org is not None:
                display = str(org.get("short_name") or org.get("canonical_name") or res.short_name or club_query)
                return display, res.organization_id, self._club_aliases_for(club_query)
            return str(res.short_name or res.canonical_name or club_query), res.organization_id, self._club_aliases_for(club_query)
        return club_query.strip(), None, {_normalize_text(club_query)}

    def _person_match_dict(self, p: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "entity_id": str(p.get("person_uid") or ""),
            "entity_kind": "person",
            "canonical_name": str(p.get("canonical_name") or ""),
            "club": str(p.get("current_club") or p.get("primary_club") or ""),
            "role": str(p.get("primary_role") or ""),
            "aliases": list(p.get("aliases") or []),
        }

    def _org_match_dict(self, o: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "entity_id": str(o.get("organization_id") or ""),
            "entity_kind": "organization",
            "canonical_name": str(o.get("canonical_name") or ""),
            "club": str(o.get("short_name") or o.get("canonical_name") or ""),
            "role": "CLUB",
            "aliases": list(o.get("aliases") or []),
        }

    # ------------------------------------------------------------------
    # Tool 1: kb_status
    # ------------------------------------------------------------------
    def tool_kb_status(self, arguments: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        from .rulesets_and_slo import build_kb_status_payload

        return build_kb_status_payload(self, auth_context)

    # ------------------------------------------------------------------
    # Tool 2: resolve_entity
    # ------------------------------------------------------------------
    def tool_resolve_entity(self, arguments: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        from .resolve_param_guard import apply_strict_disambiguation, parse_resolve_entity_arguments

        parsed_args, param_err = parse_resolve_entity_arguments(arguments)
        if param_err is not None:
            return param_err
        assert parsed_args is not None
        query = parsed_args["query"]
        entity_kind = parsed_args["entity_kind"]
        club_hint = parsed_args["club_hint"]
        all_club_filters = parsed_args["all_club_filters"]
        season_filter = parsed_args["season"]
        strict_disamb = parsed_args["strict_disambiguation"]
        system, separator, external = query.partition(":")
        if self.identity_links is not None and separator and system in SYSTEMS and entity_kind in ("any", "person"):
            matches = [
                self._person_match_dict(self._person_by_uid[uid])
                for uid in sorted(self.identity_links.lookup(system, external, self._cutoff))
                if uid in self._person_by_uid
            ]
            matches, mismatch_resp = apply_strict_disambiguation(
                self, matches, query=query, club_hint=club_hint,
                club_filters=all_club_filters, season_filter=season_filter, strict_disamb=strict_disamb,
            )
            if mismatch_resp is not None:
                return mismatch_resp
            ext_resp = self._resolve_response(matches, query, club_hint)
            ext_resp["matched"] = ext_resp.get("status") == "RESOLVED"
            return ext_resp
        q_cf = _normalize_text(query)

        exact_id_matches: List[Dict[str, Any]] = []
        exact_name_matches: List[Dict[str, Any]] = []
        alias_or_partial_matches: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()

        if entity_kind in ("any", "person"):
            for p in self.persons:
                uid = str(p.get("person_uid") or "")
                cname = _normalize_text(p.get("canonical_name"))
                ename = _normalize_text(p.get("english_name"))
                aliases = [_normalize_text(a) for a in (p.get("aliases") or ()) if a]

                if uid and _normalize_text(uid) == q_cf:
                    if uid not in seen_ids:
                        seen_ids.add(uid)
                        exact_id_matches.append(self._person_match_dict(p))
                    continue

                if q_cf in (cname, ename):
                    if uid not in seen_ids:
                        seen_ids.add(uid)
                        exact_name_matches.append(self._person_match_dict(p))
                    continue

                if (
                    q_cf in aliases
                    or (q_cf and q_cf in cname)
                    or (q_cf and q_cf in ename)
                    or any(q_cf and q_cf in a for a in aliases)
                ):
                    if uid not in seen_ids:
                        seen_ids.add(uid)
                        alias_or_partial_matches.append(self._person_match_dict(p))
            from .multi_competition_and_pulse import search_fiba_person_candidates
            for fc in search_fiba_person_candidates(self, query):
                fuid = str(fc.get('entity_id') or '')
                if fuid and fuid not in seen_ids:
                    seen_ids.add(fuid)
                    if _normalize_text(fc.get('canonical_name')) == q_cf or _normalize_text(fuid) == q_cf:
                        exact_name_matches.append(fc)
                    else:
                        alias_or_partial_matches.append(fc)

        correction_notice: Optional[str] = None
        if entity_kind in ("any", "organization"):
            reg_res = self.club_registry.resolve_search(query)
            if reg_res.status == "AMBIGUOUS":
                for cand in reg_res.candidates:
                    if cand.organization_id in seen_ids:
                        continue
                    seen_ids.add(cand.organization_id)
                    org = self.by_org_id.get(cand.organization_id)
                    if org is not None:
                        exact_name_matches.append(self._org_match_dict(org))
                    else:
                        exact_name_matches.append(
                            {
                                "entity_id": cand.organization_id,
                                "entity_kind": "organization",
                                "canonical_name": cand.canonical_name,
                                "short_name": cand.short_name,
                                "club": cand.canonical_name,
                                "aliases": [],
                            }
                        )
            elif reg_res.is_resolved and reg_res.organization_id:
                org = self.by_org_id.get(reg_res.organization_id)
                if org is not None and reg_res.organization_id not in seen_ids:
                    seen_ids.add(reg_res.organization_id)
                    if reg_res.match_kind == "exact":
                        exact_name_matches.append(self._org_match_dict(org))
                    else:
                        alias_or_partial_matches.append(self._org_match_dict(org))
                    if reg_res.correction_notice:
                        correction_notice = reg_res.correction_notice
            else:
                for o in self.organizations:
                    oid = str(o.get("organization_id") or "")
                    cname = _normalize_text(o.get("canonical_name"))
                    sname = _normalize_text(o.get("short_name"))
                    aliases = [_normalize_text(a) for a in (o.get("aliases") or ()) if a]

                    if oid and _normalize_text(oid) == q_cf:
                        if oid not in seen_ids:
                            seen_ids.add(oid)
                            exact_id_matches.append(self._org_match_dict(o))
                        continue
                    if q_cf in (cname, sname):
                        if oid not in seen_ids:
                            seen_ids.add(oid)
                            exact_name_matches.append(self._org_match_dict(o))
                        continue
                    if q_cf in aliases:
                        if oid not in seen_ids:
                            seen_ids.add(oid)
                            alias_or_partial_matches.append(self._org_match_dict(o))

        matched_mode = "EXACT"
        if exact_id_matches:
            matches = exact_id_matches
        elif exact_name_matches:
            matches = exact_name_matches
        else:
            matches = alias_or_partial_matches
            matched_mode = "ALIAS"

        # REQ-261-1 / REQ-282: Person pinyin / initials / homophone fallback + club-scoped edit-distance-1
        person_pinyin_matched = False
        person_ed1_matched = False
        if not matches and entity_kind in ("any", "person") and q_cf:
            cand_uids: List[str] = []
            if len(q_cf) >= 2 and q_cf.isascii():
                for u in (*self._person_by_pinyin.get(q_cf, ()), *self._person_by_initials.get(q_cf, ())):
                    if u not in cand_uids:
                        cand_uids.append(u)
            elif len(q_cf) >= 2 and not q_cf.isascii():
                for py_cand in self.club_registry.derive_pinyin_candidates(query):
                    for u in self._person_by_pinyin.get(py_cand, ()):
                        if u in self._person_by_uid and u not in cand_uids:
                            cn_clean = _normalize_text(self._person_by_uid[u].get("canonical_name"))
                            if not cn_clean or cn_clean.isascii() or len(cn_clean) == len(q_cf):
                                cand_uids.append(u)
            if cand_uids:
                matches = [
                    self._person_match_dict(self._person_by_uid[u])
                    for u in cand_uids
                    if u in self._person_by_uid
                ]
                person_pinyin_matched = bool(matches)
                if person_pinyin_matched:
                    matched_mode = "PINYIN_HOMOPHONE"

        if not matches and club_hint and entity_kind in ("any", "person") and len(q_cf) >= 2 and not q_cf.isascii():
            from ..club_registry import _levenshtein_1_or_more
            ed1_matches: List[Dict[str, Any]] = []
            for p in self.persons:
                uid_p = str(p.get("person_uid") or "").strip()
                if not uid_p or uid_p.upper().startswith("PERS-GRASS-"):
                    continue
                pm = self._person_match_dict(p)
                if not (
                    self._club_matches(pm.get("club"), club_hint)
                    or self._club_matches(p.get("primary_organization_id"), club_hint)
                    or self._club_matches(p.get("last_registered_club"), club_hint)
                ):
                    continue
                cn_p = _normalize_text(p.get("canonical_name"))
                if len(cn_p) >= 2 and not cn_p.isascii() and _levenshtein_1_or_more(q_cf, cn_p) == 1:
                    ed1_matches.append(pm)
            if ed1_matches:
                matches = ed1_matches
                person_ed1_matched = True
                matched_mode = "CLUB_SCOPED_EDIT_DISTANCE_1"

        matches, mismatch_resp = apply_strict_disambiguation(
            self, matches, query=query, club_hint=club_hint,
            club_filters=all_club_filters, season_filter=season_filter, strict_disamb=strict_disamb,
        )
        if mismatch_resp is not None:
            return mismatch_resp

        if not matches and entity_kind in ("any", "person"):
            r4_matches = self._resolve_cbanet_multi_fallback(query, club_hint=club_hint, as_of=arguments.get("as_of"))
            if r4_matches:
                matches = r4_matches
                matched_mode = "CBANET_MULTI_EXACT"

        resp = self._resolve_response(matches, query, club_hint)
        resp["matched"] = resp.get("status") == "RESOLVED"
        if resp.get("status") in ("AMBIGUOUS", "RESOLVED"):
            resp["candidates"] = list(matches)
        elif resp.get("status") == "NOT_FOUND":
            resp["candidates"] = []
        if person_pinyin_matched and resp.get("status") == "RESOLVED" and matches:
            target_nm = matches[0].get("canonical_name") or matches[0].get("entity_id")
            correction_notice = f"已为您按拼音/同音匹配「{target_nm}」（输入词「{query}」）"
        elif person_ed1_matched and resp.get("status") == "RESOLVED" and matches:
            target_nm = matches[0].get("canonical_name") or matches[0].get("entity_id")
            correction_notice = f"已为您按队内相近姓名匹配「{target_nm}」（输入词「{query}」）"
        if correction_notice and resp.get("status") == "RESOLVED":
            resp["correction_notice"] = correction_notice
        st_r = resp.get("status")
        if st_r == "RESOLVED" and matches:
            resp["resolution_meta"] = {
                "mode": matched_mode,
                "queried_name": query,
                "resolved_person_uid": matches[0].get("entity_id") if matches[0].get("entity_kind") == "person" else None,
                "resolved_name": matches[0].get("canonical_name"),
                "candidates": [],
            }
        elif st_r == "AMBIGUOUS":
            resp["resolution_meta"] = {
                "mode": "AMBIGUOUS_REJECTED",
                "queried_name": query,
                "resolved_person_uid": None,
                "resolved_name": None,
                "candidates": list(matches),
            }
        else:
            resp["resolution_meta"] = {
                "mode": "NOT_FOUND_REJECTED",
                "queried_name": query,
                "resolved_person_uid": None,
                "resolved_name": None,
                "candidates": [],
            }
        return resp

    def record_loaded_supply(self) -> None:
        if not self.demand_ledger_path or not self.shard_manifest_sha256 or not self.published_demands:
            return
        published_ids = {row["demand_id"] for row in self.published_demands}
        subjects = {}
        for row in load_demand_ledger(self.demand_ledger_path):
            demand = row.get("demand_id")
            if row.get("schema") != DEMAND_LEDGER_SCHEMA or not isinstance(demand, str) or demand not in published_ids:
                continue
            subject = row.get("subject_ref")
            query = row.get("query_key_normalized")
            if subject is None and self.identity_links is not None and isinstance(query, str):
                system, separator, external = query.partition(":")
                if separator and system in SYSTEMS:
                    matches = self.identity_links.lookup(system, external)
                    if len(matches) == 1:
                        subject = next(iter(matches))
            if isinstance(subject, str) and (
                subject in self._person_by_uid or any(org.get("organization_id") == subject for org in self.organizations)
            ):
                subjects.setdefault(subject, set()).add(demand)
        record_supply_stage(
            self.demand_ledger_path, demand_ids=set().union(*subjects.values()),
            published=self.published_demands, snapshot_digest=self.shard_manifest_sha256, stage="LOADED",
        )
        self._loaded_demand_ids = subjects

    def _safe_record_demand_miss(self, *, query: str, miss_reason: str, query_type: str, club_hint: str = "") -> None:
        if self.demand_ledger_path is None:
            return
        dedup_key = (miss_reason, str(query or "").strip().casefold())
        # Bounded per-process rate-limit: cap unique keys (256) and per-key writes (16)
        count = self._demand_miss_counts.get(dedup_key, 0)
        if (count == 0 and len(self._demand_miss_counts) >= 256) or count >= 16:
            return
        self._demand_miss_counts[dedup_key] = count + 1
        try:
            from ..demand_ledger import record_demand_miss

            record_demand_miss(
                self.demand_ledger_path,
                query_key=query,
                miss_reason=miss_reason,
                query_type=query_type,
                club_hint=club_hint or None,
            )
        except (OSError, ValueError):
            # Graceful read-only or corrupt-file fallback
            pass

    def _resolve_cbanet_multi_fallback(
        self, query: str, *, club_hint: str = "", as_of: Any = None,
    ) -> List[Dict[str, Any]]:
        from .multi_competition_and_pulse import lookup_person_cross_trajectories

        trajs = lookup_person_cross_trajectories(self, person_uid=query, name=query, as_of=as_of)
        if not trajs:
            return []
        hint_cf = str(club_hint or "").strip().casefold()
        if hint_cf:
            trajs = [
                {**e, "trajectories": segs}
                for e in trajs
                if (segs := [sc for sc in (e.get("trajectories") or ()) if hint_cf in str(sc.get("team_name") or "").casefold()])
            ]
            if not trajs:
                return []

        def _join_dedup(segs: Sequence[Mapping[str, Any]], *keys: str) -> str:
            vals = [str(v).strip() for sc in segs for v in (next((sc.get(k) for k in keys if sc.get(k)), None),) if v and str(v).strip()]
            return " → ".join(dict.fromkeys(vals))

        if len(trajs) == 1 and not trajs[0].get("needs_human_disambiguation"):
            t0, segs = trajs[0], list(trajs[0].get("trajectories") or ())
            subs = list(dict.fromkeys(str(sc.get("subsystem") or "") for sc in segs if sc.get("subsystem"))) or list(t0.get("subsystems") or ())
            tname = _join_dedup(segs, "team_name") if hint_cf else str(t0.get("team_name") or _join_dedup(segs, "team_name"))
            cname = _join_dedup(segs, "competition_name", "competition_label") if hint_cf else str(t0.get("competition_name") or _join_dedup(segs, "competition_name", "competition_label"))
            sea = _join_dedup(segs, "season", "season_year") if hint_cf else str(t0.get("season") or _join_dedup(segs, "season", "season_year"))
            cand: Dict[str, Any] = {
                "entity_id": str(t0.get("candidate_key") or ""), "entity_kind": "person",
                "canonical_name": str(t0.get("normalized_name") or query), "competition_scope": "CBANET_MULTI",
                "subsystem": " / ".join(subs), "subsystems": subs, "competition_name": cname,
                "team_name": tname, "club": tname, "season": sea, "role": "PLAYER", "aliases": [],
                "rights_classification": "PUBLIC_FACTUAL_STATS", "needs_human_disambiguation": False,
                "disambiguation_required": False, "aggregated_totals_allowed": True,
            }
            if t0.get("birth_date"):
                cand["birth_date"] = t0["birth_date"]
            return [cand]

        cands: List[Dict[str, Any]] = []
        for entry in trajs:
            ck, nm, segs = str(entry.get("candidate_key") or ""), str(entry.get("normalized_name") or query), list(entry.get("trajectories") or ())
            groups: List[Tuple[str, str, List[Mapping[str, Any]]]] = []
            by_pair: Dict[Tuple[str, str], List[Mapping[str, Any]]] = {}
            for sc in segs:
                pair = (str(sc.get("subsystem") or ""), str(sc.get("team_name") or ""))
                if pair not in by_pair:
                    by_pair[pair] = []
                    groups.append((pair[0], pair[1], by_pair[pair]))
                by_pair[pair].append(sc)
            if len(trajs) == 1 and len(groups) == 1 and len(segs) >= 2:
                groups = [(str(sc.get("subsystem") or ""), str(sc.get("team_name") or ""), [sc]) for sc in segs]
            if not groups:
                cands.append({
                    "entity_id": ck, "candidate_key": ck, "entity_kind": "person", "canonical_name": nm,
                    "competition_scope": "CBANET_MULTI", "subsystem": " / ".join(entry.get("subsystems") or ()),
                    "competition_name": "", "team_name": "", "club": "", "season": "", "games_played": None, "ppg": None,
                    "role": "PLAYER", "aliases": [], "rights_classification": "PUBLIC_FACTUAL_STATS",
                    "needs_human_disambiguation": True, "disambiguation_required": True, "aggregated_totals_allowed": False,
                })
                continue
            for idx, (sub, tname, grp) in enumerate(groups, 1):
                rep = grp[-1]
                rep_eid = next((str(e) for sc in grp for e in (sc.get("player_entity_ids") or ()) if e), "")
                gp = rep.get("games_played") if rep.get("games_played") is not None else rep.get("games")
                cands.append({
                    "entity_id": rep_eid or f"{ck}#{idx}", "candidate_key": ck, "entity_kind": "person",
                    "canonical_name": nm, "competition_scope": "CBANET_MULTI", "subsystem": sub,
                    "competition_name": _join_dedup(grp, "competition_name", "competition_label"),
                    "team_name": tname, "club": tname, "season": _join_dedup(grp, "season", "season_year"),
                    "games_played": gp, "ppg": rep.get("ppg"), "role": "PLAYER", "aliases": [],
                    "rights_classification": "PUBLIC_FACTUAL_STATS", "needs_human_disambiguation": True,
                    "disambiguation_required": True, "aggregated_totals_allowed": False,
                })
        return cands

    def _resolve_response(self, matches: list[dict], query: str, club_hint: str) -> dict:
        if not matches:
            self._safe_record_demand_miss(
                query=query,
                miss_reason="ENTITY_NOT_FOUND",
                query_type="resolve_entity",
                club_hint=club_hint,
            )
            return {
                "status": "NOT_FOUND",
                "matches": [],
                "clarification_needed": False,
            }
        if len(matches) == 1:
            if self.demand_ledger_path and self.shard_manifest_sha256 and self.published_demands:
                record_supply_stage(
                    self.demand_ledger_path, demand_ids=self._loaded_demand_ids.get(matches[0]["entity_id"], set()),
                    published=self.published_demands, snapshot_digest=self.shard_manifest_sha256, stage="HIT",
                )
            return {
                "status": "RESOLVED",
                "entity_id": matches[0]["entity_id"],
                "matches": matches,
                "clarification_needed": False,
            }
        self._safe_record_demand_miss(
            query=query,
            miss_reason="AMBIGUOUS_QUERY",
            query_type="resolve_entity",
            club_hint=club_hint,
        )
        return {
            "status": "AMBIGUOUS",
            "matches": matches,
            "clarification_needed": True,
        }

    # ------------------------------------------------------------------
    # Tool 3: get_person_dossier
    # ------------------------------------------------------------------
    def _resolve_single_person(
        self,
        *,
        person_uid: Optional[str],
        name: Optional[str],
        club_hint: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        if person_uid:
            uid_s = str(person_uid).strip()
            p = self._person_by_uid.get(uid_s)
            if p is not None:
                return p, {
                    "resolution_meta": {
                        "mode": "EXACT",
                        "queried_name": uid_s,
                        "resolved_person_uid": uid_s,
                        "resolved_name": p.get("canonical_name"),
                        "candidates": [],
                    }
                }
            return None, {
                "status": "NOT_FOUND",
                "person_uid": uid_s,
                "resolution_meta": {
                    "mode": "NOT_FOUND_REJECTED",
                    "queried_name": uid_s,
                    "resolved_person_uid": None,
                    "resolved_name": None,
                    "candidates": [],
                },
            }

        if name:
            res = self.tool_resolve_entity(
                {"query": name, "entity_kind": "person", "club_hint": club_hint or ""},
                AuthContext("public", "internal", "internal:resolve", True),
            )
            if res["status"] == "RESOLVED":
                uid = res["matches"][0]["entity_id"]
                notice = res.get("correction_notice")
                meta_d: Dict[str, Any] = {"resolution_meta": res.get("resolution_meta")}
                if notice:
                    meta_d["correction_notice"] = notice
                return self._person_by_uid.get(uid), meta_d
            return None, res

        raise ValueError("Either person_uid or name is required")

    def tool_get_person_dossier(
        self,
        arguments: Mapping[str, Any],
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        from .entity_dossier_helpers import build_person_dossier_payload

        return build_person_dossier_payload(self, arguments, auth_context)

    # ------------------------------------------------------------------
    # Tool 4: get_club_roster
    # ------------------------------------------------------------------
    def tool_get_club_roster(
        self,
        arguments: Mapping[str, Any],
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        tier = auth_context.effective_tier
        club_query = str(arguments.get("club") or "").strip()
        season = str(arguments.get("season") or "").strip()
        include_origins = bool(arguments.get("include_player_origins", False))
        if club_query.upper() == "ALL":
            return build_all_clubs_compact_roster(
                self, season=season, include_player_origins=include_origins, auth_context=auth_context,
            )

        if not club_query:
            if len(self.organizations) == 1:
                only_org = self.organizations[0]
                club_query = str(
                    only_org.get("short_name")
                    or only_org.get("canonical_name")
                    or only_org.get("organization_id")
                    or ""
                ).strip()
            else:
                return {
                    "status": "CLUB_PARAMETER_REQUIRED",
                    "message": "多俱乐部数据集下请指定 club 参数（如 深圳、广东 或 organization_id）。",
                    "available_clubs": build_available_clubs_catalog(self.club_registry, self.organizations),
                    "effective_tier": tier,
                }

        club_res = self.club_registry.resolve_search(club_query, season=season or None)
        if club_res.status == "AMBIGUOUS":
            self._safe_record_demand_miss(
                query=club_query,
                miss_reason="AMBIGUOUS_CLUB",
                query_type="get_club_roster",
            )
            return {
                "status": "AMBIGUOUS",
                "clarification_needed": True,
                "message": f"「{club_query}」对应多支 CBA 俱乐部，请明确指定具体球队。",
                "candidates": [c.to_dict() for c in club_res.candidates],
                "effective_tier": tier,
            }

        club_display, org_id, _ = self._resolve_club_info(club_query)

        # Use pre-built O(1) by_org_season index when (org_id, season) are known; rebuild if dataset mutated
        if hasattr(self, "_mutation_epoch") and hasattr(self, "_by_org_season_epoch") and self._mutation_epoch() != self._by_org_season_epoch:
            self.by_org_season = self._build_org_season_index()
        indexed_rows = self.by_org_season.get((org_id, season), ()) if (org_id and season) else None
        ledger_source = (
            [r for r in indexed_rows if r.get("_index_source") == "roster_ledger"]
            if indexed_rows is not None
            else self.roster_ledger
        )
        master_source = (
            [r for r in indexed_rows if r.get("_index_source") == "master_rows"]
            if indexed_rows is not None
            else self.master_rows
        )
        foreign_source = (
            [r for r in indexed_rows if r.get("_index_source") == "foreign_rows"]
            if indexed_rows is not None
            else self.foreign_rows
        )

        ledger_entries: List[Dict[str, Any]] = []
        for entry in ledger_source:
            if not record_visible_to_tier(entry, tier):
                continue
            if indexed_rows is None:
                if not self._club_matches(entry.get("club") or entry.get("organization_id"), club_query):
                    continue
                if season and str(entry.get("season") or "").strip() != season:
                    continue
            clean_entry = {k: v for k, v in entry.items() if k != "_index_source"}
            ledger_entries.append(copy.deepcopy(clean_entry))
        if not tier_allows_internal(tier):
            from .comparisons_and_slots import redact_minor_roster_entries
            from .entity_dossier_helpers import get_cached_grassroots_minors

            _m_uids, _m_names = get_cached_grassroots_minors(self)
            ledger_entries = redact_minor_roster_entries(ledger_entries, minor_uids=_m_uids, minor_names=_m_names)

        movement_ledger: Dict[str, List[Dict[str, Any]]] = {}
        contract_dist: Dict[str, int] = {}
        active_domestic: List[Dict[str, Any]] = []
        active_foreign: List[Dict[str, Any]] = []

        from .roster_and_origins import is_inactive_foreign_row

        _INACTIVE_DOMESTIC_STATUSES = {
            "CANCELLED", "CANCELED", "DELETED", "REVOKED", "UNREGISTERED",
            "WAIVED", "TRANSFERRED", "INACTIVE", "DEPARTED", "取消注册", "撤销注册",
        }
        inactive_domestic_ts_by_uid: Dict[str, str] = {}
        inactive_domestic_ts_by_name: Dict[str, str] = {}

        def _entry_ts(row: Mapping[str, Any]) -> str:
            return str(row.get("effective_at") or row.get("published_at") or "").strip()

        def _entry_names(row: Mapping[str, Any]) -> List[str]:
            vals = []
            for nk in ("player_zh", "player_name", "canonical_name", "player_en", "player"):
                nv = " ".join(str(row.get(nk) or "").strip().casefold().split())
                if nv and nv not in vals:
                    vals.append(nv)
            return vals

        for entry in ledger_entries:
            reg_type = str(entry.get("registration_type") or "").strip().upper()
            cat = str(entry.get("movement_category") or "UNKNOWN")
            if reg_type != "STAFF":
                movement_ledger.setdefault(cat, []).append(entry)
            raw_ctype = str(entry.get("contract_category") or entry.get("contract_type") or "").strip()
            ctype = raw_ctype or ("外援" if reg_type == "FOREIGN" else "UNKNOWN")
            is_foreign = (ctype == "外援" or reg_type == "FOREIGN" or "FOREIGN" in cat.upper())
            if is_foreign and reg_type != "STAFF":
                # Feed all active/registered/inactive foreign ledger rows into unified timeline resolution
                st_u = str(entry.get("status") or entry.get("status_code") or "").strip().upper()
                if is_inactive_foreign_row(entry) or st_u in ("ACTIVE", "REGISTERED", "PRE_REGISTERED", ""):
                    active_foreign.append(entry)
                continue
            entry_statuses = {
                str(entry.get(k) or "").strip().upper()
                for k in ("status_code", "status", "registration_status", "registration_status_raw", "display_status")
            }
            if bool(entry_statuses & _INACTIVE_DOMESTIC_STATUSES):
                e_uid = str(entry.get("person_uid") or entry.get("player_uid") or "").strip()
                e_ts = _entry_ts(entry)
                if e_uid:
                    if e_ts >= inactive_domestic_ts_by_uid.get(e_uid, ""):
                        inactive_domestic_ts_by_uid[e_uid] = e_ts
                else:
                    for en in _entry_names(entry):
                        if e_ts >= inactive_domestic_ts_by_name.get(en, ""):
                            inactive_domestic_ts_by_name[en] = e_ts
            elif str(entry.get("status") or "").upper() == "ACTIVE" and reg_type != "STAFF" and entry.get("current_snapshot_evidence") is not False:
                active_domestic.append(entry)

        def _superseded_by_inactive(row: Mapping[str, Any], uid_map: Mapping[str, str], name_map: Mapping[str, str]) -> bool:
            r_ts = _entry_ts(row)
            r_uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
            if r_uid:
                if r_uid in uid_map and (not r_ts or uid_map[r_uid] >= r_ts):
                    return True
                return False
            for rn in _entry_names(row):
                if rn in name_map and (not r_ts or name_map[rn] >= r_ts):
                    return True
            return False

        if inactive_domestic_ts_by_uid or inactive_domestic_ts_by_name:
            active_domestic = [
                r for r in active_domestic
                if not _superseded_by_inactive(r, inactive_domestic_ts_by_uid, inactive_domestic_ts_by_name)
            ]

        # Supplement from master_rows / foreign_rows (using pre-built index when available)
        if not active_domestic:
            for row in master_source:
                if row.get("is_current_active") is False or row.get("current_snapshot_evidence") is False:
                    continue
                if not record_visible_to_tier(row, tier):
                    continue
                if indexed_rows is None:
                    if not (
                        self._club_matches(row.get("organization_id"), club_query)
                        or self._club_matches(row.get("club") or row.get("club_official"), club_query)
                    ):
                        continue
                    if season and str(row.get("season") or "").strip() != season:
                        continue
                clean_row = {k: v for k, v in row.items() if k != "_index_source"}
                active_domestic.append(copy.deepcopy(clean_row))

        for frow in foreign_source:
            if not record_visible_to_tier(frow, tier):
                continue
            if indexed_rows is None:
                if not (
                    self._club_matches(frow.get("organization_id"), club_query)
                    or self._club_matches(frow.get("club") or frow.get("club_official"), club_query)
                ):
                    continue
                if season and str(frow.get("season") or "").strip() != season:
                    continue
            active_foreign.append(copy.deepcopy({k: v for k, v in frow.items() if k != "_index_source"}))

        # Deduplicate active_domestic & active_foreign: confirmed PERS-* UIDs never merge by name alone (INV-13 / F5)
        def _dedup_active_list(rows_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            seen_u: set[str] = set()
            seen_n: set[str] = set()
            out_list: List[Dict[str, Any]] = []
            ordered = sorted(
                rows_list,
                key=lambda r: (
                    1 if str(r.get("person_uid") or r.get("player_uid") or "").strip() else 0,
                    1 if r.get("is_current_active") is not False else 0,
                    0 if "PRE_REGISTERED" in str(r.get("registration_status") or "").upper() else 1,
                    1 if str(r.get("contract_category") or "").strip() else 0,
                ),
                reverse=True,
            )
            for r in ordered:
                ru = str(r.get("person_uid") or r.get("player_uid") or "").strip().casefold()
                rnames = _entry_names(r)
                if ru:
                    if ru in seen_u:
                        continue
                    seen_u.add(ru)
                else:
                    if any(rn in seen_n for rn in rnames):
                        continue
                for rn in rnames:
                    seen_n.add(rn)
                out_list.append(r)
            return out_list

        active_domestic = _dedup_active_list(active_domestic)
        _v264_leg = any(isinstance(r, Mapping) and str(r.get("identity_track") or "").strip().upper() == "VERIFIED_PERS" for r in active_foreign)
        active_foreign = resolve_active_foreign_rows(active_foreign, default_org_id=org_id, default_season=season)
        contract_dist = compute_contract_distribution(active_domestic, active_foreign, ledger_entries=ledger_entries, legacy_v264_foreign_ledger=_v264_leg)
        if include_origins:
            active_domestic = attach_player_origins_to_roster(self, active_domestic, tier=tier)
            active_foreign = attach_player_origins_to_roster(self, active_foreign, tier=tier)

        # 3-facet coaching staff view
        coaching_staff: Optional[Dict[str, Any]] = None
        clubs_facets = self.coach_role_facets.get("clubs") if isinstance(self.coach_role_facets, Mapping) else None
        if isinstance(clubs_facets, Mapping):
            for c_name, c_data in clubs_facets.items():
                if self._club_matches(c_name, club_query):
                    if isinstance(c_data, Mapping):
                        if not season or str(c_data.get("season") or "") in ("", season):
                            coaching_staff = copy.deepcopy(dict(c_data))
                            if season and isinstance(coaching_staff.get("staff"), list):
                                coaching_staff["staff"] = [row for row in coaching_staff["staff"]
                                                           if row.get("season") in (None, "", season)]
                            break

        # Translate raw English role & discrepancy enums to canonical Chinese for public tier
        if tier == "public" and isinstance(coaching_staff, dict) and isinstance(coaching_staff.get("staff"), list):
            for _st in coaching_staff["staff"]:
                if not isinstance(_st, dict):
                    continue
                for _rk in ("role", "league_listed_role", "club_appointed_role", "gameday_acting_role"):
                    if _rk in _st and _st[_rk] is not None:
                        _rv = str(_st[_rk]).strip()
                        if _rv.upper() == "OBSERVED_EMPTY":
                            _st[_rk] = "未见公开任命记录"
                        elif _rv:
                            _st[_rk] = display_role_zh(_rv)
                if _st.get("discrepancy_code"):
                    _zh_disc = display_discrepancy_zh(_st.get("discrepancy_code"))
                    _st["discrepancy_label_zh"] = _zh_disc
                    _st["discrepancy_code"] = _zh_disc

        obs_until, gen_id, freshness, freshness_warn_zh = build_freshness_envelope(self)
        proj_clubs = self.published_projection_view.get("club_cards_by_org")
        proj_club_md: Optional[str] = None
        if tier == "public" and self._cutoff is None and org_id and isinstance(proj_clubs, Mapping):
            entry_proj = proj_clubs.get(org_id)
            if isinstance(entry_proj, Mapping) and isinstance(entry_proj.get("markdown"), str):
                proj_club_md = entry_proj["markdown"]

        club_standings = [
            copy.deepcopy(sr)
            for sr in self.club_season_standings
            if isinstance(sr, Mapping)
            and (
                (org_id and str(sr.get("organization_id") or "").strip().upper() == org_id.upper())
                or self._club_matches(sr.get("canonical_club_name") or sr.get("club") or sr.get("club_name"), club_query)
            )
            and (not season or str(sr.get("season") or "").strip() == season)
        ]
        club_standings.sort(key=lambda x: str(x.get("season") or ""), reverse=True)
        honors_clubs = self.club_honors.get("clubs") if isinstance(self.club_honors, Mapping) else None
        club_honor_entry = (
            copy.deepcopy(honors_clubs.get(org_id))
            if isinstance(honors_clubs, Mapping) and org_id and isinstance(honors_clubs.get(org_id), Mapping)
            else None
        )

        from ..game_analytics import compute_club_recent_form
        from .comparisons_and_slots import build_club_honest_slots

        honest_slots = build_club_honest_slots(
            org_id,
            club_honor_entry,
            verified_shas=getattr(self, "verified_evidence_shas", None),
        )
        recent_form = compute_club_recent_form(
            org_id,
            season,
            getattr(self, "match_results", ()),
            [g for g in self.game_logs if stat_visible_to_tier(g, tier)],
            organizations=self.organizations,
        )

        from .news_signals_and_facts import build_team_names_context

        alias_meta = build_club_alias_metadata(self.club_registry, org_id, self.by_org_id.get(org_id or ""))
        result = {
            "club": club_display,
            "organization_id": org_id,
            "team_names": build_team_names_context(self, org_id, season=season or None) if org_id else None,
            "canonical_name": alias_meta["canonical_name"],
            "short_name": alias_meta["short_name"],
            "current_sponsor_names": alias_meta["current_sponsor_names"],
            "known_aliases": alias_meta["known_aliases"],
            "season": season or "ALL",
            "movement_ledger": movement_ledger,
            "ledger_entries": ledger_entries,
            "active_roster": {
                "domestic": active_domestic,
                "foreign": active_foreign,
            },
            "active_domestic": active_domestic,
            "active_foreign": active_foreign,
            "contract_distribution": contract_dist,
            "coaching_staff": coaching_staff,
            "standings": club_standings,
            "club_honors": club_honor_entry,
            "retired_jerseys": honest_slots["retired_jerseys"],
            "historical_head_coaches": honest_slots["historical_head_coaches"],
            "recent_form": recent_form,
            "linked_content": collect_club_linked_content(self, org_id=org_id, club_query=club_query, tier=tier),
            "ruleset_version": self._ruleset_version(season),
            "active_rulesets": __import__(
                "cba_kb.mcp_domains.rulesets_and_slo", fromlist=["build_active_rulesets_summary"]
            ).build_active_rulesets_summary(
                self.rulesets, season, cutoff=self._cutoff, fallback_observed_until=obs_until
            ),
            "observed_until": obs_until,
            "generation_id": gen_id,
            "freshness": freshness,
            "effective_tier": tier,
        }
        if freshness_warn_zh:
            result["freshness_warning_zh"] = freshness_warn_zh
        if proj_club_md is not None:
            result["markdown"] = proj_club_md
        if club_res.correction_notice:
            result["correction_notice"] = club_res.correction_notice
        if org_id:
            event_filter = {"organization_id": org_id}
            if season:
                event_filter["season"] = season
            result["official_events"], result["official_event_gap_count"] = self.official_events.select(
                event_filter, tier, self._cutoff,
            )
        sanitized = _sanitize_value_for_tier(result, tier)
        if isinstance(sanitized, dict) and isinstance(sanitized.get("active_roster"), dict):
            sanitized["active_roster"] = _ActiveRosterDict(sanitized["active_roster"])
        return sanitized
