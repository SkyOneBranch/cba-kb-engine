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
        if not isinstance(row, Mapping):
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
    metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
    pts = _stat_num(dict(metrics), dict(row), "points")
    reb = _stat_num(dict(metrics), dict(row), "rebounds")
    ast = _stat_num(dict(metrics), dict(row), "assists")
    stl = _stat_num(dict(metrics), dict(row), "steals")
    blk = _stat_num(dict(metrics), dict(row), "blocks")
    tov = _stat_num(dict(metrics), dict(row), "turnovers")
    fgm = _stat_num(dict(metrics), dict(row), "field_goals_made")
    fga = _stat_num(dict(metrics), dict(row), "field_goals_attempted")
    fg3m = _stat_num(dict(metrics), dict(row), "three_point_made")
    fg3a = _stat_num(dict(metrics), dict(row), "three_point_attempted")
    ftm = _stat_num(dict(metrics), dict(row), "free_throws_made")
    fta = _stat_num(dict(metrics), dict(row), "free_throws_attempted")
    mins = _stat_num(dict(metrics), dict(row), "minutes_played")
    return {
        "person_uid": uid,
        "person_id": uid,
        "player_name": str(row.get("player_name") or "").strip(),
        "team_id": str(row.get("team_id") or "").strip(),
        "minutes": _num_val(mins),
        "pts": _num_val(pts),
        "reb": _num_val(reb),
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
    for k in ("pts", "reb", "ast", "stl", "blk", "tov", "fg3m", "fg3a", "ftm", "fta"):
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


def compute_causal_game_analytics(
    target_match: Mapping[str, Any],
    all_matches: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    standings: Sequence[Mapping[str, Any]],
    *,
    organizations: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compute causal angle_candidates[], team_totals, boxscore, top_players, and authoritative_claims_index."""
    team_lookup = build_team_org_resolver(organizations)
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

    boxscore, top_players = compute_boxscore_and_top_players(
        target_match, game_logs, organizations=organizations, team_lookup=team_lookup, top_k=3,
    )
    team_totals = compute_game_team_totals(
        target_match, game_logs, organizations=organizations, team_lookup=team_lookup,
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

    # Causal match list: strictly <= (target_date, target_gid) within same season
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
    for sr in standings or ():
        if not isinstance(sr, Mapping):
            continue
        sr_season = str(sr.get("season") or "").strip()
        if target_season and sr_season and sr_season != target_season:
            continue
        sr_as_of = str(sr.get("as_of_date") or sr.get("observed_until") or sr.get("snapshot_date") or "").strip()[:10]
        if target_date and sr_as_of and sr_as_of > target_date:
            continue
        oid = str(sr.get("organization_id") or "").strip()
        if oid:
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
    match_date_by_gid = {
        str(mr.get("game_id") or "").strip(): str(mr.get("game_date") or "").strip()
        for mr in all_matches or ()
        if isinstance(mr, Mapping) and str(mr.get("game_id") or "").strip() and str(mr.get("game_date") or "").strip()
    }
    prior_max_pts: Dict[str, Tuple[int, float]] = {}
    for row in game_logs or ():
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
        metrics = row.get("metrics") if isinstance(row.get("metrics"), Mapping) else {}
        pts = _stat_num(dict(metrics), dict(row), "points")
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
        kp = compute_match_key_players(mr, game_logs, top_k=1, organizations=organizations, resolver=team_lookup)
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
