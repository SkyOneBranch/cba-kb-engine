"""ENG-298-E4: 20-team registration summary, situational splits/streaks/TS%, milestone & scouting watchlists."""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .four_factors_and_historical_context import _SEASON_TOTAL_KEYS


def _num(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _extract_season_stat_totals(row: Mapping[str, Any]) -> Dict[str, Optional[float]]:
    out: Dict[str, Optional[float]] = {}
    st = row.get("season_totals") if isinstance(row.get("season_totals"), Mapping) else {}
    for metric, keys in _SEASON_TOTAL_KEYS.items():
        val = None
        for k in keys:
            if k in st and st[k] is not None:
                val = _num(st[k])
                if val is not None:
                    break
            if k in row and row[k] is not None:
                val = _num(row[k])
                if val is not None:
                    break
        out[metric] = val
    return out

DEFAULT_MILESTONE_STEPS: Dict[str, Tuple[int, ...]] = {
    "points": (1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000, 9000, 10000, 11000, 12000, 13000),
    "rebounds": (500, 1000, 1500, 2000, 2500, 3000, 4000, 5000, 6000),
    "assists": (500, 1000, 1500, 2000, 2500, 3000),
    "three_point_made": (100, 200, 300, 400, 500, 600, 700, 800, 900, 1000, 1200, 1500),
    "steals": (200, 300, 400, 500, 600, 700, 800, 1000),
    "blocks": (100, 200, 300, 400, 500, 600, 800, 1000),
}
DEFAULT_MILESTONE_THRESHOLDS: Dict[str, int] = {
    "points": 50,
    "rebounds": 20,
    "assists": 15,
    "three_point_made": 10,
    "steals": 8,
    "blocks": 8,
}


def _s(v: Any) -> str:
    return str(v or "").strip()


def _resolve_org_id(dataset: Any, query: Optional[str]) -> Optional[str]:
    q = _s(query)
    if not q:
        return None
    q_up = q.upper()
    for o in getattr(dataset, "organizations", ()) or ():
        if not isinstance(o, Mapping):
            continue
        oid = _s(o.get("organization_id"))
        if oid.upper() == q_up:
            return oid
        names = [_s(o.get("canonical_name")), _s(o.get("short_name"))] + [_s(a) for a in (o.get("aliases") or ())]
        if any(n and (n == q or q in n) for n in names):
            return oid
    return None


def _compute_efficiency(logs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    games = len(logs)
    pts = sum(_num(r.get("points")) or 0.0 for r in logs)
    reb = sum(_num(r.get("rebounds")) or 0.0 for r in logs)
    ast = sum(_num(r.get("assists")) or 0.0 for r in logs)
    fgm_vals = [_num(r.get("field_goals_made") if r.get("field_goals_made") is not None else r.get("fgm")) for r in logs]
    fga_vals = [_num(r.get("field_goals_attempted") if r.get("field_goals_attempted") is not None else r.get("fga")) for r in logs]
    fg3m_vals = [_num(r.get("three_point_made") if r.get("three_point_made") is not None else r.get("fg3m")) for r in logs]
    fta_vals = [_num(r.get("free_throws_attempted") if r.get("free_throws_attempted") is not None else r.get("fta")) for r in logs]
    has_fga = games > 0 and all(v is not None for v in fga_vals) and sum(v or 0.0 for v in fga_vals) > 0
    has_fgm = games > 0 and all(v is not None for v in fgm_vals)
    has_fta = games > 0 and all(v is not None for v in fta_vals)
    fga_tot = sum(v or 0.0 for v in fga_vals) if has_fga else 0.0
    fgm_tot = sum(v or 0.0 for v in fgm_vals) if has_fgm else 0.0
    fg3m_tot = sum(v or 0.0 for v in fg3m_vals) if any(v is not None for v in fg3m_vals) else 0.0
    fta_tot = sum(v or 0.0 for v in fta_vals) if has_fta else 0.0
    efg_pct = round((fgm_tot + 0.5 * fg3m_tot) / fga_tot, 4) if (has_fga and has_fgm and fga_tot > 0) else None
    ts_den = 2.0 * (fga_tot + 0.44 * fta_tot)
    ts_pct = round(pts / ts_den, 4) if (has_fga and has_fta and ts_den > 0) else None
    q4_vals = [_num(r.get("q4_points")) for r in logs if r.get("q4_points") is not None]
    return {
        "games": games,
        "points_total": int(round(pts)),
        "points_per_game": round(pts / games, 2) if games else 0.0,
        "rebounds_total": int(round(reb)),
        "assists_total": int(round(ast)),
        "three_point_made_total": int(round(fg3m_tot)),
        "efg_pct": efg_pct,
        "ts_pct": ts_pct,
        "q4_points_total": int(round(sum(q4_vals))) if q4_vals else 0,
    }


def compute_registration_summary(
    dataset: Any,
    arguments: Mapping[str, Any],
    *,
    tier: str = "public",
) -> Dict[str, Any]:
    """Summarize registrations across all 20 clubs with multi-season deduplication."""
    seasons_arg = arguments.get("seasons")
    seasons_filter: Set[str] = set()
    if isinstance(seasons_arg, (list, tuple, set)):
        seasons_filter = {_s(x) for x in seasons_arg if _s(x)}
    elif _s(arguments.get("season")):
        seasons_filter = {_s(arguments.get("season"))}
    reg_types_arg = arguments.get("registration_types")
    reg_types_filter: Set[str] = set()
    if isinstance(reg_types_arg, (list, tuple, set)):
        reg_types_filter = {_s(x) for x in reg_types_arg if _s(x)}
    elif _s(arguments.get("registration_type")):
        reg_types_filter = {_s(arguments.get("registration_type"))}

    clubs = [
        o for o in (getattr(dataset, "organizations", ()) or ())
        if isinstance(o, Mapping) and _s(o.get("org_type") or "CLUB").upper() == "CLUB"
    ]
    club_names = {_s(o.get("organization_id")): _s(o.get("canonical_name")) for o in clubs}
    per_club_uids: Dict[str, Set[str]] = {oid: set() for oid in club_names}
    per_club_by_type: Dict[str, Dict[str, Set[str]]] = {oid: defaultdict(set) for oid in club_names}

    for row in getattr(dataset, "roster_ledger", ()) or ():
        if not isinstance(row, Mapping):
            continue
        oid = _s(row.get("organization_id"))
        if oid not in per_club_uids:
            continue
        sea = _s(row.get("season"))
        if seasons_filter and sea not in seasons_filter:
            continue
        rtype = _s(row.get("registration_type") or row.get("registration_method"))
        if reg_types_filter and rtype not in reg_types_filter:
            continue
        uid = _s(row.get("person_uid") or row.get("player_uid") or row.get("player_name"))
        if not uid:
            continue
        per_club_uids[oid].add(uid)
        if rtype:
            per_club_by_type[oid][rtype].add(uid)

    rankings: List[Dict[str, Any]] = []
    for oid, uids in per_club_uids.items():
        rankings.append({
            "organization_id": oid,
            "club_name": club_names.get(oid, oid),
            "unique_player_count": len(uids),
            "by_registration_type": {k: len(v) for k, v in sorted(per_club_by_type[oid].items())},
        })
    rankings.sort(key=lambda r: (-r["unique_player_count"], r["organization_id"]))
    for idx, r in enumerate(rankings, start=1):
        r["rank"] = idx

    target_oid = _resolve_org_id(dataset, arguments.get("club") or arguments.get("organization_id"))
    target_summary = next((r for r in rankings if r["organization_id"] == target_oid), None) if target_oid else None
    return {
        "status": "FOUND",
        "mode": "registration_summary",
        "seasons": sorted(seasons_filter),
        "registration_types": sorted(reg_types_filter),
        "club_count": len(rankings),
        "rankings": rankings,
        "target_club_summary": target_summary,
        "effective_tier": tier,
    }


def compute_situational_splits(
    dataset: Any,
    arguments: Mapping[str, Any],
    *,
    tier: str = "public",
) -> Dict[str, Any]:
    """Compute overall TS%/eFG% and situational splits (home/away/win/loss/vs_opponent/q4)."""
    uid = _s(arguments.get("person_uid"))
    season = _s(arguments.get("season"))
    opp_oid = _resolve_org_id(dataset, arguments.get("opponent") or arguments.get("opponent_org_id"))
    match_by_id = {
        _s(m.get("game_id")): m
        for m in (getattr(dataset, "match_results", ()) or ())
        if isinstance(m, Mapping) and _s(m.get("game_id"))
    }
    logs = [
        g for g in (getattr(dataset, "game_logs", ()) or ())
        if isinstance(g, Mapping)
        and (not uid or _s(g.get("person_uid")) == uid)
        and (not season or _s(g.get("season")) == season)
    ]
    home_logs, away_logs, win_logs, loss_logs, opp_logs = [], [], [], [], []
    for g in logs:
        m = match_by_id.get(_s(g.get("game_id")))
        g_oid = _s(g.get("organization_id") or g.get("team_id"))
        if m:
            h_oid = _s(m.get("home_org_id"))
            a_oid = _s(m.get("away_org_id"))
            is_home = bool(g_oid and g_oid == h_oid)
            if is_home:
                home_logs.append(g)
            elif g_oid and g_oid == a_oid:
                away_logs.append(g)
            h_sc, a_sc = _num(m.get("home_score")), _num(m.get("away_score"))
            if h_sc is not None and a_sc is not None:
                won = (h_sc > a_sc) if is_home else (a_sc > h_sc)
                (win_logs if won else loss_logs).append(g)
            other_oid = a_oid if is_home else h_oid
            if opp_oid and other_oid == opp_oid:
                opp_logs.append(g)
    overall = _compute_efficiency(logs)
    q4_total = sum(int(_num(g.get("q4_points")) or 0) for g in logs if g.get("q4_points") is not None)
    q4_games = sum(1 for g in logs if g.get("q4_points") is not None)
    return {
        "status": "FOUND" if logs else "NOT_FOUND",
        "mode": "situational_splits",
        "person_uid": uid,
        "season": season or None,
        "overall": overall,
        "splits": {
            "home": _compute_efficiency(home_logs),
            "away": _compute_efficiency(away_logs),
            "win": _compute_efficiency(win_logs),
            "loss": _compute_efficiency(loss_logs),
            "vs_opponent": _compute_efficiency(opp_logs),
            "q4": {"games": q4_games, "points_total": q4_total, "points_per_game": round(q4_total / q4_games, 2) if q4_games else 0.0},
        },
        "effective_tier": tier,
    }


def compute_player_and_team_streaks(
    dataset: Any,
    arguments: Mapping[str, Any],
    *,
    tier: str = "public",
) -> Dict[str, Any]:
    """Compute consecutive player stat streaks and team win/loss streaks."""
    uid = _s(arguments.get("person_uid"))
    season = _s(arguments.get("season"))
    club_oid = _resolve_org_id(dataset, arguments.get("club") or arguments.get("organization_id"))

    p_logs = sorted(
        [
            g for g in (getattr(dataset, "game_logs", ()) or ())
            if isinstance(g, Mapping)
            and (not uid or _s(g.get("person_uid")) == uid)
            and (not season or _s(g.get("season")) == season)
        ],
        key=lambda g: (_s(g.get("game_date")), _s(g.get("game_id"))),
    )

    def _trailing_streak(pred) -> int:
        cnt = 0
        for g in reversed(p_logs):
            if pred(g):
                cnt += 1
            else:
                break
        return cnt

    player_streaks = {
        "double_digit_points_streak": _trailing_streak(lambda g: (_num(g.get("points")) or 0) >= 10),
        "twenty_plus_points_streak": _trailing_streak(lambda g: (_num(g.get("points")) or 0) >= 20),
        "three_point_made_streak": _trailing_streak(lambda g: (_num(g.get("three_point_made") if g.get("three_point_made") is not None else g.get("fg3m")) or 0) >= 1),
    }

    t_matches = sorted(
        [
            m for m in (getattr(dataset, "match_results", ()) or ())
            if isinstance(m, Mapping)
            and _s(m.get("status")).upper() == "FINAL"
            and (not season or _s(m.get("season")) == season)
            and club_oid
            and club_oid in (_s(m.get("home_org_id")), _s(m.get("away_org_id")))
        ],
        key=lambda m: (_s(m.get("game_date")), _s(m.get("game_id"))),
    )
    win_streak = 0
    loss_streak = 0
    for m in reversed(t_matches):
        h_sc, a_sc = _num(m.get("home_score")), _num(m.get("away_score"))
        if h_sc is None or a_sc is None:
            break
        is_home = _s(m.get("home_org_id")) == club_oid
        won = (h_sc > a_sc) if is_home else (a_sc > h_sc)
        if won:
            if loss_streak > 0:
                break
            win_streak += 1
        else:
            if win_streak > 0:
                break
            loss_streak += 1

    return {
        "status": "FOUND",
        "mode": "streaks",
        "person_uid": uid or None,
        "organization_id": club_oid,
        "season": season or None,
        "player_streaks": player_streaks,
        "team_streaks": {"current_win_streak": win_streak, "current_loss_streak": loss_streak},
        "effective_tier": tier,
    }


def compute_milestone_watchlist(
    dataset: Any,
    arguments: Mapping[str, Any],
    *,
    tier: str = "public",
) -> Dict[str, Any]:
    """Scan upcoming games or target clubs for players approaching career milestones."""
    game_ids = {_s(x) for x in (arguments.get("game_ids") or ()) if _s(x)}
    target_orgs: Set[str] = set()
    for m in getattr(dataset, "match_results", ()) or ():
        if not isinstance(m, Mapping):
            continue
        if game_ids and _s(m.get("game_id")) in game_ids:
            for k in ("home_org_id", "away_org_id"):
                if _s(m.get(k)):
                    target_orgs.add(_s(m.get(k)))
    club_oid = _resolve_org_id(dataset, arguments.get("club") or arguments.get("organization_id"))
    if club_oid:
        target_orgs.add(club_oid)

    totals_by_uid: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    seasons_covered: Dict[str, Set[str]] = defaultdict(set)
    for ss in getattr(dataset, "season_stats", ()) or ():
        if not isinstance(ss, Mapping):
            continue
        uid = _s(ss.get("person_uid"))
        if not uid:
            continue
        seasons_covered[uid].add(_s(ss.get("season")))
        ext = _extract_season_stat_totals(ss)
        for mk, mv in ext.items():
            if mv is not None:
                totals_by_uid[uid][mk] += int(round(mv))
    for g in getattr(dataset, "game_logs", ()) or ():
        if not isinstance(g, Mapping):
            continue
        uid = _s(g.get("person_uid"))
        sea = _s(g.get("season"))
        if not uid or (sea and sea in seasons_covered[uid]):
            continue
        totals_by_uid[uid]["points"] += int(round(_num(g.get("points")) or 0))
        totals_by_uid[uid]["rebounds"] += int(round(_num(g.get("rebounds")) or 0))
        totals_by_uid[uid]["assists"] += int(round(_num(g.get("assists")) or 0))
        totals_by_uid[uid]["three_point_made"] += int(round(_num(g.get("three_point_made") if g.get("three_point_made") is not None else g.get("fg3m")) or 0))
        totals_by_uid[uid]["steals"] += int(round(_num(g.get("steals")) or 0))
        totals_by_uid[uid]["blocks"] += int(round(_num(g.get("blocks")) or 0))

    person_by_uid = {
        _s(p.get("person_uid")): p
        for p in (getattr(dataset, "persons", ()) or ())
        if isinstance(p, Mapping) and _s(p.get("person_uid"))
    }
    alerts: List[Dict[str, Any]] = []
    for uid, m_totals in totals_by_uid.items():
        p = person_by_uid.get(uid, {})
        p_org = _s(p.get("primary_organization_id"))
        if target_orgs and p_org and p_org not in target_orgs:
            continue
        for metric, steps in DEFAULT_MILESTONE_STEPS.items():
            cur = int(m_totals.get(metric) or 0)
            if cur <= 0:
                continue
            thresh = int(DEFAULT_MILESTONE_THRESHOLDS.get(metric, 20))
            for target in steps:
                gap = target - cur
                if 0 < gap <= thresh:
                    alerts.append({
                        "person_uid": uid,
                        "player_name": _s(p.get("canonical_name")) or uid,
                        "organization_id": p_org or None,
                        "metric": metric,
                        "current_total": cur,
                        "target_milestone": target,
                        "gap": gap,
                    })
                    break
    alerts.sort(key=lambda a: (a["gap"], a["person_uid"], a["metric"]))
    return {
        "status": "FOUND" if alerts else "NOT_FOUND",
        "mode": "milestone_watchlist",
        "game_ids": sorted(game_ids),
        "alerts": alerts,
        "count": len(alerts),
        "effective_tier": tier,
    }


def compute_scouting_watchlist_digest(
    dataset: Any,
    arguments: Mapping[str, Any],
    *,
    tier: str = "public",
) -> Dict[str, Any]:
    """Generate cross-competition weekly scouting digest with confirmed vs candidate separation."""
    uids = [_s(u) for u in (arguments.get("person_uids") or ()) if _s(u)]
    if not uids and _s(arguments.get("person_uid")):
        uids = [_s(arguments.get("person_uid"))]
    date_from = _s(arguments.get("date_from"))
    date_to = _s(arguments.get("date_to"))
    person_by_uid = {
        _s(p.get("person_uid")): p
        for p in (getattr(dataset, "persons", ()) or ())
        if isinstance(p, Mapping) and _s(p.get("person_uid"))
    }
    from .multi_competition_and_pulse import lookup_person_cross_trajectories, lookup_person_fiba_trajectories

    players_out: List[Dict[str, Any]] = []
    for uid in uids:
        p = person_by_uid.get(uid, {})
        cname = _s(p.get("canonical_name")) or uid
        logs = [
            g for g in (getattr(dataset, "game_logs", ()) or ())
            if isinstance(g, Mapping)
            and _s(g.get("person_uid")) == uid
            and (not date_from or _s(g.get("game_date")) >= date_from)
            and (not date_to or _s(g.get("game_date")) <= date_to)
        ]
        ev_gids = sorted({_s(g.get("game_id")) for g in logs if _s(g.get("game_id"))})
        cross_tr = lookup_person_cross_trajectories(dataset, person_uid=uid, name=cname)
        fiba_tr = lookup_person_fiba_trajectories(dataset, person_uid=uid, name=cname)
        confirmed = [t for t in (cross_tr + fiba_tr) if _s(t.get("link_status")).upper() != "CANDIDATE"]
        candidate = [t for t in (cross_tr + fiba_tr) if _s(t.get("link_status")).upper() == "CANDIDATE"]
        players_out.append({
            "person_uid": uid,
            "canonical_name": cname,
            "games_in_window": len(logs),
            "evidence_game_ids": ev_gids,
            "window_summary": _compute_efficiency(logs),
            "confirmed_trajectories": confirmed,
            "candidate_trajectories": candidate,
        })
    return {
        "status": "FOUND" if players_out else "NOT_FOUND",
        "mode": "scouting_watchlist_digest",
        "date_from": date_from or None,
        "date_to": date_to or None,
        "all_age_parity": True,
        "players": players_out,
        "effective_tier": tier,
    }
