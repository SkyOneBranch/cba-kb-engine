"""Deterministic causal game analytics & angle_candidates[] generator (REQ-268 M2).

100% Python stdlib, zero external LLM calls, zero future data leakage.
Strict invariants:
- Unknown != 0: if either team has < 5 logged non-DNP players, team_totals is marked
  INSUFFICIENT_LOGS and never fabricates 0 sums.
- Causal horizon (as_of_game): streaks, recent-5 form, and season-high milestones are
  computed strictly over FINAL games with (game_date, game_id) <= target game.
- Every emitted angle_candidate carries non-empty claims[] whose (entity_id, metric, value)
  match authoritative_claims_index 1:1.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .game_stats import (
    _milestone_tags,
    _stat_num,
    build_team_org_resolver,
    resolve_team_org_id,
)


def _num_val(val: Optional[float]) -> Optional[int | float]:
    if val is None:
        return None
    return int(val) if float(val).is_integer() else round(float(val), 1)


def _partition_match_logs(
    match_row: Mapping[str, Any],
    game_logs: Sequence[Mapping[str, Any]],
    *,
    team_lookup: Mapping[str, str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    gid = str(match_row.get("game_id") or "").strip()
    home_oid = resolve_team_org_id(
        match_row.get("home_org_id"),
        match_row.get("home_team"),
        match_row.get("home_team_name"),
        resolver=team_lookup,
    ) or str(match_row.get("home_org_id") or match_row.get("home_team") or "").strip()
    away_oid = resolve_team_org_id(
        match_row.get("away_org_id"),
        match_row.get("away_team"),
        match_row.get("away_team_name"),
        resolver=team_lookup,
    ) or str(match_row.get("away_org_id") or match_row.get("away_team") or "").strip()
    h_name = str(match_row.get("home_team") or match_row.get("home_team_name") or "").strip()
    a_name = str(match_row.get("away_team") or match_row.get("away_team_name") or "").strip()

    home_rows: List[Dict[str, Any]] = []
    away_rows: List[Dict[str, Any]] = []
    for row in game_logs or ():
        if type(row) is not dict and not isinstance(row, Mapping):
            continue
        if str(row.get("game_id") or "").strip() != gid:
            continue
        if row.get("did_not_play") is True or str(row.get("dnp_reason") or "").strip():
            continue
        uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
        if not uid:
            continue
        tid = str(row.get("team_id") or "").strip()
        cname = str(row.get("club") or "").strip()
        tname = str(row.get("team_name") or "").strip()
        row_oid = resolve_team_org_id(tid, cname, tname, resolver=team_lookup)
        ha = str(row.get("home_away") or "").strip().upper()
        if (home_oid and (row_oid == home_oid or tid == home_oid)) or (
            not row_oid and h_name and (tname == h_name or cname == h_name)
        ):
            home_rows.append(dict(row))
        elif (away_oid and (row_oid == away_oid or tid == away_oid)) or (
            not row_oid and a_name and (tname == a_name or cname == a_name)
        ):
            away_rows.append(dict(row))
        elif (not row_oid and not tname and not cname) or not (
            home_oid.startswith("ORG-CBA-") and away_oid.startswith("ORG-CBA-")
        ):
            if ha == "HOME":
                home_rows.append(dict(row))
            elif ha == "AWAY":
                away_rows.append(dict(row))
    return home_rows, away_rows


def _boxscore_entry(row: Mapping[str, Any]) -> Dict[str, Any]:
    uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
    raw_m = row.get("metrics")
    metrics = raw_m if (type(raw_m) is dict or isinstance(raw_m, Mapping)) else {}
    pts = _stat_num(metrics, row, "points")
    reb = _stat_num(metrics, row, "rebounds")
    ast = _stat_num(metrics, row, "assists")
    stl = _stat_num(metrics, row, "steals")
    blk = _stat_num(metrics, row, "blocks")
    tov = _stat_num(metrics, row, "turnovers")
    fgm = _stat_num(metrics, row, "field_goals_made")
    fga = _stat_num(metrics, row, "field_goals_attempted")
    fg3m = _stat_num(metrics, row, "three_point_made")
    fg3a = _stat_num(metrics, row, "three_point_attempted")
    ftm = _stat_num(metrics, row, "free_throws_made")
    fta = _stat_num(metrics, row, "free_throws_attempted")
    mins = _stat_num(metrics, row, "minutes_played")
    oreb = _stat_num(metrics, row, "offensive_rebounds")
    if oreb is None:
        oreb = _stat_num(metrics, row, "oreb")
    dreb = _stat_num(metrics, row, "defensive_rebounds")
    if dreb is None:
        dreb = _stat_num(metrics, row, "dreb")
    return {
        "person_uid": uid,
        "person_id": uid,
        "player_name": str(row.get("player_name") or "").strip(),
        "team_id": str(row.get("team_id") or "").strip(),
        "minutes": _num_val(mins),
        "pts": _num_val(pts),
        "reb": _num_val(reb),
        "oreb": _num_val(oreb),
        "dreb": _num_val(dreb),
        "ast": _num_val(ast),
        "stl": _num_val(stl),
        "blk": _num_val(blk),
        "tov": _num_val(tov),
        "fgm": _num_val(fgm),
        "fga": _num_val(fga),
        "fg3m": _num_val(fg3m),
        "fg3a": _num_val(fg3a),
        "ftm": _num_val(ftm),
        "fta": _num_val(fta),
        "milestones": _milestone_tags(
            pts or 0.0,
            reb or 0.0,
            ast or 0.0,
            stl or 0.0,
            blk or 0.0,
        )
        if all(v is not None for v in (pts, reb, ast, stl, blk))
        else [],
    }


def compute_boxscore_and_top_players(
    match_row: Mapping[str, Any],
    game_logs: Sequence[Mapping[str, Any]],
    *,
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
    team_lookup: Optional[Mapping[str, str]] = None,
    top_k: int = 3,
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, List[Dict[str, Any]]]]:
    """Compute un-truncated boxscore and top-K players per team."""
    lookup = team_lookup if team_lookup is not None else build_team_org_resolver(organizations)
    home_rows, away_rows = _partition_match_logs(match_row, game_logs, team_lookup=lookup)

    def _sort_key(e: Dict[str, Any]) -> Tuple[float, float, float, str]:
        return (
            -float(e["pts"] if e["pts"] is not None else -1),
            -float(e["reb"] if e["reb"] is not None else -1),
            -float(e["ast"] if e["ast"] is not None else -1),
            str(e["person_uid"]),
        )

    home_box = sorted((_boxscore_entry(r) for r in home_rows), key=_sort_key)
    away_box = sorted((_boxscore_entry(r) for r in away_rows), key=_sort_key)
    boxscore = {"home": home_box, "away": away_box}
    top_players = {"home": home_box[:top_k], "away": away_box[:top_k]}
    return boxscore, top_players


def _sum_team_box(entries: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"logged_players": len(entries)}
    for k in ("pts", "reb", "oreb", "dreb", "ast", "stl", "blk", "tov", "fg3m", "fg3a", "ftm", "fta"):
        if not entries or any(not isinstance(e.get(k), (int, float)) for e in entries):
            out[k] = None
        else:
            vals = [e[k] for e in entries]
            out[k] = int(sum(vals)) if all(float(v).is_integer() for v in vals) else round(sum(vals), 1)
    return out


def compute_game_team_totals(
    match_row: Mapping[str, Any],
    game_logs: Sequence[Mapping[str, Any]],
    *,
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
    team_lookup: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Sum team totals from full boxscore; refuse to fabricate 0 sums when < 5 logged players or missing metrics."""
    boxscore, _ = compute_boxscore_and_top_players(
        match_row, game_logs, organizations=organizations, team_lookup=team_lookup,
    )
    h_cnt = len(boxscore["home"])
    a_cnt = len(boxscore["away"])
    counts = {"home": h_cnt, "away": a_cnt}
    if h_cnt < 5 or a_cnt < 5:
        return {
            "status": "INSUFFICIENT_LOGS",
            "roster_logged_counts": counts,
            "home": None,
            "away": None,
        }
    home_tot = _sum_team_box(boxscore["home"])
    away_tot = _sum_team_box(boxscore["away"])
    hs, aws = match_row.get("home_score"), match_row.get("away_score")
    out: Dict[str, Any] = {
        "status": "AVAILABLE",
        "roster_logged_counts": counts,
        "home": home_tot,
        "away": away_tot,
    }
    if (
        isinstance(hs, int)
        and isinstance(aws, int)
        and isinstance(home_tot.get("pts"), (int, float))
        and isinstance(away_tot.get("pts"), (int, float))
    ):
        out["pts_reconciled"] = (home_tot["pts"] == hs and away_tot["pts"] == aws)
    return out


def _club_display_name(
    org_id: str,
    fallback: Any,
    organizations: Optional[Sequence[Mapping[str, Any]]],
) -> str:
    for org in organizations or ():
        if isinstance(org, Mapping) and str(org.get("organization_id") or "").strip() == org_id:
            return str(org.get("short_name") or org.get("canonical_name") or org_id).strip()
    fb = str(fallback or "").strip()
    return fb or org_id


def _team_streak_and_recent5(
    org_id: str,
    causal_matches: Sequence[Mapping[str, Any]],
    *,
    team_lookup: Mapping[str, str],
) -> Tuple[int, int, int, int, float]:
    """Return (win_streak, loss_streak, recent5_wins, recent5_losses, recent5_avg_margin) up to target."""
    team_games: List[Tuple[bool, int]] = []
    for mr in causal_matches:
        h_oid = resolve_team_org_id(
            mr.get("home_org_id"), mr.get("home_team"), mr.get("home_team_name"), resolver=team_lookup,
        )
        a_oid = resolve_team_org_id(
            mr.get("away_org_id"), mr.get("away_team"), mr.get("away_team_name"), resolver=team_lookup,
        )
        hs = mr.get("home_score")
        aws = mr.get("away_score")
        if not isinstance(hs, int) or not isinstance(aws, int) or hs == aws:
            continue
        if h_oid == org_id:
            team_games.append((hs > aws, hs - aws))
        elif a_oid == org_id:
            team_games.append((aws > hs, aws - hs))

    win_streak = 0
    loss_streak = 0
    for won, _ in reversed(team_games):
        if won:
            if loss_streak > 0:
                break
            win_streak += 1
        else:
            if win_streak > 0:
                break
            loss_streak += 1

    last5 = team_games[-5:]
    r5_w = sum(1 for won, _ in last5 if won)
    r5_l = len(last5) - r5_w
    r5_margin = round(sum(m for _, m in last5) / len(last5), 1) if last5 else 0.0
    return win_streak, loss_streak, r5_w, r5_l, r5_margin


def _form_from_outcomes(team_games: Sequence[Tuple[bool, int]]) -> Tuple[int, int, int, int, float]:
    ws, ls = 0, 0
    for won, _ in reversed(team_games):
        if won:
            if ls > 0:
                break
            ws += 1
        else:
            if ws > 0:
                break
            ls += 1
    last5 = team_games[-5:]
    r5_w = sum(1 for won, _ in last5 if won)
    r5_l = len(last5) - r5_w
    r5_m = round(sum(m for _, m in last5) / len(last5), 1) if last5 else 0.0
    return ws, ls, r5_w, r5_l, r5_m


def build_causal_analytics_snapshot(
    all_matches: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    *,
    team_lookup: Mapping[str, str],
) -> Dict[str, Any]:
    """Pre-index causal match streaks, recent-5 form, match dates, and player prior highs in O(G + L) (REQ-282 P1-03)."""
    match_date_by_gid: Dict[str, str] = {}
    finals_by_sea: Dict[str, List[Tuple[str, str, str, str, int, int]]] = {}
    unseasoned_finals: List[Tuple[str, str, str, str, int, int]] = []
    all_finals: List[Tuple[str, str, str, str, int, int]] = []

    for mr in all_matches or ():
        if not isinstance(mr, Mapping):
            continue
        gid = str(mr.get("game_id") or "").strip()
        gd = str(mr.get("game_date") or "").strip()
        if gid and gd:
            match_date_by_gid[gid] = gd
        if str(mr.get("status") or "").strip().upper() != "FINAL":
            continue
        hs, aws = mr.get("home_score"), mr.get("away_score")
        if not isinstance(hs, int) or isinstance(hs, bool) or not isinstance(aws, int) or isinstance(aws, bool) or hs == aws:
            continue
        h_oid = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), mr.get("home_team_name"), resolver=team_lookup) or ""
        a_oid = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), mr.get("away_team_name"), resolver=team_lookup) or ""
        sea = str(mr.get("season") or "").strip()
        rec = (gd, gid, h_oid, a_oid, hs, aws)
        all_finals.append(rec)
        if sea:
            finals_by_sea.setdefault(sea, []).append(rec)
        else:
            unseasoned_finals.append(rec)

    known_match_seasons = set(finals_by_sea.keys())
    team_timelines: Dict[Tuple[str, str], Dict[str, Any]] = {}
    sea_keys_to_build = {*known_match_seasons, "", *(("__unseasoned__",) if unseasoned_finals else ())}
    for sea_key in sea_keys_to_build:
        pool = list(all_finals) if sea_key == "" else (list(unseasoned_finals) if sea_key == "__unseasoned__" else (finals_by_sea.get(sea_key, []) + unseasoned_finals))
        pool.sort(key=lambda t: (t[0], t[1]))
        per_org: Dict[str, List[Tuple[Tuple[str, str], str, bool, int]]] = {}
        for gd, gid, h_oid, a_oid, hs, aws in pool:
            if h_oid:
                per_org.setdefault(h_oid, []).append(((gd, gid), gid, hs > aws, hs - aws))
            if a_oid and a_oid != h_oid:
                per_org.setdefault(a_oid, []).append(((gd, gid), gid, aws > hs, aws - hs))
        for oid, items in per_org.items():
            keys: List[Tuple[str, str]] = []
            gids: List[str] = []
            outcomes: List[Tuple[bool, int]] = []
            prefix_forms: List[Tuple[int, int, int, int, float]] = [(0, 0, 0, 0, 0.0)]
            gid_positions: Dict[str, List[int]] = {}
            ws, ls = 0, 0
            last5: List[Tuple[bool, int]] = []
            for idx_i, (k_t, gid_i, won, margin) in enumerate(items):
                keys.append(k_t)
                gids.append(gid_i)
                outcomes.append((won, margin))
                gid_positions.setdefault(gid_i, []).append(idx_i)
                if won:
                    ws, ls = ws + 1, 0
                else:
                    ls, ws = ls + 1, 0
                last5 = [*last5[-4:], (won, margin)]
                r5_w = sum(1 for w, _ in last5 if w)
                r5_l = len(last5) - r5_w
                r5_m = round(sum(m for _, m in last5) / len(last5), 1)
                prefix_forms.append((ws, ls, r5_w, r5_l, r5_m))
            team_timelines[(sea_key, oid)] = {
                "keys": keys, "gids": gids, "outcomes": outcomes,
                "prefix_forms": prefix_forms, "gid_positions": gid_positions,
            }

    logs_by_uid_sea: Dict[Tuple[str, str], List[Tuple[str, str, float]]] = {}
    seasons_by_uid: Dict[str, set[str]] = {}
    unseasoned_logs_by_uid: Dict[str, List[Tuple[str, str, float]]] = {}
    all_logs_by_uid: Dict[str, List[Tuple[str, str, float]]] = {}

    for row in game_logs or ():
        if type(row) is not dict and not isinstance(row, Mapping):
            continue
        if row.get("did_not_play") is True or str(row.get("dnp_reason") or "").strip():
            continue
        uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
        if not uid:
            continue
        pts = _metric_of(row, "points")
        if pts is None:
            continue
        r_gid = str(row.get("game_id") or "").strip()
        r_date = str(row.get("game_date") or "").strip() or match_date_by_gid.get(r_gid, "")
        if not r_date:
            continue
        r_sea = str(row.get("season") or "").strip()
        item = (r_date, r_gid, float(pts))
        all_logs_by_uid.setdefault(uid, []).append(item)
        if r_sea:
            seasons_by_uid.setdefault(uid, set()).add(r_sea)
            logs_by_uid_sea.setdefault((uid, r_sea), []).append(item)
        else:
            unseasoned_logs_by_uid.setdefault(uid, []).append(item)

    player_ms_timelines: Dict[Tuple[str, str], Tuple[List[Tuple[str, str]], List[Tuple[int, float]]]] = {}
    for uid, all_items in all_logs_by_uid.items():
        uid_unsea = unseasoned_logs_by_uid.get(uid, [])
        p_sea_keys = [*seasons_by_uid.get(uid, ()), "", *(("__unseasoned__",) if uid_unsea else ())]
        for sea_k in p_sea_keys:
            seq = list(all_items) if sea_k == "" else (list(uid_unsea) if sea_k == "__unseasoned__" else (logs_by_uid_sea.get((uid, sea_k), []) + uid_unsea))
            if not seq:
                continue
            seq.sort(key=lambda t: (t[0], t[1]))
            p_keys: List[Tuple[str, str]] = []
            p_pref: List[Tuple[int, float]] = [(0, -1.0)]
            cnt, mx = 0, -1.0
            for rd, rg, fp in seq:
                p_keys.append((rd, rg))
                cnt += 1
                if fp > mx:
                    mx = fp
                p_pref.append((cnt, mx))
            player_ms_timelines[(uid, sea_k)] = (p_keys, p_pref)

    return {
        "match_date_by_gid": match_date_by_gid,
        "known_match_seasons": known_match_seasons,
        "team_timelines": team_timelines,
        "player_ms_timelines": player_ms_timelines,
    }


def _lookup_snapshot_team_forms(
    snap: Mapping[str, Any],
    sea: str,
    oid: str,
    target_date: str,
    target_gid: str,
) -> Tuple[Tuple[int, int, int, int, float], Tuple[int, int, int, int, float]]:
    tl_key = ("", oid) if not sea else ((sea, oid) if sea in snap.get("known_match_seasons", ()) else ("__unseasoned__", oid))
    t_entry = snap["team_timelines"].get(tl_key)
    if t_entry is None:
        zero = (0, 0, 0, 0, 0.0)
        return zero, zero
    pos = bisect_right(t_entry["keys"], (target_date, target_gid))
    causal_form = t_entry["prefix_forms"][pos]
    g_positions = [p for p in t_entry["gid_positions"].get(target_gid, ()) if p < pos]
    if not g_positions:
        return causal_form, causal_form
    if len(g_positions) == 1 and g_positions[0] == pos - 1:
        return causal_form, t_entry["prefix_forms"][pos - 1]
    excl = set(g_positions)
    filtered = [t_entry["outcomes"][i] for i in range(pos) if i not in excl]
    return causal_form, _form_from_outcomes(filtered)


def compute_causal_game_analytics(
    target_match: Mapping[str, Any],
    all_matches: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    standings: Sequence[Mapping[str, Any]],
    *,
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
    target_game_logs: Optional[Sequence[Mapping[str, Any]]] = None,
    logs_by_uid: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
    team_lookup: Optional[Mapping[str, str]] = None,
    causal_snapshot: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute causal angle_candidates[], team_totals, boxscore, top_players, and authoritative_claims_index."""
    team_lookup = team_lookup if team_lookup is not None else build_team_org_resolver(organizations)
    target_gid = str(target_match.get("game_id") or "").strip()
    target_date = str(target_match.get("game_date") or "").strip()
    target_season = str(target_match.get("season") or "").strip()

    home_oid = resolve_team_org_id(
        target_match.get("home_org_id"),
        target_match.get("home_team"),
        target_match.get("home_team_name"),
        resolver=team_lookup,
    ) or str(target_match.get("home_org_id") or "").strip()
    away_oid = resolve_team_org_id(
        target_match.get("away_org_id"),
        target_match.get("away_team"),
        target_match.get("away_team_name"),
        resolver=team_lookup,
    ) or str(target_match.get("away_org_id") or "").strip()

    home_name = _club_display_name(home_oid, target_match.get("home_team_name") or target_match.get("home_team"), organizations)
    away_name = _club_display_name(away_oid, target_match.get("away_team_name") or target_match.get("away_team"), organizations)

    scoped_game_logs = target_game_logs if target_game_logs is not None else game_logs
    boxscore, top_players = compute_boxscore_and_top_players(
        target_match, scoped_game_logs, organizations=organizations, team_lookup=team_lookup, top_k=3,
    )
    team_totals = compute_game_team_totals(
        target_match, scoped_game_logs, organizations=organizations, team_lookup=team_lookup,
    )

    claims_index: Dict[str, Any] = {}
    hs = target_match.get("home_score")
    aws = target_match.get("away_score")
    if home_oid and isinstance(hs, int):
        claims_index[f"{home_oid}.score"] = hs
    if away_oid and isinstance(aws, int):
        claims_index[f"{away_oid}.score"] = aws

    for side_oid, side_key in ((home_oid, "home"), (away_oid, "away")):
        side_tot = team_totals.get(side_key)
        if side_oid and isinstance(side_tot, dict):
            for m_key in ("pts", "reb", "ast", "stl", "blk", "tov", "fg3m", "fg3a", "ftm", "fta"):
                if side_tot.get(m_key) is not None:
                    claims_index[f"{side_oid}.{m_key}"] = side_tot[m_key]
        for p in boxscore[side_key]:
            p_uid = p["person_uid"]
            for m_key in ("pts", "reb", "ast", "stl", "blk", "tov", "fg3m", "fg3a", "ftm", "fta"):
                if p.get(m_key) is not None:
                    claims_index[f"{p_uid}.{m_key}"] = p[m_key]

    if causal_snapshot is None:
        causal_matches = [
            mr
            for mr in all_matches or ()
            if isinstance(mr, Mapping)
            and str(mr.get("status") or "").strip().upper() == "FINAL"
            and (not target_season or not str(mr.get("season") or "").strip() or str(mr.get("season") or "").strip() == target_season)
            and (str(mr.get("game_date") or "").strip(), str(mr.get("game_id") or "").strip()) <= (target_date, target_gid)
        ]
        causal_matches.sort(key=lambda r: (str(r.get("game_date") or ""), str(r.get("game_id") or "")))
        prior_matches = [mr for mr in causal_matches if str(mr.get("game_id") or "").strip() != target_gid]
    else:
        causal_matches = ()
        prior_matches = ()

    angles: List[Dict[str, Any]] = []

    def _add_angle(
        *,
        angle_id: str,
        category: str,
        priority: int,
        headline: str,
        summary: str,
        claims: List[Dict[str, Any]],
    ) -> None:
        for c in claims:
            claims_index[f"{c['entity_id']}.{c['metric']}"] = c["value"]
        angles.append({
            "angle_id": angle_id,
            "category": category,
            "priority": priority,
            "headline": headline,
            "summary": summary,
            "claims": claims,
        })

    # 1. TEAM_TOTALS_GAP (guard None metrics so Unknown != 0)
    if team_totals.get("status") == "AVAILABLE" and isinstance(team_totals.get("home"), dict) and isinstance(team_totals.get("away"), dict):
        ht = team_totals["home"]
        at = team_totals["away"]
        h_reb, a_reb = ht.get("reb"), at.get("reb")
        h_ast, a_ast = ht.get("ast"), at.get("ast")
        h_fg3m, a_fg3m = ht.get("fg3m"), at.get("fg3m")
        reb_diff = (h_reb - a_reb) if isinstance(h_reb, (int, float)) and isinstance(a_reb, (int, float)) else None
        ast_diff = (h_ast - a_ast) if isinstance(h_ast, (int, float)) and isinstance(a_ast, (int, float)) else None
        if reb_diff is not None and abs(reb_diff) >= 10:
            leader_name, leader_oid = (home_name, home_oid) if reb_diff > 0 else (away_name, away_oid)
            _add_angle(
                angle_id="ANG-TEAM-REB-GAP",
                category="TEAM_TOTALS_GAP",
                priority=2,
                headline=f"{leader_name}篮板净胜 {abs(reb_diff)} 个",
                summary=f"{home_name}全场篮板 {h_reb} 个，{away_name} {a_reb} 个。",
                claims=[
                    {"entity": home_name, "entity_id": home_oid, "metric": "reb", "value": h_reb},
                    {"entity": away_name, "entity_id": away_oid, "metric": "reb", "value": a_reb},
                    {"entity": leader_name, "entity_id": leader_oid, "metric": "reb_lead", "value": abs(reb_diff)},
                ],
            )
        elif (
            (ast_diff is not None and abs(ast_diff) >= 8)
            or (isinstance(h_fg3m, (int, float)) and isinstance(a_fg3m, (int, float)) and (h_fg3m >= 14 or a_fg3m >= 14))
        ):
            gap_claims: List[Dict[str, Any]] = []
            if isinstance(h_ast, (int, float)) and isinstance(a_ast, (int, float)):
                gap_claims.append({"entity": home_name, "entity_id": home_oid, "metric": "ast", "value": h_ast})
                gap_claims.append({"entity": away_name, "entity_id": away_oid, "metric": "ast", "value": a_ast})
            if isinstance(h_fg3m, (int, float)):
                gap_claims.append({"entity": home_name, "entity_id": home_oid, "metric": "fg3m", "value": h_fg3m})
            if gap_claims:
                _add_angle(
                    angle_id="ANG-TEAM-TOTALS-GAP",
                    category="TEAM_TOTALS_GAP",
                    priority=3,
                    headline=f"{home_name} vs {away_name} 团队数据对比",
                    summary=f"助攻 {h_ast}:{a_ast}，三分命中 {h_fg3m}:{a_fg3m}。",
                    claims=gap_claims,
                )

    # 2. STREAK & 3. RECENT_5_FORM
    for side_oid, side_name, side_tag in ((home_oid, home_name, "HOME"), (away_oid, away_name, "AWAY")):
        if not side_oid:
            continue
        if causal_snapshot is not None:
            (ws, ls, r5w, r5l, r5m), (prev_ws, prev_ls, _, _, _) = _lookup_snapshot_team_forms(
                causal_snapshot, target_season, side_oid, target_date, target_gid,
            )
        else:
            ws, ls, r5w, r5l, r5m = _team_streak_and_recent5(side_oid, causal_matches, team_lookup=team_lookup)
            prev_ws, prev_ls, _, _, _ = _team_streak_and_recent5(side_oid, prior_matches, team_lookup=team_lookup)
        if ws >= 2:
            _add_angle(
                angle_id=f"ANG-STREAK-{side_tag}",
                category="STREAK",
                priority=1,
                headline=f"{side_name}取得 {ws} 连胜",
                summary=f"本场战罢，{side_name}连胜场次来到 {ws} 场。",
                claims=[{"entity": side_name, "entity_id": side_oid, "metric": "win_streak", "value": ws}],
            )
        elif ls >= 2:
            _add_angle(
                angle_id=f"ANG-STREAK-{side_tag}",
                category="STREAK",
                priority=2,
                headline=f"{side_name}遭遇 {ls} 连败",
                summary=f"本场战罢，{side_name}连败场次来到 {ls} 场。",
                claims=[{"entity": side_name, "entity_id": side_oid, "metric": "loss_streak", "value": ls}],
            )
        elif prev_ws >= 2 and ls == 1:
            _add_angle(
                angle_id=f"ANG-STREAK-BROKEN-{side_tag}",
                category="STREAK",
                priority=1,
                headline=f"{side_name} {prev_ws} 连胜遭终结",
                summary=f"此前取得 {prev_ws} 连胜的{side_name}本场失利。",
                claims=[{"entity": side_name, "entity_id": side_oid, "metric": "broken_win_streak", "value": prev_ws}],
            )

        if r5w + r5l > 0:
            _add_angle(
                angle_id=f"ANG-RECENT5-{side_tag}",
                category="RECENT_5_FORM",
                priority=3,
                headline=f"{side_name}近 5 场 {r5w}胜{r5l}负",
                summary=f"含本场在内近 {r5w + r5l} 场取得 {r5w} 胜 {r5l} 负，场均净胜 {r5m:+.1f} 分。",
                claims=[
                    {"entity": side_name, "entity_id": side_oid, "metric": "recent_5_wins", "value": r5w},
                    {"entity": side_name, "entity_id": side_oid, "metric": "recent_5_losses", "value": r5l},
                ],
            )

    # 4. STANDINGS_DELTA & 6. UPSET (respect as_of_date / observed_until / snapshot_date <= target_date)
    standings_by_org: Dict[str, Mapping[str, Any]] = {}
    standings_ord_by_org: Dict[str, Tuple[str, int]] = {}
    for idx_sr, sr in enumerate(standings or ()):
        if not isinstance(sr, Mapping):
            continue
        sr_season = str(sr.get("season") or "").strip()
        if target_season and sr_season and sr_season != target_season:
            continue
        sr_as_of = str(sr.get("as_of_date") or sr.get("observed_until") or sr.get("snapshot_date") or "").strip()[:10]
        if target_date and sr_as_of and sr_as_of > target_date:
            continue
        oid = str(sr.get("organization_id") or "").strip()
        ord_k = (sr_as_of, idx_sr)
        if oid and (oid not in standings_ord_by_org or ord_k >= standings_ord_by_org[oid]):
            standings_ord_by_org[oid] = ord_k
            standings_by_org[oid] = sr

    h_st = standings_by_org.get(home_oid)
    a_st = standings_by_org.get(away_oid)
    if h_st or a_st:
        st_claims: List[Dict[str, Any]] = []
        parts: List[str] = []
        for s_oid, s_name, st_row in ((home_oid, home_name, h_st), (away_oid, away_name, a_st)):
            if st_row and isinstance(st_row.get("rank"), int):
                rk = int(st_row["rank"])
                st_claims.append({"entity": s_name, "entity_id": s_oid, "metric": "rank", "value": rk})
                parts.append(f"{s_name}第{rk}名")
        if st_claims:
            _add_angle(
                angle_id="ANG-STANDINGS-DELTA",
                category="STANDINGS_DELTA",
                priority=2,
                headline="积分榜排位背景：" + " vs ".join(parts),
                summary="；".join(parts) + "。",
                claims=st_claims,
            )

    if h_st and a_st and isinstance(hs, int) and isinstance(aws, int) and hs != aws:
        h_rk, a_rk = h_st.get("rank"), a_st.get("rank")
        h_w, h_l = h_st.get("wins"), h_st.get("losses")
        a_w, a_l = a_st.get("wins"), a_st.get("losses")
        if all(isinstance(v, int) for v in (h_rk, a_rk, h_w, h_l, a_w, a_l)):
            h_gp = int(h_w) + int(h_l)
            a_gp = int(a_w) + int(a_l)
            if h_gp >= 5 and a_gp >= 5:
                h_pct = int(h_w) / h_gp
                a_pct = int(a_w) / a_gp
                home_won = hs > aws
                win_rk, lose_rk = (int(h_rk), int(a_rk)) if home_won else (int(a_rk), int(h_rk))
                win_pct, lose_pct = (h_pct, a_pct) if home_won else (a_pct, h_pct)
                win_name, win_oid = (home_name, home_oid) if home_won else (away_name, away_oid)
                lose_name, lose_oid = (away_name, away_oid) if home_won else (home_name, home_oid)
                rank_gap = win_rk - lose_rk
                if rank_gap >= 6 and (lose_pct - win_pct) >= 0.200:
                    _add_angle(
                        angle_id="ANG-UPSET",
                        category="UPSET",
                        priority=1,
                        headline=f"以下克上：{win_name}（第{win_rk}）击败{lose_name}（第{lose_rk}）",
                        summary=f"排名相差 {rank_gap} 位的{win_name}以 {max(hs, aws)}:{min(hs, aws)} 爆冷战胜{lose_name}。",
                        claims=[
                            {"entity": win_name, "entity_id": win_oid, "metric": "rank", "value": win_rk},
                            {"entity": lose_name, "entity_id": lose_oid, "metric": "rank", "value": lose_rk},
                            {"entity": win_name, "entity_id": win_oid, "metric": "upset_rank_gap", "value": rank_gap},
                        ],
                    )

    # 5. PLAYER_MILESTONE (causal prior games strictly < target; skip undated logs)
    prior_max_pts: Dict[str, Tuple[int, float]] = {}
    if causal_snapshot is not None:
        pm_tl = causal_snapshot["player_ms_timelines"]
        t_key_ms = (target_date, target_gid)
        for p in [*boxscore["home"], *boxscore["away"]]:
            bu = str(p.get("person_uid") or "").strip()
            if not bu or bu in prior_max_pts:
                continue
            p_tl = pm_tl.get((bu, "")) if not target_season else (pm_tl.get((bu, target_season)) or pm_tl.get((bu, "__unseasoned__")))
            if p_tl is not None:
                pos_p = bisect_left(p_tl[0], t_key_ms)
                if pos_p > 0:
                    prior_max_pts[bu] = p_tl[1][pos_p]
    else:
        match_date_by_gid = {
            str(mr.get("game_id") or "").strip(): str(mr.get("game_date") or "").strip()
            for mr in all_matches or ()
            if isinstance(mr, Mapping) and str(mr.get("game_id") or "").strip() and str(mr.get("game_date") or "").strip()
        }
        if logs_by_uid is not None:
            box_uids = {str(p.get("person_uid") or "").strip() for p in [*boxscore["home"], *boxscore["away"]] if p.get("person_uid")}
            candidate_prior_rows: List[Mapping[str, Any]] = [
                r for bu in box_uids for r in (logs_by_uid.get(bu) or ())
            ]
        else:
            candidate_prior_rows = list(game_logs or ())
        for row in candidate_prior_rows:
            if not isinstance(row, Mapping):
                continue
            if row.get("did_not_play") is True or str(row.get("dnp_reason") or "").strip():
                continue
            r_season = str(row.get("season") or "").strip()
            if target_season and r_season and r_season != target_season:
                continue
            r_gid = str(row.get("game_id") or "").strip()
            r_date = str(row.get("game_date") or "").strip() or match_date_by_gid.get(r_gid, "")
            if not r_date:
                continue
            r_key = (r_date, r_gid)
            if r_key >= (target_date, target_gid):
                continue
            uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
            pts = _metric_of(row, "points")
            if uid and pts is not None:
                cnt, mx = prior_max_pts.get(uid, (0, -1.0))
                prior_max_pts[uid] = (cnt + 1, max(mx, float(pts)))

    for p in [*boxscore["home"], *boxscore["away"]]:
        uid = p["person_uid"]
        pname = p["player_name"] or uid
        p_pts = p.get("pts")
        if not isinstance(p_pts, (int, float)):
            continue
        prior_cnt, prior_mx = prior_max_pts.get(uid, (0, -1.0))
        is_season_high = prior_cnt >= 2 and float(p_pts) > prior_mx
        is_big_game = float(p_pts) >= 30 or "三双" in p.get("milestones", []) or (float(p_pts) >= 20 and float(p.get("reb") or 0) >= 10)
        if is_season_high or is_big_game:
            tag = "刷新赛季新高" if is_season_high else "高光表现"
            _add_angle(
                angle_id=f"ANG-MILESTONE-{uid}",
                category="PLAYER_MILESTONE",
                priority=1,
                headline=f"{pname}{tag}：砍下 {p_pts} 分",
                summary=f"{pname}本场贡献 {p_pts} 分 {p.get('reb')} 篮板 {p.get('ast')} 助攻。",
                claims=[{"entity": pname, "entity_id": uid, "metric": "pts", "value": p_pts}],
            )

    angles.sort(key=lambda a: (int(a.get("priority", 99)), str(a.get("category") or ""), str(a.get("angle_id") or "")))
    return {
        "boxscore": boxscore,
        "top_players": top_players,
        "team_totals": team_totals,
        "angle_candidates": angles,
        "authoritative_claims_index": claims_index,
    }


def compute_club_recent_form(
    org_id: str,
    season: str,
    all_matches: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    *,
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compute recent-5 form summary and recent games list for a club (ENG-268-M5)."""
    from .game_stats import compute_match_key_players

    team_lookup = build_team_org_resolver(organizations)
    club_matches = []
    for mr in all_matches or ():
        if not isinstance(mr, Mapping):
            continue
        if str(mr.get("status") or "").strip().upper() != "FINAL":
            continue
        mr_season = str(mr.get("season") or "").strip()
        if season and mr_season and mr_season != season:
            continue
        h_oid = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), mr.get("home_team_name"), resolver=team_lookup)
        a_oid = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), mr.get("away_team_name"), resolver=team_lookup)
        if org_id in (h_oid, a_oid):
            club_matches.append(dict(mr))

    club_matches.sort(key=lambda r: (str(r.get("game_date") or ""), str(r.get("game_id") or "")))
    ws, ls, r5w, r5l, _ = _team_streak_and_recent5(org_id, club_matches, team_lookup=team_lookup)
    streak_label = f"{ws}连胜" if ws > 0 else (f"{ls}连败" if ls > 0 else "暂无连胜/连败")

    recent_desc = list(reversed(club_matches[-5:]))
    recent_gids = {str(m.get("game_id") or "").strip() for m in recent_desc if m.get("game_id")}
    logs_by_recent_gid: Dict[str, List[Mapping[str, Any]]] = {}
    if recent_gids:
        for gl_r in game_logs or ():
            if isinstance(gl_r, Mapping):
                gk_r = str(gl_r.get("game_id") or "").strip()
                if gk_r in recent_gids:
                    logs_by_recent_gid.setdefault(gk_r, []).append(gl_r)
    recent_games: List[Dict[str, Any]] = []
    for mr in recent_desc:
        h_oid = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), mr.get("home_team_name"), resolver=team_lookup)
        is_home = h_oid == org_id
        opp_oid = resolve_team_org_id(
            mr.get("away_org_id") if is_home else mr.get("home_org_id"),
            mr.get("away_team") if is_home else mr.get("home_team"),
            mr.get("away_team_name") if is_home else mr.get("home_team_name"),
            resolver=team_lookup,
        )
        opp_name = _club_display_name(
            opp_oid,
            (mr.get("away_team_name") or mr.get("away_team")) if is_home else (mr.get("home_team_name") or mr.get("home_team")),
            organizations,
        )
        hs, aws = mr.get("home_score"), mr.get("away_score")
        wl = "—"
        if isinstance(hs, int) and isinstance(aws, int) and hs != aws:
            wl = "胜" if ((hs > aws) if is_home else (aws > hs)) else "负"
        kp = compute_match_key_players(
            mr,
            logs_by_recent_gid.get(str(mr.get("game_id") or "").strip(), ()),
            top_k=1,
            organizations=organizations,
            resolver=team_lookup,
        )
        team_kp = kp["home"] if is_home else kp["away"]
        best_player = team_kp[0] if team_kp else None
        recent_games.append({
            "game_id": mr.get("game_id"),
            "game_date": mr.get("game_date"),
            "home_away": "主" if is_home else "客",
            "opponent_org_id": opp_oid,
            "opponent_name": opp_name,
            "home_score": hs,
            "away_score": aws,
            "result": wl,
            "best_player": best_player,
        })

    return {
        "last_5_record": f"{r5w}胜{r5l}负",
        "wins": r5w,
        "losses": r5l,
        "streak_label": streak_label,
        "recent_games": recent_games,
    }


# ---------------------------------------------------------------------------
# REQ-275 ENG-275-E2: Deterministic causal player form & team profile engine
# ---------------------------------------------------------------------------


def _parse_iso_ymd(raw: Any) -> Optional[str]:
    s = str(raw or "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def _days_between(d1: Optional[str], d2: Optional[str]) -> Optional[int]:
    if not d1 or not d2:
        return None
    from datetime import date

    try:
        a = date.fromisoformat(d1)
        b = date.fromisoformat(d2)
        return (b - a).days
    except ValueError:
        return None


def _within_horizon(
    game_date: Optional[str],
    game_id: str,
    *,
    as_of: Optional[str] = None,
    as_of_game: Optional[Tuple[str, str]] = None,
) -> bool:
    gd = _parse_iso_ymd(game_date)
    if as_of:
        cutoff_d = _parse_iso_ymd(as_of)
        if cutoff_d and (not gd or gd > cutoff_d):
            return False
    if as_of_game is not None:
        ref_d, ref_gid = as_of_game
        if not gd or (gd, game_id) > (ref_d, ref_gid):
            return False
    return True


def _safe_div(num: Optional[float], den: Optional[float], *, ndigits: int = 4) -> Optional[float]:
    if num is None or den is None or den <= 0:
        return None
    return round(float(num) / float(den), ndigits)


def _metric_of(row: Mapping[str, Any], key: str) -> Optional[float]:
    raw_m = row.get("metrics")
    metrics = raw_m if (type(raw_m) is dict or isinstance(raw_m, Mapping)) else {}
    return _stat_num(metrics, row, key)


def _summarize_player_rows(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {
            "games_played": 0,
            "minutes": None,
            "pts": None,
            "reb": None,
            "ast": None,
            "stl": None,
            "blk": None,
            "tov": None,
            "ts_pct": None,
            "efg_pct": None,
        }
    totals: Dict[str, float] = {}
    counts: Dict[str, int] = {}
    for k, mkey in (
        ("minutes", "minutes_played"),
        ("pts", "points"),
        ("reb", "rebounds"),
        ("ast", "assists"),
        ("stl", "steals"),
        ("blk", "blocks"),
        ("tov", "turnovers"),
        ("fgm", "field_goals_made"),
        ("fga", "field_goals_attempted"),
        ("fg3m", "three_point_made"),
        ("ftm", "free_throws_made"),
        ("fta", "free_throws_attempted"),
    ):
        vals = [v for r in rows if (v := _metric_of(r, mkey)) is not None]
        if vals:
            totals[k] = sum(vals)
            counts[k] = len(vals)

    pts_tot = totals.get("pts")
    fga_tot = totals.get("fga")
    fta_tot = totals.get("fta")
    fgm_tot = totals.get("fgm")
    fg3m_tot = totals.get("fg3m")

    ts_complete = (
        pts_tot is not None
        and fga_tot is not None
        and fta_tot is not None
        and counts.get("pts") == n
        and counts.get("fga") == n
        and counts.get("fta") == n
    )
    ts_denom = (2.0 * (fga_tot + 0.44 * fta_tot)) if ts_complete else None
    ts_pct = _safe_div(pts_tot, ts_denom, ndigits=4) if ts_complete else None
    efg_complete = (
        fgm_tot is not None
        and fg3m_tot is not None
        and fga_tot is not None
        and counts.get("fgm") == n
        and counts.get("fg3m") == n
        and counts.get("fga") == n
    )
    efg_pct = _safe_div((fgm_tot + 0.5 * fg3m_tot), fga_tot, ndigits=4) if efg_complete else None

    return {
        "games_played": n,
        "minutes": round(totals["minutes"] / counts["minutes"], 1) if "minutes" in totals else None,
        "pts": round(totals["pts"] / counts["pts"], 1) if "pts" in totals else None,
        "reb": round(totals["reb"] / counts["reb"], 1) if "reb" in totals else None,
        "ast": round(totals["ast"] / counts["ast"], 1) if "ast" in totals else None,
        "stl": round(totals["stl"] / counts["stl"], 1) if "stl" in totals else None,
        "blk": round(totals["blk"] / counts["blk"], 1) if "blk" in totals else None,
        "tov": round(totals["tov"] / counts["tov"], 1) if "tov" in totals else None,
        "ts_pct": ts_pct,
        "efg_pct": efg_pct,
    }


def _compute_team_win_pcts_as_of(
    match_results: Sequence[Mapping[str, Any]],
    *,
    team_lookup: Mapping[str, str],
    season: Optional[str] = None,
    as_of: Optional[str] = None,
    as_of_game: Optional[Tuple[str, str]] = None,
    _win_pcts_cache: Optional[Dict[Any, Any]] = None,
    _final_matches: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, float]:
    if _win_pcts_cache is not None:
        resolved = _win_pcts_cache.get("_resolved_finals")
        if resolved is None:
            src_rows = _final_matches if _final_matches is not None else (match_results or ())
            resolved = []
            max_fd = ""
            for mr in src_rows:
                if type(mr) is not dict and not isinstance(mr, Mapping):
                    continue
                if str(mr.get("status") or "").strip().upper() != "FINAL":
                    continue
                hs, aws = mr.get("home_score"), mr.get("away_score")
                if not isinstance(hs, (int, float)) or not isinstance(aws, (int, float)) or hs == aws:
                    continue
                gd = _parse_iso_ymd(mr.get("game_date")) or ""
                if gd > max_fd:
                    max_fd = gd
                h_oid = resolve_team_org_id(
                    mr.get("home_org_id"), mr.get("home_team"), mr.get("home_team_name"), resolver=team_lookup
                )
                a_oid = resolve_team_org_id(
                    mr.get("away_org_id"), mr.get("away_team"), mr.get("away_team_name"), resolver=team_lookup
                )
                resolved.append((
                    str(mr.get("season") or "").strip(),
                    gd,
                    str(mr.get("game_id") or "").strip(),
                    h_oid,
                    a_oid,
                    hs,
                    aws,
                ))
            _win_pcts_cache["_resolved_finals"] = resolved
            _win_pcts_cache["_max_final_date"] = max_fd
        else:
            max_fd = _win_pcts_cache["_max_final_date"]
        as_of_ymd = _parse_iso_ymd(as_of) if as_of else None
        if (
            (as_of_ymd is None and as_of_game is None)
            or (as_of_game is None and as_of_ymd and max_fd and as_of_ymd >= max_fd)
            or (as_of_ymd is None and as_of_game is not None and max_fd and as_of_game[0] > max_fd)
        ):
            ckey: Any = (season or "", "ALL")
        else:
            ckey = (season or "", as_of_ymd, as_of_game)
        cached_res = _win_pcts_cache.get(ckey)
        if cached_res is not None:
            return cached_res
        wl_c: Dict[str, List[int]] = {}
        cutoff_d = _parse_iso_ymd(as_of) if as_of else None
        for m_sea, gd, gid, h_oid, a_oid, hs, aws in resolved:
            if season and m_sea != season:
                continue
            if cutoff_d and (not gd or gd > cutoff_d):
                continue
            if as_of_game is not None and (not gd or (gd, gid) > as_of_game):
                continue
            if h_oid:
                wl_c.setdefault(h_oid, [0, 0])[0 if hs > aws else 1] += 1
            if a_oid:
                wl_c.setdefault(a_oid, [0, 0])[0 if aws > hs else 1] += 1
        out_c = {oid: w / (w + l) for oid, (w, l) in wl_c.items() if (w + l) > 0}
        _win_pcts_cache[ckey] = out_c
        return out_c

    wl: Dict[str, List[int]] = {}
    for mr in match_results or ():
        if type(mr) is not dict and not isinstance(mr, Mapping):
            continue
        if str(mr.get("status") or "").strip().upper() != "FINAL":
            continue
        if season and str(mr.get("season") or "").strip() != season:
            continue
        gid = str(mr.get("game_id") or "").strip()
        if not _within_horizon(mr.get("game_date"), gid, as_of=as_of, as_of_game=as_of_game):
            continue
        hs, aws = mr.get("home_score"), mr.get("away_score")
        if not isinstance(hs, (int, float)) or not isinstance(aws, (int, float)) or hs == aws:
            continue
        h_oid = resolve_team_org_id(
            mr.get("home_org_id"), mr.get("home_team"), mr.get("home_team_name"), resolver=team_lookup
        )
        a_oid = resolve_team_org_id(
            mr.get("away_org_id"), mr.get("away_team"), mr.get("away_team_name"), resolver=team_lookup
        )
        if h_oid:
            wl.setdefault(h_oid, [0, 0])[0 if hs > aws else 1] += 1
        if a_oid:
            wl.setdefault(a_oid, [0, 0])[0 if aws > hs else 1] += 1
    return {oid: w / (w + l) for oid, (w, l) in wl.items() if (w + l) > 0}


def _date_in_tenure_intervals(
    gd: Optional[str],
    intervals: Sequence[Tuple[Optional[str], Optional[str]]],
) -> bool:
    if not intervals:
        return True
    if not gd:
        return False
    for s_d, e_d in intervals:
        if (s_d is None or gd >= s_d) and (e_d is None or gd <= e_d):
            return True
    return False


def _preindex_match_results(
    match_results: Sequence[Mapping[str, Any]],
    lookup: Mapping[str, str],
) -> Tuple[bool, Dict[str, Mapping[str, Any]], Dict[str, List[Mapping[str, Any]]]]:
    has_match_table = False
    final_match_by_id: Dict[str, Mapping[str, Any]] = {}
    final_matches_by_club: Dict[str, List[Mapping[str, Any]]] = {}
    for mr in match_results or ():
        if type(mr) is not dict and not isinstance(mr, Mapping):
            continue
        gid = str(mr.get("game_id") or "").strip()
        if not gid:
            continue
        has_match_table = True
        if str(mr.get("status") or "").strip().upper() == "FINAL":
            final_match_by_id[gid] = mr
            h_oid = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), mr.get("home_team_name"), resolver=lookup)
            a_oid = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), mr.get("away_team_name"), resolver=lookup)
            if h_oid:
                final_matches_by_club.setdefault(h_oid, []).append(mr)
            if a_oid and a_oid != h_oid:
                final_matches_by_club.setdefault(a_oid, []).append(mr)
    return has_match_table, final_match_by_id, final_matches_by_club


def _compute_availability_and_absence_flag(
    uid: str,
    *,
    player_rows: Sequence[Mapping[str, Any]],
    window_games: int,
    match_results: Sequence[Mapping[str, Any]],
    lookup: Mapping[str, str],
    season: Optional[str],
    as_of: Optional[str],
    as_of_game: Optional[Tuple[str, str]],
    club_id: Optional[str],
    join_date: Optional[str],
    tenure_intervals: Optional[Sequence[Tuple[Optional[str], Optional[str]]]],
    injury_events: Sequence[Mapping[str, Any]],
    reference_date: Optional[str],
    _match_index: Optional[Tuple[bool, Dict[str, Mapping[str, Any]], Dict[str, List[Mapping[str, Any]]]]] = None,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Compute deterministic 11-key Wire v3.3.0 availability_status & optional LONG_ABSENCE_WARNING flag."""
    from .mcp_domains.availability_and_injuries import (
        _row_positive_minutes,
        annotate_injury_events_with_appearances,
    )

    eff_club_id = resolve_team_org_id(club_id, resolver=lookup) or (
        str(club_id).strip() if club_id and str(club_id).strip() else None
    )
    if not eff_club_id and player_rows:
        lr = player_rows[-1]
        eff_club_id = (
            resolve_team_org_id(
                lr.get("organization_id"),
                lr.get("team_id"),
                lr.get("club"),
                lr.get("team_name"),
                resolver=lookup,
            )
            or str(lr.get("organization_id") or lr.get("team_id") or "").strip()
            or None
        )

    explicit_season = str(season or "").strip()
    _, _idx_final_by_id, _idx_final_by_club = _match_index if _match_index is not None else _preindex_match_results(match_results, lookup)
    club_horizon_matches: List[Mapping[str, Any]] = []
    seen_match_gids: set[str] = set()
    if eff_club_id:
        for mr in _idx_final_by_club.get(eff_club_id, ()):
            gid = str(mr.get("game_id") or "").strip()
            if not gid or gid in seen_match_gids or not _within_horizon(mr.get("game_date"), gid, as_of=as_of, as_of_game=as_of_game):
                continue
            if explicit_season and str(mr.get("season") or "").strip() != explicit_season:
                continue
            seen_match_gids.add(gid)
            club_horizon_matches.append(mr)

    if explicit_season:
        eff_avail_season = explicit_season
    else:
        m_seasons = sorted({str(mr.get("season") or "").strip() for mr in club_horizon_matches if str(mr.get("season") or "").strip()})
        if m_seasons:
            eff_avail_season = m_seasons[-1]
        else:
            p_seasons = sorted({str(r.get("season") or "").strip() for r in player_rows if str(r.get("season") or "").strip()})
            eff_avail_season = p_seasons[-1] if p_seasons else ""
        if eff_avail_season:
            club_horizon_matches = [
                mr for mr in club_horizon_matches
                if not str(mr.get("season") or "").strip() or str(mr.get("season") or "").strip() == eff_avail_season
            ]

    avail_player_rows: List[Mapping[str, Any]] = []
    seen_player_gids: set[str] = set()
    for r in player_rows:
        if eff_avail_season and str(r.get("season") or "").strip() and str(r.get("season") or "").strip() != eff_avail_season:
            continue
        if not _row_positive_minutes(r):
            continue
        rgid = str(r.get("game_id") or "").strip()
        _mr_v = _idx_final_by_id.get(rgid) if rgid else None
        if _mr_v is None or not _within_horizon(_mr_v.get("game_date"), rgid, as_of=as_of, as_of_game=as_of_game):
            continue
        if eff_club_id:
            r_club = resolve_team_org_id(
                r.get("organization_id"), r.get("team_id"), r.get("club"), r.get("team_name"), resolver=lookup
            )
            if r_club and r_club != eff_club_id:
                continue
        if rgid in seen_player_gids:
            continue
        seen_player_gids.add(rgid)
        avail_player_rows.append(r)

    eff_intervals: List[Tuple[Optional[str], Optional[str]]] = []
    if tenure_intervals:
        for s_iv, e_iv in tenure_intervals:
            eff_intervals.append((_parse_iso_ymd(s_iv), _parse_iso_ymd(e_iv)))
    else:
        eff_join_ymd = _parse_iso_ymd(join_date)
        if eff_join_ymd and avail_player_rows:
            p_dates = [d for r in avail_player_rows if (d := _parse_iso_ymd(r.get("_eff_date") or r.get("game_date")))]
            if p_dates:
                eff_join_ymd = min(eff_join_ymd, min(p_dates))
        if eff_join_ymd:
            eff_intervals = [(eff_join_ymd, None)]

    played_gids = {str(r.get("game_id") or "").strip() for r in avail_player_rows if r.get("game_id")}
    club_completed_matches = [
        mr for mr in club_horizon_matches
        if (str(mr.get("game_id") or "").strip() in played_gids)
        or _date_in_tenure_intervals(_parse_iso_ymd(mr.get("game_date")), eff_intervals)
    ]
    club_completed_matches.sort(key=lambda mr: (str(mr.get("game_date") or ""), str(mr.get("game_id") or "")))

    player_games_played = len(avail_player_rows)
    team_completed_games = max(len(club_completed_matches), player_games_played) if club_completed_matches else player_games_played

    horizon_ymd = (
        _parse_iso_ymd(as_of)
        or (_parse_iso_ymd(as_of_game[0]) if as_of_game else None)
        or _parse_iso_ymd(reference_date)
    )

    if player_games_played > 0:
        last_r = avail_player_rows[-1]
        last_played_game_id: Optional[str] = str(last_r.get("game_id") or "").strip() or None
        last_played_game_date: Optional[str] = _parse_iso_ymd(last_r.get("_eff_date") or last_r.get("game_date"))
        raw_days = _days_between(last_played_game_date, horizon_ymd) if (last_played_game_date and horizon_ymd) else None
        days_since_last_game: Optional[int] = int(max(0, raw_days)) if raw_days is not None else None
        missed_rev: List[str] = []
        for mr in reversed(club_completed_matches):
            mgid = str(mr.get("game_id") or "").strip()
            mdate = _parse_iso_ymd(mr.get("game_date")) or ""
            if mgid in played_gids:
                break
            if last_played_game_date and (mdate, mgid) <= (last_played_game_date, last_played_game_id or ""):
                break
            missed_rev.append(mgid)
        missed_gids = list(reversed(missed_rev))
        consecutive_missed = len(missed_gids)
    else:
        last_played_game_id = None
        last_played_game_date = None
        days_since_last_game = None
        missed_gids = [str(mr.get("game_id") or "").strip() for mr in club_completed_matches if mr.get("game_id")]
        consecutive_missed = team_completed_games

    w5 = max(1, int(window_games or 5))
    avail_recent = avail_player_rows[-w5:]
    rolling_window_start_date = (
        _parse_iso_ymd(avail_recent[0].get("_eff_date") or avail_recent[0].get("game_date"))
        if avail_recent
        else None
    )
    rolling_window_end_date = (
        _parse_iso_ymd(avail_recent[-1].get("_eff_date") or avail_recent[-1].get("game_date"))
        if avail_recent
        else None
    )
    absence_flag = (
        "LONG_ABSENCE_WARNING"
        if consecutive_missed >= 3
        else ("RECENT_DNP" if consecutive_missed >= 1 else "NONE")
    )

    _, active_inj_status, active_inj_basis = annotate_injury_events_with_appearances(
        injury_events,
        avail_player_rows,
        as_of_ymd=horizon_ymd,
        as_of_game=as_of_game,
        match_results=match_results,
    )

    availability_status: Dict[str, Any] = {
        "team_completed_games": team_completed_games,
        "player_games_played": player_games_played,
        "last_played_game_id": last_played_game_id,
        "last_played_game_date": last_played_game_date,
        "days_since_last_game": days_since_last_game,
        "consecutive_team_games_missed": consecutive_missed,
        "rolling_window_start_date": rolling_window_start_date,
        "rolling_window_end_date": rolling_window_end_date,
        "absence_flag": absence_flag,
        "active_injury_status": active_inj_status,
        "active_injury_epistemic_basis": active_inj_basis,
    }

    long_abs_flag: Optional[Dict[str, Any]] = None
    if consecutive_missed >= 3:
        abs_claims: List[Dict[str, Any]] = [
            {"entity_id": uid, "metric": "consecutive_team_games_missed", "value": consecutive_missed},
            {"entity_id": uid, "metric": "team_completed_games", "value": team_completed_games},
            {"entity_id": uid, "metric": "player_games_played", "value": player_games_played},
        ]
        if days_since_last_game is not None:
            abs_claims.append({"entity_id": uid, "metric": "days_since_last_game", "value": days_since_last_game})
        inj_suffix = f"（当前伤停状态：{active_inj_status}）" if active_inj_status else ""
        long_abs_flag = {
            "flag_type": "LONG_ABSENCE_WARNING",
            "metric": "consecutive_team_games_missed",
            "direction": "ABSENCE",
            "delta": consecutive_missed,
            "season_value": team_completed_games,
            "recent_value": player_games_played,
            "confidence": "HIGH",
            "summary_zh": (
                f"连续缺席所属俱乐部已完赛场次{consecutive_missed}场"
                f"（球队已完赛{team_completed_games}场，球员实际出场{player_games_played}场）{inj_suffix}"
            ),
            "claims": abs_claims,
            "game_ids": missed_gids,
        }
    return availability_status, long_abs_flag


def compute_player_form(
    person_uid: str,
    *,
    game_logs: Sequence[Mapping[str, Any]],
    match_results: Sequence[Mapping[str, Any]] = (),
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
    season: Optional[str] = None,
    as_of: Optional[str] = None,
    as_of_game: Optional[Tuple[str, str]] = None,
    window_games: int = 5,
    club_id: Optional[str] = None,
    join_date: Optional[str] = None,
    tenure_intervals: Optional[Sequence[Tuple[Optional[str], Optional[str]]]] = None,
    injury_events: Sequence[Mapping[str, Any]] = (),
    reference_date: Optional[str] = None,
    _lookup: Optional[Mapping[str, str]] = None,
    _match_index: Optional[Tuple[bool, Dict[str, Mapping[str, Any]], Dict[str, List[Mapping[str, Any]]]]] = None,
    _win_pcts_cache: Optional[Dict[Any, Any]] = None,
) -> Dict[str, Any]:
    """Deterministic causal player advanced form, inflection & availability detector (REQ-275 / REQ-281)."""
    from .mcp_domains.availability_and_injuries import _row_positive_minutes

    uid = str(person_uid or "").strip()
    lookup = _lookup if _lookup is not None else build_team_org_resolver(organizations)
    eff_match_index = _match_index if _match_index is not None else _preindex_match_results(match_results, lookup)
    has_match_table, final_match_by_id, _ = eff_match_index

    dedup_by_gid: Dict[str, Tuple[int, Dict[str, Any]]] = {}
    ungid_rows: List[Dict[str, Any]] = []
    for row in game_logs or ():
        if type(row) is not dict and not isinstance(row, Mapping):
            continue
        if str(row.get("person_uid") or row.get("player_uid") or "").strip() != uid:
            continue
        if row.get("did_not_play") is True or str(row.get("dnp_reason") or "").strip():
            continue
        if not _row_positive_minutes(row):
            continue
        row_status = str(row.get("status") or row.get("game_status") or "").strip().upper()
        if row_status and row_status != "FINAL":
            continue
        if season and str(row.get("season") or "").strip() != season:
            continue
        gid = str(row.get("game_id") or "").strip()
        if has_match_table:
            if not gid or gid not in final_match_by_id:
                continue
        elif row_status != "FINAL":
            continue
        gdate = (
            _parse_iso_ymd(final_match_by_id[gid].get("game_date")) if gid in final_match_by_id else None
        ) or _parse_iso_ymd(row.get("game_date"))
        if not _within_horizon(gdate, gid, as_of=as_of, as_of_game=as_of_game):
            continue
        enriched = dict(row)
        enriched["_eff_date"] = gdate or ""
        score = sum(
            1
            for mk in ("minutes_played", "points", "rebounds", "assists", "field_goals_attempted", "free_throws_attempted", "turnovers")
            if _metric_of(enriched, mk) is not None
        )
        if gid:
            prev = dedup_by_gid.get(gid)
            if prev is None or score > prev[0]:
                dedup_by_gid[gid] = (score, enriched)
        else:
            ungid_rows.append(enriched)

    player_rows: List[Dict[str, Any]] = [item[1] for item in dedup_by_gid.values()] + ungid_rows
    player_rows.sort(key=lambda r: (str(r.get("_eff_date") or ""), str(r.get("game_id") or "")))

    if not player_rows:
        empty_avail, empty_abs_flag = _compute_availability_and_absence_flag(
            uid,
            player_rows=(),
            window_games=window_games,
            match_results=match_results,
            lookup=lookup,
            season=season,
            as_of=as_of,
            as_of_game=as_of_game,
            club_id=club_id,
            join_date=join_date,
            tenure_intervals=tenure_intervals,
            injury_events=injury_events,
            reference_date=reference_date,
            _match_index=eff_match_index,
        )
        empty_flags = [empty_abs_flag] if empty_abs_flag is not None else []
        return {
            "person_uid": uid,
            "season": season,
            "as_of": as_of,
            "insufficient_sample": True,
            "season_averages": _summarize_player_rows([]),
            "ts_pct": None,
            "efg_pct": None,
            "approx_usg_pct": None,
            "per_36": {"pts": None, "reb": None, "ast": None, "stl": None, "blk": None, "tov": None},
            "rolling_5": _summarize_player_rows([]),
            "rolling_10": _summarize_player_rows([]),
            "rolling_deltas": {"pts": None, "reb": None, "ast": None, "ts_pct": None, "efg_pct": None},
            "splits": {
                "home": _summarize_player_rows([]),
                "away": _summarize_player_rows([]),
                "back_to_back": _summarize_player_rows([]),
                "vs_winning_teams": _summarize_player_rows([]),
                "vs_losing_teams": _summarize_player_rows([]),
            },
            "availability_status": empty_avail,
            "form_inflection_flags": empty_flags,
            "angle_candidates": [],
        }

    season_avg = _summarize_player_rows(player_rows)
    n_rows = len(player_rows)
    min_vals = [v for r in player_rows if (v := _metric_of(r, "minutes_played")) is not None]
    mins_complete = len(min_vals) == n_rows
    total_mins = sum(min_vals) if mins_complete else 0.0
    per_36: Dict[str, Optional[float]] = {}
    for k, mkey in (
        ("pts", "points"),
        ("reb", "rebounds"),
        ("ast", "assists"),
        ("stl", "steals"),
        ("blk", "blocks"),
        ("tov", "turnovers"),
    ):
        vals = [v for r in player_rows if (v := _metric_of(r, mkey)) is not None]
        per_36[k] = round(sum(vals) * 36.0 / total_mins, 1) if (mins_complete and total_mins > 0 and len(vals) == n_rows) else None

    # Approximate usage rate: player possessions used / (player_min/48 * 88.0 estimated CBA team possessions)
    fga_vals = [v for r in player_rows if (v := _metric_of(r, "field_goals_attempted")) is not None]
    fta_vals = [v for r in player_rows if (v := _metric_of(r, "free_throws_attempted")) is not None]
    tov_vals = [v for r in player_rows if (v := _metric_of(r, "turnovers")) is not None]
    if mins_complete and total_mins > 0 and len(fga_vals) == n_rows and len(fta_vals) == n_rows and len(tov_vals) == n_rows:
        player_poss = sum(fga_vals) + 0.44 * sum(fta_vals) + sum(tov_vals)
        est_team_poss_while_on = (total_mins / 48.0) * 88.0
        approx_usg_pct = _safe_div(player_poss, est_team_poss_while_on, ndigits=4)
    else:
        approx_usg_pct = None

    w5 = max(1, int(window_games or 5))
    recent_5_rows = player_rows[-w5:]
    recent_10_rows = player_rows[-10:]
    rolling_5 = _summarize_player_rows(recent_5_rows)
    rolling_10 = _summarize_player_rows(recent_10_rows)

    def _delta(a: Optional[float], b: Optional[float], ndigits: int = 2) -> Optional[float]:
        if a is None or b is None:
            return None
        return round(float(a) - float(b), ndigits)

    rolling_deltas = {
        "pts": _delta(rolling_5["pts"], season_avg["pts"], 1),
        "reb": _delta(rolling_5["reb"], season_avg["reb"], 1),
        "ast": _delta(rolling_5["ast"], season_avg["ast"], 1),
        "ts_pct": _delta(rolling_5["ts_pct"], season_avg["ts_pct"], 4),
        "efg_pct": _delta(rolling_5["efg_pct"], season_avg["efg_pct"], 4),
    }

    # Splits: home / away / back_to_back / vs_winning_teams / vs_losing_teams
    opp_win_pcts = _compute_team_win_pcts_as_of(
        match_results, team_lookup=lookup, season=season, as_of=as_of, as_of_game=as_of_game,
        _win_pcts_cache=_win_pcts_cache, _final_matches=list(final_match_by_id.values()) if _win_pcts_cache is not None else None,
    )
    home_rows: List[Dict[str, Any]] = []
    away_rows: List[Dict[str, Any]] = []
    b2b_rows: List[Dict[str, Any]] = []
    vs_win_rows: List[Dict[str, Any]] = []
    vs_lose_rows: List[Dict[str, Any]] = []

    prev_date: Optional[str] = None
    for r in player_rows:
        ha = str(r.get("home_away") or "").strip().upper()
        if ha == "HOME":
            home_rows.append(r)
        elif ha == "AWAY":
            away_rows.append(r)
        cur_d = r.get("_eff_date") or None
        if prev_date and cur_d and _days_between(prev_date, cur_d) == 1:
            b2b_rows.append(r)
        prev_date = cur_d

        opp_oid = resolve_team_org_id(r.get("opponent_org_id"), r.get("opponent"), resolver=lookup)
        if not opp_oid:
            gid = str(r.get("game_id") or "").strip()
            mr = final_match_by_id.get(gid)
            if mr:
                t_oid = resolve_team_org_id(r.get("team_id"), r.get("club"), resolver=lookup)
                h_oid = resolve_team_org_id(mr.get("home_org_id"), mr.get("home_team"), resolver=lookup)
                a_oid = resolve_team_org_id(mr.get("away_org_id"), mr.get("away_team"), resolver=lookup)
                opp_oid = a_oid if t_oid == h_oid else (h_oid if t_oid == a_oid else "")
        if opp_oid and opp_oid in opp_win_pcts:
            if opp_win_pcts[opp_oid] >= 0.50:
                vs_win_rows.append(r)
            else:
                vs_lose_rows.append(r)

    # Form inflection flags + high-confidence angle_candidates[]
    inflection_flags: List[Dict[str, Any]] = []
    angle_candidates: List[Dict[str, Any]] = []
    recent_gids = [str(r.get("game_id") or "") for r in recent_5_rows if r.get("game_id")]

    if len(player_rows) >= 5:
        pts_d = rolling_deltas["pts"]
        if pts_d is not None and abs(pts_d) >= 4.0:
            direction = "SURGE" if pts_d > 0 else "SLUMP"
            flag = {
                "flag_type": f"SCORING_{direction}",
                "metric": "pts",
                "direction": direction,
                "delta": pts_d,
                "season_value": season_avg["pts"],
                "recent_value": rolling_5["pts"],
                "confidence": "HIGH" if abs(pts_d) >= 5.0 else "MEDIUM",
                "summary_zh": f"近{len(recent_5_rows)}场场均{rolling_5['pts']}分，较赛季均值{season_avg['pts']}分变动{pts_d:+.1f}分",
                "claims": [
                    {"entity_id": uid, "metric": "rolling_5_pts", "value": rolling_5["pts"]},
                    {"entity_id": uid, "metric": "season_avg_pts", "value": season_avg["pts"]},
                ],
                "game_ids": recent_gids,
            }
            inflection_flags.append(flag)
            if flag["confidence"] == "HIGH":
                angle_candidates.append(
                    {
                        "angle_type": flag["flag_type"],
                        "headline_zh": flag["summary_zh"],
                        "confidence": "HIGH",
                        "claims": flag["claims"],
                        "game_ids": recent_gids,
                    }
                )

        ts_d = rolling_deltas["ts_pct"]
        if ts_d is not None and abs(ts_d) >= 0.06:
            direction = "SURGE" if ts_d > 0 else "SLUMP"
            flag = {
                "flag_type": f"EFFICIENCY_{direction}",
                "metric": "ts_pct",
                "direction": direction,
                "delta": ts_d,
                "season_value": season_avg["ts_pct"],
                "recent_value": rolling_5["ts_pct"],
                "confidence": "HIGH" if abs(ts_d) >= 0.08 else "MEDIUM",
                "summary_zh": f"近{len(recent_5_rows)}场真实命中率{rolling_5['ts_pct']:.3f}，较赛季均值变动{ts_d:+.3f}",
                "claims": [
                    {"entity_id": uid, "metric": "rolling_5_ts_pct", "value": rolling_5["ts_pct"]},
                    {"entity_id": uid, "metric": "season_ts_pct", "value": season_avg["ts_pct"]},
                ],
                "game_ids": recent_gids,
            }
            inflection_flags.append(flag)
            if flag["confidence"] == "HIGH":
                angle_candidates.append(
                    {
                        "angle_type": flag["flag_type"],
                        "headline_zh": flag["summary_zh"],
                        "confidence": "HIGH",
                        "claims": flag["claims"],
                        "game_ids": recent_gids,
                    }
                )

    availability_status, long_abs_flag = _compute_availability_and_absence_flag(
        uid,
        player_rows=player_rows,
        window_games=window_games,
        match_results=match_results,
        lookup=lookup,
        season=season,
        as_of=as_of,
        as_of_game=as_of_game,
        club_id=club_id,
        join_date=join_date,
        tenure_intervals=tenure_intervals,
        injury_events=injury_events,
        reference_date=reference_date,
        _match_index=eff_match_index,
    )
    if long_abs_flag is not None:
        inflection_flags.append(long_abs_flag)

    has_any_derived = any(
        v is not None
        for v in (
            season_avg.get("ts_pct"),
            season_avg.get("efg_pct"),
            approx_usg_pct,
            *(per_36.values()),
        )
    )
    insufficient_sample = (mins_complete and total_mins <= 0) or (not has_any_derived)

    return {
        "person_uid": uid,
        "season": season,
        "as_of": as_of,
        "insufficient_sample": insufficient_sample,
        "season_averages": season_avg,
        "ts_pct": season_avg["ts_pct"],
        "efg_pct": season_avg["efg_pct"],
        "approx_usg_pct": approx_usg_pct,
        "per_36": per_36,
        "rolling_5": rolling_5,
        "rolling_10": rolling_10,
        "rolling_deltas": rolling_deltas,
        "splits": {
            "home": _summarize_player_rows(home_rows),
            "away": _summarize_player_rows(away_rows),
            "back_to_back": _summarize_player_rows(b2b_rows),
            "vs_winning_teams": _summarize_player_rows(vs_win_rows),
            "vs_losing_teams": _summarize_player_rows(vs_lose_rows),
        },
        "availability_status": availability_status,
        "form_inflection_flags": inflection_flags,
        "angle_candidates": angle_candidates,
    }


def compute_team_profile(
    organization_id: str,
    *,
    match_results: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]] = (),
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
    season: Optional[str] = None,
    as_of: Optional[str] = None,
    as_of_game: Optional[Tuple[str, str]] = None,
) -> Dict[str, Any]:
    """Deterministic causal team profile: pace, OffRtg/DefRtg/NetRtg, Four Factors & rolling NetRtg."""
    oid = str(organization_id or "").strip()
    lookup = build_team_org_resolver(organizations)

    team_matches: List[Tuple[Mapping[str, Any], bool]] = []
    for mr in match_results or ():
        if not isinstance(mr, Mapping):
            continue
        if str(mr.get("status") or "").strip().upper() != "FINAL":
            continue
        if season and str(mr.get("season") or "").strip() != season:
            continue
        gid = str(mr.get("game_id") or "").strip()
        if not _within_horizon(mr.get("game_date"), gid, as_of=as_of, as_of_game=as_of_game):
            continue
        h_oid = resolve_team_org_id(
            mr.get("home_org_id"), mr.get("home_team"), mr.get("home_team_name"), resolver=lookup
        )
        a_oid = resolve_team_org_id(
            mr.get("away_org_id"), mr.get("away_team"), mr.get("away_team_name"), resolver=lookup
        )
        if h_oid == oid:
            team_matches.append((mr, True))
        elif a_oid == oid:
            team_matches.append((mr, False))

    team_matches.sort(key=lambda item: (str(item[0].get("game_date") or ""), str(item[0].get("game_id") or "")))

    if not team_matches:
        return {
            "organization_id": oid,
            "season": season,
            "as_of": as_of,
            "insufficient_sample": True,
            "record": {"games_played": 0, "wins": 0, "losses": 0, "win_pct": None},
            "pace_est": None,
            "off_rtg_est": None,
            "def_rtg_est": None,
            "net_rtg_est": None,
            "four_factors": {"efg_pct": None, "tov_pct": None, "orb_pct_est": None, "ftr": None},
            "rolling_net_rtg": {"last_5": None, "last_10": None},
        }

    # Pre-index game_logs by game_id for team boxscore stats
    logs_by_gid: Dict[str, List[Mapping[str, Any]]] = {}
    for gl in game_logs or ():
        if not isinstance(gl, Mapping):
            continue
        gid = str(gl.get("game_id") or "").strip()
        if gid:
            logs_by_gid.setdefault(gid, []).append(gl)

    wins = 0
    losses = 0
    tot_pf = 0.0
    tot_pa = 0.0
    tot_poss = 0.0
    per_game_net: List[float] = []

    sum_fgm = 0.0
    sum_fga = 0.0
    sum_fg3m = 0.0
    sum_fta = 0.0
    sum_tov = 0.0
    sum_orb = 0.0
    sum_reb = 0.0
    box_games = 0
    games_with_fgm = 0
    games_with_fg3m = 0
    games_with_fta = 0
    games_with_tov = 0
    games_with_orb = 0
    games_with_reb = 0

    for mr, is_home in team_matches:
        hs = mr.get("home_score")
        aws = mr.get("away_score")
        if not isinstance(hs, (int, float)) or not isinstance(aws, (int, float)):
            continue
        pf = float(hs if is_home else aws)
        pa = float(aws if is_home else hs)
        if pf > pa:
            wins += 1
        elif pa > pf:
            losses += 1
        tot_pf += pf
        tot_pa += pa

        gid = str(mr.get("game_id") or "").strip()
        t_logs = [
            gl for gl in logs_by_gid.get(gid, ())
            if resolve_team_org_id(gl.get("team_id"), gl.get("club"), gl.get("team_name"), resolver=lookup) == oid
            and not (gl.get("did_not_play") is True or str(gl.get("dnp_reason") or "").strip())
        ]
        n_t = len(t_logs)
        fga_v = [v for gl in t_logs if (v := _metric_of(gl, "field_goals_attempted")) is not None]
        fgm_v = [v for gl in t_logs if (v := _metric_of(gl, "field_goals_made")) is not None]
        fg3m_v = [v for gl in t_logs if (v := _metric_of(gl, "three_point_made")) is not None]
        fta_v = [v for gl in t_logs if (v := _metric_of(gl, "free_throws_attempted")) is not None]
        tov_v = [v for gl in t_logs if (v := _metric_of(gl, "turnovers")) is not None]
        orb_v = [v for gl in t_logs if (v := _metric_of(gl, "offensive_rebounds")) is not None]
        reb_v = [v for gl in t_logs if (v := _metric_of(gl, "rebounds")) is not None]

        g_fga = sum(fga_v) if (n_t > 0 and len(fga_v) == n_t) else 0.0
        if n_t > 0 and len(fga_v) == n_t and g_fga > 0:
            box_games += 1
            sum_fga += g_fga
            if len(fgm_v) == n_t:
                games_with_fgm += 1
                sum_fgm += sum(fgm_v)
            if len(fg3m_v) == n_t:
                games_with_fg3m += 1
                sum_fg3m += sum(fg3m_v)
            if len(fta_v) == n_t:
                games_with_fta += 1
                sum_fta += sum(fta_v)
            if len(tov_v) == n_t:
                games_with_tov += 1
                sum_tov += sum(tov_v)
            if len(orb_v) == n_t:
                games_with_orb += 1
                sum_orb += sum(orb_v)
            if len(reb_v) == n_t:
                games_with_reb += 1
                sum_reb += sum(reb_v)

        # Estimate possessions: full boxscore formula when >=5 players logged with complete inputs, else score-calibrated pace estimate
        if n_t >= 5 and len(fga_v) == n_t and len(fta_v) == n_t and len(orb_v) == n_t and len(tov_v) == n_t and g_fga > 0:
            poss_g = max(40.0, g_fga + 0.44 * sum(fta_v) - sum(orb_v) + sum(tov_v))
        else:
            poss_g = max(60.0, (pf + pa) / 2.2)
        tot_poss += poss_g
        per_game_net.append(((pf - pa) / poss_g) * 100.0)

    gp = len(per_game_net)
    if gp == 0 or tot_poss <= 0:
        return {
            "organization_id": oid,
            "season": season,
            "as_of": as_of,
            "insufficient_sample": True,
            "record": {"games_played": 0, "wins": 0, "losses": 0, "win_pct": None},
            "pace_est": None,
            "off_rtg_est": None,
            "def_rtg_est": None,
            "net_rtg_est": None,
            "four_factors": {"efg_pct": None, "tov_pct": None, "orb_pct_est": None, "ftr": None},
            "rolling_net_rtg": {"last_5": None, "last_10": None},
        }

    pace_est = round(tot_poss / gp, 1)
    off_rtg = round((tot_pf / tot_poss) * 100.0, 1)
    def_rtg = round((tot_pa / tot_poss) * 100.0, 1)
    net_rtg = round(off_rtg - def_rtg, 1)

    has_box = box_games > 0
    efg_pct = (
        _safe_div(sum_fgm + 0.5 * sum_fg3m, sum_fga, ndigits=4)
        if has_box and games_with_fgm == box_games and games_with_fg3m == box_games
        else None
    )
    tov_denom = sum_fga + 0.44 * sum_fta + sum_tov
    tov_pct = (
        _safe_div(sum_tov, tov_denom, ndigits=4)
        if has_box and games_with_tov == box_games and games_with_fta == box_games and tov_denom > 0
        else None
    )
    orb_pct_est = (
        _safe_div(sum_orb, sum_reb, ndigits=4)
        if has_box and games_with_orb == box_games and games_with_reb == box_games and sum_reb > 0
        else None
    )
    ftr = (
        _safe_div(sum_fta, sum_fga, ndigits=4)
        if has_box and games_with_fta == box_games
        else None
    )

    last_5_net = round(sum(per_game_net[-5:]) / len(per_game_net[-5:]), 1)
    last_10_net = round(sum(per_game_net[-10:]) / len(per_game_net[-10:]), 1)

    return {
        "organization_id": oid,
        "season": season,
        "as_of": as_of,
        "insufficient_sample": False,
        "record": {
            "games_played": gp,
            "wins": wins,
            "losses": losses,
            "win_pct": round(wins / gp, 4),
        },
        "pace_est": pace_est,
        "off_rtg_est": off_rtg,
        "def_rtg_est": def_rtg,
        "net_rtg_est": net_rtg,
        "four_factors": {
            "efg_pct": efg_pct,
            "tov_pct": tov_pct,
            "orb_pct_est": orb_pct_est,
            "ftr": ftr,
        },
        "rolling_net_rtg": {
            "last_5": last_5_net,
            "last_10": last_10_net,
        },
    }


def validate_calendar_birth_date(raw_val: Any, *, reference_date: Any = None) -> Optional[str]:
    """Validate strict YYYY-MM-DD real calendar date within [1940-01-01, reference_year - 5]."""
    from datetime import date as _dt_date

    if not isinstance(raw_val, str):
        return None
    s = raw_val.strip()
    if len(s) < 10 or s[4:5] != "-" or s[7:8] != "-":
        return None
    ymd = s[:10]
    if not (ymd[:4].isdigit() and ymd[5:7].isdigit() and ymd[8:10].isdigit()):
        return None
    try:
        bdate = _dt_date.fromisoformat(ymd)
    except ValueError:
        return None

    ref_d = _dt_date(2026, 12, 31)
    ref_ymd = _parse_iso_ymd(reference_date)
    if ref_ymd:
        try:
            ref_d = _dt_date.fromisoformat(ref_ymd)
        except ValueError:
            pass
    if bdate < _dt_date(1940, 1, 1) or bdate > ref_d or bdate.year > (ref_d.year - 5):
        return None
    return ymd


def normalize_competition_phase(row_or_val: Any) -> str:
    """Normalize competition_phase / match_type / phase into 'REGULAR', 'PLAYOFFS', or 'UNKNOWN'."""
    if isinstance(row_or_val, Mapping):
        raw = None
        for k in ("competition_phase", "match_type", "phase"):
            v = row_or_val.get(k)
            if v is not None and str(v).strip() != "":
                raw = v
                break
    else:
        raw = row_or_val
    if raw is None:
        return "UNKNOWN"
    s = str(raw).strip().upper()
    if s in ("PLAYOFFS", "PLAYOFF", "2", "季后赛"):
        return "PLAYOFFS"
    if s in ("REGULAR", "REGULAR_SEASON", "1", "常规赛"):
        return "REGULAR"
    return "UNKNOWN"


def _opt_stat_number(row: Mapping[str, Any], metrics: Mapping[str, Any], *keys: str) -> Optional[int | float]:
    """Read numeric stat preserving integer 0 and Unknown -> None (never using `or`)."""
    for k in keys:
        val = None
        if k in row and row[k] is not None:
            val = row[k]
        elif k in metrics and metrics[k] is not None:
            val = metrics[k]
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, int):
            return val
        if isinstance(val, float):
            return int(val) if val.is_integer() else val
        if isinstance(val, str):
            sv = val.strip()
            if not sv:
                continue
            try:
                fv = float(sv)
                return int(fv) if fv.is_integer() else fv
            except ValueError:
                continue
    return None


def _filter_season_stats_by_as_of(
    stat_rows: Sequence[Mapping[str, Any]],
    *,
    as_of: Any = None,
    snapshot_horizon: Any = None,
) -> List[Dict[str, Any]]:
    """Filter season_stats within causal as_of horizon, or block future seasons/timestamps past snapshot_horizon."""
    import re as _re
    from .known_time import HistoricalCutoff, known_instant, parse_as_of

    rows = [dict(r) for r in (stat_rows or ()) if isinstance(r, Mapping)]
    if as_of is None or not str(as_of).strip():
        snap_ymd = _parse_iso_ymd(snapshot_horizon)
        if not snap_ymd:
            return rows
        snap_cutoff: Optional[HistoricalCutoff] = None
        try:
            snap_cutoff = parse_as_of(str(snapshot_horizon).strip())
        except ValueError:
            snap_cutoff = None
        obs_yr, obs_mo = int(snap_ymd[:4]), int(snap_ymd[5:7])
        max_season_start_yr = obs_yr if obs_mo >= 7 else (obs_yr - 1)
        _ALL_TS_KEYS = (
            "occurred_at", "effective_at", "game_date",
            "as_of_date", "observed_until", "stat_as_of",
            "known_time", "captured_at", "ingested_at", "published_at",
        )
        bounded: List[Dict[str, Any]] = []
        for r in rows:
            m_s = _re.match(r"^(\d{4})[-–](\d{4})$", str(r.get("season") or "").strip())
            if m_s and int(m_s.group(1)) > max_season_start_yr:
                continue
            prov = r.get("provenance") if isinstance(r.get("provenance"), Mapping) else {}
            future_ts = False
            for dk in _ALL_TS_KEYS:
                for src_map in (r, prov):
                    v_ts = src_map.get(dk)
                    if v_ts is None or not str(v_ts).strip():
                        continue
                    s_ts = str(v_ts).strip()
                    inst = known_instant(s_ts)
                    if inst is not None:
                        ok = snap_cutoff.includes(s_ts) if snap_cutoff is not None else (inst.date().isoformat() <= snap_ymd)
                    else:
                        d_ymd = _parse_iso_ymd(s_ts)
                        ok = True if not d_ymd else (snap_cutoff.includes(f"{d_ymd}T00:00:00Z") if snap_cutoff is not None else (d_ymd <= snap_ymd))
                    if not ok:
                        future_ts = True
                        break
                if future_ts:
                    break
            if not future_ts:
                bounded.append(r)
        return bounded
    as_of_s = str(as_of).strip()
    cutoff: Optional[HistoricalCutoff] = None
    try:
        cutoff = parse_as_of(as_of_s)
    except ValueError:
        cutoff = None
    cutoff_ymd = _parse_iso_ymd(as_of_s)
    if cutoff is None and not cutoff_ymd:
        return rows
    if not cutoff_ymd and cutoff is not None:
        cutoff_ymd = cutoff.instant.date().isoformat()

    def _ts_status(raw_ts: Any) -> Optional[bool]:
        """Return True if raw_ts <= as_of cutoff, False if raw_ts > cutoff, None if absent/unparseable."""
        if raw_ts is None:
            return None
        s_ts = str(raw_ts).strip()
        if not s_ts:
            return None
        inst = known_instant(s_ts)
        if inst is not None:
            if cutoff is not None:
                return cutoff.includes(s_ts)
            return inst.date().isoformat() <= str(cutoff_ymd)
        ymd = _parse_iso_ymd(s_ts)
        if not ymd:
            return None
        if cutoff is not None:
            return cutoff.includes(f"{ymd}T00:00:00Z")
        return ymd <= str(cutoff_ymd)

    _EVENT_KEYS = ("occurred_at", "effective_at", "game_date")
    _STAT_HORIZON_KEYS = ("as_of_date", "observed_until", "stat_as_of")
    _KNOWN_KEYS = ("known_time", "captured_at", "ingested_at", "published_at")

    causal: List[Dict[str, Any]] = []
    for r in rows:
        prov = r.get("provenance") if isinstance(r.get("provenance"), Mapping) else {}
        violated_cutoff = False
        has_valid_event_ts = False
        has_valid_stat_horizon_ts = False
        has_valid_known_ts = False

        for grp_name, keys in (
            ("event", _EVENT_KEYS),
            ("horizon", _STAT_HORIZON_KEYS),
            ("known", _KNOWN_KEYS),
        ):
            for dk in keys:
                for src_map in (r, prov):
                    cand = src_map.get(dk)
                    st = _ts_status(cand)
                    if st is False:
                        violated_cutoff = True
                        break
                    if st is True:
                        if grp_name == "event":
                            has_valid_event_ts = True
                        elif grp_name == "horizon":
                            has_valid_stat_horizon_ts = True
                        else:
                            has_valid_known_ts = True
                if violated_cutoff:
                    break
            if violated_cutoff:
                break

        if violated_cutoff:
            continue

        s_str = str(r.get("season") or "").strip()
        m_sea = _re.match(r"^(\d{4})[-–](\d{4})$", s_str)
        if m_sea:
            y1, y2 = int(m_sea.group(1)), int(m_sea.group(2))
            season_start_floor = f"{y1:04d}-10-01"
            season_end_floor = f"{y2:04d}-06-01"
            if str(cutoff_ymd) < season_start_floor:
                continue
            # Mid-season queries require an explicit statistical horizon or knowledge/capture timestamp <= cutoff;
            # an early event occurrence timestamp alone cannot establish a whole-season aggregate mid-season.
            if str(cutoff_ymd) < season_end_floor and not (has_valid_stat_horizon_ts or has_valid_known_ts):
                continue
        elif not (has_valid_stat_horizon_ts or has_valid_known_ts or has_valid_event_ts):
            continue
        causal.append(r)
    return causal


_WHOLE_SCOPE_TOKENS = frozenset({"WHOLE_SEASON", "SEASON_TOTAL", "TOTAL", "FULL_SEASON", "ALL_TEAMS"})
_SPLIT_SCOPE_TOKENS = frozenset({"TEAM_SPLIT", "CLUB_SPLIT", "STINT", "PARTIAL", "SPLIT"})


def _select_summable_phase_rows(phase_rows: Sequence[Mapping[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Select non-overlapping summable rows for a single (season, phase), preferring WHOLE_SEASON over TEAM_SPLIT."""
    whole_rows: List[Dict[str, Any]] = []
    split_rows: List[Dict[str, Any]] = []
    unscoped_rows: List[Dict[str, Any]] = []

    for raw in phase_rows:
        if not isinstance(raw, Mapping):
            continue
        r = dict(raw)
        sc = str(r.get("scope") or "").strip().upper()
        if sc in _WHOLE_SCOPE_TOKENS:
            whole_rows.append(r)
        elif sc in _SPLIT_SCOPE_TOKENS:
            split_rows.append(r)
        else:
            unscoped_rows.append(r)

    if whole_rows:
        # Pick the authoritative whole-season row (highest GP if multiple duplicate whole-season records exist)
        def _whole_rank(item: Mapping[str, Any]) -> Tuple[int, float]:
            m_it = item.get("metrics") if isinstance(item.get("metrics"), Mapping) else {}
            gp_v = _opt_stat_number(item, m_it, "games_played")
            tid = str(item.get("team_id") or item.get("organization_id") or "").strip().upper()
            is_tot_team = 1 if tid in ("", "ALL", "TOTAL", "TOT") else 0
            return (is_tot_team, float(gp_v) if gp_v is not None else -1.0)

        chosen = sorted(whole_rows, key=_whole_rank, reverse=True)[0]
        superseded = [s for s in [*split_rows, *unscoped_rows]]
        return [chosen], superseded

    pool = split_rows if split_rows else unscoped_rows
    dedup_splits: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for idx_s, s_row in enumerate(pool):
        t_key = str(s_row.get("organization_id") or s_row.get("team_id") or s_row.get("club") or s_row.get("team_name") or "").strip()
        rk_key = str(s_row.get("record_id") or s_row.get("record_key") or "").strip()
        dedup_k = (t_key, rk_key) if (t_key or rk_key) else ("__idx__", str(idx_s))
        dedup_splits[dedup_k] = s_row
    return list(dedup_splits.values()), []


def compute_shot_zone_profile(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Compute rim / mid_range / three_point shot-zone efficiency and FGA share (Unknown != 0)."""
    r = row if isinstance(row, Mapping) else {}
    metrics = r.get("metrics") if isinstance(r.get("metrics"), Mapping) else {}

    rim_fgm = _opt_stat_number(r, metrics, "rim_fgm")
    rim_fga = _opt_stat_number(r, metrics, "rim_fga")
    mid_fgm = _opt_stat_number(r, metrics, "mid_fgm")
    mid_fga = _opt_stat_number(r, metrics, "mid_fga")
    fg3m = _opt_stat_number(r, metrics, "three_point_made", "fg3m")
    fg3a = _opt_stat_number(r, metrics, "three_point_attempted", "fg3a")
    tot_fgm = _opt_stat_number(r, metrics, "field_goals_made", "fgm")
    tot_fga = _opt_stat_number(r, metrics, "field_goals_attempted", "fga")

    if tot_fga is None and rim_fga is not None and mid_fga is not None and fg3a is not None:
        tot_fga = rim_fga + mid_fga + fg3a
    if tot_fgm is None and rim_fgm is not None and mid_fgm is not None and fg3m is not None:
        tot_fgm = rim_fgm + mid_fgm + fg3m

    zone_available = (rim_fga is not None) or (mid_fga is not None)

    def _zone(z_m: Optional[int | float], z_a: Optional[int | float], *, enabled: bool) -> Dict[str, Any]:
        if not enabled:
            return {"fgm": None, "fga": None, "fg_pct": None, "fga_share": None}
        pct = (
            round(float(z_m) / float(z_a), 4)
            if (z_m is not None and z_a is not None and float(z_a) > 0.0)
            else None
        )
        share = (
            round(float(z_a) / float(tot_fga), 4)
            if (z_a is not None and tot_fga is not None and float(tot_fga) > 0.0)
            else None
        )
        return {"fgm": z_m, "fga": z_a, "fg_pct": pct, "fga_share": share}

    rim_block = _zone(rim_fgm, rim_fga, enabled=zone_available)
    mid_block = _zone(mid_fgm, mid_fga, enabled=zone_available)
    fg3_block = _zone(fg3m, fg3a, enabled=True)
    return {
        "zone_breakdown_available": zone_available,
        "total_fgm": tot_fgm,
        "total_fga": tot_fga,
        "rim": rim_block,
        "mid_range": mid_block,
        "three_point": fg3_block,
        "rim_fgm": rim_block["fgm"],
        "rim_fga": rim_block["fga"],
        "rim_fg_pct": rim_block["fg_pct"],
        "rim_share": rim_block["fga_share"],
        "mid_fgm": mid_block["fgm"],
        "mid_fga": mid_block["fga"],
        "mid_fg_pct": mid_block["fg_pct"],
        "mid_share": mid_block["fga_share"],
        "fg3_pct": fg3_block["fg_pct"],
        "fg3_share": fg3_block["fga_share"],
    }


def select_primary_shot_zone_profile(
    stat_rows: Sequence[Mapping[str, Any]],
    *,
    season: Optional[str] = None,
    explicit_season: bool = False,
    as_of: Any = None,
    snapshot_horizon: Any = None,
) -> Dict[str, Any]:
    """Select primary shot_zone_profile without cross-season fallback on explicit missing season or double-counting splits."""
    causal_rows = _filter_season_stats_by_as_of(stat_rows, as_of=as_of, snapshot_horizon=snapshot_horizon)
    rows = [r for r in causal_rows if normalize_competition_phase(r) in ("REGULAR", "PLAYOFFS")]
    if not rows:
        return compute_shot_zone_profile({})

    has_explicit_season = explicit_season or (season is not None and str(season).strip() != "")
    if has_explicit_season:
        season_s = str(season or "").strip()
        scoped = [r for r in rows if str(r.get("season") or "").strip() == season_s]
        if not scoped:
            return compute_shot_zone_profile({})
    else:
        latest_season = max(str(r.get("season") or "").strip() for r in rows)
        scoped = [r for r in rows if str(r.get("season") or "").strip() == latest_season]

    reg_scoped = [r for r in scoped if normalize_competition_phase(r) == "REGULAR"]
    phase_pool = reg_scoped if reg_scoped else [r for r in scoped if normalize_competition_phase(r) == "PLAYOFFS"]
    chosen_pool, _ = _select_summable_phase_rows(phase_pool)
    if not chosen_pool:
        return compute_shot_zone_profile({})
    if len(chosen_pool) == 1:
        return compute_shot_zone_profile(chosen_pool[0])

    profs = [compute_shot_zone_profile(r) for r in chosen_pool]
    if not all(pr.get("zone_breakdown_available") for pr in profs):
        return compute_shot_zone_profile({})

    def _sum_opt(items: Sequence[Dict[str, Any]], zkey: str, fkey: str) -> Optional[int | float]:
        vals = [it[zkey][fkey] for it in items if it.get(zkey, {}).get(fkey) is not None]
        if len(vals) != len(items):
            return None
        s = sum(vals)
        return int(s) if all(isinstance(v, int) for v in vals) else round(float(s), 1)

    agg_row = {
        "rim_fgm": _sum_opt(profs, "rim", "fgm"),
        "rim_fga": _sum_opt(profs, "rim", "fga"),
        "mid_fgm": _sum_opt(profs, "mid_range", "fgm"),
        "mid_fga": _sum_opt(profs, "mid_range", "fga"),
        "three_point_made": _sum_opt(profs, "three_point", "fgm"),
        "three_point_attempted": _sum_opt(profs, "three_point", "fga"),
        "field_goals_made": sum(it["total_fgm"] for it in profs if it.get("total_fgm") is not None) if all(it.get("total_fgm") is not None for it in profs) else None,
        "field_goals_attempted": sum(it["total_fga"] for it in profs if it.get("total_fga") is not None) if all(it.get("total_fga") is not None for it in profs) else None,
    }
    return compute_shot_zone_profile(agg_row)


def compute_career_seasons_summary(
    stat_rows: Sequence[Mapping[str, Any]],
    *,
    as_of: Any = None,
    snapshot_horizon: Any = None,
) -> Dict[str, Any]:
    """Build full career summary across confirmed REGULAR & PLAYOFFS without double-counting splits or fabricating 0 for Unknown."""
    causal_rows = _filter_season_stats_by_as_of(stat_rows, as_of=as_of, snapshot_horizon=snapshot_horizon)
    by_season_phase: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    unclassified_count = 0

    for raw in causal_rows:
        phase = normalize_competition_phase(raw)
        if phase not in ("REGULAR", "PLAYOFFS"):
            unclassified_count += 1
            continue
        season_s = str(raw.get("season") or "").strip()
        if not season_s:
            unclassified_count += 1
            continue
        by_season_phase.setdefault((season_s, phase), []).append(raw)

    ordered_keys = sorted(
        by_season_phase.keys(),
        key=lambda sp: (sp[0], 0 if sp[1] == "REGULAR" else 1),
    )

    entries: List[Dict[str, Any]] = []
    for season_s, phase in ordered_keys:
        summable_rows, superseded_splits = _select_summable_phase_rows(by_season_phase[(season_s, phase)])
        for r in sorted(
            summable_rows,
            key=lambda item: str(item.get("organization_id") or item.get("team_id") or item.get("club") or ""),
        ):
            metrics = r.get("metrics") if isinstance(r.get("metrics"), Mapping) else {}
            gp = _opt_stat_number(r, metrics, "games_played")
            gs = _opt_stat_number(r, metrics, "games_started")
            pts_tot = _opt_stat_number(r, metrics, "points_total")
            ppg = _opt_stat_number(r, metrics, "points_per_game")
            if pts_tot is None and gp is not None and ppg is not None:
                pts_tot = int(round(float(gp) * float(ppg)))
            sz = compute_shot_zone_profile(r)
            entry = dict(r)
            entry["season"] = season_s
            entry["competition_phase"] = phase
            entry["games_played"] = gp
            entry["games_started"] = gs
            entry["points_total"] = pts_tot
            entry["points_per_game"] = ppg
            entry["rebounds_per_game"] = _opt_stat_number(r, metrics, "rebounds_per_game")
            entry["assists_per_game"] = _opt_stat_number(r, metrics, "assists_per_game")
            entry["field_goals_made"] = _opt_stat_number(r, metrics, "field_goals_made", "fgm")
            entry["field_goals_attempted"] = _opt_stat_number(r, metrics, "field_goals_attempted", "fga")
            entry["three_point_made"] = _opt_stat_number(r, metrics, "three_point_made", "fg3m")
            entry["three_point_attempted"] = _opt_stat_number(r, metrics, "three_point_attempted", "fg3a")
            entry["rim_fgm"] = _opt_stat_number(r, metrics, "rim_fgm")
            entry["rim_fga"] = _opt_stat_number(r, metrics, "rim_fga")
            entry["mid_fgm"] = _opt_stat_number(r, metrics, "mid_fgm")
            entry["mid_fga"] = _opt_stat_number(r, metrics, "mid_fga")
            entry["shot_zone_profile"] = sz
            if superseded_splits:
                entry["superseded_team_splits_count"] = len(superseded_splits)
            entries.append(entry)

    distinct_seasons = sorted({e["season"] for e in entries if e.get("season")})
    reg_entries = [e for e in entries if e["competition_phase"] == "REGULAR"]
    po_entries = [e for e in entries if e["competition_phase"] == "PLAYOFFS"]
    reg_seasons = sorted({e["season"] for e in reg_entries if e.get("season")})
    po_seasons = sorted({e["season"] for e in po_entries if e.get("season")})

    modes = {
        str(e.get("career_coverage_mode") or "").strip().upper()
        for e in entries
        if str(e.get("career_coverage_mode") or "").strip()
    }
    coverage_mode = (
        "FULL_CBA_CAREER"
        if (entries and modes == {"FULL_CBA_CAREER"})
        else ("PARTIAL_SEASONS_OBSERVED" if entries else "NO_STATS_OBSERVED")
    )

    if not entries:
        reg_gp: Optional[int] = 0
        po_gp: Optional[int] = 0
        career_gp: Optional[int] = 0
        career_pts: Optional[int | float] = 0
        gp_complete = True
        pts_complete = True
        known_gp_sum: Optional[int] = 0
        known_pts_sum: Optional[int | float] = 0
    else:
        reg_gp_complete = all(e.get("games_played") is not None for e in reg_entries)
        po_gp_complete = all(e.get("games_played") is not None for e in po_entries)
        gp_complete = reg_gp_complete and po_gp_complete

        known_reg = sum(int(e["games_played"]) for e in reg_entries if e.get("games_played") is not None)
        known_po = sum(int(e["games_played"]) for e in po_entries if e.get("games_played") is not None)
        has_any_gp = any(e.get("games_played") is not None for e in entries)
        known_gp_sum = (known_reg + known_po) if has_any_gp else None

        reg_gp = 0 if not reg_entries else (known_reg if reg_gp_complete else None)
        po_gp = 0 if not po_entries else (known_po if po_gp_complete else None)
        career_gp = (known_reg + known_po) if gp_complete else None

        pts_rows_present = all(e.get("points_total") is not None for e in entries)
        pts_complete = gp_complete and pts_rows_present
        pts_vals = [e["points_total"] for e in entries if e.get("points_total") is not None]
        if pts_vals:
            raw_sum = sum(pts_vals)
            known_pts_sum = int(raw_sum) if all(float(v).is_integer() for v in pts_vals) else round(float(raw_sum), 1)
        else:
            known_pts_sum = None
        career_pts = known_pts_sum if (pts_complete and pts_vals) else None

    return {
        "seasons_count": len(distinct_seasons),
        "regular_seasons_count": len(reg_seasons),
        "playoff_seasons_count": len(po_seasons),
        "career_games_played": career_gp,
        "regular_games_played": reg_gp,
        "playoff_games_played": po_gp,
        "career_points_total": career_pts,
        "games_played_complete": gp_complete,
        "points_total_complete": pts_complete,
        "known_games_played_sum": known_gp_sum,
        "known_points_total_sum": known_pts_sum,
        "career_coverage_mode": coverage_mode,
        "unclassified_phase_rows_count": unclassified_count,
        "seasons": entries,
        "total_seasons": len(distinct_seasons),
        "regular_games": reg_gp,
        "playoff_games": po_gp,
    }
