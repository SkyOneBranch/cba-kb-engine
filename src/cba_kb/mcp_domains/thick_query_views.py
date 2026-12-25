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


def _build_leader_afus(leaders: Sequence[Dict[str, Any]], sort_by: str, team_name: str, season: str) -> List[Dict[str, Any]]:
    field, label_zh, unit_zh = TEAM_LEADER_SORT_FIELDS[sort_by]
    afus: List[Dict[str, Any]] = []
    for idx, row in enumerate(leaders):
        uid = str(row.get("person_uid") or "").strip()
        pname = str(row.get("player_name") or uid).strip()
        val = row.get(field)
        gp = row.get("games_played")
        row_afus: List[Dict[str, Any]] = []
        if uid and isinstance(val, (int, float)):
            if sort_by in ("ts_pct", "efg_pct"):
                pct = round(float(val) * 100.0, 1)
                phrase = f"{pname}本季{label_zh}{pct:.1f}%"
                variants = [phrase, f"{pname}{label_zh}{pct:.1f}%"]
                nums: List[Any] = [round(float(val), 3), pct]
            else:
                val_r = round(float(val), 1)
                phrase = f"{pname}本季场均{val_r:.1f}{unit_zh}"
                variants = [phrase, f"{pname}场均{label_zh}{val_r:.1f}{unit_zh}"]
                nums = [val_r]
            unit_obj = {
                "entity_id": uid,
                "entity_name": pname,
                "metric_family": f"team_leader_{sort_by}",
                "canonical_phrase_zh": phrase,
                "accepted_variants_zh": variants,
                "numbers": nums,
                "games_played": gp,
                "team_name": team_name,
                "season": season,
            }
            row_afus.append(unit_obj)
            if idx < 5:
                afus.append(unit_obj)
        row["atomic_fact_units"] = row_afus
    return afus


def compute_team_leaders(
    dataset: Any,
    *,
    club: str,
    season: Optional[str],
    sort_by: Optional[str],
    min_games: Optional[int],
    active_roster_only: bool,
    limit: Optional[int],
    as_of: Optional[str],
    as_of_game: Optional[str],
    tier: str,
    bypass_materialized: bool = False,
    _unbounded_materialization: bool = False,
) -> Dict[str, Any]:
    """Compute club leaderboard with active-roster filter, dynamic min_games & multi-metric sorting."""
    sort_key = str(sort_by or "minutes").strip().lower()
    if sort_key not in TEAM_LEADER_SORT_FIELDS:
        raise ValueError(f"Invalid sort_by for team_leaders: {sort_key!r}")
    if not isinstance(active_roster_only, bool):
        raise ValueError(f"Invalid active_roster_only for team_leaders: {active_roster_only!r}")

    team_lookup = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    org_id = _resolve_club_org_id(dataset, club, team_lookup)
    visible_matches = (
        dataset._visible_match_results(tier)
        if hasattr(dataset, "_visible_match_results")
        else [
            mr for mr in (getattr(dataset, "match_results", ()) or ())
            if (type(mr) is dict or isinstance(mr, Mapping)) and stat_visible_to_tier(mr, tier)
        ]
    )
    target_season = str(season or "").strip() or _default_target_season(dataset, visible_matches)
    cutoff_tuple = _resolve_strict_cutoff_tuple(dataset, as_of, as_of_game, visible_matches)

    if _unbounded_materialization:
        eff_limit: Optional[int] = None
    else:
        if limit is None:
            eff_limit = 10
        elif isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= 200:
            eff_limit = int(limit)
        else:
            raise ValueError(f"Invalid limit for team_leaders (must be 1..200): {limit!r}")
    is_historical = bool(bypass_materialized or cutoff_tuple is not None)

    # Materialized fast path (unfiltered, strictly non-historical, default active_roster_only & min_games)
    if (
        not is_historical
        and org_id
        and target_season
        and active_roster_only is True
        and min_games is None
        and can_reuse_public_materialized_for_tier(
            dataset, tier, domains=("match_results", "game_logs", "season_stats")
        )
    ):
        mat = getattr(dataset, "materialized_analytics", None)
        if isinstance(mat, Mapping):
            tl_map = mat.get("team_leaders")
            hit_key = f"{org_id}|{target_season}"
            if isinstance(tl_map, Mapping) and hit_key in tl_map:
                cached = copy.deepcopy(tl_map[hit_key])
                rows = list(cached.get("leaders") or [])
                rows.sort(key=lambda r: _leader_sort_key(r, sort_key))
                if eff_limit is not None:
                    rows = rows[:eff_limit]
                for idx, r in enumerate(rows, start=1):
                    r["rank"] = idx
                tname = str(cached.get("club_name") or org_id)
                afus = _build_leader_afus(rows, sort_key, tname, target_season)
                cached["sort_by"] = sort_key
                cached["count"] = len(rows)
                cached["leaders"] = rows
                cached["records"] = rows
                cached["atomic_fact_units"] = afus
                cached["status"] = "FOUND" if rows else "NOT_FOUND"
                cached["effective_tier"] = tier
                return cached

    if not org_id:
        return _sanitize_value_for_tier({
            "status": "NOT_FOUND",
            "mode": "team_leaders",
            "organization_id": None,
            "club": club,
            "season": target_season,
            "sort_by": sort_key,
            "active_roster_only": active_roster_only,
            "min_games": int(min_games) if min_games is not None else 1,
            "effective_min_games": int(min_games) if min_games is not None else 1,
            "team_completed_games": 0,
            "count": 0,
            "leaders": [],
            "records": [],
            "atomic_fact_units": [],
            "effective_tier": tier,
        }, tier)

    # Causal horizon cutoff already validated & resolved above

    def _within_cutoff(gdate: str, gid: str) -> bool:
        if cutoff_tuple is None:
            return True
        return (gdate[:10], gid) <= cutoff_tuple

    # Count team completed games in target_season
    team_completed_games = 0
    for mr in visible_matches:
        if target_season and str(mr.get("season") or "").strip() != target_season:
            continue
        if str(mr.get("status") or "").strip().upper() != "FINAL":
            continue
        gdate = str(mr.get("game_date") or "").strip()[:10]
        gid = str(mr.get("game_id") or "").strip()
        if not _within_cutoff(gdate, gid):
            continue
        h_o = (resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=team_lookup) or "").strip().upper()
        a_o = (resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=team_lookup) or "").strip().upper()
        if org_id in (h_o, a_o):
            team_completed_games += 1

    effective_min_games = int(min_games) if min_games is not None else (3 if team_completed_games >= 5 else 1)

    visible_logs = [
        g for g in (getattr(dataset, "game_logs", ()) or ())
        if isinstance(g, Mapping) and stat_visible_to_tier(g, tier)
        and _within_cutoff(str(g.get("game_date") or "").strip()[:10], str(g.get("game_id") or "").strip())
    ]

    active_uids: Optional[Set[str]] = None
    if active_roster_only:
        active_uids = _active_roster_player_uids(
            dataset,
            org_id,
            target_season,
            visible_logs,
            team_lookup,
            ref_date=cutoff_tuple[0] if cutoff_tuple is not None else None,
        )

    # Aggregate stats per player (Unknown != 0; exclude explicit DNP rows)
    agg: Dict[str, Dict[str, Any]] = {}
    p_by_uid = getattr(dataset, "by_person_uid", None) or getattr(dataset, "_person_by_uid", None) or {}
    for gl in visible_logs:
        gl_sea = str(gl.get("season") or "").strip()
        if active_roster_only:
            if target_season and gl_sea != target_season:
                continue
        else:
            if season and gl_sea != target_season:
                continue
        gl_oid = (resolve_team_org_id(
            gl.get("team_id"), gl.get("organization_id"), gl.get("club"), resolver=team_lookup
        ) or str(gl.get("team_id") or "")).strip().upper()
        if gl_oid != org_id:
            continue
        uid = str(gl.get("person_uid") or gl.get("player_uid") or "").strip()
        if not uid:
            continue
        if active_uids is not None and uid not in active_uids:
            continue
        gid = str(gl.get("game_id") or "").strip()
        metrics = gl.get("metrics") if isinstance(gl.get("metrics"), Mapping) else {}
        md = dict(metrics)
        rd = dict(gl)
        if _is_dnp_log(rd, md):
            continue

        rec = agg.get(uid)
        if rec is None:
            prec = p_by_uid.get(uid) if isinstance(p_by_uid, Mapping) else None
            pname = str(
                (prec.get("canonical_name") if isinstance(prec, Mapping) else None)
                or gl.get("player_name")
                or uid
            ).strip()
            rec = {
                "person_uid": uid,
                "player_name": pname,
                "gids": set(),
                "sums": {dst: 0.0 for dst, _ in _STAT_KEY_MAP},
                "counts": {dst: 0 for dst, _ in _STAT_KEY_MAP},
                "efg_fgm": 0.0,
                "efg_tpm": 0.0,
                "efg_fga": 0.0,
                "efg_n": 0,
                "ts_pts": 0.0,
                "ts_fga": 0.0,
                "ts_fta": 0.0,
                "ts_n": 0,
            }
            agg[uid] = rec
        if gid:
            if gid in rec["gids"]:
                continue
            rec["gids"].add(gid)
        else:
            rec["gids"].add(f"_anon_{len(rec['gids'])}")

        row_vals: Dict[str, Optional[float]] = {}
        for dst, key in _STAT_KEY_MAP:
            v = _stat_num(md, rd, key)
            row_vals[dst] = float(v) if v is not None else None
            if v is not None:
                rec["sums"][dst] += float(v)
                rec["counts"][dst] += 1
        # Joint-component accumulation for advanced ratios (Unknown != 0; Q2-05)
        if row_vals["fgm"] is not None and row_vals["tpm"] is not None and row_vals["fga"] is not None:
            rec["efg_fgm"] += row_vals["fgm"]
            rec["efg_tpm"] += row_vals["tpm"]
            rec["efg_fga"] += row_vals["fga"]
            rec["efg_n"] += 1
        if row_vals["points"] is not None and row_vals["fga"] is not None and row_vals["fta"] is not None:
            rec["ts_pts"] += row_vals["points"]
            rec["ts_fga"] += row_vals["fga"]
            rec["ts_fta"] += row_vals["fta"]
            rec["ts_n"] += 1

    leaders: List[Dict[str, Any]] = []
    for uid, rec in agg.items():
        gp = len(rec["gids"])
        if gp < effective_min_games:
            continue
        sums = rec["sums"]
        cnts = rec["counts"]

        def _pg(k: str) -> Optional[float]:
            return round(sums[k] / cnts[k], 1) if cnts[k] > 0 else None

        def _tot_int(k: str) -> Optional[int]:
            return int(round(sums[k])) if cnts[k] > 0 else None

        efg_pct = (
            round((rec["efg_fgm"] + 0.5 * rec["efg_tpm"]) / rec["efg_fga"], 3)
            if rec["efg_n"] > 0 and rec["efg_fga"] > 0
            else None
        )
        ts_den = 2.0 * (rec["ts_fga"] + 0.44 * rec["ts_fta"])
        ts_pct = (
            round(rec["ts_pts"] / ts_den, 3)
            if rec["ts_n"] > 0 and ts_den > 0
            else None
        )
        leaders.append({
            "rank": 0,
            "person_uid": uid,
            "player_name": rec["player_name"],
            "organization_id": org_id,
            "season": target_season,
            "games_played": gp,
            "minutes_per_game": _pg("minutes"),
            "points_per_game": _pg("points"),
            "rebounds_per_game": _pg("rebounds"),
            "assists_per_game": _pg("assists"),
            "steals_per_game": _pg("steals"),
            "blocks_per_game": _pg("blocks"),
            "tpm_per_game": _pg("tpm"),
            "efg_pct": efg_pct,
            "ts_pct": ts_pct,
            "totals": {
                "minutes": round(sums["minutes"], 1) if cnts["minutes"] > 0 else None,
                "points": _tot_int("points"),
                "rebounds": _tot_int("rebounds"),
                "assists": _tot_int("assists"),
                "steals": _tot_int("steals"),
                "blocks": _tot_int("blocks"),
                "fgm": _tot_int("fgm"),
                "fga": _tot_int("fga"),
                "tpm": _tot_int("tpm"),
                "tpa": _tot_int("tpa"),
                "ftm": _tot_int("ftm"),
                "fta": _tot_int("fta"),
            },
        })

    leaders.sort(key=lambda r: _leader_sort_key(r, sort_key))
    if eff_limit is not None:
        leaders = leaders[:eff_limit]
    for idx, r in enumerate(leaders, start=1):
        r["rank"] = idx

    tname_ctx = build_team_names_context(dataset, org_id, season=target_season, standings_rows=getattr(dataset, "club_season_standings", ()) or ())
    club_name = str(
        (tname_ctx.get("display_competition_name") if isinstance(tname_ctx, Mapping) else None)
        or (tname_ctx.get("canonical_name") if isinstance(tname_ctx, Mapping) else None)
        or org_id
    )
    afus = _build_leader_afus(leaders, sort_key, club_name, target_season)
    res = {
        "status": "FOUND" if leaders else "NOT_FOUND",
        "mode": "team_leaders",
        "organization_id": org_id,
        "club_name": club_name,
        "team_names": tname_ctx,
        "season": target_season,
        "sort_by": sort_key,
        "active_roster_only": active_roster_only,
        "min_games": effective_min_games,
        "effective_min_games": effective_min_games,
        "team_completed_games": team_completed_games,
        "count": len(leaders),
        "leaders": leaders,
        "records": leaders,
        "atomic_fact_units": afus,
        "effective_tier": tier,
    }
    return _sanitize_value_for_tier(res, tier)
