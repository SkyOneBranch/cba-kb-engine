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
    is_inactive_foreign_row,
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
        tier = auth_context.effective_tier
        if tier_allows_internal(tier):
            story_count = len(self.stories)
        else:
            story_count = sum(
                1
                for s in self.stories
                if isinstance(s.get("visibility_policy"), Mapping)
                and s["visibility_policy"].get("public_export_allowed") is True
            )

        freshness = (
            self.published_projection_view.get("freshness")
            or self.operational_checkpoint.get("freshness")
            or {
                "as_of": self.observed_until,
                "source_health": "UNKNOWN",
                "is_stale": False,
                "notice_zh": f"数据观察截止至 {self.observed_until}",
                "domains": {},
            }
        )
        return {
            "release_id": self.release_id,
            "code_commit": self.code_commit,
            "observed_until": self.observed_until,
            "freshness": freshness,
            "upstream_collector_health": probe_upstream_collector_health(
                shard_dir=getattr(self, "_shard_dir", None),
            ),
            "entity_counts": {
                "persons": len(self.persons),
                "organizations": len(self.organizations),
            },
            "available_clubs": build_available_clubs_catalog(self.club_registry, self.organizations),
            "story_count": story_count,
            "overseas_tenure_count": len(self.overseas_tenures),
            "youth_tenure_count": len(self.youth_tenures),
            "effective_tier": tier,
            "capabilities": {
                "visibility": tier_visibility(tier),
                "quote_spans_allowed": tier_allows_quote_spans(tier),
                "internal_clues_allowed": tier_allows_internal(tier),
                "full_game_logs_filter": tier != "public",
            },
        }

    # ------------------------------------------------------------------
    # Tool 2: resolve_entity
    # ------------------------------------------------------------------
    def tool_resolve_entity(self, arguments: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ValueError("Missing required argument: query")
        entity_kind = str(arguments.get("entity_kind") or "any").strip()
        club_hint = str(arguments.get("club_hint") or "").strip()
        system, separator, external = query.partition(":")
        if self.identity_links is not None and separator and system in SYSTEMS and entity_kind in ("any", "person"):
            matches = [
                self._person_match_dict(self._person_by_uid[uid])
                for uid in sorted(self.identity_links.lookup(system, external, self._cutoff))
                if uid in self._person_by_uid
            ]
            return self._resolve_response(matches, query, club_hint)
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

        if exact_id_matches:
            matches = exact_id_matches
        elif exact_name_matches:
            matches = exact_name_matches
        else:
            matches = alias_or_partial_matches

        # REQ-261-1 Cut 1c: Person pinyin / initials / homophone fallback (only when standard search finds nothing)
        person_pinyin_matched = False
        if not matches and entity_kind in ("any", "person") and q_cf:
            cand_uids: List[str] = []
            if len(q_cf) >= 2 and q_cf.isascii():
                for u in (*self._person_by_pinyin.get(q_cf, ()), *self._person_by_initials.get(q_cf, ())):
                    if u not in cand_uids:
                        cand_uids.append(u)
            elif len(q_cf) >= 2 and not q_cf.isascii():
                for py_cand in self.club_registry.derive_pinyin_candidates(query):
                    for u in self._person_by_pinyin.get(py_cand, ()):
                        if u not in cand_uids:
                            cand_uids.append(u)
            if cand_uids:
                matches = [
                    self._person_match_dict(self._person_by_uid[u])
                    for u in cand_uids
                    if u in self._person_by_uid
                ]
                person_pinyin_matched = bool(matches)

        if club_hint and len(matches) > 1:
            def _match_club_hint(m: Mapping[str, Any]) -> bool:
                if self._club_matches(m.get("club"), club_hint):
                    return True
                eid = str(m.get("entity_id") or "").strip()
                p_obj = self._person_by_uid.get(eid) if eid else None
                if isinstance(p_obj, Mapping):
                    for c_val in (
                        p_obj.get("last_registered_club"),
                        p_obj.get("primary_club"),
                        p_obj.get("current_organization_id"),
                    ):
                        if c_val and self._club_matches(c_val, club_hint):
                            return True
                    for t_row in p_obj.get("role_tenures") or ():
                        if isinstance(t_row, Mapping):
                            for tk in (t_row.get("organization_name"), t_row.get("club"), t_row.get("organization_id")):
                                if tk and self._club_matches(tk, club_hint):
                                    return True
                return False

            narrowed = [m for m in matches if _match_club_hint(m)]
            if narrowed:
                matches = narrowed

        resp = self._resolve_response(matches, query, club_hint)
        if person_pinyin_matched and resp.get("status") == "RESOLVED" and matches:
            target_nm = matches[0].get("canonical_name") or matches[0].get("entity_id")
            correction_notice = f"已为您按拼音/同音匹配「{target_nm}」（输入词「{query}」）"
        if correction_notice and resp.get("status") == "RESOLVED":
            resp["correction_notice"] = correction_notice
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
                return p, None
            return None, {"status": "NOT_FOUND", "person_uid": uid_s}

        if name:
            res = self.tool_resolve_entity(
                {"query": name, "entity_kind": "person", "club_hint": club_hint or ""},
                AuthContext("public", "internal", "internal:resolve", True),
            )
            if res["status"] == "RESOLVED":
                uid = res["matches"][0]["entity_id"]
                notice = res.get("correction_notice")
                return self._person_by_uid.get(uid), ({"correction_notice": notice} if notice else None)
            return None, res

        raise ValueError("Either person_uid or name is required")

    def tool_get_person_dossier(
        self,
        arguments: Mapping[str, Any],
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        if arguments.get("names") is not None:
            return build_batch_person_dossiers(
                self,
                names=arguments["names"],
                club_hint=arguments.get("club_hint"),
                auth_context=auth_context,
            )
        tier = auth_context.effective_tier
        person, meta_or_err = self._resolve_single_person(
            person_uid=arguments.get("person_uid"),
            name=arguments.get("name"),
            club_hint=arguments.get("club_hint"),
        )
        if person is None:
            return {
                "status": (meta_or_err or {}).get("status", "NOT_FOUND"),
                "effective_tier": tier,
                "resolution": meta_or_err,
            }

        uid = str(person["person_uid"])
        req_sections = arguments.get("sections")
        if req_sections is None:
            sections = list(_ALL_DOSSIER_SECTIONS)
        else:
            sections = [str(s) for s in req_sections if str(s) in _ALL_DOSSIER_SECTIONS]

        obs_until, gen_id, _p_fresh, warn_zh = build_freshness_envelope(self)
        result: Dict[str, Any] = {
            "status": "FOUND",
            "person_uid": uid,
            "canonical_name": person.get("canonical_name"),
            "observed_until": obs_until,
            "generation_id": gen_id,
            "effective_tier": tier,
        }
        if warn_zh:
            result["freshness_warning_zh"] = warn_zh
        if isinstance(meta_or_err, Mapping) and meta_or_err.get("correction_notice"):
            result["correction_notice"] = meta_or_err["correction_notice"]

        bio = self.bio_profiles.get(uid, {})
        if not tier_allows_internal(tier):
            bio = project_public_bio(bio)
        stats_rows = [s for s in self.season_stats
                      if str(s.get("person_uid") or "") == uid and stat_visible_to_tier(s, tier)]
        game_rows = sorted(
            [g for g in self.game_logs
             if str(g.get("person_uid") or "") == uid and stat_visible_to_tier(g, tier)],
            key=lambda g: str(g.get("game_date") or ""),
            reverse=True,
        )
        def _project_overseas_for_tier(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
            if tier_allows_internal(tier):
                return [dict(o) for o in rows]
            out: List[Dict[str, Any]] = []
            for o in rows:
                if o.get("rights_verified") is False or o.get("rights_tier") != "D01_FACTUAL_INDEX_ONLY":
                    continue
                raw_refs = list(o.get("evidence_refs") or [])
                if isinstance(o.get("evidence_ref"), Mapping):
                    raw_refs.append(o["evidence_ref"])
                verified_refs = [
                    dict(r)
                    for r in raw_refs
                    if isinstance(r, Mapping)
                    and bool(r.get("raw_sha256"))
                    and r.get("evidence_verification") != "UNVERIFIED_MISSING_RAW_SHA256"
                ]
                if not verified_refs:
                    continue
                oc = dict(o)
                oc["evidence_refs"] = verified_refs
                out.append(oc)
            return out

        overseas_rows = _project_overseas_for_tier(
            [o for o in self.overseas_tenures if str(o.get("person_uid") or "") == uid]
        )
        youth_rows = [y for y in self.youth_tenures if str(y.get("person_uid") or "") == uid]

        person_stories: List[Dict[str, Any]] = []
        for s in self.stories:
            parts = s.get("participants") or []
            if not any(isinstance(pt, Mapping) and str(pt.get("person_uid") or "") == uid for pt in parts):
                continue
            pub_allowed = (
                isinstance(s.get("visibility_policy"), Mapping)
                and s["visibility_policy"].get("public_export_allowed") is True
            )
            if not tier_allows_internal(tier) and not pub_allowed:
                continue
            story_copy = copy.deepcopy(s)
            if not tier_allows_internal(tier):
                from ..story_record import _is_public_export_allowed, _public_canonical_source

                if not _is_public_export_allowed(story_copy):
                    continue
                story_copy["canonical_source"] = _public_canonical_source(story_copy.get("canonical_source"))
                story_copy.pop("supporting_sources", None)
                story_copy.pop("deduped_reprints", None)
                story_copy = project_bio_without_evidence_digests(story_copy)
            person_stories.append(story_copy)

        if "summary" in sections:
            def _fact_visible(f: Mapping[str, Any]) -> bool:
                if tier_allows_internal(tier):
                    return True
                return f.get("public_export_allowed") is True and f.get("visibility") == "public_safe"

            proj_cutoff = self._cutoff
            if proj_cutoff is None:
                proj_as_of_raw = (
                    (self.published_projection_view.get("as_of") if isinstance(self.published_projection_view, Mapping) else None)
                    or (self.operational_checkpoint.get("observed_until") if isinstance(self.operational_checkpoint, Mapping) else None)
                )
                if isinstance(proj_as_of_raw, str) and proj_as_of_raw.strip():
                    try:
                        proj_cutoff = parse_as_of(proj_as_of_raw.strip())
                    except ValueError:
                        proj_cutoff = None

            def _fact_in_cutoff(f: Mapping[str, Any]) -> bool:
                if proj_cutoff is None:
                    return True
                kt = f.get("known_time") or f.get("published_at")
                et = f.get("effective_at") or f.get("published_at")
                vt = f.get("valid_to")
                if vt and proj_cutoff.includes(vt):
                    return False
                return proj_cutoff.includes(kt) and proj_cutoff.includes(et)

            person_facts = [
                f for f in self.canonical_facts
                if str(f.get("person_uid") or "") == uid and _fact_visible(f) and _fact_in_cutoff(f)
            ]
            winning_by_uid = (
                self.published_projection_view.get("winning_contracts_by_uid")
                if isinstance(self.published_projection_view, Mapping)
                else None
            )
            winning_proj = (
                winning_by_uid.get(uid)
                if self._cutoff is None and isinstance(winning_by_uid, Mapping)
                else None
            )
            contract_summary = None
            if isinstance(winning_proj, Mapping):
                contract_summary = copy.deepcopy(dict(winning_proj))
            elif person_facts:
                max_eff = max(
                    (str(f.get("effective_at") or ""), str(f.get("published_at") or ""))
                    for f in person_facts
                )
                latest_candidates = [
                    f for f in person_facts
                    if (str(f.get("effective_at") or ""), str(f.get("published_at") or "")) == max_eff
                ]
                if len(latest_candidates) > 1:
                    from ..canonical_projection import resolve_atomic_contract_rows

                    flat_rows = [
                        {
                            **f,
                            **(f.get("contract") if isinstance(f.get("contract"), Mapping) else {}),
                        }
                        for f in latest_candidates
                    ]
                    win_flat, _, _ = resolve_atomic_contract_rows(flat_rows)
                    latest_fact = {
                        **win_flat,
                        "contract": {
                            "contract_category": win_flat.get("contract_category"),
                            "contract_expires_on": win_flat.get("contract_expires_on"),
                            "contract_term_raw": win_flat.get("contract_term_raw"),
                            "registration_stage": win_flat.get("registration_stage"),
                            "registration_method": win_flat.get("registration_method"),
                            "former_club_raw": win_flat.get("former_club_raw"),
                        },
                    }
                else:
                    latest_fact = latest_candidates[0]
                c = latest_fact.get("contract") if isinstance(latest_fact.get("contract"), Mapping) else {}
                contract_summary = {
                    "season": latest_fact.get("season"),
                    "organization_id": latest_fact.get("organization_id"),
                    "status_code": latest_fact.get("status_code"),
                    "display_status": latest_fact.get("display_status"),
                    "contract_category": c.get("contract_category"),
                    "contract_expires_on": c.get("contract_expires_on"),
                    "contract_term_raw": c.get("contract_term_raw"),
                    "registration_stage": c.get("registration_stage"),
                    "registration_method": c.get("registration_method"),
                    "former_club_raw": c.get("former_club_raw"),
                }
            else:
                person_master = [
                    m for m in self.master_rows
                    if str(m.get("person_uid") or m.get("player_uid") or "") == uid
                ]
                latest_master = person_master[-1] if person_master else None
                if latest_master is not None:
                    contract_summary = {
                        "season": latest_master.get("season"),
                        "organization_id": latest_master.get("organization_id"),
                        "display_status": latest_master.get("display_status") or latest_master.get("registration_status"),
                        "contract_category": latest_master.get("contract_category"),
                        "contract_expires_on": latest_master.get("contract_expires_on"),
                        "contract_term_raw": latest_master.get("contract_term_raw"),
                        "registration_method": latest_master.get("registration_method"),
                        "former_club_raw": latest_master.get("former_club_raw"),
                    }
            _raw_tenures = copy.deepcopy(person.get("role_tenures") or [])
            _dedup_tenures: List[Dict[str, Any]] = []
            _seen_tkeys: set[tuple[str, str, str, str]] = set()
            for _t in _raw_tenures:
                if not isinstance(_t, Mapping):
                    continue
                _tk = (
                    str(_t.get("organization_id") or "").strip(),
                    str(_t.get("season_start") or _t.get("season") or "").strip(),
                    str(_t.get("season_end") or _t.get("season") or "").strip(),
                    str(_t.get("role") or "PLAYER").strip().upper(),
                    str(_t.get("valid_from") or "").strip(),
                    str(_t.get("valid_to") or "").strip(),
                )
                if _tk in _seen_tkeys:
                    continue
                _seen_tkeys.add(_tk)
                _dedup_tenures.append(dict(_t))
            _origins = format_person_origins(person, bio)
            _prim_club, _eng_name, _bilingual_aliases = resolve_person_primary_club_and_names(self, person, bio)
            result["summary"] = {
                "person_uid": uid,
                "canonical_name": person.get("canonical_name"),
                "english_name": _eng_name,
                "aliases": _bilingual_aliases,
                "primary_club": _prim_club,
                "current_club": person.get("current_club"),
                "primary_role": person.get("primary_role"),
                "roles": list(person.get("roles") or []),
                "role_tenures": _dedup_tenures,
                "contract_summary": contract_summary,
                **_origins,
                "temporal_registrations": [
                    {
                        "season": f.get("season"),
                        "organization_id": f.get("organization_id"),
                        "status_code": f.get("status_code"),
                        "display_status": f.get("display_status"),
                        "effective_at": f.get("effective_at"),
                        "published_at": f.get("published_at"),
                    }
                    for f in person_facts
                ],
            }
            result["person"] = dict(result["summary"])
            result["role_tenures"] = _dedup_tenures
            from ..canonical_projection import collect_person_registration_history
            result["registration_history"] = collect_person_registration_history(
                uid,
                self.master_rows,
                self.foreign_rows,
                self.roster_ledger,
                registry=self.club_registry,
            )

        if "bio" in sections:
            bio_out = copy.deepcopy(bio)
            if isinstance(bio_out, dict):
                _bio_origins = format_person_origins(person, bio)
                _has_any_origin = any(
                    _bio_origins.get(k) for k in ("native_place", "birth_place", "supplying_unit", "origin_claims")
                )
                if bio_out or _has_any_origin:
                    bio_out.update(_bio_origins)
                    bio_out["current_club"] = person.get("current_club")
                    if "last_registered_season" in person and not bio_out.get("last_registered_season"):
                        bio_out["last_registered_season"] = person.get("last_registered_season")
                    if "last_registered_club" in person and not bio_out.get("last_registered_club"):
                        bio_out["last_registered_club"] = person.get("last_registered_club")
            result["bio"] = bio_out

        if "career_stats" in sections:
            modes = {str(s.get("career_coverage_mode") or "") for s in stats_rows if s.get("career_coverage_mode")}
            coverage_mode = (
                "FULL_CBA_CAREER"
                if modes == {"FULL_CBA_CAREER"}
                else ("PARTIAL_SEASONS_OBSERVED" if stats_rows else "NO_STATS_OBSERVED")
            )
            seasons_copy = copy.deepcopy(stats_rows)
            result["career_stats"] = {
                "career_coverage_mode": coverage_mode,
                "seasons": seasons_copy,
                "season_stats": seasons_copy,
            }

        if "recent_games" in sections:
            cap = DEFAULT_PUBLIC_GAME_LOGS_CAP if not tier_allows_internal(tier) else len(game_rows)
            rg_slice = game_rows[:cap]
            result["recent_games"] = (
                [copy.deepcopy(g) for g in rg_slice]
                if tier_allows_internal(tier)
                else [project_public_stat_row(g) for g in rg_slice]
            )

        if tier_allows_internal(tier):
            combine_rows = [
                copy.deepcopy(c)
                for c in getattr(self, "physical_combine_metrics", ()) or ()
                if str(c.get("person_uid") or "") == uid and stat_visible_to_tier(c, tier)
            ]
            if combine_rows:
                result["combine_metrics"] = combine_rows

        from .comparisons_and_slots import filter_public_relationships

        if tier_allows_internal(tier):
            rel_rows = [
                copy.deepcopy(r) for r in getattr(self, "person_relationships", ()) or ()
                if str(r.get("person_uid") or "") == uid
            ]
        else:
            minor_uids = {
                str(g.get("person_uid") or "").strip()
                for g in (getattr(self, "grassroots_registrations_2025", ()) or ())
                if isinstance(g, Mapping) and str(g.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-")
            }
            minor_names = {
                str(g.get("canonical_name") or "").strip()
                for g in (getattr(self, "grassroots_registrations_2025", ()) or ())
                if isinstance(g, Mapping) and str(g.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-") and g.get("canonical_name")
            }
            rel_rows = filter_public_relationships(
                getattr(self, "person_relationships", ()) or (),
                person_uid=uid,
                minor_uids=minor_uids,
                minor_names=minor_names,
            )
        if rel_rows:
            result["relationships"] = rel_rows
        bridge_rows = (getattr(self, "grassroots_bridges", {}) or {}).get(uid) or []
        if bridge_rows:
            result["grassroots_bridges"] = copy.deepcopy(bridge_rows)

        if "youth_national" in sections:
            enriched_youth = []
            for y in youth_rows:
                yc = copy.deepcopy(y)
                stage = str(yc.get("participation_stage") or "")
                if stage in _YOUTH_STAGE_LABELS_ZH:
                    yc["participation_stage_zh"] = _YOUTH_STAGE_LABELS_ZH[stage]
                enriched_youth.append(yc)
            result["youth_national"] = enriched_youth

        if "overseas" in sections:
            result["overseas"] = copy.deepcopy(overseas_rows)

        if "stories" in sections:
            result["stories"] = person_stories

        if "social" in sections:
            from ..social_workbench import project_social_for_person

            social_vis = "public_safe" if tier == "public" else "internal_full"
            result["social"] = project_social_for_person(
                uid,
                profiles=[row for row in self.social_profiles if record_visible_to_tier(row, tier)],
                posts=[row for row in self.social_posts if record_visible_to_tier(row, tier)],
                visibility=social_vis,
            )

        if "official_events" in sections:
            result["official_events"], result["official_event_gap_count"] = self.official_events.select(
                {"person_uid": uid}, tier, self._cutoff,
            )

        if "references" in sections:
            registration = [row["source_url"] for row in self.roster_ledger
                            if row.get("collector_registration") and row.get("person_uid") == uid
                            and row.get("source_url")]
            ref_sources = [person, bio, stats_rows, overseas_rows, youth_rows, person_stories, registration]
            result["references"] = _extract_https_urls(ref_sources)

        from .comparisons_and_slots import compute_recent5_vs_season_delta

        result["deterministic_comparisons"] = {
            "recent5_vs_season_delta": compute_recent5_vs_season_delta(game_rows),
        }

        return _sanitize_value_for_tier(result, tier)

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

        # Use pre-built O(1) by_org_season index when (org_id, season) are known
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

            _m_uids = {
                str(g.get("person_uid") or "").strip()
                for g in (getattr(self, "grassroots_registrations_2025", ()) or ())
                if isinstance(g, Mapping) and str(g.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-")
            }
            _m_names = {
                str(g.get("canonical_name") or "").strip()
                for g in (getattr(self, "grassroots_registrations_2025", ()) or ())
                if isinstance(g, Mapping) and str(g.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-") and g.get("canonical_name")
            }
            ledger_entries = redact_minor_roster_entries(ledger_entries, minor_uids=_m_uids, minor_names=_m_names)

        movement_ledger: Dict[str, List[Dict[str, Any]]] = {}
        contract_dist: Dict[str, int] = {}
        active_domestic: List[Dict[str, Any]] = []
        active_foreign: List[Dict[str, Any]] = []

        _INACTIVE_FOREIGN_STATUSES = {
            "CANCELLED", "CANCELED", "DELETED", "REVOKED", "UNREGISTERED",
            "WAIVED", "TRANSFERRED", "INACTIVE", "DEPARTED", "取消注册", "撤销注册",
        }
        inactive_foreign_ts_by_uid: Dict[str, str] = {}
        inactive_foreign_ts_by_name: Dict[str, str] = {}
        inactive_domestic_ts_by_uid: Dict[str, str] = {}
        inactive_domestic_ts_by_name: Dict[str, str] = {}

        def _entry_ts(row: Mapping[str, Any]) -> str:
            return str(row.get("effective_at") or row.get("published_at") or "").strip()

        def _entry_names(row: Mapping[str, Any]) -> List[str]:
            vals = []
            for nk in ("player_zh", "player_name", "canonical_name", "player_en", "player"):
                nv = str(row.get(nk) or "").strip().casefold()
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
            entry_statuses = {
                str(entry.get(k) or "").strip().upper()
                for k in ("status_code", "status", "registration_status", "registration_status_raw", "display_status")
            }
            is_inactive = bool(entry_statuses & _INACTIVE_FOREIGN_STATUSES)
            is_foreign = (ctype == "外援" or reg_type == "FOREIGN" or "FOREIGN" in cat.upper())
            if is_inactive:
                e_uid = str(entry.get("person_uid") or entry.get("player_uid") or "").strip()
                e_ts = _entry_ts(entry)
                uid_map = inactive_foreign_ts_by_uid if is_foreign else inactive_domestic_ts_by_uid
                name_map = inactive_foreign_ts_by_name if is_foreign else inactive_domestic_ts_by_name
                if e_uid and e_ts >= uid_map.get(e_uid, ""):
                    uid_map[e_uid] = e_ts
                for en in _entry_names(entry):
                    if e_ts >= name_map.get(en, ""):
                        name_map[en] = e_ts
            elif str(entry.get("status") or "").upper() == "ACTIVE" and reg_type != "STAFF":
                if is_foreign:
                    active_foreign.append(entry)
                else:
                    active_domestic.append(entry)

        def _superseded_by_inactive(row: Mapping[str, Any], uid_map: Mapping[str, str], name_map: Mapping[str, str]) -> bool:
            r_ts = _entry_ts(row)
            r_uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
            if r_uid and r_uid in uid_map:
                if not r_ts or uid_map[r_uid] >= r_ts:
                    return True
            for rn in _entry_names(row):
                if rn in name_map:
                    if not r_ts or name_map[rn] >= r_ts:
                        return True
            return False

        if inactive_foreign_ts_by_uid or inactive_foreign_ts_by_name:
            active_foreign = [
                r for r in active_foreign
                if not _superseded_by_inactive(r, inactive_foreign_ts_by_uid, inactive_foreign_ts_by_name)
            ]
        if inactive_domestic_ts_by_uid or inactive_domestic_ts_by_name:
            active_domestic = [
                r for r in active_domestic
                if not _superseded_by_inactive(r, inactive_domestic_ts_by_uid, inactive_domestic_ts_by_name)
            ]
        inactive_foreign_uids = set(inactive_foreign_ts_by_uid)
        inactive_foreign_names = set(inactive_foreign_ts_by_name)

        # Supplement from master_rows / foreign_rows (using pre-built index when available)
        if not active_domestic:
            for row in master_source:
                if row.get("is_current_active") is False:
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
            if is_inactive_foreign_row(frow):
                continue
            if indexed_rows is None:
                if not (
                    self._club_matches(frow.get("organization_id"), club_query)
                    or self._club_matches(frow.get("club") or frow.get("club_official"), club_query)
                ):
                    continue
                if season and str(frow.get("season") or "").strip() != season:
                    continue
            if _superseded_by_inactive(frow, inactive_foreign_ts_by_uid, inactive_foreign_ts_by_name):
                continue
            clean_frow = {k: v for k, v in frow.items() if k != "_index_source"}
            active_foreign.append(copy.deepcopy(clean_frow))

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
        active_foreign = annotate_foreign_identity_tracks(
            _dedup_active_list([r for r in active_foreign if not is_inactive_foreign_row(r)])
        )
        contract_dist = compute_contract_distribution(active_domestic, active_foreign, ledger_entries=ledger_entries)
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

        alias_meta = build_club_alias_metadata(self.club_registry, org_id, self.by_org_id.get(org_id or ""))
        result = {
            "club": club_display,
            "organization_id": org_id,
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
            "contract_distribution": contract_dist,
            "coaching_staff": coaching_staff,
            "standings": club_standings,
            "club_honors": club_honor_entry,
            "retired_jerseys": honest_slots["retired_jerseys"],
            "historical_head_coaches": honest_slots["historical_head_coaches"],
            "recent_form": recent_form,
            "linked_content": collect_club_linked_content(self, org_id=org_id, club_query=club_query, tier=tier),
            "ruleset_version": self._ruleset_version(season),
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
