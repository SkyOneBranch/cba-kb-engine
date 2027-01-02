"""Stats/games queries, official events, and single-game dossier handlers (REQ-269..REQ-282)."""
from __future__ import annotations

from collections import defaultdict
import copy
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..known_time import parse_as_of
from ..mcp_auth import AuthContext, tier_allows_internal
from .definitions import DEFAULT_PUBLIC_GAME_LOGS_CAP
from .news_signals_and_facts import (
    build_game_atomic_fact_units,
    build_team_names_context,
    compute_game_news_value_signals,
)
from .rulesets_and_slo import build_active_rulesets_summary
from .stats_bridge import _normalize_text
from .tier_guardrails import (
    _is_public_record_allowed,
    _resolve_authorized_recipient_tier,
    _sanitize_value_for_tier,
    filter_by_recipient_tier,
    project_public_stat_row,
    record_visible_to_tier,
    standings_visible_to_tier,
    stat_visible_to_tier,
)


class _GamesAndDossierMixin:
    """Domain methods for stats/games querying, official events, and game dossiers."""

    def tool_query_stats_and_games(
        self,
        arguments: Mapping[str, Any],
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        tier = auth_context.effective_tier
        mode = str(arguments.get("mode") or "").strip()
        if mode in ("registration_summary", "situational_splits", "streaks", "milestone_watchlist", "scouting_watchlist_digest", "player_trajectory", "get_player_trajectory"):
            from .situational_splits_and_scouting import (
                compute_milestone_watchlist,
                compute_player_and_team_streaks,
                compute_player_trajectory,
                compute_registration_summary,
                compute_scouting_watchlist_digest,
                compute_situational_splits,
            )
            _dispatch_v298 = {
                "registration_summary": compute_registration_summary,
                "situational_splits": compute_situational_splits,
                "streaks": compute_player_and_team_streaks,
                "milestone_watchlist": compute_milestone_watchlist,
                "scouting_watchlist_digest": compute_scouting_watchlist_digest,
                "player_trajectory": compute_player_trajectory,
                "get_player_trajectory": compute_player_trajectory,
            }
            return _dispatch_v298[mode](self, arguments, tier=tier)
        if mode in ("tactical_game_attribution", "team_tactical_profile"):
            from .tactical_attribution_and_runs import (
                query_tactical_game_attribution,
                query_team_tactical_profile,
            )
            return (query_tactical_game_attribution if mode == "tactical_game_attribution" else query_team_tactical_profile)(
                self, arguments, tier=tier
            )
        if mode not in ("season_stats", "game_logs", "matches", "standings", "daily_slate", "team_leaders"):
            raise ValueError(f"Invalid mode: {mode!r}")

        if arguments.get("competition_scope") or arguments.get("subsystem"):
            from .multi_competition_and_pulse import normalize_competition_scope, query_cbanet_stats_and_games, query_fiba_stats_and_games

            _norm_sc = normalize_competition_scope(arguments.get("competition_scope"), arguments.get("subsystem"))
            if _norm_sc == "FIBA" or _norm_sc.startswith("FIBA_"):
                return query_fiba_stats_and_games(self, arguments, tier=tier)
            if _norm_sc != "CBA":
                return query_cbanet_stats_and_games(self, arguments, tier=tier)

        applicable_domain = str(arguments.get("applicable_domain") or "").strip() or None
        active_on_date = str(arguments.get("active_on_date") or "").strip() or None

        from ..evidence_search import extract_standing_fields, format_standing_brief

        visible_standings = [
            sr
            for sr in (getattr(self, "club_season_standings", ()) or ())
            if isinstance(sr, Mapping) and standings_visible_to_tier(sr, tier)
        ]

        standings_by_org_season: Dict[Tuple[str, str], Mapping[str, Any]] = {}
        for sr in visible_standings:
            oid_s = str(sr.get("organization_id") or "").strip().upper()
            sea_s = str(sr.get("season") or "").strip()
            if oid_s and sea_s:
                standings_by_org_season[(oid_s, sea_s)] = sr

        if mode == "daily_slate":
            from .thick_query_views import compute_daily_slate

            as_of_raw = arguments.get("as_of")
            as_of_game_raw = arguments.get("as_of_game")
            return compute_daily_slate(
                self,
                active_on_date=arguments.get("active_on_date"),
                date_from=arguments.get("date_from"),
                date_to=arguments.get("date_to"),
                club=str(arguments.get("club") or "").strip() or None,
                season=str(arguments.get("season") or "").strip() or None,
                as_of=as_of_raw,
                as_of_game=as_of_game_raw,
                tier=tier,
                standings_by_org_season=standings_by_org_season,
                bypass_materialized=bool(
                    getattr(self, "_cutoff", None) is not None
                    or as_of_raw is not None
                    or as_of_game_raw is not None
                ),
            )

        if mode == "team_leaders":
            from .thick_query_views import compute_team_leaders

            aro_raw = arguments.get("active_roster_only")
            if aro_raw is None:
                aro = True
            elif isinstance(aro_raw, bool):
                aro = aro_raw
            else:
                raise ValueError(f"Invalid active_roster_only for team_leaders: {aro_raw!r}")
            mg_raw = arguments.get("min_games")
            if mg_raw is None:
                mg = None
            elif isinstance(mg_raw, int) and not isinstance(mg_raw, bool) and mg_raw >= 1:
                mg = int(mg_raw)
            else:
                raise ValueError(f"Invalid min_games for team_leaders: {mg_raw!r}")
            lim_raw = arguments.get("limit")
            if lim_raw is None:
                lim = 10
            elif isinstance(lim_raw, int) and not isinstance(lim_raw, bool) and 1 <= lim_raw <= 200:
                lim = int(lim_raw)
            else:
                raise ValueError(f"Invalid limit for team_leaders (must be 1..200): {lim_raw!r}")
            as_of_raw = arguments.get("as_of")
            as_of_game_raw = arguments.get("as_of_game")
            return compute_team_leaders(
                self,
                club=str(arguments.get("club") or "").strip(),
                season=str(arguments.get("season") or "").strip() or None,
                sort_by=str(arguments.get("sort_by") or "").strip() or None,
                min_games=mg,
                active_roster_only=aro,
                limit=lim,
                as_of=as_of_raw,
                as_of_game=as_of_game_raw,
                tier=tier,
                bypass_materialized=bool(
                    getattr(self, "_cutoff", None) is not None
                    or as_of_raw is not None
                    or as_of_game_raw is not None
                ),
            )

        if mode == "standings":
            club_q = str(arguments.get("club") or "").strip()
            season_q = str(arguments.get("season") or "").strip()
            if not season_q and visible_standings:
                seasons_avail = sorted(
                    {str(sr.get("season") or "").strip() for sr in visible_standings if str(sr.get("season") or "").strip()}
                )
                if seasons_avail:
                    season_q = seasons_avail[-1]
            if not season_q:
                season_q = str(self.operational_checkpoint.get("target_season") or "").strip()

            standings_rows: List[Dict[str, Any]] = []
            for sr in visible_standings:
                sr_season = str(sr.get("season") or "").strip()
                if season_q and sr_season != season_q:
                    continue
                oid_s = str(sr.get("organization_id") or "").strip()
                org_rec = self.by_org_id.get(oid_s) if oid_s else None
                spec = self.club_registry.get_spec(oid_s) if oid_s else None
                fallback_name = (
                    (org_rec.get("short_name") or org_rec.get("canonical_name"))
                    if isinstance(org_rec, Mapping)
                    else None
                ) or (spec.short_name if spec is not None else None)
                t_name = str(
                    sr.get("season_team_name")
                    or sr.get("canonical_club_name")
                    or sr.get("club_name")
                    or sr.get("club")
                    or fallback_name
                    or oid_s
                ).strip()
                if club_q and not (
                    self._club_matches(oid_s, club_q) or self._club_matches(t_name, club_q)
                ):
                    continue
                wins_i, losses_i, rank_i, is_tied = extract_standing_fields(sr)
                win_rate_str: Optional[str] = None
                win_pct = 0.0
                if wins_i is not None and losses_i is not None and (wins_i + losses_i) > 0:
                    win_pct = wins_i / (wins_i + losses_i)
                    win_rate_str = f"{win_pct * 100:.1f}%"
                row_out: Dict[str, Any] = {
                    "organization_id": oid_s,
                    "team_name": t_name,
                    "team_names": build_team_names_context(self, oid_s, season=sr_season, standings_rows=visible_standings),
                    "season": sr_season,
                    "wins": wins_i,
                    "losses": losses_i,
                    "win_rate": win_rate_str,
                    "rank": rank_i,
                    "standing_brief": format_standing_brief(sr),
                    "playoff_finish": sr.get("playoff_finish"),
                    "_win_pct": win_pct,
                }
                if is_tied:
                    row_out["rank_is_tied"] = True
                standings_rows.append(row_out)

            standings_rows.sort(
                key=lambda r: (
                    r["rank"] is None,
                    r["rank"] if r["rank"] is not None else 999999,
                    -r["_win_pct"],
                    -(r["wins"] if r["wins"] is not None else -1),
                    str(r["organization_id"] or ""),
                )
            )
            for r in standings_rows:
                r.pop("_win_pct", None)

            res_s = {
                "status": "FOUND" if standings_rows else "NOT_FOUND",
                "mode": "standings",
                "season": season_q,
                "count": len(standings_rows),
                "standings": standings_rows,
                "records": standings_rows,
                "effective_tier": tier,
            }
            return _sanitize_value_for_tier(res_s, tier)

        if mode == "matches":
            from ..game_stats import build_team_org_resolver, compute_match_key_players, normalize_quarter_scores

            club_q = str(arguments.get("club") or "").strip()
            season_q = str(arguments.get("season") or "").strip()
            match_type_q = str(arguments.get("match_type") or "").strip()
            status_q = str(arguments.get("status") or "").strip().upper()
            _upcoming_statuses = frozenset({"SCHEDULED", "UPCOMING", "PREGAME", "NOT_STARTED"})
            scope_q = str(arguments.get("scope") or "").strip().lower()
            if scope_q and scope_q not in ("all", "upcoming", "completed"):
                raise ValueError(f"Invalid scope for matches: {scope_q!r}")
            if scope_q == "completed" and status_q and status_q != "FINAL":
                raise ValueError(f"Conflicting scope={scope_q!r} and status={status_q!r}")
            if scope_q == "upcoming" and status_q and status_q not in _upcoming_statuses:
                raise ValueError(f"Conflicting scope={scope_q!r} and status={status_q!r}")
            from .thick_query_views import _validate_iso_date_arg

            date_from = _validate_iso_date_arg(arguments.get("date_from"), "date_from")
            date_to = _validate_iso_date_arg(arguments.get("date_to"), "date_to")
            if date_from and date_to and date_from > date_to:
                raise ValueError(f"Invalid date range for matches: date_from={date_from!r} > date_to={date_to!r}")
            limit = arguments.get("limit")
            if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
                raise ValueError(f"Invalid limit for matches: {limit!r}")
            logs_by_gid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for g in self.game_logs:
                if stat_visible_to_tier(g, tier):
                    gid_k = str(g.get("game_id") or "").strip()
                    if gid_k:
                        logs_by_gid[gid_k].append(g)
            team_lookup_m = build_team_org_resolver(self.organizations)
            matched: List[Dict[str, Any]] = []
            for mr in getattr(self, "match_results", ()) or ():
                if not isinstance(mr, Mapping):
                    continue
                if not stat_visible_to_tier(mr, tier):
                    continue
                if season_q and str(mr.get("season") or "").strip() != season_q:
                    continue
                if match_type_q and str(mr.get("match_type") or "").strip() != match_type_q:
                    continue
                mr_status = str(mr.get("status") or "").strip().upper()
                if status_q and mr_status != status_q:
                    continue
                if scope_q == "completed" and mr_status != "FINAL":
                    continue
                if scope_q == "upcoming" and mr_status not in _upcoming_statuses:
                    continue
                gdate = str(mr.get("game_date") or "").strip()[:10]
                if date_from and gdate < date_from:
                    continue
                if date_to and gdate > date_to:
                    continue
                home_match = False
                away_match = False
                if club_q:
                    home_match = self._club_matches(mr.get("home_org_id") or mr.get("home_team"), club_q) or self._club_matches(mr.get("home_team"), club_q)
                    away_match = self._club_matches(mr.get("away_org_id") or mr.get("away_team"), club_q) or self._club_matches(mr.get("away_team"), club_q)
                    if not (home_match or away_match):
                        continue
                row_copy = copy.deepcopy(dict(mr)) if tier_allows_internal(tier) else project_public_stat_row(mr)
                if club_q:
                    row_copy["home_away"] = "HOME" if home_match else ("AWAY" if away_match else None)
                if str(row_copy.get("status") or "").strip().upper() == "FINAL":
                    mgid = str(row_copy.get("game_id") or "").strip()
                    row_copy["key_players"] = compute_match_key_players(
                        row_copy, logs_by_gid.get(mgid, ()), organizations=self.organizations, resolver=team_lookup_m,
                    )
                    norm_qs, qs_status = normalize_quarter_scores(
                        row_copy.get("quarter_scores"),
                        home_score=row_copy.get("home_score"),
                        away_score=row_copy.get("away_score"),
                    )
                    row_copy["quarter_scores"] = norm_qs
                    row_copy["quarter_scores_status"] = qs_status
                else:
                    row_copy["quarter_scores"] = None
                m_sea = str(row_copy.get("season") or "").strip()
                h_oid = str(row_copy.get("home_org_id") or "").strip().upper()
                a_oid = str(row_copy.get("away_org_id") or "").strip().upper()
                row_copy["home_standing_brief"] = format_standing_brief(
                    standings_by_org_season.get((h_oid, m_sea))
                ) if h_oid else None
                row_copy["away_standing_brief"] = format_standing_brief(
                    standings_by_org_season.get((a_oid, m_sea))
                ) if a_oid else None
                row_copy["evidence_grade"] = "A"
                row_copy["source_badge"] = "[A·CBA官方数据]"
                row_copy["epistemic_status"] = "CANONICAL_FACT"
                matched.append(row_copy)
            summary_m = {
                "total_games": len(matched),
                "completed_games": sum(1 for r in matched if str(r.get("status") or "").strip().upper() == "FINAL"),
                "upcoming_games": sum(1 for r in matched if str(r.get("status") or "").strip().upper() in _upcoming_statuses),
            }
            sort_desc = not (scope_q == "upcoming" or status_q in _upcoming_statuses)
            matched.sort(
                key=lambda r: (str(r.get("game_date") or ""), str(r.get("game_id") or "")),
                reverse=sort_desc,
            )
            if isinstance(limit, int) and limit > 0:
                matched = matched[:limit]
            res_m = {
                "status": "FOUND" if matched else "NOT_FOUND",
                "mode": "matches",
                "scope": scope_q or ("completed" if status_q == "FINAL" else ("upcoming" if status_q == "SCHEDULED" else "all")),
                "count": len(matched),
                "summary": summary_m,
                "matches": matched,
                "records": matched,
                "effective_tier": tier,
            }
            return _sanitize_value_for_tier(res_m, tier)

        person_uid = str(arguments.get("person_uid") or "").strip()
        name = str(arguments.get("name") or "").strip()
        if not person_uid and name:
            person, unresolved = self._resolve_single_person(person_uid=None, name=name)
            if person is not None:
                person_uid = str(person["person_uid"])
            elif unresolved is not None and unresolved["status"] == "AMBIGUOUS":
                return {**unresolved, "rows": [], "count": 0}

        season = str(arguments.get("season") or "").strip()
        match_type = str(arguments.get("match_type") or "").strip()
        club = str(arguments.get("club") or "").strip()
        limit = arguments.get("limit")

        if mode == "season_stats":
            rows: List[Dict[str, Any]] = []
            for s in self.season_stats:
                if not stat_visible_to_tier(s, tier):
                    continue
                if person_uid and str(s.get("person_uid") or "") != person_uid:
                    continue
                if not person_uid and name and _normalize_text(name) not in _normalize_text(s.get("player_name")):
                    continue
                if season and str(s.get("season") or "").strip() != season:
                    continue
                if match_type and str(s.get("match_type") or "").strip() != match_type:
                    continue
                if club and not self._club_matches(s.get("club"), club):
                    continue
                rows.append(copy.deepcopy(s) if tier_allows_internal(tier) else project_public_stat_row(s))

            sort_by = str(arguments.get("sort_by") or "season")
            if sort_by == "season":
                rows.sort(key=lambda r: str(r.get("season") or ""), reverse=True)
            if isinstance(limit, int) and limit > 0:
                rows = rows[:limit]

            modes = {str(r.get("career_coverage_mode") or "") for r in rows if r.get("career_coverage_mode")}
            if not rows:
                coverage_mode = "NO_STATS_OBSERVED"
            elif modes == {"FULL_CBA_CAREER"}:
                coverage_mode = "FULL_CBA_CAREER"
            else:
                coverage_mode = "PARTIAL_SEASONS_OBSERVED"

            total_games = sum(int(r.get("games_played") or 0) for r in rows)
            if total_games > 0:
                weighted_ppg = round(sum(float(r.get("points_per_game") or 0.0) * int(r.get("games_played") or 0) for r in rows) / total_games, 2)
                weighted_rpg = round(sum(float(r.get("rebounds_per_game") or 0.0) * int(r.get("games_played") or 0) for r in rows) / total_games, 2)
                weighted_apg = round(sum(float(r.get("assists_per_game") or 0.0) * int(r.get("games_played") or 0) for r in rows) / total_games, 2)
            else:
                weighted_ppg = weighted_rpg = weighted_apg = None

            result = {
                "status": "FOUND" if rows else "NOT_FOUND",
                "mode": "season_stats",
                "career_coverage_mode": coverage_mode,
                "count": len(rows),
                "rows": rows,
                "records": rows,
                "aggregate": {
                    "total_games_played": total_games,
                    "weighted_points_per_game": weighted_ppg,
                    "weighted_rebounds_per_game": weighted_rpg,
                    "weighted_assists_per_game": weighted_apg,
                },
                "effective_tier": tier,
                "ruleset_version": self._ruleset_version(season),
            }
            if applicable_domain or active_on_date:
                from ..phase2_guardrails import filter_policies_by_domain_and_date

                result["policies"] = filter_policies_by_domain_and_date(
                    self.rulesets, applicable_domain=applicable_domain, active_on_date=active_on_date,
                )
            return _sanitize_value_for_tier(result, tier)

        # mode == "game_logs"
        is_public_tier = not tier_allows_internal(tier) and tier == "public"
        opponent = str(arguments.get("opponent") or "").strip()
        date_from = str(arguments.get("date_from") or "").strip()
        date_to = str(arguments.get("date_to") or "").strip()
        min_points = arguments.get("min_points")
        min_rebounds = arguments.get("min_rebounds")
        min_assists = arguments.get("min_assists")
        sort_by = str(arguments.get("sort_by") or "game_date")

        games: List[Dict[str, Any]] = []
        for g in self.game_logs:
            if not stat_visible_to_tier(g, tier):
                continue
            if person_uid and str(g.get("person_uid") or "") != person_uid:
                continue
            if not person_uid and name and _normalize_text(name) not in _normalize_text(g.get("player_name")):
                continue
            if season and str(g.get("season") or "").strip() != season:
                continue
            if match_type and str(g.get("match_type") or "").strip() != match_type:
                continue
            if club and not self._club_matches(g.get("club"), club):
                continue

            if not is_public_tier:
                if opponent and _normalize_text(opponent) not in _normalize_text(g.get("opponent")):
                    continue
                gdate = str(g.get("game_date") or "")
                if date_from and gdate < date_from:
                    continue
                if date_to and gdate > date_to:
                    continue
                if min_points is not None and float(g.get("points") or 0) < float(min_points):
                    continue
                if min_rebounds is not None and float(g.get("rebounds") or 0) < float(min_rebounds):
                    continue
                if min_assists is not None and float(g.get("assists") or 0) < float(min_assists):
                    continue

            games.append(copy.deepcopy(g) if tier_allows_internal(tier) else project_public_stat_row(g))

        if sort_by in ("points", "rebounds", "assists"):
            games.sort(key=lambda r: float(r.get(sort_by) or 0.0), reverse=True)
        else:
            games.sort(key=lambda r: str(r.get("game_date") or ""), reverse=True)

        if is_public_tier:
            eff_limit = min(int(limit) if isinstance(limit, int) and limit > 0 else DEFAULT_PUBLIC_GAME_LOGS_CAP, DEFAULT_PUBLIC_GAME_LOGS_CAP)
            games = games[:eff_limit]
        elif isinstance(limit, int) and limit > 0:
            games = games[:limit]

        result = {
            "status": "FOUND" if games else "NOT_FOUND",
            "mode": "game_logs",
            "count": len(games),
            "games": games,
            "game_logs": games,
            "records": games,
            "public_capped": is_public_tier,
            "effective_tier": tier,
        }
        return _sanitize_value_for_tier(result, tier)

    def tool_query_official_events(self, args: Mapping, auth_context: AuthContext) -> dict:
        from ..evidence_search import classify_evidence_grade_and_badge

        cutoff = parse_as_of(args["as_of"]) if "as_of" in args else None
        result = self.official_events.query(args, auth_context.effective_tier, self.release_id, cutoff)
        for ev in result.get("events") or ():
            if isinstance(ev, dict):
                g, b, ep = classify_evidence_grade_and_badge(ev, domain="official_events")
                ev.setdefault("evidence_grade", g)
                ev.setdefault("source_badge", b)
                ev.setdefault("epistemic_status", ep)
                if ev.get("event_id"):
                    ev.setdefault("full_text_evidence_id", f"official_events:{ev['event_id']}")
        return _sanitize_value_for_tier(result, auth_context.effective_tier)

    def _get_or_build_dossier_tier_cache(
        self,
        effective_auth_tier: str,
        effective_recipient_tier: str,
    ) -> Dict[str, Any]:
        """Pre-index matches, game_logs, season_stats, standings, causal analytics & linked_content per tier epoch."""
        from ..content_envelope import link_envelopes_to_games, normalize_content_envelopes
        from ..game_analytics import build_causal_analytics_snapshot
        from .comparisons_and_slots import build_causal_standings_snapshot
        from ..game_stats import build_team_org_resolver, resolve_team_org_id
        from .dataset_optional_domains import _TrackedList

        mr_src = getattr(self, "match_results", ()) or ()
        gl_src = getattr(self, "game_logs", ()) or ()
        ss_src = getattr(self, "season_stats", ()) or ()
        ce_src = getattr(self, "content_envelopes", ()) or ()
        sp_src = getattr(self, "social_posts", ()) or ()
        na_src = getattr(self, "news_articles", ()) or ()
        st_src = getattr(self, "club_season_standings", ()) or ()
        cur_epoch = self._mutation_epoch() if hasattr(self, "_mutation_epoch") else 0
        cache_key = (
            effective_auth_tier, effective_recipient_tier, cur_epoch,
            id(mr_src), len(mr_src), id(gl_src), len(gl_src), id(ss_src), len(ss_src),
            id(st_src), len(st_src), id(ce_src), len(ce_src), id(sp_src), len(sp_src), id(na_src), len(na_src),
        )
        store = getattr(self, "_dossier_tier_cache_map", None)
        if isinstance(store, dict):
            for stale_k in [k for k in store if not isinstance(k, tuple) or len(k) < 3 or k[2] != cur_epoch]:
                del store[stale_k]
            if cache_key in store:
                return store[cache_key]

        team_lookup = build_team_org_resolver(self.organizations)
        org_display_by_id = {
            str(o.get("organization_id")).strip(): str(o.get("short_name") or o.get("canonical_name") or o.get("organization_id")).strip()
            for o in (self.organizations or ())
            if isinstance(o, Mapping) and str(o.get("organization_id") or "").strip()
        }
        all_matches = [dict(mr) for mr in mr_src if isinstance(mr, Mapping) and stat_visible_to_tier(mr, effective_auth_tier)]
        matches_by_gid: Dict[str, Dict[str, Any]] = {}
        org_final_matches: Dict[Tuple[str, str], List[Mapping[str, Any]]] = defaultdict(list)
        for m in all_matches:
            mg = str(m.get("game_id") or "").strip()
            if mg and mg not in matches_by_gid:
                matches_by_gid[mg] = m
            if str(m.get("status") or "").strip().upper() == "FINAL":
                m_sea = str(m.get("season") or "").strip()
                ho = resolve_team_org_id(m.get("home_org_id"), m.get("home_team"), m.get("home_team_name"), resolver=team_lookup) or str(m.get("home_org_id") or "").strip()
                ao = resolve_team_org_id(m.get("away_org_id"), m.get("away_team"), m.get("away_team_name"), resolver=team_lookup) or str(m.get("away_org_id") or "").strip()
                for side_o in ({ho, ao} - {""}):
                    org_final_matches[("", side_o)].append(m)
                    if m_sea:
                        org_final_matches[(m_sea, side_o)].append(m)

        visible_logs = [g for g in gl_src if stat_visible_to_tier(g, effective_auth_tier)]
        logs_by_gid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        logs_by_uid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for g in visible_logs:
            mg = str(g.get("game_id") or "").strip()
            if mg:
                logs_by_gid[mg].append(g)
            pu = str(g.get("person_uid") or g.get("player_uid") or "").strip()
            if pu:
                logs_by_uid[pu].append(g)

        visible_season_stats = [s for s in ss_src if isinstance(s, Mapping) and stat_visible_to_tier(s, effective_auth_tier)]
        authorized_standings: List[Mapping[str, Any]] = []
        standings_by_season: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
        unseasoned_standings: List[Mapping[str, Any]] = []
        restricted_by_season: Dict[str, set[str]] = defaultdict(set)
        for sr in st_src:
            if not isinstance(sr, Mapping):
                continue
            sr_sea = str(sr.get("season") or "").strip()
            sr_oid = str(sr.get("organization_id") or "").strip()
            if standings_visible_to_tier(sr, effective_auth_tier):
                authorized_standings.append(sr)
                standings_by_season[""].append(sr)
                if sr_sea:
                    standings_by_season[sr_sea].append(sr)
                else:
                    unseasoned_standings.append(sr)
            elif sr_oid:
                restricted_by_season[""].add(sr_oid)
                if sr_sea:
                    restricted_by_season[sr_sea].add(sr_oid)

        def _row_authorized(row: Any) -> bool:
            return (
                isinstance(row, Mapping)
                and record_visible_to_tier(row, effective_auth_tier)
                and (effective_recipient_tier != "public" or _is_public_record_allowed(row))
            )

        envelopes = normalize_content_envelopes(
            [r for r in ce_src if _row_authorized(r)],
            social_posts=[r for r in sp_src if _row_authorized(r)],
            news_articles=[r for r in na_src if _row_authorized(r)],
        )
        linked_by_gid, _ = link_envelopes_to_games(envelopes, all_matches, organizations=self.organizations)
        causal_snap = build_causal_analytics_snapshot(all_matches, visible_logs, team_lookup=team_lookup)
        standings_snap = build_causal_standings_snapshot(all_matches, team_lookup=team_lookup)

        _ec = getattr(self, "_epoch_cell", None)
        if isinstance(_ec, list) and _ec:
            all_matches = _TrackedList(all_matches, _epoch_cell=_ec)
            visible_logs = _TrackedList(visible_logs, _epoch_cell=_ec)
            visible_season_stats = _TrackedList(visible_season_stats, _epoch_cell=_ec)
        entry = {
            "all_matches": all_matches,
            "matches_by_gid": matches_by_gid,
            "org_final_matches": org_final_matches,
            "visible_logs": visible_logs,
            "logs_by_gid": logs_by_gid,
            "logs_by_uid": logs_by_uid,
            "visible_season_stats": visible_season_stats,
            "authorized_standings": authorized_standings,
            "standings_by_season": standings_by_season,
            "unseasoned_standings": unseasoned_standings,
            "restricted_by_season": restricted_by_season,
            "linked_by_gid": linked_by_gid,
            "team_lookup": team_lookup,
            "org_display_by_id": org_display_by_id,
            "causal_analytics_snapshot": causal_snap,
            "causal_standings_snapshot": standings_snap,
        }
        if not isinstance(store, dict):
            store = {}
            try:
                setattr(self, "_dossier_tier_cache_map", store)
            except Exception:
                return entry
        for dup_k in [k for k in store if isinstance(k, tuple) and len(k) >= 2 and k[0] == effective_auth_tier and k[1] == effective_recipient_tier]:
            del store[dup_k]
        store[cache_key] = entry
        return entry

    def tool_get_game_dossier(
        self,
        arguments: Mapping[str, Any],
        auth_context: AuthContext,
    ) -> Dict[str, Any]:
        """Return complete read-only dossier for a single game_id (ENG-268-M4 .. REQ-282)."""
        from .. import __version__
        from ..game_analytics import compute_causal_game_analytics
        from ..game_stats import normalize_quarter_scores, resolve_team_org_id

        auth_tier = auth_context.effective_tier
        effective_recipient_tier = _resolve_authorized_recipient_tier(auth_tier, arguments.get("recipient_tier"))
        effective_auth_tier = "public" if effective_recipient_tier == "public" else auth_tier

        gid = str(arguments.get("game_id") or "").strip()
        if not bool(arguments.get("bypass_materialized")) and effective_recipient_tier == "public" and getattr(self, "_cutoff", None) is None and not arguments.get("as_of") and gid:
            mat = getattr(self, "materialized_analytics", None)
            mat_gd = mat.get("game_dossier") if isinstance(mat, Mapping) else None
            if isinstance(mat_gd, Mapping) and gid in mat_gd and isinstance(mat_gd.get(gid), Mapping):
                from .causal_views import can_reuse_public_materialized_for_tier
                if can_reuse_public_materialized_for_tier(self, effective_auth_tier, domains=("match_results", "game_logs", "season_stats", "club_season_standings", "injury_availability_events")):
                    cached_gd = copy.deepcopy(mat_gd[gid])
                    from .multi_competition_and_pulse import get_game_fan_pulse_summary

                    cached_gd["fan_pulse_summary"] = get_game_fan_pulse_summary(self, gid, as_of=arguments.get("as_of"))
                    from .tactical_attribution_and_runs import enrich_game_dossier_with_tactical
                    enrich_game_dossier_with_tactical(self, cached_gd, as_of=arguments.get("as_of"))
                    return cached_gd
        tcache = self._get_or_build_dossier_tier_cache(effective_auth_tier, effective_recipient_tier)
        all_matches = tcache["all_matches"]
        target_match = tcache["matches_by_gid"].get(gid)
        if target_match is None:
            from .multi_competition_and_pulse import build_cbanet_game_dossier

            cbanet_fallback = build_cbanet_game_dossier(
                self, gid, effective_recipient_tier=effective_recipient_tier, as_of=arguments.get("as_of"),
            )
            if cbanet_fallback is not None:
                return cbanet_fallback
            return {
                "tool": "get_game_dossier",
                "version": __version__,
                "found": False,
                "recipient_tier": effective_recipient_tier,
                "game_id": gid,
                "match_header": None,
                "team_names": {"home": None, "away": None},
                "quarter_scores": None,
                "quarter_inflections": [],
                "team_totals": None,
                "top_players": {"home": [], "away": []},
                "boxscore": {"home": [], "away": []},
                "standings_context": {"home": None, "away": None},
                "atomic_fact_units": [],
                "news_value_score": 0,
                "news_value_signals": [],
                "angle_candidates": [],
                "linked_content": [],
                "fan_pulse_summary": [],
                "authoritative_claims_index": {},
            }

        visible_logs = tcache["visible_logs"]
        visible_season_stats = tcache["visible_season_stats"]
        authorized_standings = tcache["authorized_standings"]
        team_lookup = tcache["team_lookup"]

        m_season_pre = str(target_match.get("season") or "").strip()
        season_standings_rows = tcache["standings_by_season"].get(m_season_pre, ()) if m_season_pre else authorized_standings
        analytics_standings_rows = (
            ([sr for sr in authorized_standings if not str(sr.get("season") or "").strip() or str(sr.get("season") or "").strip() == m_season_pre] if tcache["unseasoned_standings"] else season_standings_rows)
            if m_season_pre else authorized_standings
        )
        analytics = compute_causal_game_analytics(
            target_match,
            all_matches,
            visible_logs,
            analytics_standings_rows,
            organizations=self.organizations,
            target_game_logs=tcache["logs_by_gid"].get(gid, ()),
            logs_by_uid=tcache["logs_by_uid"],
            team_lookup=team_lookup,
            causal_snapshot=tcache["causal_analytics_snapshot"],
        )
        norm_qs, qs_status = normalize_quarter_scores(
            target_match.get("quarter_scores"),
            home_score=target_match.get("home_score"),
            away_score=target_match.get("away_score"),
        )
        if norm_qs is None and target_match.get("quarter_scores_status"):
            qs_status = str(target_match.get("quarter_scores_status"))

        home_oid = resolve_team_org_id(
            target_match.get("home_org_id"), target_match.get("home_team"), target_match.get("home_team_name"),
            resolver=team_lookup,
        ) or str(target_match.get("home_org_id") or "").strip()
        away_oid = resolve_team_org_id(
            target_match.get("away_org_id"), target_match.get("away_team"), target_match.get("away_team_name"),
            resolver=team_lookup,
        ) or str(target_match.get("away_org_id") or "").strip()

        _disp_map = tcache["org_display_by_id"]
        def _org_display(oid: str, fallback: Any) -> str:
            return _disp_map.get(oid) or str(fallback or oid).strip()

        logged_counts = analytics["team_totals"]["roster_logged_counts"]
        total_logged = logged_counts["home"] + logged_counts["away"]
        completeness = "FULL" if total_logged >= 10 else ("PARTIAL" if total_logged > 0 else "MISSING")

        _raw_phase = str(target_match.get("phase") or "").strip()
        _raw_match_type = str(target_match.get("match_type") or "").strip()
        _phase_val = _raw_phase or _raw_match_type or None
        _stage_val = _raw_match_type or _phase_val
        _raw_round = target_match.get("round")
        _round_val = _raw_round if (_raw_round is not None and str(_raw_round).strip() != "") else target_match.get("round_label")

        match_header: Dict[str, Any] = {
            "game_id": gid,
            "season": target_match.get("season"),
            "phase": _phase_val,
            "stage": _stage_val,
            "round": _round_val,
            "match_date": target_match.get("game_date"),
            "status": target_match.get("status"),
            "home_org_id": home_oid,
            "home_team_name": _org_display(home_oid, target_match.get("home_team_name") or target_match.get("home_team")),
            "home_score": target_match.get("home_score"),
            "away_org_id": away_oid,
            "away_team_name": _org_display(away_oid, target_match.get("away_team_name") or target_match.get("away_team")),
            "away_score": target_match.get("away_score"),
            "venue": target_match.get("venue"),
            "roster_completeness": completeness,
        }
        if qs_status != "AVAILABLE":
            match_header["quarter_scores_status"] = qs_status

        from .comparisons_and_slots import (
            apply_consensus_guardrail,
            compute_opponent_strength_context,
            enrich_standing_context,
            fold_envelopes_by_origin_source_key,
            lookup_causal_standing_from_snapshot,
        )

        m_season = str(target_match.get("season") or "").strip()
        t_date = str(target_match.get("game_date") or "").strip()[:10]
        restricted_standing_orgs = tcache["restricted_by_season"].get(m_season or "", set())
        standings_ctx: Dict[str, Any] = {"home": None, "away": None}
        best_st_ord: Dict[str, Tuple[str, int]] = {}
        for idx_sr, sr in enumerate(season_standings_rows):
            sr_as_of = str(sr.get("as_of_date") or sr.get("observed_until") or sr.get("snapshot_date") or "").strip()[:10]
            if t_date and sr_as_of and sr_as_of > t_date:
                continue
            s_oid = str(sr.get("organization_id") or "").strip()
            ord_k = (sr_as_of, idx_sr)
            if s_oid == home_oid and ("home" not in best_st_ord or ord_k >= best_st_ord["home"]):
                best_st_ord["home"] = ord_k
                standings_ctx["home"] = enrich_standing_context(sr)
            elif s_oid == away_oid and ("away" not in best_st_ord or ord_k >= best_st_ord["away"]):
                best_st_ord["away"] = ord_k
                standings_ctx["away"] = enrich_standing_context(sr)
        _t_comp = str(target_match.get("competition") or target_match.get("competition_type") or "").strip()
        _t_ts = str(
            target_match.get("tipoff_at")
            or target_match.get("scheduled_at")
            or target_match.get("start_time")
            or target_match.get("game_date")
            or ""
        ).strip()
        for _side, _oid in (("home", home_oid), ("away", away_oid)):
            if standings_ctx[_side] is None and _oid and _oid not in restricted_standing_orgs:
                standings_ctx[_side] = lookup_causal_standing_from_snapshot(
                    tcache["causal_standings_snapshot"], org_id=_oid, season=m_season, target_game_date=t_date,
                    target_game_id=gid, target_competition=_t_comp,
                    target_phase=str(_phase_val or "").strip(), target_timestamp=_t_ts,
                )

        team_names_ctx = {
            "home": build_team_names_context(
                self, home_oid, season=m_season, standings_rows=authorized_standings,
                match_team_fallback=target_match.get("home_team_name") or target_match.get("home_team"),
                as_of_date=t_date or None,
            ) if home_oid else None,
            "away": build_team_names_context(
                self, away_oid, season=m_season, standings_rows=authorized_standings,
                match_team_fallback=target_match.get("away_team_name") or target_match.get("away_team"),
                as_of_date=t_date or None,
            ) if away_oid else None,
        }

        nv_score, nv_signals, q_inflections = compute_game_news_value_signals(
            self,
            target_match=target_match,
            match_header=match_header,
            quarter_scores=norm_qs,
            boxscore=analytics["boxscore"],
            standings_context=standings_ctx,
            team_names=team_names_ctx,
            all_matches=all_matches,
            visible_logs=visible_logs,
            visible_season_stats=visible_season_stats,
            tier=effective_auth_tier,
        )
        atomic_units = build_game_atomic_fact_units(
            match_header, norm_qs, analytics["team_totals"], analytics["boxscore"], team_names_ctx,
            news_value_signals=nv_signals,
        )

        linked_items = []
        for item in tcache["linked_by_gid"].get(gid, []):
            item_copy = apply_consensus_guardrail(item, tier=effective_auth_tier)
            if item_copy is None:
                continue
            acct = str(item_copy.get("account_type") or "").strip().lower()
            item_copy.setdefault(
                "epistemic_status",
                "SELF_STATEMENT" if acct in ("official_club", "official_league") else "ATTRIBUTED_STATEMENT",
            )
            linked_items.append(item_copy)
        linked_items = fold_envelopes_by_origin_source_key(linked_items)

        raw_dossier = {
            "tool": "get_game_dossier",
            "version": __version__,
            "found": True,
            "recipient_tier": effective_recipient_tier,
            "game_id": gid,
            "ruleset_version": self._ruleset_version(m_season),
            "active_rulesets": build_active_rulesets_summary(
                getattr(self, "rulesets", ()) or (), m_season, fallback_observed_until=getattr(self, "observed_until", None),
            ),
            "match_header": match_header,
            "team_names": team_names_ctx,
            "quarter_scores": norm_qs,
            "quarter_inflections": q_inflections,
            "team_totals": analytics["team_totals"],
            "top_players": analytics["top_players"],
            "boxscore": analytics["boxscore"],
            "standings_context": standings_ctx,
            "deterministic_comparisons": {
                "opponent_strength_context": compute_opponent_strength_context(
                    standings_ctx["home"], standings_ctx["away"]
                ),
            },
            "atomic_fact_units": atomic_units,
            "news_value_score": nv_score,
            "news_value_signals": nv_signals,
            "angle_candidates": analytics["angle_candidates"],
            "linked_content": linked_items,
            "authoritative_claims_index": analytics["authoritative_claims_index"],
        }
        from .four_factors_and_historical_context import enrich_game_with_stage61_context
        enrich_game_with_stage61_context(
            self, target_match, raw_dossier, target_date=t_date, season=m_season,
            home_name=match_header["home_team_name"], away_name=match_header["away_team_name"],
            visible_matches=all_matches, visible_logs=visible_logs, visible_season_stats=visible_season_stats, tier=effective_auth_tier,
        )
        from .multi_competition_and_pulse import get_game_fan_pulse_summary

        raw_dossier["fan_pulse_summary"] = get_game_fan_pulse_summary(self, gid, as_of=arguments.get("as_of"))
        from .tactical_attribution_and_runs import enrich_game_dossier_with_tactical
        enrich_game_dossier_with_tactical(self, raw_dossier, target_match=target_match, as_of=arguments.get("as_of"))
        filtered = filter_by_recipient_tier(raw_dossier, effective_recipient_tier)
        return _sanitize_value_for_tier(filtered, "public" if effective_recipient_tier == "public" else auth_tier)
