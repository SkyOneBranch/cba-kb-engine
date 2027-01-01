"""Thick query views embedded inside query_stats_and_games (REQ-290 E1 & E2).

Provides:
- mode="daily_slate": full-day FINAL + SCHEDULED slate with standings, news value signals, and AFUs.
- mode="team_leaders": active-roster-filtered multi-metric club leaderboard with dynamic min_games.
- mode="matches" schedule scope & summary helpers.

100% Python stdlib, zero external dependencies, strict INV-17 public-safe sanitization.
"""
from __future__ import annotations

import copy
from collections import defaultdict
from datetime import date as _date
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..known_time import parse_as_of

from ..evidence_search import extract_standing_fields, format_standing_brief
from ..game_analytics import compute_boxscore_and_top_players, compute_game_team_totals
from ..game_stats import (
    _stat_num,
    build_team_org_resolver,
    compute_match_key_players,
    normalize_quarter_scores,
    resolve_team_org_id,
)
from .news_signals_and_facts import (
    build_game_atomic_fact_units,
    build_team_names_context,
    compute_game_news_value_signals,
)
from ..mcp_auth import tier_allows_internal
from .causal_views import can_reuse_public_materialized_for_tier
from .tier_guardrails import (
    _sanitize_value_for_tier,
    project_public_stat_row,
    stat_visible_to_tier,
)

TEAM_LEADER_SORT_FIELDS: Dict[str, Tuple[str, str, str]] = {
    "minutes": ("minutes_per_game", "出场", "分钟"),
    "points": ("points_per_game", "得分", "分"),
    "rebounds": ("rebounds_per_game", "篮板", "篮板"),
    "assists": ("assists_per_game", "助攻", "助攻"),
    "steals": ("steals_per_game", "抢断", "抢断"),
    "blocks": ("blocks_per_game", "盖帽", "盖帽"),
    "tpm": ("tpm_per_game", "三分命中", "记三分"),
    "ts_pct": ("ts_pct", "真实命中率", ""),
    "efg_pct": ("efg_pct", "有效命中率", ""),
}

_NON_PLAYER_ROLES = frozenset({
    "HEAD_COACH", "COACH", "ASSISTANT_COACH", "STAFF", "EXECUTIVE", "REFEREE",
})

_UPCOMING_STATUSES = frozenset({
    "SCHEDULED", "UPCOMING", "PREGAME", "NOT_STARTED",
})

_STAT_KEY_MAP = (
    ("minutes", "minutes_played"),
    ("points", "points"),
    ("rebounds", "rebounds"),
    ("assists", "assists"),
    ("steals", "steals"),
    ("blocks", "blocks"),
    ("fgm", "field_goals_made"),
    ("fga", "field_goals_attempted"),
    ("tpm", "three_point_made"),
    ("tpa", "three_point_attempted"),
    ("ftm", "free_throws_made"),
    ("fta", "free_throws_attempted"),
)


def _is_dnp_log(gl: Mapping[str, Any], md: Mapping[str, Any]) -> bool:
    if gl.get("dnp") is True or md.get("dnp") is True or gl.get("did_not_play") is True or md.get("did_not_play") is True:
        return True
    if gl.get("played") is False or md.get("played") is False:
        return True
    st = str(gl.get("status") or md.get("status") or "").strip().upper()
    if st in ("DNP", "DID_NOT_PLAY", "INACTIVE", "NWT"):
        return True
    return False


def _default_target_season(dataset: Any, visible_matches: Sequence[Mapping[str, Any]]) -> str:
    cp = getattr(dataset, "operational_checkpoint", None) or {}
    s = str(cp.get("target_season") or "").strip()
    if s:
        return s
    seasons = sorted({str(m.get("season") or "").strip() for m in visible_matches if str(m.get("season") or "").strip()})
    if seasons:
        return seasons[-1]
    gl_seasons = sorted({
        str(g.get("season") or "").strip()
        for g in (getattr(dataset, "game_logs", ()) or ())
        if isinstance(g, Mapping) and str(g.get("season") or "").strip()
    })
    return gl_seasons[-1] if gl_seasons else ""


def _default_slate_date(
    dataset: Any,
    visible_matches: Sequence[Mapping[str, Any]],
    season: str,
) -> str:
    cp = getattr(dataset, "operational_checkpoint", None) or {}
    for k in ("observed_until", "data_as_of_date", "as_of_date"):
        v = str(cp.get(k) or "").strip()[:10]
        if len(v) == 10 and v[4] == "-" and v[7] == "-":
            return v
    dates = sorted({
        str(m.get("game_date") or "").strip()[:10]
        for m in visible_matches
        if (not season or str(m.get("season") or "").strip() == season)
        and len(str(m.get("game_date") or "").strip()[:10]) == 10
    })
    return dates[-1] if dates else ""


def _resolve_club_org_id(dataset: Any, club_q: str, team_lookup: Mapping[str, str]) -> str:
    cq = str(club_q or "").strip()
    if not cq:
        return ""
    if cq.upper().startswith("ORG-"):
        return cq.upper()
    hit = resolve_team_org_id(cq, resolver=team_lookup)
    if hit:
        return str(hit).strip().upper()
    for org in getattr(dataset, "organizations", ()) or ():
        if not isinstance(org, Mapping):
            continue
        oid = str(org.get("organization_id") or "").strip().upper()
        if not oid:
            continue
        if hasattr(dataset, "_club_matches") and dataset._club_matches(oid, cq):
            return oid
        for fld in ("canonical_name", "short_name", "official_name"):
            val = str(org.get(fld) or "").strip()
            if val and (cq == val or cq in val or val in cq):
                return oid
    return ""


_INACTIVE_ROSTER_STATUSES = frozenset({
    "CANCELLED", "CANCELED", "DELETED", "TERMINATED", "WAIVED", "RELEASED", "INACTIVE", "EXPIRED",
})
_CANCELLED_MATCH_STATUSES = frozenset({"CANCELLED", "CANCELED", "VOID", "FORFEITED_CANCELLED"})


def _validate_iso_date_arg(val: Any, field_name: str) -> str:
    """Validate optional ISO YYYY-MM-DD date string strictly (fail-closed)."""
    if val is None:
        return ""
    if not isinstance(val, str):
        raise ValueError(f"Invalid {field_name}: expected YYYY-MM-DD string, got {val!r}")
    s = val.strip()
    if not s:
        return ""
    if len(s) != 10:
        raise ValueError(f"Invalid {field_name}: expected YYYY-MM-DD, got {val!r}")
    try:
        _date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"Invalid {field_name}: {val!r}") from exc
    return s


def _resolve_strict_cutoff_tuple(
    dataset: Any,
    as_of: Any,
    as_of_game: Any,
    visible_matches: Sequence[Mapping[str, Any]],
) -> Optional[Tuple[str, str]]:
    """Validate as_of & as_of_game strictly and return the stricter (earlier) causal cutoff tuple."""
    as_of_ymd: Optional[str] = None
    if as_of is not None:
        if not isinstance(as_of, str) or not as_of.strip():
            raise ValueError(f"INVALID_AS_OF: {as_of!r}")
        from .causal_views import cutoff_inclusive_ymd
        as_of_ymd = cutoff_inclusive_ymd(parse_as_of(as_of))

    game_tuple: Optional[Tuple[str, str]] = None
    if as_of_game is not None:
        if not isinstance(as_of_game, str) or not as_of_game.strip():
            raise ValueError(f"INVALID_AS_OF_GAME: {as_of_game!r}")
        gid = as_of_game.strip()
        if hasattr(dataset, "_resolve_as_of_game"):
            game_tuple = dataset._resolve_as_of_game(gid)
        else:
            for mr in visible_matches:
                if str(mr.get("game_id") or "").strip() == gid:
                    game_tuple = (str(mr.get("game_date") or "").strip()[:10], gid)
                    break
            if game_tuple is None:
                raise ValueError(f"AS_OF_GAME_NOT_FOUND: {gid}")

    ds_cutoff = getattr(dataset, "_cutoff", None)
    from .causal_views import cutoff_inclusive_ymd as _c_ymd
    ds_ymd = _c_ymd(ds_cutoff) if ds_cutoff is not None else None
    ds_game = getattr(dataset, "_as_of_game_cutoff", None)

    cands: List[Tuple[str, str]] = []
    if as_of_ymd:
        cands.append((as_of_ymd, "\uffff"))
    if game_tuple:
        cands.append(game_tuple)
    if ds_ymd and len(ds_ymd) == 10:
        cands.append((ds_ymd, "\uffff"))
    if isinstance(ds_game, tuple) and len(ds_game) == 2:
        cands.append(ds_game)
    return min(cands) if cands else None


def _active_roster_player_uids(
    dataset: Any,
    org_id: str,
    season: str,
    visible_logs: Sequence[Mapping[str, Any]],
    team_lookup: Mapping[str, str],
    *,
    ref_date: Optional[str] = None,
) -> Set[str]:
    """Delegate to unified active-roster & role-validity resolver."""
    from .fact_unit_helpers import resolve_active_roster_player_uids

    return resolve_active_roster_player_uids(
        dataset,
        org_id,
        season,
        visible_logs=visible_logs,
        team_lookup=team_lookup,
        ref_date=ref_date,
    )

def compute_daily_slate(
    dataset: Any,
    *,
    active_on_date: Optional[str],
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    club: Optional[str],
    season: Optional[str],
    as_of: Optional[str] = None,
    as_of_game: Optional[str] = None,
    tier: str,
    standings_by_org_season: Optional[Mapping[Tuple[str, str], Mapping[str, Any]]] = None,
    bypass_materialized: bool = False,
) -> Dict[str, Any]:
    """Build daily_slate view for a date or inclusive [date_from, date_to] range."""
    if standings_by_org_season is None:
        from .tier_guardrails import standings_visible_to_tier
        standings_by_org_season = {
            (str(sr.get("organization_id") or "").strip().upper(), str(sr.get("season") or "").strip()): sr
            for sr in (getattr(dataset, "club_season_standings", ()) or ())
            if isinstance(sr, Mapping) and standings_visible_to_tier(sr, tier)
            and str(sr.get("organization_id") or "").strip() and str(sr.get("season") or "").strip()
        }
    visible_matches = (
        dataset._visible_match_results(tier)
        if hasattr(dataset, "_visible_match_results")
        else [
            mr for mr in (getattr(dataset, "match_results", ()) or ())
            if (type(mr) is dict or isinstance(mr, Mapping)) and stat_visible_to_tier(mr, tier)
        ]
    )
    cutoff_tuple = _resolve_strict_cutoff_tuple(dataset, as_of, as_of_game, visible_matches)
    is_historical = bool(bypass_materialized or cutoff_tuple is not None)

    if cutoff_tuple is not None:
        cutoff_ymd = cutoff_tuple[0]
        visible_matches = [
            mr for mr in visible_matches
            if (str(mr.get("game_date") or "").strip()[:10], str(mr.get("game_id") or "").strip()) <= cutoff_tuple
        ]
        # Causally filter standings_by_org_season as well (defense-in-depth for direct calls)
        standings_by_org_season = {
            k: sr for k, sr in standings_by_org_season.items()
            if all(
                not (sr.get(tk) and len(str(sr.get(tk)).strip()) >= 10 and str(sr.get(tk)).strip()[:10] > cutoff_ymd)
                for tk in ("known_time", "published_at", "captured_at", "as_of_date", "observed_until")
            )
        }

    season_q = str(season or "").strip()
    club_q = str(club or "").strip()
    d_from = _validate_iso_date_arg(date_from, "date_from")
    d_to = _validate_iso_date_arg(date_to, "date_to")
    if d_from and d_to and d_from > d_to:
        raise ValueError(f"Invalid date range for daily_slate: date_from={d_from!r} > date_to={d_to!r}")

    a_date = _validate_iso_date_arg(active_on_date, "active_on_date")
    is_range_mode = bool((d_from or d_to) and not a_date)
    if a_date:
        target_date = a_date
        eff_from = max(d_from, a_date) if d_from else a_date
        eff_to = min(d_to, a_date) if d_to else a_date
    elif is_range_mode:
        target_date = d_from if (d_from and d_from == d_to) else ""
        eff_from = d_from
        eff_to = d_to
    else:
        target_date = _default_slate_date(dataset, visible_matches, season_q)
        eff_from = target_date
        eff_to = target_date

    # Materialized fast path (single-day slate, unfiltered or explicit active season, strictly non-historical)
    mat = getattr(dataset, "materialized_analytics", None)
    mat_target_season = str(mat.get("target_season") or "").strip() if isinstance(mat, Mapping) else ""
    season_matches_mat = (not season_q) or (bool(mat_target_season) and season_q == mat_target_season)
    can_hit_mat = (
        not is_historical
        and not club_q
        and season_matches_mat
        and bool(target_date)
        and eff_from == target_date
        and eff_to == target_date
        and can_reuse_public_materialized_for_tier(
            dataset, tier, domains=("match_results", "game_logs", "season_stats", "club_season_standings", "injury_availability_events")
        )
    )
    if can_hit_mat and isinstance(mat, Mapping):
        slates = mat.get("daily_slate")
        if isinstance(slates, Mapping) and target_date in slates:
            raw_cached = slates[target_date]
            cached_games = raw_cached.get("games") if isinstance(raw_cached, Mapping) else None
            _req_k = ("schedule_time", "captured_at", "quarter_scores", "team_totals", "key_stat_diffs", "advanced_team_factors", "schedule_fatigue", "without_star_redistribution", "historical_context_signals")
            if (
                isinstance(cached_games, list)
                and all(isinstance(g, Mapping) and all(k in g for k in _req_k) for g in cached_games)
                and (not season_q or all(str(g.get("season") or "").strip() == season_q for g in cached_games))
            ):
                cached_slate = copy.deepcopy(raw_cached)
                if season_q:
                    cached_slate["season"] = season_q
                cached_slate["effective_tier"] = tier
                return cached_slate

    if cutoff_tuple is None and hasattr(dataset, "_visible_game_logs") and hasattr(dataset, "_visible_season_stats"):
        visible_logs = dataset._visible_game_logs(tier)
        visible_season_stats = dataset._visible_season_stats(tier)
    else:
        visible_logs = [
            g for g in (getattr(dataset, "game_logs", ()) or ())
            if isinstance(g, Mapping) and stat_visible_to_tier(g, tier)
            and (cutoff_tuple is None or (str(g.get("game_date") or "").strip()[:10], str(g.get("game_id") or "").strip()) <= cutoff_tuple)
        ]
        visible_season_stats = [
            s for s in (getattr(dataset, "season_stats", ()) or ())
            if isinstance(s, Mapping) and stat_visible_to_tier(s, tier)
            and (
                cutoff_tuple is None
                or all(
                    not (s.get(tk) and len(str(s.get(tk)).strip()) >= 10 and str(s.get(tk)).strip()[:10] > cutoff_tuple[0])
                    for tk in ("known_time", "published_at", "captured_at", "as_of_date")
                )
            )
        ]
    logs_by_gid: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for g in visible_logs:
        gid_k = str(g.get("game_id") or "").strip()
        if gid_k:
            logs_by_gid[gid_k].append(g)

    team_lookup = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    games_out: List[Dict[str, Any]] = []
    all_afus: List[Dict[str, Any]] = []

    for mr in visible_matches:
        gdate = str(mr.get("game_date") or "").strip()[:10]
        if eff_from and eff_to and eff_from > eff_to:
            continue
        if eff_from and gdate < eff_from:
            continue
        if eff_to and gdate > eff_to:
            continue
        m_sea = str(mr.get("season") or "").strip()
        if season_q and m_sea != season_q:
            continue
        h_oid = (resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=team_lookup) or str(mr.get("home_org_id") or "")).strip().upper()
        a_oid = (resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=team_lookup) or str(mr.get("away_org_id") or "")).strip().upper()
        if club_q:
            h_m = dataset._club_matches(h_oid or mr.get("home_team"), club_q) or dataset._club_matches(mr.get("home_team"), club_q)
            a_m = dataset._club_matches(a_oid or mr.get("away_team"), club_q) or dataset._club_matches(mr.get("away_team"), club_q)
            if not (h_m or a_m):
                continue

        gid = str(mr.get("game_id") or "").strip()
        status = str(mr.get("status") or "").strip().upper()
        if status in _CANCELLED_MATCH_STATUSES:
            continue
        st_rows_all = list(standings_by_org_season.values())
        team_names_ctx = {
            "home": build_team_names_context(
                dataset, h_oid, season=m_sea, standings_rows=st_rows_all,
                match_team_fallback=mr.get("home_team_name") or mr.get("home_team"),
                as_of_date=gdate or None,
            ) if h_oid else None,
            "away": build_team_names_context(
                dataset, a_oid, season=m_sea, standings_rows=st_rows_all,
                match_team_fallback=mr.get("away_team_name") or mr.get("away_team"),
                as_of_date=gdate or None,
            ) if a_oid else None,
        }
        st_h_raw = standings_by_org_season.get((h_oid, m_sea)) if h_oid else None
        st_a_raw = standings_by_org_season.get((a_oid, m_sea)) if a_oid else None
        st_h_f = extract_standing_fields(st_h_raw) if st_h_raw else None
        st_a_f = extract_standing_fields(st_a_raw) if st_a_raw else None
        st_h = list(st_h_f) if isinstance(st_h_f, tuple) else st_h_f
        st_a = list(st_a_f) if isinstance(st_a_f, tuple) else st_a_f
        if isinstance(st_h, dict):
            st_h["brief"] = format_standing_brief(st_h_raw)
        if isinstance(st_a, dict):
            st_a["brief"] = format_standing_brief(st_a_raw)
        standings_ctx = {"home": st_h, "away": st_a}

        from .postgame_recap_and_injury_quality import (
            build_key_stat_diffs_and_afus,
            build_slate_team_totals,
            enrich_quarter_scores_with_flow,
            resolve_canonical_season_team_display,
        )
        home_disp_name = resolve_canonical_season_team_display(
            dataset, h_oid, team_names_ctx.get("home"), season=m_sea,
            fallback_primary=mr.get("home_team"), fallback_alt=mr.get("home_team_name"),
        )
        away_disp_name = resolve_canonical_season_team_display(
            dataset, a_oid, team_names_ctx.get("away"), season=m_sea,
            fallback_primary=mr.get("away_team"), fallback_alt=mr.get("away_team_name"),
        )
        sched_time = str(mr.get("schedule_time") or "").strip() or None
        prov_m = mr.get("provenance") if isinstance(mr.get("provenance"), Mapping) else {}
        cap_at = str(mr.get("captured_at") or prov_m.get("captured_at") or "").strip() or None

        match_header = {
            "game_id": gid,
            "season": m_sea,
            "match_date": gdate,
            "game_date": gdate,
            "round": mr.get("round"),
            "match_type": mr.get("match_type"),
            "status": status,
            "home_org_id": h_oid,
            "away_org_id": a_oid,
            "home_team_name": home_disp_name or mr.get("home_team_name"),
            "away_team_name": away_disp_name or mr.get("away_team_name"),
            "home_score": mr.get("home_score"),
            "away_score": mr.get("away_score"),
        }

        norm_qs = None
        boxscore = None
        team_totals = None
        key_players = None
        slate_qs = None
        slate_tt = None
        key_stat_diffs: List[Dict[str, Any]] = []
        diff_afus: List[Dict[str, Any]] = []
        if status == "FINAL":
            norm_qs, _ = normalize_quarter_scores(
                mr.get("quarter_scores"),
                home_score=mr.get("home_score"),
                away_score=mr.get("away_score"),
            )
            g_logs = logs_by_gid.get(gid, ())
            boxscore, _ = compute_boxscore_and_top_players(
                mr, g_logs, organizations=dataset.organizations, team_lookup=team_lookup,
            )
            team_totals = compute_game_team_totals(
                mr, g_logs, organizations=dataset.organizations, team_lookup=team_lookup,
            )
            key_players = compute_match_key_players(
                mr, g_logs, organizations=dataset.organizations, resolver=team_lookup,
            )
            slate_qs = enrich_quarter_scores_with_flow(norm_qs)
            slate_tt = build_slate_team_totals(team_totals, boxscore)
            key_stat_diffs, diff_afus = build_key_stat_diffs_and_afus(
                h_oid=h_oid, a_oid=a_oid,
                h_name=home_disp_name or h_oid, a_name=away_disp_name or a_oid,
                team_totals=slate_tt, quarter_scores=slate_qs, game_id=gid,
            )

        nv_score, nv_signals, _ = compute_game_news_value_signals(
            dataset,
            target_match=mr,
            match_header=match_header,
            quarter_scores=norm_qs,
            boxscore=boxscore,
            standings_context=standings_ctx,
            team_names=team_names_ctx,
            all_matches=visible_matches,
            visible_logs=visible_logs,
            visible_season_stats=visible_season_stats,
            tier=tier,
        )
        game_afus = build_game_atomic_fact_units(
            match_header, norm_qs, team_totals, boxscore, team_names_ctx,
            news_value_signals=nv_signals,
        )
        game_afus.extend(diff_afus)

        game_row: Dict[str, Any] = {
            "game_id": gid,
            "season": m_sea,
            "game_date": gdate,
            "schedule_time": sched_time,
            "captured_at": cap_at,
            "round": mr.get("round"),
            "match_type": mr.get("match_type"),
            "status": status,
            "home_org_id": h_oid,
            "away_org_id": a_oid,
            "home_team": home_disp_name,
            "away_team": away_disp_name,
            "home_team_name": home_disp_name or mr.get("home_team_name"),
            "away_team_name": away_disp_name or mr.get("away_team_name"),
            "home_score": mr.get("home_score"),
            "away_score": mr.get("away_score"),
            "quarter_scores": slate_qs,
            "team_totals": slate_tt,
            "key_stat_diffs": key_stat_diffs,
            "team_names": team_names_ctx,
            "home_standing": st_h,
            "away_standing": st_a,
            "news_value_score": nv_score,
            "news_value_signals": nv_signals[:3],
            "key_players": key_players,
            "atomic_fact_units": game_afus,
            "evidence_grade": "A",
            "source_badge": "[A·CBA官方数据]",
            "epistemic_status": "CANONICAL_FACT",
        }
        from .four_factors_and_historical_context import enrich_game_with_stage61_context
        enrich_game_with_stage61_context(
            dataset, mr, game_row, target_date=gdate, season=m_sea,
            home_name=home_disp_name or h_oid, away_name=away_disp_name or a_oid,
            visible_matches=visible_matches, visible_logs=visible_logs, visible_season_stats=visible_season_stats, tier=tier,
        )
        game_row["news_value_signals"] = list(game_row.get("news_value_signals") or [])[:3]
        all_afus.extend(game_row["atomic_fact_units"])
        games_out.append(game_row)

    games_out.sort(key=lambda g: (-int(g.get("news_value_score") or 0), g["status"] != "FINAL", g["game_id"]))
    default_sea = season_q or (games_out[0]["season"] if games_out else _default_target_season(dataset, visible_matches))
    from .domain_freshness import filter_quarantined_games_for_slate

    q_games = filter_quarantined_games_for_slate(
        getattr(dataset, "quarantined_games", ()) or (),
        eff_from=eff_from,
        eff_to=eff_to,
        season_q=season_q,
        club_q=club_q,
        club_matcher=getattr(dataset, "_club_matches", None),
    )
    res = {
        "status": "FOUND" if games_out else "NOT_FOUND",
        "mode": "daily_slate",
        "date": target_date,
        "active_on_date": target_date,
        "date_from": eff_from or None,
        "date_to": eff_to or None,
        "season": default_sea,
        "count": len(games_out),
        "completed_count": sum(1 for g in games_out if g["status"] == "FINAL"),
        "upcoming_count": sum(1 for g in games_out if g["status"] in _UPCOMING_STATUSES),
        "games": games_out,
        "records": games_out,
        "quarantined_games_count": len(q_games),
        "quarantined_games": q_games,
        "atomic_fact_units": all_afus,
        "effective_tier": tier,
    }
    return _sanitize_value_for_tier(res, tier)


def _leader_sort_key(row: Mapping[str, Any], sort_by: str) -> Tuple[bool, float, bool, float, bool, float, str]:
    field = TEAM_LEADER_SORT_FIELDS[sort_by][0]
    val = row.get(field)
    val_missing = not isinstance(val, (int, float)) or isinstance(val, bool)
    primary = float(val) if not val_missing else 0.0
    pts_v = row.get("points_per_game")
    pts_missing = not isinstance(pts_v, (int, float)) or isinstance(pts_v, bool)
    pts = float(pts_v) if not pts_missing else 0.0
    mins_v = row.get("minutes_per_game")
    mins_missing = not isinstance(mins_v, (int, float)) or isinstance(mins_v, bool)
    mins = float(mins_v) if not mins_missing else 0.0
    return (val_missing, -primary, pts_missing, -pts, mins_missing, -mins, str(row.get("person_uid") or ""))



from .query_view_helpers import (  # noqa: E402
    _build_leader_afus, compute_team_leaders,
)
