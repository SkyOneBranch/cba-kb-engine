"""Historical cutoff view helper for _VerificationAndSearchMixin (ENG-298-E1 refactor)."""
from __future__ import annotations
import copy
import re
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from ..known_time import HistoricalCutoff, known_instant, parse_as_of
from ..mcp_auth import AuthContext, tier_allows_internal, tier_allows_quote_spans
from .definitions import _ALL_DOSSIER_SECTIONS, _SEASON_RE, _SENTENCE_SPLIT_RE, _YOUTH_STAGE_LABELS_ZH
from .stats_bridge import _normalize_and_bridge_stats_records, _normalize_text
from .tier_guardrails import (
    _extract_https_urls,
    _sanitize_value_for_tier,
    record_visible_to_tier,
    standings_visible_to_tier,
    stat_visible_to_tier,
)

def build_historical_view(self, cutoff: HistoricalCutoff, tool: str, args: Mapping, tier: str) -> tuple["KnowledgeDataset", int]:
    view = copy.copy(self)
    view._cutoff = cutoff
    view.demand_ledger_path = None
    view.published_projection_view = {}
    view.materialized_analytics = None
    view._runtime_sqlite_path = None
    view._runtime_sqlite_sha256 = None
    gaps = 0

    person_uid = args.get("person_uid") or args.get("person_hint")
    person_name = _normalize_text(args.get("name"))
    club = args.get("club") or args.get("club_hint")
    season = args.get("season") or args.get("season_hint")
    mode = args.get("mode", "season_stats")
    sections = args.get("sections", _ALL_DOSSIER_SECTIONS)
    relevant = {
        "get_person_dossier": {"persons"},
        "get_club_roster": {"organizations", "roster_ledger", "registration_time_slices", "master_rows", "club_contexts"},
        "query_stats_and_games": (
            {"season_stats"}
            if mode == "season_stats"
            else (
                {"match_results", "club_season_standings"}
                if mode == "matches"
                else (
                    {"club_season_standings"}
                    if mode == "standings"
                    else (
                        {"match_results", "club_season_standings", "game_logs", "season_stats"}
                        if mode == "daily_slate"
                        else (
                            {"match_results", "game_logs", "master_rows", "foreign_rows"}
                            if mode == "team_leaders"
                            else {"game_logs"}
                        )
                    )
                )
            )
        ),
        "verify_statement": set(),
        "get_team_profile": {"match_results", "game_logs", "roster_change_events", "injury_availability_events"},
        "get_player_form": {"match_results", "game_logs", "injury_availability_events"},
        "get_research_pack": {"match_results", "game_logs", "injury_availability_events", "roster_change_events"},
    }.get(tool, set())
    if tool == "get_person_dossier":
        section_sources = {
            "summary": ("role_tenures",), "bio": ("bio_profiles",),
            "career_stats": ("season_stats",), "recent_games": ("game_logs",),
            "stories": ("stories",), "overseas": ("overseas_tenures",), "youth_national": ("youth_tenures",),
            "social": ("social_profiles", "social_posts"),
            "references": ("bio_profiles", "season_stats", "overseas_tenures", "youth_tenures", "stories"),
        }
        relevant.update(source for section in sections for source in section_sources.get(str(section), ()))

    def visible(row: Mapping) -> bool:
        visibility = row.get("visibility")
        return (
            visibility in (None, "public_safe")
            or (visibility == "club_media" and tier != "public")
            or (visibility == "internal_full" and tier_allows_internal(tier))
        )

    def allows_gap(row: Mapping, source: str) -> bool:
        if source not in relevant:
            return False
        if source in ("stories", "social_profiles", "social_posts") and not tier_allows_internal(tier):
            policy = row.get("visibility_policy")
            if source != "stories" or not isinstance(policy, Mapping) or policy.get("public_export_allowed") is not True:
                return False
        if person_uid and row.get("person_uid") != person_uid:
            if source != "stories" or not any(
                isinstance(subject, Mapping) and subject.get("person_uid") == person_uid
                for subject in row.get("participants") or ()
            ):
                return False
        if person_name:
            names = (row.get("player_name"), row.get("canonical_name"), row.get("name"))
            if person_name not in {_normalize_text(name) for name in names}:
                return False
        if club and not any(self._club_matches(row.get(key), club) for key in (
            "club", "organization_id", "club_id", "short_name", "canonical_name",
        )):
            return False
        if season and row.get("season") != season and source not in ("organizations", "club_contexts", "persons", "bio_profiles"):
            return False
        return (
            source == "club_season_standings"
            or not args.get("match_type")
            or row.get("match_type") == args["match_type"]
        )

    def available(rows: Iterable[dict], source: str = "") -> list[dict]:
        nonlocal gaps
        kept = []
        for row in rows:
            if not visible(row):
                continue
            instant = row.get("known_time")
            if cutoff.includes(instant):
                kept.append(row)
            elif known_instant(instant) is None and allows_gap(row, source):
                gaps += 1
        return kept

    for attribute in (
        "organizations", "master_rows", "stories", "roster_ledger", "registration_time_slices",
        "overseas_tenures", "youth_tenures", "social_profiles", "social_posts",
    ):
        setattr(view, attribute, available(getattr(self, attribute), attribute))
    view.canonical_facts = [
        f for f in self.canonical_facts
        if cutoff.includes(f.get("known_time") or f.get("published_at"))
        and cutoff.includes(f.get("effective_at") or f.get("published_at"))
        and (
            tier_allows_internal(tier)
            or (f.get("public_export_allowed") is True and f.get("visibility") == "public_safe")
        )
    ]
    fact_uids_at_cutoff = {
        str(f.get("person_uid") or "") for f in view.canonical_facts if f.get("person_uid")
    }
    # Re-resolve each entity's effective state at `cutoff` (reconstructing pre-cancellation active rosters)
    grouped_at_cutoff: Dict[tuple, List[Dict[str, Any]]] = {}
    for f in view.canonical_facts:
        k = (
            f.get("organization_id"),
            f.get("season"),
            f.get("role") or "PLAYER",
            f.get("registration_type") or "DOMESTIC",
            f.get("person_uid"),
        )
        grouped_at_cutoff.setdefault(k, []).append(f)

    cancelled_keys_at_cutoff: set[tuple] = set()
    reconstructed_active_rows: List[Dict[str, Any]] = []
    orgs_by_oid = {
        str(o.get("organization_id") or ""): o
        for o in self.organizations
        if isinstance(o, Mapping) and o.get("organization_id")
    }
    for k, f_list in grouped_at_cutoff.items():
        max_eff = max(
            (str(f.get("effective_at") or ""), str(f.get("published_at") or ""))
            for f in f_list
        )
        latest_list = [
            f for f in f_list
            if (str(f.get("effective_at") or ""), str(f.get("published_at") or "")) == max_eff
        ]
        if len(latest_list) > 1:
            from ..canonical_projection import resolve_atomic_contract_rows

            flat_cands = [
                {**f, **(f.get("contract") if isinstance(f.get("contract"), Mapping) else {})}
                for f in latest_list
            ]
            win_row, _, _ = resolve_atomic_contract_rows(flat_cands)
            winner_f = {
                **win_row,
                "contract": {
                    "contract_category": win_row.get("contract_category"),
                    "contract_expires_on": win_row.get("contract_expires_on"),
                    "contract_term_raw": win_row.get("contract_term_raw"),
                    "registration_stage": win_row.get("registration_stage"),
                    "registration_method": win_row.get("registration_method"),
                    "former_club_raw": win_row.get("former_club_raw"),
                },
            }
        else:
            winner_f = latest_list[0]
        st_code = str(winner_f.get("status_code") or "").upper()
        vt_k = winner_f.get("valid_to")
        is_expired_at_cutoff = bool(vt_k and cutoff.includes(vt_k))
        oid_k, season_k, role_k, kind_k, uid_k = k
        if st_code in {"CANCELLED", "CANCELED", "DELETED"} or is_expired_at_cutoff:
            cancelled_keys_at_cutoff.add((oid_k, season_k, uid_k))
        elif st_code in {"REGISTERED", "ACTIVE", "PRE_REGISTERED"} and kind_k == "DOMESTIC":
            c_map = winner_f.get("contract") if isinstance(winner_f.get("contract"), Mapping) else {}
            org_obj = orgs_by_oid.get(str(oid_k or ""), {})
            club_label = str(org_obj.get("canonical_name") or org_obj.get("short_name") or oid_k or "")
            reconstructed_active_rows.append(
                {
                    "person_uid": uid_k,
                    "player_uid": uid_k,
                    "player": winner_f.get("canonical_name"),
                    "player_name": winner_f.get("canonical_name"),
                    "canonical_name": winner_f.get("canonical_name"),
                    "organization_id": oid_k,
                    "club": club_label,
                    "club_official": club_label,
                    "organization_name": club_label,
                    "season": season_k,
                    "role": role_k,
                    "registration_type": kind_k,
                    "status_code": st_code,
                    "display_status": winner_f.get("display_status"),
                    "registration_status": winner_f.get("display_status"),
                    "contract_category": c_map.get("contract_category"),
                    "contract_expires_on": c_map.get("contract_expires_on"),
                    "contract_term_raw": c_map.get("contract_term_raw"),
                    "registration_stage": c_map.get("registration_stage"),
                    "registration_method": c_map.get("registration_method"),
                    "former_club_raw": c_map.get("former_club_raw"),
                    "effective_at": winner_f.get("effective_at"),
                    "published_at": winner_f.get("published_at"),
                    "known_time": winner_f.get("known_time"),
                    "visibility": winner_f.get("visibility"),
                }
            )

    if cancelled_keys_at_cutoff or reconstructed_active_rows:
        reconstructed_keys = {
            (r.get("organization_id"), r.get("season"), r.get("person_uid"))
            for r in reconstructed_active_rows
        }
        kept_master = [
            m for m in view.master_rows
            if (m.get("organization_id"), m.get("season"), m.get("person_uid") or m.get("player_uid"))
            not in (cancelled_keys_at_cutoff | reconstructed_keys)
        ]
        view.master_rows = kept_master + reconstructed_active_rows
        if cancelled_keys_at_cutoff:
            view.roster_ledger = [
                r for r in view.roster_ledger
                if (r.get("organization_id"), r.get("season"), r.get("person_uid") or r.get("player_uid"))
                not in cancelled_keys_at_cutoff
            ]
    avail_persons = available(self.persons, "persons")
    avail_uids = {str(p.get("person_uid") or "") for p in avail_persons}
    for p in self.persons:
        puid = str(p.get("person_uid") or "")
        if puid and puid in fact_uids_at_cutoff and puid not in avail_uids:
            avail_persons.append(p)
            avail_uids.add(puid)
    def _collect_claim_fields(rec: Mapping) -> list[str]:
        return sorted({
            str(cl.get("field") or cl.get("attribute") or cl.get("kind") or "").strip().lower()
            for cl in (rec.get("origin_claims") or ())
            if isinstance(cl, Mapping) and str(cl.get("field") or cl.get("attribute") or cl.get("kind") or "").strip()
        })

    view.persons = [
        {**person, "role_tenures": available(
            ({**row, "person_uid": person.get("person_uid")} for row in person.get("role_tenures") or ()
             if isinstance(row, Mapping)),
            "role_tenures",
         ),
         "aliases": [
             name for alias in person.get("aliases") or ()
             for name in ([alias] if isinstance(alias, str) else
                          [alias.get("alias")] if isinstance(alias, Mapping)
                          and cutoff.includes(alias.get("known_time")) else [])
             if isinstance(name, str)
         ],
         "_origin_claim_fields": _collect_claim_fields(person),
         "origin_claims": [
             cl for cl in (person.get("origin_claims") or ())
             if isinstance(cl, Mapping) and cutoff.includes(cl.get("known_time"))
         ],
         "current_club": None, "primary_club": None}
        for person in avail_persons
    ]
    view._person_by_uid = {person["person_uid"]: person for person in view.persons if person.get("person_uid")}
    view.bio_profiles = {
        row["person_uid"]: {
            **row,
            "_origin_claim_fields": _collect_claim_fields(row),
            "origin_claims": [
                cl for cl in (row.get("origin_claims") or ())
                if isinstance(cl, Mapping) and cutoff.includes(cl.get("known_time"))
            ],
        }
        for row in available(
            ({**bio, "person_uid": uid} for uid, bio in self.bio_profiles.items()), "bio_profiles",
        )
    }
    view.coach_role_facets = self.coach_role_facets if cutoff.includes(self.coach_role_facets.get("known_time")) else {}
    view.club_contexts = {
        oid: context for oid, context in self.club_contexts.items()
        if available([{**context, "organization_id": oid}], "club_contexts")
    }
    view.shenzhen_pilot_context = {}
    view.season_stats, raw_hist_games = _normalize_and_bridge_stats_records(
        available(self._raw_season_stats, "season_stats"), available(self._raw_game_logs, "game_logs"), view.persons,
        view.organizations, self.identity_links, cutoff,
    )
    from ..game_stats import compute_match_key_players
    from ..phase2_guardrails import withhold_and_flag_implausible_official_numbers
    from ..refresh_inputs import deduplicate_match_results, deduplicate_stats

    dedup_hist_games = deduplicate_stats(raw_hist_games, games=True)
    avail_combines = available(getattr(self, "_raw_physical_combine_metrics", ()), "physical_combine_metrics")
    _, clean_hist_combines, clean_hist_games, _ = withhold_and_flag_implausible_official_numbers(
        {}, avail_combines, dedup_hist_games
    )
    view.game_logs = clean_hist_games
    view.physical_combine_metrics = clean_hist_combines

    raw_matches_src = getattr(self, "_raw_match_results", ()) or ()
    cutoff_matches = []
    for mr in raw_matches_src:
        if not isinstance(mr, Mapping):
            continue
        kt = mr.get("known_time") or mr.get("captured_at") or mr.get("game_date")
        if kt is None or not str(kt).strip():
            if "match_results" in relevant:
                gaps += 1
            continue
        kt_s = str(kt).strip()
        if len(kt_s) == 10 and kt_s[4] == "-":
            kt_s = f"{kt_s}T00:00:00Z"
        if known_instant(kt_s) is None or not cutoff.includes(kt_s):
            if "match_results" in relevant:
                gaps += 1
            continue
        cutoff_matches.append(mr)
    dedup_hist_matches = deduplicate_match_results(cutoff_matches, organizations=view.organizations)
    hist_kp_by_gid: Dict[str, List[Dict[str, Any]]] = {}
    for g in view.game_logs:
        if stat_visible_to_tier(g, "public"):
            gk = str(g.get("game_id") or "").strip()
            if gk:
                hist_kp_by_gid.setdefault(gk, []).append(g)
    for m_row in dedup_hist_matches:
        if str(m_row.get("status") or "").strip().upper() == "FINAL":
            m_row["key_players"] = compute_match_key_players(
                m_row, hist_kp_by_gid.get(str(m_row.get("game_id") or "").strip(), ()),
            )
    view.match_results = dedup_hist_matches
    view.foreign_rows = available(self.foreign_rows, "foreign_rows")
    hist_standings: List[Dict[str, Any]] = []
    for sr in getattr(self, "club_season_standings", ()) or ():
        if not isinstance(sr, Mapping) or not standings_visible_to_tier(sr, tier):
            continue
        kt_sr = sr.get("known_time") or sr.get("published_at") or sr.get("captured_at") or sr.get("as_of_date") or sr.get("observed_until")
        if kt_sr is None or not str(kt_sr).strip():
            if allows_gap(sr, "club_season_standings"):
                gaps += 1
            continue
        kt_sr_s = str(kt_sr).strip()
        if len(kt_sr_s) == 10 and kt_sr_s[4] == "-":
            kt_sr_s = f"{kt_sr_s}T00:00:00Z"
        if known_instant(kt_sr_s) is None or not cutoff.includes(kt_sr_s):
            if known_instant(kt_sr_s) is None and allows_gap(sr, "club_season_standings"):
                gaps += 1
            continue
        hist_standings.append(dict(sr))
    view.club_season_standings = hist_standings
    from .causal_views import cutoff_inclusive_ymd, row_within_historical_cutoff

    cutoff_ymd = cutoff_inclusive_ymd(cutoff)
    for _ev_attr in ("injury_availability_events", "raw_injury_availability_events", "roster_change_events"):
        setattr(view, _ev_attr, [
            dict(ev) for ev in (getattr(self, _ev_attr, ()) or ())
            if isinstance(ev, Mapping) and row_within_historical_cutoff(ev, cutoff, cutoff_ymd)
        ])
    view.by_person_uid = MappingProxyType(view._person_by_uid)
    view.by_org_id = MappingProxyType({
        str(o.get("organization_id")): o for o in view.organizations if isinstance(o, Mapping) and o.get("organization_id")
    })
    view.by_org_season = view._build_org_season_index()
    return view, gaps
