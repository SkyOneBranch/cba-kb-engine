"""ENG-298-E4: 20-team registration summary, situational splits/streaks/TS%, milestone & scouting watchlists."""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..game_stats import build_team_org_resolver, resolve_team_org_id
from .four_factors_and_historical_context import _SEASON_TOTAL_KEYS
from .tier_guardrails import _sanitize_value_for_tier, record_visible_to_tier, stat_visible_to_tier

__all__ = [
    "DEFAULT_MILESTONE_STEPS", "DEFAULT_MILESTONE_THRESHOLDS", "compute_milestone_watchlist",
    "compute_player_and_team_streaks", "compute_player_trajectory", "compute_registration_summary",
    "compute_scouting_watchlist_digest", "compute_situational_splits",
]

DEFAULT_MILESTONE_STEPS: Dict[str, Tuple[int, ...]] = {
    "points": (1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000, 9000, 10000, 11000, 12000, 13000),
    "rebounds": (500, 1000, 1500, 2000, 2500, 3000, 4000, 5000, 6000),
    "assists": (500, 1000, 1500, 2000, 2500, 3000),
    "three_point_made": (100, 200, 300, 400, 500, 600, 700, 800, 900, 1000, 1200, 1500),
    "steals": (200, 300, 400, 500, 600, 700, 800, 1000),
    "blocks": (100, 200, 300, 400, 500, 600, 800, 1000),
    "games_played": (100, 200, 300, 400, 500, 600, 700, 800),
}
DEFAULT_MILESTONE_THRESHOLDS: Dict[str, int] = {
    "points": 15, "rebounds": 10, "assists": 10, "three_point_made": 5, "steals": 3, "blocks": 3, "games_played": 2,
}
_CONFIRMED_LINK_TOKENS = frozenset({"CONFIRMED", "LINK_APPROVED_HUMAN", "AUTO_HIGH_CONFIDENCE", "EXACT_UID_MATCH", "VERIFIED", "APPROVED"})


def _s(v: Any) -> str:
    return str(v or "").strip()


def _log_uid(row: Mapping[str, Any]) -> str:
    return _s(row.get("person_uid") or row.get("player_uid"))


def _log_org_id(row: Mapping[str, Any], org_res: Mapping[str, str]) -> str:
    return _s(row.get("organization_id")) or resolve_team_org_id(None, row.get("team_id"), row.get("team_name"), resolver=org_res) or _s(row.get("team_id"))


def _num(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pick_num(row: Mapping[str, Any], *keys: str) -> Optional[float]:
    for src in (row, row.get("metrics"), row.get("stats")):
        if isinstance(src, Mapping):
            for k in keys:
                if k in src and src[k] is not None and (v := _num(src[k])) is not None:
                    return v
    return None


def _extract_season_stat_totals(row: Mapping[str, Any]) -> Dict[str, Optional[float]]:
    out: Dict[str, Optional[float]] = {}
    st = row.get("season_totals") if isinstance(row.get("season_totals"), Mapping) else {}
    ms = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
    for metric, keys in _SEASON_TOTAL_KEYS.items():
        val = _pick_num(st, *keys)
        if val is None:
            val = _pick_num(row, *keys)
        if val is None and metric == "games_played":
            val = _pick_num(ms, "games_played", "games")
        out[metric] = val
    return out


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


def _resolve_person_uid(dataset: Any, arguments: Mapping[str, Any]) -> str:
    uid = _s(arguments.get("person_uid"))
    if uid:
        return uid
    nm = _s(arguments.get("name") or arguments.get("player_name"))
    if not nm:
        return ""
    for p in getattr(dataset, "persons", ()) or ():
        if not isinstance(p, Mapping):
            continue
        if _s(p.get("canonical_name")) == nm or nm in {_s(a) for a in (p.get("aliases") or ())}:
            return _s(p.get("person_uid"))
    return ""


def _is_confirmed_trajectory(tr: Mapping[str, Any]) -> bool:
    conf = _s(tr.get("link_confidence")).upper()
    st = _s(tr.get("link_status")).upper()
    if conf:
        return conf in _CONFIRMED_LINK_TOKENS
    if st:
        return st in _CONFIRMED_LINK_TOKENS
    return False


def _compute_efficiency(logs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    games = len(logs)
    pts_vals = [_pick_num(r, "points", "pts") for r in logs]
    reb_vals = [_pick_num(r, "rebounds", "reb") for r in logs]
    ast_vals = [_pick_num(r, "assists", "ast") for r in logs]
    fgm_vals = [_pick_num(r, "field_goals_made", "fgm") for r in logs]
    fga_vals = [_pick_num(r, "field_goals_attempted", "fga") for r in logs]
    fg3m_vals = [_pick_num(r, "three_point_made", "fg3m", "tpm") for r in logs]
    fta_vals = [_pick_num(r, "free_throws_attempted", "fta") for r in logs]
    pts = sum(v or 0.0 for v in pts_vals)
    reb = sum(v or 0.0 for v in reb_vals)
    ast = sum(v or 0.0 for v in ast_vals)
    has_pts = games > 0 and all(v is not None for v in pts_vals)
    has_fga = games > 0 and all(v is not None for v in fga_vals) and sum(v or 0.0 for v in fga_vals) > 0
    has_fgm = games > 0 and all(v is not None for v in fgm_vals)
    has_fg3m = games > 0 and all(v is not None for v in fg3m_vals)
    has_fta = games > 0 and all(v is not None for v in fta_vals)
    fga_tot = sum(v or 0.0 for v in fga_vals) if has_fga else 0.0
    fgm_tot = sum(v or 0.0 for v in fgm_vals) if has_fgm else 0.0
    fg3m_tot = sum(v or 0.0 for v in fg3m_vals) if has_fg3m else 0.0
    fg3m_known = sum(v for v in fg3m_vals if v is not None)
    fta_tot = sum(v or 0.0 for v in fta_vals) if has_fta else 0.0
    efg_pct = round((fgm_tot + 0.5 * fg3m_tot) / fga_tot, 4) if (has_fga and has_fgm and has_fg3m and fga_tot > 0) else None
    ts_den = 2.0 * (fga_tot + 0.44 * fta_tot)
    ts_pct = round(pts / ts_den, 4) if (has_pts and has_fga and has_fta and ts_den > 0) else None
    min_vals = [_parse_minutes(r) for r in logs]
    known_mins = [v for v in min_vals if v is not None]
    min_tot = round(sum(known_mins), 2) if known_mins else None
    min_pg = round(sum(known_mins) / len(known_mins), 2) if known_mins else None
    q4_vals = [v for r in logs if (v := _pick_num(r, "q4_points")) is not None]
    return {
        "games": games, "points_total": int(round(pts)), "points_per_game": round(pts / games, 2) if games else 0.0,
        "minutes_total": min_tot, "minutes_per_game": min_pg,
        "rebounds_total": int(round(reb)), "assists_total": int(round(ast)),
        "three_point_made_total": int(round(fg3m_known)), "efg_pct": efg_pct, "ts_pct": ts_pct,
        "q4_points_total": int(round(sum(q4_vals))) if q4_vals else 0,
    }


def _parse_minutes(row: Mapping[str, Any]) -> Optional[float]:
    srcs = [s for s in (row, row.get("metrics"), row.get("stats")) if isinstance(s, Mapping)]
    for src in srcs:
        for k in ("minutes", "minutes_played", "playing_time_minutes", "mins", "min"):
            raw = src.get(k)
            if raw is None or isinstance(raw, bool):
                continue
            if isinstance(raw, (int, float)):
                return float(raw)
            s = str(raw).strip()
            if ":" in s:
                parts = s.split(":")
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    return round(int(parts[0]) + int(parts[1]) / 60.0, 2)
            if s and (v := _num(s)) is not None:
                return v
    sec = _pick_num(row, "seconds_played")
    return round(sec / 60.0, 2) if sec is not None else None


def _aggregate_team_game_logs(logs: Sequence[Mapping[str, Any]], club_oid: str) -> List[Dict[str, Any]]:
    """Collapse per-player boxscores for one club into one synthetic team row per distinct game_id."""
    by_gid: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for idx, g in enumerate(logs):
        gid = _s(g.get("game_id")) or f"__row_{idx}"
        by_gid[gid].append(g)

    team_rows: List[Dict[str, Any]] = []
    sum_specs = (
        ("points", ("points", "pts")),
        ("rebounds", ("rebounds", "reb")),
        ("assists", ("assists", "ast")),
        ("field_goals_made", ("field_goals_made", "fgm")),
        ("field_goals_attempted", ("field_goals_attempted", "fga")),
        ("three_point_made", ("three_point_made", "fg3m", "tpm")),
        ("free_throws_attempted", ("free_throws_attempted", "fta")),
    )
    for gid in sorted(by_gid):
        grp = by_gid[gid]
        first = grp[0]
        t_row: Dict[str, Any] = {
            "game_id": gid,
            "game_date": _s(first.get("game_date")),
            "season": _s(first.get("season")),
            "organization_id": club_oid or _s(first.get("organization_id") or first.get("team_id")),
        }
        for out_k, aliases in sum_specs:
            vals = [_pick_num(r, *aliases) for r in grp]
            t_row[out_k] = sum(vals) if all(v is not None for v in vals) else None
        q4s = [v for r in grp if (v := _pick_num(r, "q4_points")) is not None]
        if q4s:
            t_row["q4_points"] = sum(q4s)
        team_rows.append(t_row)
    return team_rows


def _matches_reg_filter(rmethod: str, rtype: str, filters: Set[str]) -> Tuple[bool, str]:
    """Match registration_method (preferred) or registration_type against requested filter tokens."""
    primary = rmethod or rtype
    if not filters:
        return True, primary
    candidates = [rmethod] if rmethod else ([rtype] if rtype else [])
    for cand in candidates:
        for f in filters:
            if cand == f or f in cand or (len(cand) >= 2 and cand in f):
                return True, cand
    return False, primary


def compute_registration_summary(dataset: Any, arguments: Mapping[str, Any], *, tier: str = "public") -> Dict[str, Any]:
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
    per_club_players: Dict[str, Dict[str, Dict[str, Any]]] = {oid: {} for oid in club_names}

    for row in getattr(dataset, "roster_ledger", ()) or ():
        if not isinstance(row, Mapping) or not record_visible_to_tier(row, tier):
            continue
        oid = _s(row.get("organization_id"))
        if oid not in per_club_uids:
            continue
        sea = _s(row.get("season"))
        if seasons_filter and sea not in seasons_filter:
            continue
        rmethod = _s(row.get("registration_method"))
        rtype = _s(row.get("registration_type"))
        matched, eff_cat = _matches_reg_filter(rmethod, rtype, reg_types_filter)
        if not matched:
            continue
        uid = _s(row.get("person_uid") or row.get("player_uid") or row.get("player_name"))
        if not uid:
            continue
        per_club_uids[oid].add(uid)
        if eff_cat:
            per_club_by_type[oid][eff_cat].add(uid)
        pinfo = per_club_players[oid].setdefault(uid, {"person_uid": uid, "player_name": _s(row.get("player_name") or row.get("canonical_name")) or uid, "seasons": [], "registration_methods": []})
        if sea and sea not in pinfo["seasons"]:
            pinfo["seasons"].append(sea)
        if eff_cat and eff_cat not in pinfo["registration_methods"]:
            pinfo["registration_methods"].append(eff_cat)

    rankings: List[Dict[str, Any]] = []
    for oid, uids in per_club_uids.items():
        rankings.append({"organization_id": oid, "club_name": club_names.get(oid, oid), "unique_player_count": len(uids), "by_registration_type": {k: len(v) for k, v in sorted(per_club_by_type[oid].items())}, "players": sorted(per_club_players[oid].values(), key=lambda x: x["person_uid"])})
    rankings.sort(key=lambda r: (-r["unique_player_count"], r["organization_id"]))
    for idx, r in enumerate(rankings, start=1):
        r["rank"] = idx

    target_oid = _resolve_org_id(dataset, arguments.get("club") or arguments.get("organization_id"))
    target_summary = next((r for r in rankings if r["organization_id"] == target_oid), None) if target_oid else None
    return _sanitize_value_for_tier({
        "status": "FOUND", "mode": "registration_summary", "seasons": sorted(seasons_filter),
        "registration_types": sorted(reg_types_filter), "club_count": len(rankings),
        "rankings": rankings, "target_club_summary": target_summary, "effective_tier": tier,
    }, tier)


def compute_situational_splits(dataset: Any, arguments: Mapping[str, Any], *, tier: str = "public") -> Dict[str, Any]:
    """Compute overall TS%/eFG% and situational splits (home/away/win/loss/vs_opponent/q4)."""
    uid = _resolve_person_uid(dataset, arguments)
    club_oid = _resolve_org_id(dataset, arguments.get("club") or arguments.get("organization_id"))
    season = _s(arguments.get("season"))
    game_ids_f = {_s(x) for x in (arguments.get("game_ids") or ()) if _s(x)}
    opp_oid = _resolve_org_id(dataset, arguments.get("opponent") or arguments.get("opponent_org_id"))
    match_by_id = {
        _s(m.get("game_id")): m
        for m in (getattr(dataset, "match_results", ()) or ())
        if isinstance(m, Mapping) and record_visible_to_tier(m, tier) and _s(m.get("game_id"))
    }
    org_res = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    raw_logs = [
        g for g in (getattr(dataset, "game_logs", ()) or ())
        if isinstance(g, Mapping)
        and stat_visible_to_tier(g, tier)
        and (not uid or _log_uid(g) == uid)
        and (not club_oid or _log_org_id(g, org_res) == club_oid)
        and (not season or _s(g.get("season")) == season)
        and (not game_ids_f or _s(g.get("game_id")) in game_ids_f)
    ]
    logs: Sequence[Mapping[str, Any]] = _aggregate_team_game_logs(raw_logs, club_oid) if (club_oid and not uid) else raw_logs

    home_logs, away_logs, win_logs, loss_logs, opp_logs = [], [], [], [], []
    for g in logs:
        m = match_by_id.get(_s(g.get("game_id")))
        g_oid = _log_org_id(g, org_res)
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
    q4_vals = [v for g in logs if (v := _pick_num(g, "q4_points")) is not None]
    q4_total, q4_games = int(round(sum(q4_vals))), len(q4_vals)
    return _sanitize_value_for_tier({
        "status": "FOUND" if logs else "NOT_FOUND", "mode": "situational_splits",
        "person_uid": uid or None, "organization_id": club_oid, "season": season or None, "overall": overall,
        "splits": {
            "home": _compute_efficiency(home_logs), "away": _compute_efficiency(away_logs),
            "win": _compute_efficiency(win_logs), "loss": _compute_efficiency(loss_logs),
            "vs_opponent": _compute_efficiency(opp_logs),
            "q4": {"games": q4_games, "points_total": q4_total, "points_per_game": round(q4_total / q4_games, 2) if q4_games else 0.0},
        }, "effective_tier": tier,
    }, tier)


def compute_player_and_team_streaks(dataset: Any, arguments: Mapping[str, Any], *, tier: str = "public") -> Dict[str, Any]:
    """Compute consecutive player stat streaks and team win/loss streaks."""
    uid = _resolve_person_uid(dataset, arguments)
    season = _s(arguments.get("season"))
    club_oid = _resolve_org_id(dataset, arguments.get("club") or arguments.get("organization_id"))

    org_res = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    p_logs = sorted(
        [
            g for g in (getattr(dataset, "game_logs", ()) or ())
            if isinstance(g, Mapping)
            and stat_visible_to_tier(g, tier)
            and (not uid or _log_uid(g) == uid)
            and (not club_oid or _log_org_id(g, org_res) == club_oid)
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
        "double_digit_points_streak": _trailing_streak(lambda g: (_pick_num(g, "points", "pts") or 0) >= 10),
        "twenty_plus_points_streak": _trailing_streak(lambda g: (_pick_num(g, "points", "pts") or 0) >= 20),
        "three_point_made_streak": _trailing_streak(lambda g: (_pick_num(g, "three_point_made", "fg3m", "tpm") or 0) >= 1),
    }

    t_matches = sorted(
        [
            m for m in (getattr(dataset, "match_results", ()) or ())
            if isinstance(m, Mapping)
            and record_visible_to_tier(m, tier)
            and _s(m.get("status")).upper() == "FINAL"
            and (not season or _s(m.get("season")) == season)
            and club_oid
            and club_oid in (_s(m.get("home_org_id")), _s(m.get("away_org_id")))
        ],
        key=lambda m: (_s(m.get("game_date")), _s(m.get("game_id"))),
    )
    win_streak, loss_streak = 0, 0
    for m in reversed(t_matches):
        h_sc, a_sc = _num(m.get("home_score")), _num(m.get("away_score"))
        if h_sc is None or a_sc is None:
            break
        won = (h_sc > a_sc) if (_s(m.get("home_org_id")) == club_oid) else (a_sc > h_sc)
        if won:
            if loss_streak > 0:
                break
            win_streak += 1
        else:
            if win_streak > 0:
                break
            loss_streak += 1

    return _sanitize_value_for_tier({
        "status": "FOUND", "mode": "streaks", "person_uid": uid or None, "organization_id": club_oid,
        "season": season or None, "player_streaks": player_streaks,
        "team_streaks": {"current_win_streak": win_streak, "current_loss_streak": loss_streak}, "effective_tier": tier,
    }, tier)


def compute_milestone_watchlist(dataset: Any, arguments: Mapping[str, Any], *, tier: str = "public") -> Dict[str, Any]:
    """Scan scheduled games/date or target clubs for players approaching career/leaderboard milestones."""
    game_ids = {_s(x) for x in (arguments.get("game_ids") or ()) if _s(x)}
    date_f = _s(arguments.get("active_on_date") or arguments.get("date") or arguments.get("game_date") or arguments.get("as_of"))[:10]
    club_oid = _resolve_org_id(dataset, arguments.get("club") or arguments.get("organization_id"))

    visible_matches = [
        m for m in (getattr(dataset, "match_results", ()) or ())
        if isinstance(m, Mapping) and record_visible_to_tier(m, tier)
    ]
    scheduled_orgs: Optional[Set[str]] = None
    matched_gids: Set[str] = set()
    if game_ids:
        scheduled_orgs = set()
        for m in visible_matches:
            if _s(m.get("game_id")) in game_ids:
                matched_gids.add(_s(m.get("game_id")))
                for k in ("home_org_id", "away_org_id"):
                    if _s(m.get(k)):
                        scheduled_orgs.add(_s(m.get(k)))
    elif date_f:
        scheduled_orgs = set()
        for m in visible_matches:
            if _s(m.get("game_date"))[:10] == date_f:
                matched_gids.add(_s(m.get("game_id")))
                for k in ("home_org_id", "away_org_id"):
                    if _s(m.get(k)):
                        scheduled_orgs.add(_s(m.get(k)))

    if scheduled_orgs is not None and not scheduled_orgs:
        return _sanitize_value_for_tier({"status": "NOT_FOUND", "mode": "milestone_watchlist", "active_on_date": date_f or None, "game_ids": sorted(game_ids), "alerts": [], "count": 0, "effective_tier": tier}, tier)

    target_orgs: Set[str] = set()
    if scheduled_orgs is not None:
        target_orgs = (scheduled_orgs & {club_oid}) if club_oid else set(scheduled_orgs)
        if not target_orgs:
            return _sanitize_value_for_tier({
                "status": "NOT_FOUND", "mode": "milestone_watchlist",
                "active_on_date": date_f or None, "game_ids": sorted(game_ids),
                "alerts": [], "count": 0, "effective_tier": tier,
            }, tier)
    elif club_oid:
        target_orgs = {club_oid}

    totals_by_uid: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    seasons_covered: Dict[str, Set[str]] = defaultdict(set)
    for ss in getattr(dataset, "season_stats", ()) or ():
        if not isinstance(ss, Mapping) or not stat_visible_to_tier(ss, tier):
            continue
        uid = _log_uid(ss)
        if not uid:
            continue
        seasons_covered[uid].add(_s(ss.get("season")))
        for mk, mv in _extract_season_stat_totals(ss).items():
            if mv is not None:
                totals_by_uid[uid][mk] += int(round(mv))
    for g in getattr(dataset, "game_logs", ()) or ():
        if not isinstance(g, Mapping) or not stat_visible_to_tier(g, tier):
            continue
        uid = _log_uid(g)
        sea = _s(g.get("season"))
        if not uid or (sea and sea in seasons_covered[uid]):
            continue
        totals_by_uid[uid]["games_played"] += 1
        totals_by_uid[uid]["points"] += int(round(_pick_num(g, "points", "pts") or 0))
        totals_by_uid[uid]["rebounds"] += int(round(_pick_num(g, "rebounds", "reb") or 0))
        totals_by_uid[uid]["assists"] += int(round(_pick_num(g, "assists", "ast") or 0))
        totals_by_uid[uid]["three_point_made"] += int(round(_pick_num(g, "three_point_made", "fg3m", "tpm") or 0))
        totals_by_uid[uid]["steals"] += int(round(_pick_num(g, "steals", "stl") or 0))
        totals_by_uid[uid]["blocks"] += int(round(_pick_num(g, "blocks", "blk") or 0))

    person_by_uid = {
        _s(p.get("person_uid")): p
        for p in (getattr(dataset, "persons", ()) or ())
        if isinstance(p, Mapping) and _s(p.get("person_uid"))
    }
    alerts: List[Dict[str, Any]] = []
    seen_alerts: Set[Tuple[str, str, str, Any]] = set()
    for uid, m_totals in totals_by_uid.items():
        p = person_by_uid.get(uid, {})
        p_org = _s(p.get("primary_organization_id"))
        if target_orgs and (not p_org or p_org not in target_orgs):
            continue
        for metric, steps in DEFAULT_MILESTONE_STEPS.items():
            cur = int(m_totals.get(metric) or 0)
            if cur <= 0:
                continue
            thresh = int(DEFAULT_MILESTONE_THRESHOLDS.get(metric, 10))
            for target in steps:
                gap = target - cur
                if 0 < gap <= thresh:
                    akey = (uid, metric, "ROUND_NUMBER", target)
                    if akey not in seen_alerts:
                        seen_alerts.add(akey)
                        alerts.append({
                            "person_uid": uid, "player_name": _s(p.get("canonical_name")) or uid,
                            "organization_id": p_org or None, "alert_type": "ROUND_NUMBER",
                            "metric": metric, "current_total": cur, "target_milestone": target, "gap": gap,
                        })
                    break

    # Also scan League Top-30 & Franchise leaderboards via existing chase calculators
    try:
        from .alltime_rank_and_calibration import compute_alltime_league_leaderboard_chase, compute_franchise_leaderboard_chase_v2
        alltime_ch = compute_alltime_league_leaderboard_chase(dataset, cutoff_date=date_f or None, tier=tier)
        for c in alltime_ch:
            uid = _s(c.get("person_uid"))
            p_org = _s((person_by_uid.get(uid) or {}).get("primary_organization_id"))
            if target_orgs and (not p_org or p_org not in target_orgs):
                continue
            metric = _s(c.get("metric"))
            gap = c.get("gap_to_next")
            trank = c.get("target_rank")
            thresh = int(DEFAULT_MILESTONE_THRESHOLDS.get(metric, 10))
            if isinstance(gap, int) and 0 < gap <= thresh and isinstance(trank, int) and trank <= 30:
                akey = (uid, metric, "LEAGUE_TOP30_CHASE", c.get("target_total"))
                if akey not in seen_alerts:
                    seen_alerts.add(akey)
                    alerts.append({
                        "person_uid": uid, "player_name": _s(c.get("player_name")) or uid,
                        "organization_id": p_org or None, "alert_type": "LEAGUE_TOP30_CHASE",
                        "metric": metric, "current_total": c.get("current_total"),
                        "target_milestone": c.get("target_total"), "target_rank": trank,
                        "target_player_name": c.get("target_player_name"), "gap": gap,
                    })
        for oid_scan in sorted(target_orgs):
            for c in compute_franchise_leaderboard_chase_v2(dataset, oid_scan, cutoff_date=date_f or None, tier=tier):
                uid = _s(c.get("person_uid"))
                metric = _s(c.get("metric"))
                gap = c.get("gap_to_next")
                thresh = int(DEFAULT_MILESTONE_THRESHOLDS.get(metric, 10))
                if isinstance(gap, int) and 0 < gap <= thresh:
                    akey = (uid, metric, "FRANCHISE_CHASE", c.get("target_total"))
                    if akey not in seen_alerts:
                        seen_alerts.add(akey)
                        alerts.append({
                            "person_uid": uid, "player_name": _s(c.get("player_name")) or uid,
                            "organization_id": oid_scan, "alert_type": "FRANCHISE_CHASE",
                            "metric": metric, "current_total": c.get("current_total"),
                            "target_milestone": c.get("target_total"), "target_rank": c.get("target_rank"),
                            "target_player_name": c.get("target_player_name"), "gap": gap,
                        })
    except Exception:
        pass

    alerts.sort(key=lambda a: (a["gap"], a["person_uid"], a["metric"], a.get("alert_type", "")))
    return _sanitize_value_for_tier({
        "status": "FOUND" if alerts else "NOT_FOUND",
        "mode": "milestone_watchlist",
        "active_on_date": date_f or None,
        "game_ids": sorted(matched_gids or game_ids),
        "alerts": alerts,
        "count": len(alerts),
        "effective_tier": tier,
    }, tier)


def compute_player_trajectory(
    dataset: Any,
    arguments: Mapping[str, Any],
    *,
    tier: str = "public",
) -> Dict[str, Any]:
    """Unified player trajectory across CBA, Round 4 non-CBA, and FIBA (15-tool lock compliant)."""
    uid = _resolve_person_uid(dataset, arguments)
    cname = _s(arguments.get("name") or arguments.get("player_name"))
    if uid and not cname:
        for p in getattr(dataset, "persons", ()) or ():
            if isinstance(p, Mapping) and _s(p.get("person_uid")) == uid:
                cname = _s(p.get("canonical_name"))
                break
    from .multi_competition_and_pulse import lookup_person_cross_trajectories, lookup_person_fiba_trajectories

    cross_tr = lookup_person_cross_trajectories(dataset, person_uid=uid or None, name=cname or None, as_of=arguments.get("as_of"))
    fiba_tr = lookup_person_fiba_trajectories(dataset, person_uid=uid or None, name=cname or None, as_of=arguments.get("as_of"))
    all_tr = list(cross_tr) + list(fiba_tr)
    confirmed = [t for t in all_tr if _is_confirmed_trajectory(t)]
    candidate = [t for t in all_tr if not _is_confirmed_trajectory(t)]
    return _sanitize_value_for_tier({
        "status": "FOUND" if all_tr else "NOT_FOUND", "mode": _s(arguments.get("mode") or "player_trajectory"),
        "person_uid": uid or None, "canonical_name": cname or uid or None, "all_age_parity": True,
        "confirmed_trajectories": confirmed, "candidate_trajectories": candidate,
        "fiba_national_trajectories": list(fiba_tr), "cross_competition_trajectories": list(cross_tr), "effective_tier": tier,
    }, tier)


def _norm_pos(raw: Any) -> str:
    s = _s(raw).upper()
    if not s:
        return ""
    if any(t in s for t in ("PG", "SG", "GUARD", "后卫")) or s == "G":
        return "G"
    if any(t in s for t in ("SF", "PF", "FORWARD", "前锋")) or s == "F":
        return "F"
    if any(t in s for t in ("CENTER", "中锋")) or s == "C":
        return "C"
    return s


def _pct_rank(vals: Sequence[float], target: Optional[float]) -> Optional[float]:
    if target is None or len(vals) < 2:
        return None
    return round(100.0 * sum(1 for v in vals if v <= target) / len(vals), 1)


def compute_scouting_watchlist_digest(
    dataset: Any, arguments: Mapping[str, Any], *, tier: str = "public",
) -> Dict[str, Any]:
    """Generate cross-competition weekly scouting digest with confirmed vs candidate separation."""
    uids = [_s(u) for u in (arguments.get("person_uids") or ()) if _s(u)]
    if not uids and _s(arguments.get("person_uid")):
        uids = [_s(arguments.get("person_uid"))]
    date_from, date_to = _s(arguments.get("date_from")), _s(arguments.get("date_to"))
    club_oid = _resolve_org_id(dataset, arguments.get("club") or arguments.get("organization_id"))
    org_res = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    person_by_uid = {
        _s(p.get("person_uid")): p
        for p in (getattr(dataset, "persons", ()) or ()) if isinstance(p, Mapping) and _s(p.get("person_uid"))
    }
    from .multi_competition_and_pulse import (
        get_fiba_archive_context, lookup_person_cross_trajectories, lookup_person_fiba_trajectories,
    )
    fiba_ctx = get_fiba_archive_context(dataset)
    fiba_match_meta = {
        _s(m.get("game_id")): (_s(m.get("game_date")), _s(m.get("competition_code") or m.get("competition") or "FIBA"))
        for m in (fiba_ctx.get("matches") or ()) if isinstance(m, Mapping) and _s(m.get("game_id"))
    }
    vis_cba = [
        g for g in (getattr(dataset, "game_logs", ()) or ())
        if isinstance(g, Mapping) and stat_visible_to_tier(g, tier) and (not club_oid or _log_org_id(g, org_res) == club_oid)
    ]
    vis_fiba: List[Dict[str, Any]] = []
    for fb in (fiba_ctx.get("player_boxscores") or ()):
        if not isinstance(fb, Mapping) or not record_visible_to_tier(fb, tier):
            continue
        gd, mcomp = fiba_match_meta.get(_s(fb.get("game_id")), ("", "FIBA"))
        row = dict(fb)
        if gd and not _s(row.get("game_date")):
            row["game_date"] = gd
        if not _s(row.get("competition_code") or row.get("competition")):
            row["competition_code"] = mcomp or "FIBA"
        vis_fiba.append(row)

    def _in_win(gd: str) -> bool:
        if date_from and (not gd or gd < date_from):
            return False
        if date_to and (not gd or gd > date_to):
            return False
        return True

    def _peer_percentiles(uid: str, cname: str, pos: str, comp: str, win_eff: Mapping[str, Any]) -> Dict[str, Any]:
        empty = {"points_per_game": None, "minutes_per_game": None, "efg_pct": None, "ts_pct": None}
        if not pos:
            return {"status": "UNKNOWN", "competition": comp or None, "position": None, "peer_count": 0, "reason": "POSITION_UNKNOWN", "percentiles": empty}
        pool = vis_cba if comp == "CBA" else [r for r in vis_fiba if _s(r.get("competition_code") or r.get("competition") or "FIBA") == comp]
        for restrict_win in (True, False):
            by_peer: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
            for r in pool:
                if restrict_win and (date_from or date_to) and not _in_win(_s(r.get("game_date"))):
                    continue
                pk = _log_uid(r) or _s(r.get("player_name"))
                if not pk:
                    continue
                rpos = _norm_pos(r.get("position") or (person_by_uid.get(_log_uid(r)) or {}).get("position"))
                if rpos == pos:
                    by_peer[pk].append(r)
            if len(by_peer) >= 2:
                effs = [_compute_efficiency(rows) for rows in by_peer.values()]
                return {
                    "status": "FOUND", "competition": comp, "position": pos, "peer_count": len(by_peer),
                    "percentiles": {
                        "points_per_game": _pct_rank([e["points_per_game"] for e in effs if e["games"] > 0], win_eff["points_per_game"] if win_eff["games"] > 0 else None),
                        "minutes_per_game": _pct_rank([e["minutes_per_game"] for e in effs if e["minutes_per_game"] is not None], win_eff["minutes_per_game"]),
                        "efg_pct": _pct_rank([e["efg_pct"] for e in effs if e["efg_pct"] is not None], win_eff["efg_pct"]),
                        "ts_pct": _pct_rank([e["ts_pct"] for e in effs if e["ts_pct"] is not None], win_eff["ts_pct"]),
                    },
                }
        return {"status": "UNKNOWN", "competition": comp or None, "position": pos, "peer_count": len(by_peer), "reason": "INSUFFICIENT_SAME_COMPETITION_POSITION_PEERS", "percentiles": empty}

    players_out: List[Dict[str, Any]] = []
    for uid in uids:
        p = person_by_uid.get(uid, {})
        cname = _s(p.get("canonical_name")) or uid
        all_cba = [g for g in vis_cba if _log_uid(g) == uid]
        all_fiba = [fb for fb in vis_fiba if (_log_uid(fb) == uid) or (cname and _s(fb.get("player_name")) == cname)]
        cba_win = [g for g in all_cba if _in_win(_s(g.get("game_date")))]
        fiba_win = [fb for fb in all_fiba if _in_win(_s(fb.get("game_date")))]
        all_window_logs = list(cba_win) + list(fiba_win)
        all_vis = list(all_cba) + list(all_fiba)
        if date_from:
            base_logs = [g for g in all_vis if _s(g.get("game_date")) and _s(g.get("game_date")) < date_from]
        else:
            base_logs = all_vis
        win_eff = _compute_efficiency(all_window_logs)
        base_eff = _compute_efficiency(base_logs) if base_logs else None
        ev_gids = sorted({_s(g.get("game_id")) for g in all_window_logs if _s(g.get("game_id"))})
        cross_tr = lookup_person_cross_trajectories(dataset, person_uid=uid, name=cname)
        fiba_tr = lookup_person_fiba_trajectories(dataset, person_uid=uid, name=cname)
        all_tr = list(cross_tr) + list(fiba_tr)
        confirmed = [t for t in all_tr if _is_confirmed_trajectory(t)]
        candidate = [t for t in all_tr if not _is_confirmed_trajectory(t)]
        pos = _norm_pos(p.get("position")) or next((_norm_pos(r.get("position")) for r in all_window_logs + all_vis + all_tr if _norm_pos(r.get("position"))), "")
        comp = (_s(fiba_win[0].get("competition_code") or fiba_win[0].get("competition")) if fiba_win else ("CBA" if cba_win else (_s(all_fiba[0].get("competition_code")) if all_fiba else "CBA")))
        eff_delta = {
            "ppg_delta": round(win_eff["points_per_game"] - base_eff["points_per_game"], 2) if (base_eff and base_eff["games"] > 0 and win_eff["games"] > 0) else None,
            "minutes_delta": round(win_eff["minutes_per_game"] - base_eff["minutes_per_game"], 2) if (base_eff and win_eff["minutes_per_game"] is not None and base_eff["minutes_per_game"] is not None) else None,
            "efg_delta": round(win_eff["efg_pct"] - base_eff["efg_pct"], 4) if (base_eff and win_eff["efg_pct"] is not None and base_eff["efg_pct"] is not None) else None,
            "ts_delta": round(win_eff["ts_pct"] - base_eff["ts_pct"], 4) if (base_eff and win_eff["ts_pct"] is not None and base_eff["ts_pct"] is not None) else None,
        }
        players_out.append({
            "person_uid": uid, "canonical_name": cname, "position": pos or None, "primary_competition": comp,
            "games_in_window": len(all_window_logs), "cba_games_in_window": len(cba_win), "fiba_games_in_window": len(fiba_win),
            "evidence_game_ids": ev_gids, "window_summary": win_eff, "efficiency_delta": eff_delta,
            "window_games": [{"game_id": _s(g.get("game_id")), "game_date": _s(g.get("game_date"))[:10], "points": _pick_num(g, "points", "pts"), "rebounds": _pick_num(g, "rebounds", "reb"), "assists": _pick_num(g, "assists", "ast")} for g in all_window_logs[:10]],
            "position_percentiles": _peer_percentiles(uid, cname, pos, comp, win_eff),
            "confirmed_trajectories": confirmed, "candidate_trajectories": candidate,
        })
    return _sanitize_value_for_tier({
        "status": "FOUND" if players_out else "NOT_FOUND", "mode": "scouting_watchlist_digest",
        "date_from": date_from or None, "date_to": date_to or None,
        "all_age_parity": True, "players": players_out, "effective_tier": tier,
    }, tier)
