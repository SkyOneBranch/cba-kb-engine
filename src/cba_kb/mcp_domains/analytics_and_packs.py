"""Read-only MCP tools for REQ-275..REQ-282 (pre-split with availability_and_injuries & news_signals_and_facts)."""
from __future__ import annotations

import copy
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from ..game_analytics import (
    _parse_iso_ymd,
    compute_career_seasons_summary,
    compute_player_form,
    compute_team_profile,
    select_primary_shot_zone_profile,
    validate_calendar_birth_date,
)
from ..game_stats import build_team_org_resolver, resolve_team_org_id
from ..kc_visibility import project_public_bio
from ..known_time import parse_as_of
from ..mcp_auth import AuthContext, tier_allows_internal
from .availability_and_injuries import (
    AVAILABILITY_CLAIM_METRICS,
    AVAILABILITY_STATUS_REQUIRED_KEYS,
    _PCT_METRICS,
    _extract_doc_text,
    _safe_nonneg_int,
    annotate_injury_events_with_appearances,
    build_availability_claims_whitelist_entries,
    build_orthogonal_pack_for_dataset,
    fuse_injury_and_official_events,
    resolve_player_club_and_join_date,
    resolve_player_club_and_tenure_intervals,
)
from .dataset_optional_domains import query_dataset_injury_events
from .news_signals_and_facts import (
    _compare_op,
    _parse_target_number,
    build_research_pack_atomic_fact_units,
    build_team_names_context,
    check_exact_career_milestone_eligibility,
    resolve_analytics_person_with_meta,
    resolve_assertions_for_dataset,
)
from .causal_views import can_reuse_public_materialized_for_tier
from .rulesets_and_slo import build_active_rulesets_summary
from .tier_guardrails import _sanitize_value_for_tier, stat_visible_to_tier

_EXTERNAL_ID_FIELDS = ("wikidata_qid", "nationality", "birth_place", "fiba_id", "realgm_id", "proballers_id", "basketball_reference_id")


class _AnalyticsAndPacksMixin:
    """Mixin on KnowledgeDataset providing get_player_form, get_team_profile, get_research_pack & resolve_assertions."""

    def _resolve_person_uid_for_analytics(
        self,
        person_uid: Optional[str],
        name: Optional[str],
        club_hint: Optional[str] = None,
    ) -> Optional[str]:
        uid, _ = resolve_analytics_person_with_meta(self, person_uid=person_uid, name=name, club_hint=club_hint)
        return uid

    def _resolve_org_id_for_analytics(self, club: Optional[str]) -> Optional[str]:
        if not club or not str(club).strip():
            return None
        s = str(club).strip()
        if s in self.by_org_id:
            return s
        if hasattr(self, "club_registry"):
            reg_res = self.club_registry.resolve_search(s)
            if reg_res.is_resolved and reg_res.organization_id:
                return reg_res.organization_id
        lookup = build_team_org_resolver(self.organizations)
        resolved = resolve_team_org_id(s, resolver=lookup)
        if resolved:
            return resolved
        if s.upper().startswith("ORG-"):
            s_up = s.upper()
            if s_up in self.by_org_id:
                return s_up
            for mr in getattr(self, "match_results", ()) or ():
                if isinstance(mr, Mapping) and s_up in (
                    str(mr.get("home_org_id") or "").strip().upper(),
                    str(mr.get("away_org_id") or "").strip().upper(),
                ):
                    return s_up
        return None

    def _visible_game_logs(self, tier: str) -> List[Dict[str, Any]]:
        from .availability_calculators import cached_visible_rows
        return cached_visible_rows(self, "game_logs", tier)

    def _visible_match_results(self, tier: str) -> List[Dict[str, Any]]:
        from .availability_calculators import cached_visible_rows
        return cached_visible_rows(self, "match_results", tier)

    def _visible_season_stats(self, tier: str) -> List[Dict[str, Any]]:
        from .availability_calculators import cached_visible_rows
        return cached_visible_rows(self, "season_stats", tier)

    def _resolve_as_of_game(self, as_of_game_arg: Any) -> Optional[Tuple[str, str]]:
        if as_of_game_arg is None:
            return None
        if not isinstance(as_of_game_arg, str) or not as_of_game_arg.strip():
            raise ValueError(f"INVALID_AS_OF_GAME: {as_of_game_arg!r}")
        gid = as_of_game_arg.strip()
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
        from .multi_competition_and_pulse import resolve_cbanet_as_of_game

        cbanet_hit = resolve_cbanet_as_of_game(self, gid)
        if cbanet_hit is not None:
            return cbanet_hit
        raise ValueError(f"AS_OF_GAME_NOT_FOUND: {gid}")

    def _person_display_name(self, uid: str) -> str:
        p = self.by_person_uid.get(uid)
        if isinstance(p, Mapping):
            nm = str(p.get("canonical_name") or "").strip()
            if nm:
                return nm
        return uid

    def _compute_person_form_and_injuries(
        self,
        uid: str,
        *,
        vis_logs: List[Dict[str, Any]],
        season: Optional[str] = None,
        as_of: Any = None,
        as_of_game: Optional[Tuple[str, str]] = None,
        window_games: int = 5,
        explicit_club_id: Optional[str] = None,
        tier: str = "public",
        p_logs_override: Optional[List[Dict[str, Any]]] = None,
        match_results_override: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """Compute player form + availability_status + annotated injury_events from homologous dataset."""
        cp_doc = getattr(self, "operational_checkpoint", None)
        default_season = cp_doc.get("target_season") if isinstance(cp_doc, Mapping) else None
        eff_season = season if (season is not None and str(season).strip() != "") else default_season
        eff_horizon = as_of or (as_of_game[0] if as_of_game else None) or getattr(self, "observed_until", None)
        eff_as_of = as_of if as_of is not None else (None if as_of_game is not None else getattr(self, "observed_until", None))

        club_id, join_date, tenure_intervals = resolve_player_club_and_tenure_intervals(
            self,
            uid,
            season=eff_season,
            explicit_club_id=explicit_club_id,
            as_of_ymd=_parse_iso_ymd(eff_horizon),
        )
        if p_logs_override is not None:
            p_logs = p_logs_override
        elif vis_logs is self._visible_game_logs(tier):
            from .availability_calculators import cached_visible_game_logs_by_uid
            p_logs = list(cached_visible_game_logs_by_uid(self, tier).get(uid, ()))
        else:
            p_logs = [
                gl for gl in vis_logs
                if (type(gl) is dict or isinstance(gl, Mapping)) and str(gl.get("person_uid") or gl.get("player_uid") or "").strip() == uid
            ]
        eff_matches = match_results_override if match_results_override is not None else self.match_results
        _mat_fc = getattr(self, "_mat_form_cache", None)
        _fc_key = (
            uid, eff_season, eff_as_of, as_of_game, window_games, explicit_club_id, tier,
            id(eff_matches), len(eff_matches), len(p_logs),
        ) if isinstance(_mat_fc, dict) else None
        if _fc_key is not None and _fc_key in _mat_fc:
            _cf, _ci = _mat_fc[_fc_key]
            return dict(_cf), list(_ci)
        inj_events = query_dataset_injury_events(
            self,
            person_uid=uid,
            season=eff_season,
            as_of_ymd=_parse_iso_ymd(eff_horizon),
            as_of_game=as_of_game,
            played_game_rows=p_logs,
            match_results=eff_matches,
            tier=tier,
        )
        from ..game_analytics import _preindex_match_results
        from ..game_stats import build_team_org_resolver

        _orgs = self.organizations
        _lk_key = (id(_orgs), len(_orgs))
        _lk_c = getattr(self, "_cached_org_lookup", None)
        if isinstance(_lk_c, tuple) and len(_lk_c) == 2 and _lk_c[0] == _lk_key:
            _lookup = _lk_c[1]
        else:
            _lookup = build_team_org_resolver(_orgs)
            try:
                self._cached_org_lookup = (_lk_key, _lookup)
            except AttributeError:
                pass
        _mi_cache = getattr(self, "_cached_match_indices", None)
        if not isinstance(_mi_cache, dict):
            _mi_cache = {}
            try:
                self._cached_match_indices = _mi_cache
            except AttributeError:
                pass
        _wp_caches = getattr(self, "_cached_win_pcts_maps", None)
        if not isinstance(_wp_caches, dict):
            _wp_caches = {}
            try:
                self._cached_win_pcts_maps = _wp_caches
            except AttributeError:
                pass
        _mi_key = (id(eff_matches), len(eff_matches), id(_lookup))
        _m_idx = _mi_cache.get(_mi_key)
        if _m_idx is None:
            if len(_mi_cache) > 64:
                _mi_cache.clear()
                _wp_caches.clear()
            _m_idx = _preindex_match_results(eff_matches, _lookup)
            _mi_cache[_mi_key] = _m_idx
        _wp_cache = _wp_caches.setdefault(_mi_key, {})
        raw_form = compute_player_form(
            uid,
            game_logs=p_logs,
            match_results=eff_matches,
            organizations=_orgs,
            season=eff_season,
            as_of=eff_as_of,
            as_of_game=as_of_game,
            window_games=window_games,
            club_id=club_id,
            join_date=join_date,
            tenure_intervals=tenure_intervals,
            injury_events=inj_events,
            reference_date=getattr(self, "observed_until", None),
            _lookup=_lookup,
            _match_index=_m_idx,
            _win_pcts_cache=_wp_cache,
        )
        if season is None:
            raw_form["season"] = None
        if as_of is None:
            raw_form["as_of"] = None
        raw_form["injury_events"] = list(inj_events)
        if _fc_key is not None and isinstance(_mat_fc, dict):
            _mat_fc[_fc_key] = (raw_form, inj_events)
        return raw_form, inj_events

    def _decorate_player_form(
        self,
        uid: str,
        form: Dict[str, Any],
        *,
        tier: str = "public",
        explicit_season: Optional[str] = None,
        as_of: Any = None,
        preindexed_season_stats: Optional[List[Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Attach wire v3.1..v3.4 aliases & tier-aligned shot_zone_profile onto player form."""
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
            dec_claims = [{**dict(cl), "entity": pname} for cl in (fcopy.get("claims") or ()) if isinstance(cl, Mapping)]
            fcopy["claims"] = dec_claims
            dec_flags.append(fcopy)
        out["form_inflection_flags"] = dec_flags
        if preindexed_season_stats is not None:
            vis_season_stats = preindexed_season_stats
        else:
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
        from .availability_calculators import cached_club_roster_uids
        return cached_club_roster_uids(self, oid, season)

    def tool_get_player_form(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        tier = auth_context.effective_tier
        as_of_game = self._resolve_as_of_game(args.get("as_of_game"))
        season = args.get("season")
        as_of = args.get("as_of")
        if as_of is not None:
            if not isinstance(as_of, str) or not as_of.strip():
                raise ValueError(f"INVALID_AS_OF: {as_of!r}")
            parse_as_of(as_of)
        window_games = int(args.get("window_games") or 5)
        vis_logs = self._visible_game_logs(tier)

        has_person_arg = bool((args.get("person_uid") and str(args.get("person_uid")).strip()) or (args.get("name") and str(args.get("name")).strip()))
        club_arg = args.get("club") or args.get("organization_id")
        if not has_person_arg and club_arg and str(club_arg).strip():
            oid = self._resolve_org_id_for_analytics(str(club_arg))
            if not oid:
                raise ValueError("ORGANIZATION_NOT_FOUND")
            if (
                getattr(self, "_cutoff", None) is None
                and as_of is None
                and as_of_game is None
                and window_games == 5
                and can_reuse_public_materialized_for_tier(
                    self, tier, domains=("game_logs", "match_results", "season_stats", "injury_availability_events")
                )
            ):
                mat_pf = (getattr(self, "materialized_analytics", None) or {}).get("player_form")
                if isinstance(mat_pf, Mapping):
                    pf_key = f"{oid}|{str(season or '').strip()}"
                    if pf_key in mat_pf:
                        return copy.deepcopy(mat_pf[pf_key])
            players: List[Dict[str, Any]] = []
            all_flags: List[Dict[str, Any]] = []
            eff_as_of = as_of or (as_of_game[0] if as_of_game else None)
            logs_by_uid: Dict[str, List[Dict[str, Any]]] = {}
            for gl in vis_logs:
                if isinstance(gl, Mapping):
                    g_uid = str(gl.get("person_uid") or gl.get("player_uid") or "").strip()
                    if g_uid:
                        logs_by_uid.setdefault(g_uid, []).append(gl)
            ss_by_uid: Dict[str, List[Mapping[str, Any]]] = {}
            for s in (getattr(self, "season_stats", ()) or ()):
                if isinstance(s, Mapping) and stat_visible_to_tier(s, tier):
                    s_uid = str(s.get("person_uid") or "").strip()
                    if s_uid:
                        ss_by_uid.setdefault(s_uid, []).append(s)
            for uid in self._club_roster_uids(oid, season):
                raw_form, _ = self._compute_person_form_and_injuries(
                    uid, vis_logs=vis_logs, season=season, as_of=as_of,
                    as_of_game=as_of_game, window_games=window_games,
                    explicit_club_id=oid, tier=tier,
                    p_logs_override=logs_by_uid.get(uid, []),
                )
                pf = self._decorate_player_form(
                    uid, raw_form, tier=tier, explicit_season=season, as_of=eff_as_of,
                    preindexed_season_stats=ss_by_uid.get(uid, []),
                )
                players.append(pf)
                all_flags.extend(pf.get("form_inflection_flags") or ())
            return _sanitize_value_for_tier({
                "club": oid,
                "season": season,
                "team_names": build_team_names_context(self, oid, season=season),
                "players": players,
                "form_inflection_flags": all_flags,
            }, tier)

        club_hint = args.get("club_hint") or (args.get("club") if has_person_arg else None)
        uid, res_meta = resolve_analytics_person_with_meta(
            self, person_uid=args.get("person_uid"), name=args.get("name"), club_hint=club_hint
        )
        if not uid:
            return {
                "not_found": True,
                "person_uid": None,
                "resolution_meta": res_meta,
                "candidates": res_meta.get("candidates", []),
            }
        raw_form, _ = self._compute_person_form_and_injuries(
            uid, vis_logs=vis_logs, season=season, as_of=as_of,
            as_of_game=as_of_game, window_games=window_games, tier=tier,
        )
        dec = self._decorate_player_form(
            uid, raw_form, tier=tier, explicit_season=season,
            as_of=as_of or (as_of_game[0] if as_of_game else None),
        )
        dec["not_found"] = False
        dec["resolution_meta"] = res_meta
        return dec

    def tool_get_team_profile(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        oid = self._resolve_org_id_for_analytics(args.get("club") or args.get("organization_id"))
        if not oid:
            raise ValueError("ORGANIZATION_NOT_FOUND")
        tier = auth_context.effective_tier
        season = args.get("season")
        as_of = args.get("as_of")
        if as_of is not None:
            if not isinstance(as_of, str) or not as_of.strip():
                raise ValueError(f"INVALID_AS_OF: {as_of!r}")
            parse_as_of(as_of)
        as_of_game = self._resolve_as_of_game(args.get("as_of_game"))
        if (
            getattr(self, "_cutoff", None) is None
            and as_of is None
            and as_of_game is None
            and can_reuse_public_materialized_for_tier(
                self, tier, domains=("game_logs", "match_results", "season_stats", "injury_availability_events", "roster_change_events")
            )
        ):
            mat_tp = (getattr(self, "materialized_analytics", None) or {}).get("team_profile")
            if isinstance(mat_tp, Mapping):
                tp_key = f"{oid}|{str(season or '').strip()}"
                if tp_key in mat_tp:
                    return copy.deepcopy(mat_tp[tp_key])
        vis_logs = self._visible_game_logs(tier)

        profile = compute_team_profile(
            oid, match_results=self.match_results, game_logs=vis_logs,
            organizations=self.organizations, season=season, as_of=as_of, as_of_game=as_of_game,
        )
        org_rec = self.by_org_id.get(oid) if isinstance(self.by_org_id, Mapping) else None
        team_name = str(
            (org_rec.get("canonical_name") or org_rec.get("short_name") or oid)
            if isinstance(org_rec, Mapping) else oid
        ).strip()

        season_s = str(season or "").strip()
        eff_cutoff_dates = [
            d for d in (
                str(as_of).strip()[:10] if isinstance(as_of, str) and len(str(as_of).strip()) >= 10 else None,
                as_of_game[0] if as_of_game else None,
                str(getattr(getattr(self, "_cutoff", None), "label", "") or "")[:10] or None,
            )
            if d and len(d) == 10
        ]
        eff_rce_cutoff = min(eff_cutoff_dates) if eff_cutoff_dates else None
        rce_list = getattr(self, "roster_change_events", []) or []
        matched_rce = sorted(
            [
                dict(ev) for ev in rce_list
                if isinstance(ev, Mapping)
                and str(ev.get("organization_id") or "").strip() == oid
                and (not season_s or not ev.get("season") or str(ev.get("season")).strip() == season_s)
                and (
                    eff_rce_cutoff is None
                    or (
                        (not ev.get("event_date") or str(ev.get("event_date")).strip()[:10] <= eff_rce_cutoff)
                        and (not ev.get("known_time") or str(ev.get("known_time")).strip()[:10] <= eff_rce_cutoff)
                    )
                )
            ],
            key=lambda e: str(e.get("event_date") or ""),
            reverse=True,
        )

        team_flags: List[Dict[str, Any]] = []
        eff_as_of = as_of or (as_of_game[0] if as_of_game else None)
        logs_by_uid: Dict[str, List[Dict[str, Any]]] = {}
        for gl in vis_logs:
            if isinstance(gl, Mapping):
                g_uid = str(gl.get("person_uid") or gl.get("player_uid") or "").strip()
                if g_uid:
                    logs_by_uid.setdefault(g_uid, []).append(gl)
        ss_by_uid: Dict[str, List[Mapping[str, Any]]] = {}
        for s in (getattr(self, "season_stats", ()) or ()):
            if isinstance(s, Mapping) and stat_visible_to_tier(s, tier):
                s_uid = str(s.get("person_uid") or "").strip()
                if s_uid:
                    ss_by_uid.setdefault(s_uid, []).append(s)
        for uid in self._club_roster_uids(oid, season):
            raw_form, _ = self._compute_person_form_and_injuries(
                uid, vis_logs=vis_logs, season=season, as_of=as_of,
                as_of_game=as_of_game, window_games=5, explicit_club_id=oid, tier=tier,
                p_logs_override=logs_by_uid.get(uid, []),
            )
            pf = self._decorate_player_form(
                uid, raw_form, tier=tier, explicit_season=season, as_of=eff_as_of,
                preindexed_season_stats=ss_by_uid.get(uid, []),
            )
            team_flags.extend(pf.get("form_inflection_flags") or ())

        profile.setdefault(
            "ratings",
            {
                "pace_est": profile.get("pace_est"),
                "off_rtg_est": profile.get("off_rtg_est"),
                "def_rtg_est": profile.get("def_rtg_est"),
                "net_rtg_est": profile.get("net_rtg_est"),
            },
        )
        if isinstance(profile.get("record"), Mapping) and "games_played" in profile["record"]:
            profile.setdefault("games_played", profile["record"]["games_played"])
        profile["club"] = oid
        profile["team_name"] = team_name
        profile["team_names"] = build_team_names_context(self, oid, season=season)
        profile["roster_change_events"] = matched_rce
        profile["form_inflection_flags"] = team_flags
        from .four_factors_and_historical_context import compute_team_season_advanced_factors
        profile["advanced_team_factors"] = compute_team_season_advanced_factors(self, oid, season=season, visible_logs=vis_logs, tier=tier)
        return _sanitize_value_for_tier(profile, tier)

    def _build_orthogonal_evidence_pack(
        self, *, person_uid: Optional[str], organization_id: Optional[str], tier: str,
    ) -> List[Dict[str, Any]]:
        return build_orthogonal_pack_for_dataset(self, person_uid=person_uid, organization_id=organization_id, tier=tier)

    def tool_get_research_pack(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        subject = str(args.get("subject") or "").strip()
        if not subject:
            raise ValueError("MISSING_SUBJECT")
        tier = auth_context.effective_tier
        allow_internal = tier_allows_internal(tier)
        season = args.get("season")
        window_games = int(args.get("window_games") or 5)
        as_of = args.get("as_of")
        club_hint = args.get("club_hint") or args.get("club")

        person_uid: Optional[str] = None
        org_id: Optional[str] = None
        res_meta: Dict[str, Any] = {}

        if subject in self.by_person_uid:
            person_uid, res_meta = resolve_analytics_person_with_meta(self, person_uid=subject, club_hint=club_hint)
        elif subject in self.by_org_id:
            org_id = subject
            o_rec = self.by_org_id.get(org_id) or {}
            res_meta = {
                "mode": "EXACT",
                "queried_name": subject,
                "resolved_person_uid": None,
                "resolved_organization_id": org_id,
                "resolved_name": o_rec.get("canonical_name") or org_id,
                "candidates": [],
            }
        else:
            person_uid, res_meta = resolve_analytics_person_with_meta(self, name=subject, club_hint=club_hint)
            if not person_uid and res_meta.get("mode") != "AMBIGUOUS_REJECTED":
                org_id = self._resolve_org_id_for_analytics(subject)
                if org_id:
                    o_rec = self.by_org_id.get(org_id) or {}
                    res_meta = {
                        "mode": "EXACT",
                        "queried_name": subject,
                        "resolved_person_uid": None,
                        "resolved_organization_id": org_id,
                        "resolved_name": o_rec.get("canonical_name") or org_id,
                        "candidates": [],
                    }

        if not person_uid and not org_id:
            return {
                "not_found": True,
                "subject": subject,
                "resolution_meta": res_meta,
                "candidates": res_meta.get("candidates", []),
                "entity_profile": None,
                "team_names": None,
                "atomic_fact_units": [],
            }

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
        availability_status_block: Optional[Dict[str, Any]] = None
        injury_events_block: List[Dict[str, Any]] = []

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
            eff_bday = validate_calendar_birth_date(cand_bday, reference_date=(as_of or getattr(self, "observed_until", None)))

            canon_name = p.get("canonical_name") or bio.get("canonical_name")
            entity_profile = {
                "entity_kind": "person",
                "person_uid": person_uid,
                "canonical_name": canon_name,
                "name": canon_name,
                "organization_id": primary_org,
                "club": primary_org,
                "birth_date": eff_bday,
                "height_cm": bio.get("height_cm"),
                "weight_kg": bio.get("weight_kg"),
                "native_place": bio.get("native_place"),
            }
            for fk in _EXTERNAL_ID_FIELDS:
                entity_profile[fk] = ext.get(fk)
            if allow_internal:
                entity_profile["physical_combine_metrics"] = [
                    copy.deepcopy(c)
                    for c in (getattr(self, "physical_combine_metrics", ()) or ())
                    if isinstance(c, Mapping) and str(c.get("person_uid") or "").strip() == person_uid
                ]

            as_of_game_pack = self._resolve_as_of_game(args.get("as_of_game"))
            eff_as_of = as_of or (as_of_game_pack[0] if as_of_game_pack else None)
            has_exp_season = season is not None and str(season).strip() != ""
            vis_logs = self._visible_game_logs(tier)

            raw_form, injury_events_block = self._compute_person_form_and_injuries(
                person_uid, vis_logs=vis_logs, season=season, as_of=as_of,
                as_of_game=as_of_game_pack, window_games=window_games, tier=tier,
            )
            advanced_form = self._decorate_player_form(person_uid, raw_form, tier=tier, explicit_season=season, as_of=eff_as_of)
            availability_status_block = dict(advanced_form.get("availability_status") or {})

            if advanced_form.get("season_averages", {}).get("pts") is not None:
                claims_whitelist.append({
                    "claim_id": f"{person_uid}:season_avg_pts", "entity_id": person_uid, "entity": canon_name,
                    "metric": "season_avg_pts", "value": advanced_form["season_averages"]["pts"],
                    "source_kind": "OFFICIAL_GAME_LOGS",
                })
            if entity_profile.get("birth_date"):
                claims_whitelist.append({
                    "claim_id": f"{person_uid}:birth_date", "entity_id": person_uid, "entity": canon_name,
                    "metric": "birth_date", "value": entity_profile["birth_date"],
                    "source_kind": "OFFICIAL_BIO_REGISTRY",
                })
            claims_whitelist.extend(build_availability_claims_whitelist_entries(person_uid, canon_name, availability_status_block))
            existing_avail_claim_ids = {c["claim_id"] for c in claims_whitelist}
            for fl in advanced_form.get("form_inflection_flags") or ():
                for cl in fl.get("claims") or ():
                    cid = f"{person_uid}:{cl.get('metric')}"
                    if cid not in existing_avail_claim_ids:
                        claims_whitelist.append({
                            "claim_id": cid, "entity_id": cl.get("entity_id") or person_uid,
                            "entity": cl.get("entity") or canon_name, "metric": cl.get("metric"),
                            "value": cl.get("value"), "source_kind": "FORM_INFLECTION",
                        })
            person_sstats = [
                s for s in (getattr(self, "season_stats", ()) or ())
                if isinstance(s, Mapping) and str(s.get("person_uid") or "").strip() == person_uid and stat_visible_to_tier(s, tier)
            ]
            _snap_obs = getattr(self, "observed_until", None)
            career_seasons_summary = compute_career_seasons_summary(person_sstats, as_of=eff_as_of, snapshot_horizon=_snap_obs)
            elig_info = check_exact_career_milestone_eligibility(
                person_sstats,
                target_season=str(season or advanced_form.get("season") or ""),
            )
            career_seasons_summary["exact_milestone_eligible"] = elig_info["exact_milestone_eligible"]

            shot_zone_profile = select_primary_shot_zone_profile(
                person_sstats, season=season, explicit_season=has_exp_season,
                as_of=eff_as_of, snapshot_horizon=_snap_obs,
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
                claims_whitelist.append({
                    "claim_id": f"{person_uid}:{c_metric}", "entity_id": person_uid, "entity": canon_name,
                    "metric": c_metric, "value": c_val, "source_kind": "OFFICIAL_CAREER_STATS",
                })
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
                org_id, match_results=self.match_results, game_logs=self._visible_game_logs(tier),
                organizations=self.organizations, season=season, as_of=as_of,
            )
            injury_events_block = query_dataset_injury_events(
                self, organization_id=org_id, season=season,
                as_of_ymd=_parse_iso_ymd(as_of or getattr(self, "observed_until", None)), tier=tier,
            )
            if advanced_form.get("net_rtg_est") is not None:
                claims_whitelist.append({
                    "claim_id": f"{org_id}:net_rtg_est", "entity_id": org_id, "entity": canon_name or org_id,
                    "metric": "net_rtg_est", "value": advanced_form["net_rtg_est"],
                    "source_kind": "OFFICIAL_MATCH_RESULTS",
                })

        matched_rce = sorted(
            [
                dict(ev) for ev in rce_list
                if isinstance(ev, Mapping)
                and (
                    (person_uid and str(ev.get("person_uid") or "").strip() == person_uid)
                    or (not person_uid and primary_org and str(ev.get("organization_id") or "").strip() == primary_org)
                )
            ],
            key=lambda e: str(e.get("event_date") or ""),
            reverse=True,
        )
        active_rulesets = build_active_rulesets_summary(
            self.rulesets, season or "ALL", fallback_observed_until=self.observed_until,
        )
        clean_injury_events = _sanitize_value_for_tier(list(injury_events_block), tier)
        event_timeline = {
            "roster_change_events": matched_rce,
            "injury_events": list(clean_injury_events),
            "active_rulesets": active_rulesets,
        }

        opp_oid = self._resolve_org_id_for_analytics(args.get("opponent")) if args.get("opponent") else None
        if opp_oid:
            opp_profile = compute_team_profile(
                opp_oid, match_results=self.match_results, game_logs=self._visible_game_logs(tier),
                organizations=self.organizations, season=season, as_of=as_of,
            )
            h2h_wins = h2h_losses = 0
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
                        if (hs > aws) if h_o == primary_org else (aws > hs):
                            h2h_wins += 1
                        else:
                            h2h_losses += 1
            from .franchise_h2h_and_records import (
                compute_franchise_leaderboard_chase,
                compute_historical_h2h_summary,
            )
            _pack_h2h = (
                compute_historical_h2h_summary(self, primary_org, opp_oid, cutoff_date=as_of, tier=tier)
                if primary_org else None
            )
            _pack_chase = (
                compute_franchise_leaderboard_chase(self, primary_org, cutoff_date=as_of, tier=tier)
                if primary_org else []
            )
            matchup_context: Dict[str, Any] = {
                "opponent_organization_id": opp_oid,
                "opponent_team_names": build_team_names_context(self, opp_oid, season=season),
                "four_factors": opp_profile.get("four_factors"),
                "opponent_record": opp_profile.get("record"),
                "opponent_net_rtg_est": opp_profile.get("net_rtg_est"),
                "head_to_head": {
                    "games_played": len(h2h_games),
                    "wins": h2h_wins,
                    "losses": h2h_losses,
                    "game_ids": h2h_games,
                },
                "historical_h2h_summary": _pack_h2h,
                "franchise_leaderboard_chase": _pack_chase,
            }
        else:
            matchup_context = {
                "opponent_organization_id": None,
                "four_factors": None,
                "head_to_head": None,
            }

        orthogonal_evidence = self._build_orthogonal_evidence_pack(
            person_uid=person_uid, organization_id=primary_org, tier=tier,
        )
        team_names_block = build_team_names_context(self, primary_org, season=season) if primary_org else None
        atomic_fact_units = build_research_pack_atomic_fact_units(
            entity_profile, advanced_form, availability_status_block, career_seasons_summary, team_names_block,
        )

        return {
            "not_found": False,
            "resolution_meta": res_meta,
            "entity_profile": entity_profile,
            "team_names": team_names_block,
            "advanced_form": advanced_form,
            "availability_status": availability_status_block,
            "injury_events": list(clean_injury_events),
            "event_timeline": event_timeline,
            "matchup_context": matchup_context,
            "orthogonal_evidence": orthogonal_evidence,
            "claims_whitelist": claims_whitelist,
            "atomic_fact_units": atomic_fact_units,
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
            return resolved_o or raw_id
        for pkey in ("person", "entity"):
            cand = str(item.get(pkey) or "").strip()
            if cand:
                if cand.startswith("PERS-") or cand.startswith("ORG-"):
                    return cand
                rp = self._resolve_person_uid_for_analytics(None, cand)
                if rp:
                    return rp
                ro = resolve_team_org_id(cand, resolver=lookup)
                return ro or cand
        club_cand = str(item.get("club") or "").strip()
        if club_cand:
            if club_cand.startswith("ORG-") or club_cand in self.by_org_id:
                return club_cand
            ro = resolve_team_org_id(club_cand, resolver=lookup)
            return ro or club_cand
        return ""

    def tool_resolve_assertions(self, args: Mapping[str, Any], auth_context: AuthContext) -> Dict[str, Any]:
        return resolve_assertions_for_dataset(self, args, auth_context)


__all__ = [
    "AVAILABILITY_CLAIM_METRICS",
    "AVAILABILITY_STATUS_REQUIRED_KEYS",
    "_AnalyticsAndPacksMixin",
    "_EXTERNAL_ID_FIELDS",
    "_PCT_METRICS",
    "_compare_op",
    "_extract_doc_text",
    "_parse_target_number",
    "_safe_nonneg_int",
    "annotate_injury_events_with_appearances",
    "build_availability_claims_whitelist_entries",
    "build_orthogonal_pack_for_dataset",
    "fuse_injury_and_official_events",
    "resolve_assertions_for_dataset",
    "resolve_player_club_and_join_date",
]
