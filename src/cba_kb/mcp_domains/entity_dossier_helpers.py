"""Person dossier assembly helpers for tiered MCP dataset (REQ-280 ENG-280-E1)."""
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



def get_cached_grassroots_minors(dataset: Any) -> Tuple[Set[str], Set[str]]:
    """Return cached (minor_uids, minor_names) for PERS-GRASS-* rows on dataset."""
    gr_rows = getattr(dataset, "grassroots_registrations_2025", ()) or ()
    ds_epoch = dataset._mutation_epoch() if (dataset is not None and hasattr(dataset, "_mutation_epoch")) else 0
    gr_key = (id(gr_rows), len(gr_rows), ds_epoch)
    gr_cached = getattr(dataset, "_cached_grassroots_minor_sets", None)
    if isinstance(gr_cached, tuple) and len(gr_cached) == 3 and gr_cached[0] == gr_key:
        return gr_cached[1], gr_cached[2]
    minor_uids: Set[str] = set()
    minor_names: Set[str] = set()
    for g in gr_rows:
        if type(g) is dict or isinstance(g, Mapping):
            gu = str(g.get("person_uid") or "").strip()
            if gu.upper().startswith("PERS-GRASS-"):
                minor_uids.add(gu)
                gn = g.get("canonical_name")
                if gn:
                    minor_names.add(str(gn).strip())
    try:
        dataset._cached_grassroots_minor_sets = (gr_key, minor_uids, minor_names)
    except AttributeError:
        pass
    return minor_uids, minor_names


def get_cached_reg_rows_by_uid(
    dataset: Any,
) -> Tuple[
    Dict[str, List[Mapping[str, Any]]],
    Dict[str, List[Mapping[str, Any]]],
    Dict[str, List[Mapping[str, Any]]],
]:
    """Return cached (master_by_uid, foreign_by_uid, roster_by_uid) dicts on dataset."""
    m_rows = getattr(dataset, "master_rows", ()) or ()
    f_rows = getattr(dataset, "foreign_rows", ()) or ()
    r_rows = getattr(dataset, "roster_ledger", ()) or ()
    ds_epoch = dataset._mutation_epoch() if (dataset is not None and hasattr(dataset, "_mutation_epoch")) else 0
    cache_key = (id(m_rows), len(m_rows), id(f_rows), len(f_rows), id(r_rows), len(r_rows), ds_epoch)
    cached = getattr(dataset, "_cached_reg_rows_by_uid", None)
    if isinstance(cached, tuple) and len(cached) == 4 and cached[0] == cache_key:
        return cached[1], cached[2], cached[3]

    def _index(rows: Sequence[Any]) -> Dict[str, List[Mapping[str, Any]]]:
        out: Dict[str, List[Mapping[str, Any]]] = {}
        for row in rows:
            if type(row) is dict or isinstance(row, Mapping):
                ru = str(row.get("person_uid") or row.get("player_uid") or "").strip()
                if ru:
                    out.setdefault(ru, []).append(row)
        return out

    m_by_uid = _index(m_rows)
    f_by_uid = _index(f_rows)
    r_by_uid = _index(r_rows)
    try:
        dataset._cached_reg_rows_by_uid = (cache_key, m_by_uid, f_by_uid, r_by_uid)
    except AttributeError:
        pass
    return m_by_uid, f_by_uid, r_by_uid


def build_person_dossier_payload(
    self: Any,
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
        st_err = (meta_or_err or {}).get("status", "NOT_FOUND")
        if st_err == "NOT_FOUND" and (arguments.get("name") or arguments.get("person_uid")):
            from .multi_competition_and_pulse import build_cbanet_person_dossier

            cbanet_fallback = build_cbanet_person_dossier(
                self,
                name=arguments.get("name"),
                person_uid=arguments.get("person_uid"),
                recipient_tier=tier,
                as_of=arguments.get("as_of"),
            )
            if cbanet_fallback is not None:
                return cbanet_fallback
            from .multi_competition_and_pulse import build_fiba_person_dossier
            fiba_fallback = build_fiba_person_dossier(
                self, name=arguments.get("name"), person_uid=arguments.get("person_uid"), recipient_tier=tier, as_of=arguments.get("as_of"),
            )
            if fiba_fallback is not None:
                return fiba_fallback
        rm_err = (meta_or_err or {}).get("resolution_meta") or {
            "mode": "AMBIGUOUS_REJECTED" if st_err == "AMBIGUOUS" else "NOT_FOUND_REJECTED",
            "queried_name": str(arguments.get("name") or arguments.get("person_uid") or ""),
            "resolved_person_uid": None,
            "resolved_name": None,
            "candidates": list((meta_or_err or {}).get("matches") or ()),
        }
        return {
            "status": st_err,
            "not_found": True,
            "effective_tier": tier,
            "resolution": meta_or_err,
            "resolution_meta": rm_err,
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
        "found": True,
        "not_found": False,
        "all_age_parity": True,
        "person_uid": uid,
        "canonical_name": person.get("canonical_name"),
        "observed_until": obs_until,
        "generation_id": gen_id,
        "effective_tier": tier,
        "resolution_meta": (meta_or_err.get("resolution_meta") if isinstance(meta_or_err, Mapping) and meta_or_err.get("resolution_meta") else {
            "mode": "EXACT",
            "queried_name": str(arguments.get("name") or arguments.get("person_uid") or uid),
            "resolved_person_uid": uid,
            "resolved_name": person.get("canonical_name"),
            "candidates": [],
        }),
    }
    if warn_zh:
        result["freshness_warning_zh"] = warn_zh
    if isinstance(meta_or_err, Mapping) and meta_or_err.get("correction_notice"):
        result["correction_notice"] = meta_or_err["correction_notice"]

    bio = self.bio_profiles.get(uid, {})
    if not tier_allows_internal(tier):
        bio = project_public_bio(bio)
    from ..game_analytics import _filter_season_stats_by_as_of

    from .availability_calculators import cached_visible_game_logs_by_uid, cached_visible_season_stats_by_uid

    _dossier_as_of = arguments.get("as_of") or (getattr(self._cutoff, "label", None) if self._cutoff is not None else None)
    stats_rows = _filter_season_stats_by_as_of(
        list(cached_visible_season_stats_by_uid(self, tier).get(uid, ())),
        as_of=_dossier_as_of,
        snapshot_horizon=obs_until,
    )
    game_rows = sorted(
        [g for g in cached_visible_game_logs_by_uid(self, tier).get(uid, ()) if str(g.get("person_uid") or "") == uid],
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

    _m_by_uid, _f_by_uid, _r_by_uid = get_cached_reg_rows_by_uid(self)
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
            person_master = _m_by_uid.get(uid, ())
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
        _origins = format_person_origins(person, bio, tier=tier, cutoff=self._cutoff)
        _prim_club, _eng_name, _bilingual_aliases = resolve_person_primary_club_and_names(self, person, bio)
        from ..game_analytics import validate_calendar_birth_date

        _bday_ref_horizon = arguments.get("as_of") or (getattr(self._cutoff, "label", None) if self._cutoff is not None else None) or obs_until
        _raw_bday_sum = (
            (person.get("birth_date") or (bio.get("birth_date") if isinstance(bio, Mapping) else None))
            if not uid.upper().startswith("PERS-GRASS-")
            else None
        )
        _bday_sum = validate_calendar_birth_date(_raw_bday_sum, reference_date=_bday_ref_horizon)
        result["summary"] = {
            "person_uid": uid,
            "canonical_name": person.get("canonical_name"),
            **({"birth_date": _bday_sum} if _bday_sum else {}),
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
        result["origins"] = dict(_origins)
        result["role_tenures"] = _dedup_tenures
        from ..canonical_projection import collect_person_registration_history
        result["registration_history"] = collect_person_registration_history(
            uid,
            _m_by_uid.get(uid, ()),
            _f_by_uid.get(uid, ()),
            _r_by_uid.get(uid, ()),
            registry=self.club_registry,
        )

    if "bio" in sections:
        from ..game_analytics import validate_calendar_birth_date

        _bio_bday_ref = arguments.get("as_of") or (getattr(self._cutoff, "label", None) if self._cutoff is not None else None) or obs_until
        bio_out = copy.deepcopy(bio)
        if isinstance(bio_out, dict):
            if "birth_date" in bio_out:
                _valid_bio_bday = (
                    None
                    if uid.upper().startswith("PERS-GRASS-")
                    else validate_calendar_birth_date(bio_out.get("birth_date"), reference_date=_bio_bday_ref)
                )
                if _valid_bio_bday:
                    bio_out["birth_date"] = _valid_bio_bday
                else:
                    bio_out.pop("birth_date", None)
            _bio_origins = format_person_origins(person, bio, tier=tier, cutoff=self._cutoff)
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
        minor_uids, minor_names = get_cached_grassroots_minors(self)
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
        registration = [row["source_url"] for row in _r_by_uid.get(uid, ())
                        if row.get("collector_registration") and row.get("source_url")]
        ref_sources = [person, bio, stats_rows, overseas_rows, youth_rows, person_stories, registration]
        result["references"] = _extract_https_urls(ref_sources)

    from ..game_analytics import compute_career_seasons_summary, select_primary_shot_zone_profile
    from .comparisons_and_slots import compute_recent5_vs_season_delta

    projected_stats_for_summary = (
        [copy.deepcopy(s) for s in stats_rows]
        if tier_allows_internal(tier)
        else [project_public_stat_row(s) for s in stats_rows]
    )
    _req_season = arguments.get("season")
    result["career_seasons_summary"] = compute_career_seasons_summary(
        projected_stats_for_summary,
        as_of=_dossier_as_of,
        snapshot_horizon=obs_until,
    )
    result["shot_zone_profile"] = select_primary_shot_zone_profile(
        projected_stats_for_summary,
        season=_req_season,
        explicit_season=(_req_season is not None and str(_req_season).strip() != ""),
        as_of=_dossier_as_of,
        snapshot_horizon=obs_until,
    )
    ext_raw = dict((getattr(self, "external_entity_ids", {}) or {}).get(uid) or {})
    result["external_ids"] = {
        k: ext_raw.get(k)
        for k in (
            "wikidata_qid",
            "nationality",
            "birth_place",
            "fiba_id",
            "realgm_id",
            "proballers_id",
            "basketball_reference_id",
            "source_url",
        )
        if k in ext_raw or k in ("wikidata_qid", "fiba_id", "nationality", "birth_place")
    }

    result["deterministic_comparisons"] = {
        "recent5_vs_season_delta": compute_recent5_vs_season_delta(game_rows),
    }

    _vis_logs_dossier = self._visible_game_logs(tier)
    _raw_form_dossier, _inj_events_dossier = self._compute_person_form_and_injuries(
        uid,
        vis_logs=_vis_logs_dossier,
        season=_req_season,
        as_of=_dossier_as_of,
        tier=tier,
    )
    result["availability_status"] = dict(_raw_form_dossier.get("availability_status") or {})
    result["injury_events"] = list(_inj_events_dossier)
    _matched_rce_dossier = sorted(
        [
            dict(ev)
            for ev in (getattr(self, "roster_change_events", ()) or ())
            if isinstance(ev, Mapping) and str(ev.get("person_uid") or "").strip() == uid
        ],
        key=lambda e: str(e.get("event_date") or ""),
        reverse=True,
    )
    result["event_timeline"] = {
        "roster_change_events": _matched_rce_dossier,
        "injury_events": list(_inj_events_dossier),
    }
    from .multi_competition_and_pulse import get_person_recent_fan_pulse, lookup_person_cross_trajectories, lookup_person_fiba_trajectories

    result["cross_competition_trajectories"] = lookup_person_cross_trajectories(
        self, person_uid=uid, name=person.get("canonical_name"), as_of=arguments.get("as_of"),
    )
    result["fiba_national_trajectories"] = lookup_person_fiba_trajectories(
        self, person_uid=uid, name=person.get("canonical_name"), as_of=arguments.get("as_of"),
    )
    def _capture_visible(row_m: Mapping[str, Any]) -> bool:
        if not record_visible_to_tier(row_m, tier):
            return False
        if tier == "public":
            if row_m.get("public_export_allowed") is False:
                return False
            exp_pol = str(row_m.get("export_policy") or row_m.get("rights_policy") or "").strip().lower()
            if exp_pol in ("no_public_export", "internal_only", "restricted", "do_not_export", "private"):
                return False
        return True

    _cname_s = str(person.get("canonical_name") or "").strip()
    _uc_rows = [
        _sanitize_value_for_tier(dict(r), tier) for r in (getattr(self, "unified_captures", ()) or ())
        if isinstance(r, Mapping) and _capture_visible(r)
        and (str(r.get("person_uid") or "").strip() == uid or (_cname_s and str(r.get("player_name") or "").strip() == _cname_s))
    ]
    if _uc_rows:
        result["unified_captures"] = _uc_rows
    _fo_rows = [
        _sanitize_value_for_tier(dict(r), tier) for r in (getattr(self, "foreigner_origins", ()) or ())
        if isinstance(r, Mapping) and _capture_visible(r)
        and (str(r.get("person_uid") or "").strip() == uid or (_cname_s and str(r.get("player_name") or "").strip() == _cname_s))
    ]
    if _fo_rows:
        result["foreigner_origins"] = _fo_rows
    result["recent_fan_pulse"] = get_person_recent_fan_pulse(
        self, person_uid=uid, name=person.get("canonical_name"), as_of=arguments.get("as_of"),
    )

    from .alltime_rank_and_calibration import build_person_alltime_and_franchise_chase, resolve_person_active_org_id
    _f_chase, _a_chase = build_person_alltime_and_franchise_chase(
        self, uid, org_id=resolve_person_active_org_id(self, person), as_of=arguments.get("as_of"), tier=tier,
    )
    result["franchise_leaderboard_chase"] = _f_chase
    result["alltime_league_leaderboard_chase"] = _a_chase

    return _sanitize_value_for_tier(result, tier)
