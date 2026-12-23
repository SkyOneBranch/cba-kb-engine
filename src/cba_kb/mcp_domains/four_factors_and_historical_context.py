"""Deterministic Four Factors, Pace/ORtg/DRtg, Fatigue, Without-X & Historical Context Engine (REQ-293).

100% pure stdlib, deterministic, causal (strictly prior to target game), and
strictly enforces ``Unknown != 0`` (missing box-score inputs propagate as ``None``).
"""
from __future__ import annotations

from datetime import date
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .postgame_recap_and_injury_quality import _finite_float_or_none, _metric_of, _row_positive_minutes

__all__ = [
    "aggregate_career_totals_dedup",
    "compute_advanced_team_factors",
    "compute_historical_context_signals",
    "compute_schedule_fatigue",
    "compute_team_season_advanced_factors",
    "compute_without_star_redistribution",
    "enrich_game_with_stage61_context",
]

_CAREER_MILESTONES: Dict[str, Tuple[int, ...]] = {
    "points": tuple(range(1000, 15000, 1000)),
    "rebounds": tuple(range(1000, 8000, 1000)),
    "assists": (500, 1000, 1500, 2000, 2500, 3000),
    "three_point_made": (300, 500, 800, 1000, 1500, 2000),
}
_COUNTDOWN_WINDOWS = {"points": 35, "rebounds": 12, "assists": 10, "three_point_made": 6}
_METRIC_ZH = {
    "points": ("生涯总得分", "分"),
    "rebounds": ("生涯总篮板", "篮板"),
    "assists": ("生涯总助攻", "助攻"),
    "three_point_made": ("生涯三分命中数", "记三分"),
}
_SEASON_TOTAL_KEYS = {
    "points": ("points_total", "points"),
    "rebounds": ("rebounds_total", "rebounds"),
    "assists": ("assists_total", "assists"),
    "three_point_made": ("three_point_made_total", "three_point_made"),
}
_LOG_METRIC_KEYS = {
    "points": ("points",),
    "rebounds": ("rebounds",),
    "assists": ("assists",),
    "three_point_made": ("three_point_made", "fg3m"),
}
_BOX_FIELDS = {
    "pts": ("points",), "fgm": ("field_goals_made", "fgm"), "fga": ("field_goals_attempted", "fga"),
    "fg3m": ("three_point_made", "fg3m"), "fta": ("free_throws_attempted", "fta"),
    "oreb": ("offensive_rebounds", "oreb"), "dreb": ("defensive_rebounds", "dreb"), "tov": ("turnovers", "tov"),
}


def _parse_ymd(val: Any) -> Optional[date]:
    s = str(val or "").strip()[:10]
    if len(s) != 10:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _is_prior(gd: str, gid: str, target_date: str, target_game_id: str) -> bool:
    return gd < target_date or (gd == target_date and bool(target_game_id) and bool(gid) and gid < target_game_id)


def _log_uid(row: Mapping[str, Any]) -> str:
    return str(row.get("person_uid") or row.get("player_uid") or "").strip()


def _log_oid(row: Mapping[str, Any]) -> str:
    return str(row.get("organization_id") or row.get("team_id") or "").strip()


def _log_num(row: Mapping[str, Any], *keys: str) -> Optional[float]:
    for k in keys:
        v = _finite_float_or_none(_metric_of(row, k))
        if v is not None:
            return v
    return None


def _overtime_periods_of(match: Mapping[str, Any]) -> int:
    qs = match.get("quarter_scores")
    if isinstance(qs, Mapping):
        ot = qs.get("overtime_periods")
        if isinstance(ot, int) and not isinstance(ot, bool) and ot >= 0:
            return ot
        for k in ("home", "away"):
            arr = qs.get(k)
            if isinstance(arr, list) and len(arr) > 4:
                return len(arr) - 4
    ot_top = match.get("overtime_periods")
    return ot_top if (isinstance(ot_top, int) and not isinstance(ot_top, bool) and ot_top >= 0) else 0


def _sum_team_box(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Optional[float]]:
    if not rows:
        return {k: None for k in _BOX_FIELDS}
    out: Dict[str, Optional[float]] = {}
    for key, aliases in _BOX_FIELDS.items():
        vals = [_log_num(r, *aliases) for r in rows]
        out[key] = None if any(v is None for v in vals) else sum(v for v in vals if v is not None)
    return out


def _poss_est(box: Mapping[str, Optional[float]]) -> Optional[float]:
    fga, fta, oreb, tov = box["fga"], box["fta"], box["oreb"], box["tov"]
    if None in (fga, fta, oreb, tov):
        return None
    raw = float(fga) + 0.44 * float(fta) - float(oreb) + float(tov)
    return round(raw, 2) if (raw > 0.0 and math.isfinite(raw)) else None


def _side_factors(
    box: Mapping[str, Optional[float]],
    opp_box: Mapping[str, Optional[float]],
    score: Optional[float],
    opp_score: Optional[float],
) -> Dict[str, Any]:
    fgm, fga, fg3m, fta, oreb, tov = box["fgm"], box["fga"], box["fg3m"], box["fta"], box["oreb"], box["tov"]
    opp_dreb = opp_box["dreb"]
    poss, opp_poss = _poss_est(box), _poss_est(opp_box)
    efg = round((fgm + 0.5 * fg3m) / fga, 4) if (fgm is not None and fg3m is not None and fga is not None and fga > 0) else None
    tov_pct = round(tov / poss, 4) if (tov is not None and poss is not None and poss > 0) else None
    oreb_pct = round(oreb / (oreb + opp_dreb), 4) if (oreb is not None and opp_dreb is not None and (oreb + opp_dreb) > 0) else None
    ft_rate = round(fta / fga, 4) if (fta is not None and fga is not None and fga > 0) else None
    pts_val = score if score is not None else box["pts"]
    opp_pts = opp_score if opp_score is not None else opp_box["pts"]
    ortg = round(pts_val / poss * 100.0, 1) if (pts_val is not None and poss is not None and poss > 0) else None
    drtg = round(opp_pts / opp_poss * 100.0, 1) if (opp_pts is not None and opp_poss is not None and opp_poss > 0) else None
    net_rtg = round(ortg - drtg, 1) if (ortg is not None and drtg is not None) else None
    complete = all(x is not None for x in (poss, ortg, drtg, efg, tov_pct, oreb_pct, ft_rate))
    return {
        "possessions_est": poss, "ortg": ortg, "drtg": drtg, "net_rtg": net_rtg,
        "efg_pct": efg, "tov_pct": tov_pct, "oreb_pct": oreb_pct, "ft_rate": ft_rate,
        "data_completeness": "COMPLETE" if complete else "PARTIAL",
    }


def compute_advanced_team_factors(
    match: Mapping[str, Any],
    game_logs: Sequence[Mapping[str, Any]],
    *,
    home_name: str = "",
    away_name: str = "",
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Compute Dean Oliver Four Factors, Pace (40 + 5*OT), ORtg/DRtg/NetRtg and AFUs."""
    if str(match.get("status") or "").strip().upper() != "FINAL":
        return None, []
    gid = str(match.get("game_id") or "").strip()
    h_oid, a_oid = str(match.get("home_org_id") or "").strip(), str(match.get("away_org_id") or "").strip()
    if not gid or not h_oid or not a_oid:
        return None, []

    h_logs = [r for r in game_logs if isinstance(r, Mapping) and str(r.get("game_id") or "").strip() == gid and _log_oid(r) == h_oid]
    a_logs = [r for r in game_logs if isinstance(r, Mapping) and str(r.get("game_id") or "").strip() == gid and _log_oid(r) == a_oid]
    ot = _overtime_periods_of(match)
    game_minutes = 40 + 5 * ot
    h_box, a_box = _sum_team_box(h_logs), _sum_team_box(a_logs)
    h_fac = _side_factors(h_box, a_box, _finite_float_or_none(match.get("home_score")), _finite_float_or_none(match.get("away_score")))
    a_fac = _side_factors(a_box, h_box, _finite_float_or_none(match.get("away_score")), _finite_float_or_none(match.get("home_score")))

    hp, ap = h_fac["possessions_est"], a_fac["possessions_est"]
    game_poss = round(0.5 * (hp + ap), 2) if (hp is not None and ap is not None) else None
    pace_40 = round(game_poss * (40.0 / float(game_minutes)), 1) if (game_poss is not None and game_minutes > 0) else None
    h_disp = home_name or str(match.get("home_team_name") or h_oid)
    a_disp = away_name or str(match.get("away_team_name") or a_oid)

    parts: List[str] = []
    if pace_40 is not None:
        parts.append(f"40分钟节奏{pace_40}回合")
    if h_fac["ortg"] is not None and a_fac["ortg"] is not None:
        parts.append(f"{h_disp}进攻效率{h_fac['ortg']}/{a_disp}{a_fac['ortg']}")
    if h_fac["efg_pct"] is not None and a_fac["efg_pct"] is not None:
        parts.append(f"有效命中率{round(h_fac['efg_pct'] * 100, 1)}%比{round(a_fac['efg_pct'] * 100, 1)}%")
    if h_fac["tov_pct"] is not None and a_fac["tov_pct"] is not None:
        parts.append(f"失误率{round(h_fac['tov_pct'] * 100, 1)}%比{round(a_fac['tov_pct'] * 100, 1)}%")
    summary_zh = "；".join(parts) if parts else f"{h_disp}与{a_disp}部分高阶统计缺失"

    payload: Dict[str, Any] = {
        "game_minutes": game_minutes, "overtime_periods": ot, "game_possessions": game_poss,
        "pace_40": pace_40, "home": h_fac, "away": a_fac, "four_factors_summary_zh": summary_zh,
    }
    afus: List[Dict[str, Any]] = []
    if pace_40 is not None:
        afus.append({
            "entity_id": f"{h_oid}:{a_oid}", "entity_name": f"{h_disp}对阵{a_disp}",
            "metric_family": "advanced_team_factors.pace_40", "numeric_value": pace_40, "numbers": [pace_40],
            "canonical_phrase_zh": f"{h_disp}对阵{a_disp}40分钟节奏{pace_40}回合",
            "accepted_variants_zh": [f"节奏{pace_40}回合", f"40分钟节奏{pace_40}"], "game_id": gid,
        })
    for oid, nm, fac in ((h_oid, h_disp, h_fac), (a_oid, a_disp, a_fac)):
        if fac["ortg"] is not None:
            afus.append({
                "entity_id": oid, "entity_name": nm, "metric_family": "advanced_team_factors.ortg",
                "numeric_value": fac["ortg"], "numbers": [fac["ortg"]], "canonical_phrase_zh": f"{nm}进攻效率{fac['ortg']}",
                "accepted_variants_zh": [f"{nm}ORtg{fac['ortg']}", f"{nm}百回合得分{fac['ortg']}"], "game_id": gid,
            })
        if fac["efg_pct"] is not None:
            pct = round(fac["efg_pct"] * 100.0, 1)
            afus.append({
                "entity_id": oid, "entity_name": nm, "metric_family": "four_factors.efg_pct",
                "numeric_value": fac["efg_pct"], "numbers": [fac["efg_pct"], pct], "canonical_phrase_zh": f"{nm}有效命中率{pct}%",
                "accepted_variants_zh": [f"{nm}eFG%{pct}%", f"有效命中率{pct}%"], "game_id": gid,
            })
    return payload, afus


def _side_fatigue(
    all_matches: Sequence[Mapping[str, Any]],
    org_id: str,
    target_date_str: str,
    target_game_id: str,
    season: str,
    *,
    is_road_target: bool,
) -> Dict[str, Any]:
    t_dt = _parse_ymd(target_date_str)
    prior: List[Tuple[str, str, date, bool]] = []
    for m in all_matches:
        if not isinstance(m, Mapping) or str(m.get("status") or "").strip().upper() != "FINAL":
            continue
        if season and str(m.get("season") or "").strip() != season:
            continue
        h_id, a_id = str(m.get("home_org_id") or "").strip(), str(m.get("away_org_id") or "").strip()
        if org_id not in (h_id, a_id):
            continue
        gd, gid = str(m.get("game_date") or "").strip()[:10], str(m.get("game_id") or "").strip()
        dt = _parse_ymd(gd)
        if dt is not None and _is_prior(gd, gid, target_date_str, target_game_id):
            prior.append((gd, gid, dt, a_id == org_id))
    prior.sort(key=lambda x: (x[0], x[1]))
    if not prior or t_dt is None:
        return {"rest_days": None, "is_back_to_back": False, "games_in_last_5d": 1, "games_in_last_7d": 1, "consecutive_road_games": 1 if is_road_target else 0}
    rest_days = max(0, (t_dt - prior[-1][2]).days - 1)
    road_streak = 0
    if is_road_target:
        road_streak = 1
        for _, _, _, was_road in reversed(prior):
            if was_road:
                road_streak += 1
            else:
                break
    return {
        "rest_days": rest_days,
        "is_back_to_back": rest_days == 0,
        "games_in_last_5d": 1 + sum(1 for _, _, dt, _ in prior if 0 <= (t_dt - dt).days <= 4),
        "games_in_last_7d": 1 + sum(1 for _, _, dt, _ in prior if 0 <= (t_dt - dt).days <= 6),
        "consecutive_road_games": road_streak,
    }


def compute_schedule_fatigue(
    all_matches: Sequence[Mapping[str, Any]],
    *,
    home_oid: str,
    away_oid: str,
    target_date: str,
    target_game_id: str,
    season: str,
    home_name: str = "",
    away_name: str = "",
) -> Dict[str, Any]:
    """Compute causal rest days, B2B, 5d/7d density, and road trip fatigue for both teams."""
    h_fat = _side_fatigue(all_matches, home_oid, target_date, target_game_id, season, is_road_target=False)
    a_fat = _side_fatigue(all_matches, away_oid, target_date, target_game_id, season, is_road_target=True)
    h_disp, a_disp = home_name or home_oid, away_name or away_oid
    tags: List[str] = []
    for nm, f in ((h_disp, h_fat), (a_disp, a_fat)):
        sub = []
        if f["is_back_to_back"]:
            sub.append("背靠背")
        if f["games_in_last_5d"] >= 3:
            sub.append(f"5天{f['games_in_last_5d']}赛")
        if f["consecutive_road_games"] >= 3:
            sub.append(f"连续第{f['consecutive_road_games']}场客场")
        if sub:
            tags.append(f"{nm}（{'、'.join(sub)}）")
    return {"home": h_fat, "away": a_fat, "fatigue_summary_zh": "；".join(tags) if tags else f"{h_disp}与{a_disp}赛程体能均处于常规节奏"}


def compute_without_star_redistribution(
    dataset: Any,
    match: Mapping[str, Any],
    *,
    target_date: str,
    target_game_id: str,
    season: str,
    absent_items: Sequence[Mapping[str, Any]],
    home_name: str = "",
    away_name: str = "",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Compute deterministic Without-X teammate usage/scoring surges (G_on >= 3, G_off >= 2)."""
    if not absent_items:
        return [], []
    h_oid, a_oid = str(match.get("home_org_id") or "").strip(), str(match.get("away_org_id") or "").strip()
    name_by_oid = {h_oid: home_name or h_oid, a_oid: away_name or a_oid}
    prior_gids_by_team: Dict[str, Set[str]] = {h_oid: set(), a_oid: set()}
    for m in getattr(dataset, "match_results", ()) or ():
        if not isinstance(m, Mapping) or str(m.get("status") or "").strip().upper() != "FINAL":
            continue
        if season and str(m.get("season") or "").strip() != season:
            continue
        gd, gid = str(m.get("game_date") or "").strip()[:10], str(m.get("game_id") or "").strip()
        if not gid or not _is_prior(gd, gid, target_date, target_game_id):
            continue
        for k in ("home_org_id", "away_org_id"):
            oid = str(m.get(k) or "").strip()
            if oid in prior_gids_by_team:
                prior_gids_by_team[oid].add(gid)

    logs_by_tp: Dict[Tuple[str, str], Dict[str, Mapping[str, Any]]] = {}
    player_names: Dict[str, str] = {}
    for gl in getattr(dataset, "game_logs", ()) or ():
        if not isinstance(gl, Mapping) or (season and str(gl.get("season") or "").strip() != season):
            continue
        oid, gid, uid = _log_oid(gl), str(gl.get("game_id") or "").strip(), _log_uid(gl)
        if oid in prior_gids_by_team and gid in prior_gids_by_team[oid] and uid and _row_positive_minutes(gl):
            logs_by_tp.setdefault((oid, uid), {})[gid] = gl
            if gl.get("player_name"):
                player_names[uid] = str(gl["player_name"]).strip()

    results: List[Dict[str, Any]] = []
    afus: List[Dict[str, Any]] = []
    seen_stars: Set[Tuple[str, str]] = set()
    for item in absent_items:
        star_uid, oid = str(item.get("person_uid") or "").strip(), str(item.get("organization_id") or "").strip()
        if not star_uid or oid not in prior_gids_by_team or (oid, star_uid) in seen_stars:
            continue
        seen_stars.add((oid, star_uid))
        team_gids = prior_gids_by_team[oid]
        on_gids = set(logs_by_tp.get((oid, star_uid), ())) & team_gids
        off_gids = team_gids - on_gids
        if len(on_gids) < 3 or len(off_gids) < 2:
            continue

        beneficiaries: List[Dict[str, Any]] = []
        for (t_oid, mate_uid), gmap in logs_by_tp.items():
            if t_oid != oid or mate_uid == star_uid:
                continue
            m_on = [gmap[g] for g in on_gids if g in gmap]
            m_off = [gmap[g] for g in off_gids if g in gmap]
            if len(m_on) < 2 or len(m_off) < 2:
                continue
            pts_on = [v for r in m_on if (v := _log_num(r, "points")) is not None]
            pts_off = [v for r in m_off if (v := _log_num(r, "points")) is not None]
            fga_on = [v for r in m_on if (v := _log_num(r, "field_goals_attempted", "fga")) is not None]
            fga_off = [v for r in m_off if (v := _log_num(r, "field_goals_attempted", "fga")) is not None]
            if not pts_on or not pts_off:
                continue
            ppg_on, ppg_off = round(sum(pts_on) / len(pts_on), 1), round(sum(pts_off) / len(pts_off), 1)
            ppg_delta = round(ppg_off - ppg_on, 1)
            fga_avg_on = round(sum(fga_on) / len(fga_on), 1) if fga_on else None
            fga_avg_off = round(sum(fga_off) / len(fga_off), 1) if fga_off else None
            fga_delta = round(fga_avg_off - fga_avg_on, 1) if (fga_avg_on is not None and fga_avg_off is not None) else 0.0
            if ppg_delta < 3.0 and fga_delta < 2.5:
                continue
            med_pts_delta = sorted(pts_off)[len(pts_off) // 2] - sorted(pts_on)[len(pts_on) // 2]
            med_fga_delta = (sorted(fga_off)[len(fga_off) // 2] - sorted(fga_on)[len(fga_on) // 2]) if (fga_on and fga_off) else 0.0
            if med_pts_delta < 2.0 and med_fga_delta < 2.0:
                continue
            mate_nm = player_names.get(mate_uid) or (dataset._person_display_name(mate_uid) if hasattr(dataset, "_person_display_name") else mate_uid)
            beneficiaries.append({
                "person_uid": mate_uid, "player_name": mate_nm, "games_with_star": len(m_on), "games_without_star": len(m_off),
                "ppg_with_star": ppg_on, "ppg_without_star": ppg_off, "ppg_delta": ppg_delta,
                "fga_with_star": fga_avg_on, "fga_without_star": fga_avg_off, "fga_delta": fga_delta,
            })
        if not beneficiaries:
            continue
        beneficiaries.sort(key=lambda b: (-float(b["ppg_delta"]), -float(b["fga_delta"]), str(b["person_uid"])))
        beneficiaries = beneficiaries[:3]
        star_nm = str(item.get("player_name") or player_names.get(star_uid) or star_uid)
        team_nm = str(item.get("team_name") or name_by_oid.get(oid) or oid)
        top_b = beneficiaries[0]
        sum_zh = f"{team_nm}在{star_nm}缺阵的{len(off_gids)}场中（在场{len(on_gids)}场），{top_b['player_name']}场均得分由{top_b['ppg_with_star']}升至{top_b['ppg_without_star']}（+{top_b['ppg_delta']}分）"
        results.append({
            "organization_id": oid, "team_name": team_nm, "absent_person_uid": star_uid, "absent_player_name": star_nm,
            "games_with_star": len(on_gids), "games_without_star": len(off_gids), "beneficiaries": beneficiaries, "summary_zh": sum_zh,
        })
        afus.append({
            "entity_id": top_b["person_uid"], "entity_name": top_b["player_name"],
            "metric_family": "without_star_redistribution.ppg_delta", "numeric_value": top_b["ppg_delta"], "numbers": [top_b["ppg_with_star"], top_b["ppg_without_star"], top_b["ppg_delta"]],
            "canonical_phrase_zh": sum_zh, "accepted_variants_zh": [f"{top_b['player_name']}场均增幅+{top_b['ppg_delta']}分"], "game_id": target_game_id,
        })
    return results, afus


def aggregate_career_totals_dedup(
    season_stats: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    *,
    person_uid: str,
    target_season: str,
    cutoff_date: str,
    cutoff_game_id: str = "",
    match_type: str = "REGULAR",
) -> Dict[str, Any]:
    """Aggregate career totals strictly deduplicated by (season, match_type); never double-count target_season."""
    mt_norm = str(match_type or "REGULAR").strip().upper()
    prior_by_key: Dict[Tuple[str, str], Mapping[str, Any]] = {}
    for row in season_stats or ():
        if not isinstance(row, Mapping) or str(row.get("person_uid") or row.get("player_uid") or "").strip() != person_uid:
            continue
        r_season, r_mt = str(row.get("season") or "").strip(), str(row.get("match_type") or "REGULAR").strip().upper()
        if not r_season or r_mt != mt_norm or r_season >= target_season:
            continue
        key = (r_season, r_mt)
        if key not in prior_by_key or (prior_by_key[key].get("season_totals") is None and row.get("season_totals") is not None):
            prior_by_key[key] = row

    prior_totals = {m: 0 for m in _SEASON_TOTAL_KEYS}
    career_complete = True
    prior_seasons_counted: List[str] = []
    for (r_season, _), row in sorted(prior_by_key.items()):
        st = row.get("season_totals")
        if not isinstance(st, Mapping):
            career_complete = False
            continue
        vals: Dict[str, int] = {}
        for m, aliases in _SEASON_TOTAL_KEYS.items():
            fv = next((v for a in aliases if (v := _finite_float_or_none(st.get(a))) is not None), None)
            if fv is None:
                career_complete = False
                vals = {}
                break
            vals[m] = int(round(fv))
        if vals:
            for m, v in vals.items():
                prior_totals[m] += v
            prior_seasons_counted.append(r_season)

    before_cur, in_cur = {m: 0 for m in _SEASON_TOTAL_KEYS}, {m: 0 for m in _SEASON_TOTAL_KEYS}
    seen_gids: Set[str] = set()
    for gl in game_logs or ():
        if not isinstance(gl, Mapping) or _log_uid(gl) != person_uid:
            continue
        if str(gl.get("season") or "").strip() != target_season or str(gl.get("match_type") or "REGULAR").strip().upper() != mt_norm:
            continue
        gid, gd = str(gl.get("game_id") or "").strip(), str(gl.get("game_date") or "").strip()[:10]
        if not gid or gid in seen_gids:
            continue
        seen_gids.add(gid)
        bucket = in_cur if (cutoff_game_id and gid == cutoff_game_id) else (before_cur if _is_prior(gd, gid, cutoff_date, cutoff_game_id) else None)
        if bucket is None:
            continue
        for m, aliases in _LOG_METRIC_KEYS.items():
            v = _log_num(gl, *aliases)
            if v is not None:
                bucket[m] += int(round(v))

    before_totals = {m: prior_totals[m] + before_cur[m] for m in _SEASON_TOTAL_KEYS}
    return {
        "person_uid": person_uid, "career_totals_complete": career_complete, "prior_seasons_counted": prior_seasons_counted,
        "before_totals": before_totals, "after_totals": {m: before_totals[m] + in_cur[m] for m in _SEASON_TOTAL_KEYS},
        "current_game_totals": in_cur,
    }


def compute_historical_context_signals(
    dataset: Any,
    match: Mapping[str, Any],
    *,
    target_date: str,
    target_game_id: str,
    season: str,
    home_name: str = "",
    away_name: str = "",
) -> List[Dict[str, Any]]:
    """Compute 10-year historical & career milestone signals with strict anti-double-counting."""
    signals: List[Dict[str, Any]] = []
    status = str(match.get("status") or "").strip().upper()
    h_oid, a_oid = str(match.get("home_org_id") or "").strip(), str(match.get("away_org_id") or "").strip()
    h_disp, a_disp = home_name or str(match.get("home_team_name") or h_oid), away_name or str(match.get("away_team_name") or a_oid)
    season_stats, game_logs, all_matches = getattr(dataset, "season_stats", ()) or (), getattr(dataset, "game_logs", ()) or (), getattr(dataset, "match_results", ()) or ()

    if status == "FINAL":
        cur_logs = [gl for gl in game_logs if isinstance(gl, Mapping) and str(gl.get("game_id") or "").strip() == target_game_id]
        for gl in cur_logs:
            uid = _log_uid(gl)
            if not uid:
                continue
            pnm = str(gl.get("player_name") or (dataset._person_display_name(uid) if hasattr(dataset, "_person_display_name") else uid))
            agg = aggregate_career_totals_dedup(season_stats, game_logs, person_uid=uid, target_season=season, cutoff_date=target_date, cutoff_game_id=target_game_id)
            if agg["career_totals_complete"]:
                for metric, thresholds in _CAREER_MILESTONES.items():
                    b_val, a_val = agg["before_totals"][metric], agg["after_totals"][metric]
                    for thr in thresholds:
                        if b_val < thr <= a_val:
                            m_zh, unit = _METRIC_ZH[metric]
                            signals.append({
                                "code": "CAREER_MILESTONE_REACHED",
                                "summary_zh": f"{pnm}{m_zh}突破{thr}{unit}大关（赛前{b_val}→赛后{a_val}）",
                                "details": {"person_uid": uid, "player_name": pnm, "metric": metric, "before_total": b_val, "after_total": a_val, "threshold": thr, "career_totals_complete": True},
                            })
            prior_p = [r for r in game_logs if isinstance(r, Mapping) and _log_uid(r) == uid and str(r.get("season") or "").strip() == season and _is_prior(str(r.get("game_date") or "")[:10], str(r.get("game_id") or "").strip(), target_date, target_game_id)]
            if prior_p:
                for m_key, floor_val, unit in (("points", 25, "分"), ("rebounds", 14, "篮板"), ("assists", 10, "助攻")):
                    cur_v = _log_num(gl, m_key)
                    prev_vals = [v for r in prior_p if (v := _log_num(r, m_key)) is not None]
                    if cur_v is not None and cur_v >= floor_val and prev_vals and cur_v > max(prev_vals):
                        signals.append({
                            "code": "PLAYER_SEASON_HIGH", "summary_zh": f"{pnm}砍下本赛季个人新高{int(round(cur_v))}{unit}",
                            "details": {"person_uid": uid, "player_name": pnm, "metric": m_key, "value": int(round(cur_v)), "prior_high": int(round(max(prev_vals)))},
                        })

        for oid, nm, score_raw in ((h_oid, h_disp, match.get("home_score")), (a_oid, a_disp, match.get("away_score"))):
            sc = _finite_float_or_none(score_raw)
            if sc is None:
                continue
            season_highs: Dict[str, float] = {}
            for m in all_matches:
                if not isinstance(m, Mapping) or str(m.get("status") or "").strip().upper() != "FINAL":
                    continue
                ms = str(m.get("season") or "").strip()
                if not ms or ms > season or (ms == season and not _is_prior(str(m.get("game_date") or "")[:10], str(m.get("game_id") or "").strip(), target_date, target_game_id)):
                    continue
                msc = _finite_float_or_none(m.get("home_score")) if str(m.get("home_org_id") or "").strip() == oid else (_finite_float_or_none(m.get("away_score")) if str(m.get("away_org_id") or "").strip() == oid else None)
                if msc is not None:
                    season_highs[ms] = max(season_highs.get(ms, -1.0), msc)
            if season not in season_highs or sc <= season_highs[season]:
                continue
            since_season = season
            for prev_s in sorted((s for s in season_highs if s < season), reverse=True):
                if sc > season_highs[prev_s]:
                    since_season = prev_s
                else:
                    break
            if since_season < season:
                signals.append({
                    "code": "TEAM_HISTORICAL_EXTREME",
                    "summary_zh": f"{nm}单场轰下{int(round(sc))}分，刷新自{since_season}赛季以来单场得分新高",
                    "details": {"organization_id": oid, "team_name": nm, "metric": "points", "value": int(round(sc)), "since_season": since_season},
                })
    else:
        seen_u: Set[str] = set()
        candidates: List[Tuple[str, str]] = []
        for gl in game_logs:
            if isinstance(gl, Mapping) and str(gl.get("season") or "").strip() == season and _log_oid(gl) in (h_oid, a_oid):
                uid = _log_uid(gl)
                if uid and uid not in seen_u:
                    seen_u.add(uid)
                    candidates.append((uid, str(gl.get("player_name") or uid)))
        for uid, pnm in sorted(candidates):
            agg = aggregate_career_totals_dedup(season_stats, game_logs, person_uid=uid, target_season=season, cutoff_date=target_date, cutoff_game_id=target_game_id)
            if not agg["career_totals_complete"]:
                continue
            for metric, thresholds in _CAREER_MILESTONES.items():
                cur_val, win = agg["before_totals"][metric], _COUNTDOWN_WINDOWS[metric]
                for thr in thresholds:
                    if 0 < (thr - cur_val) <= win:
                        m_zh, unit = _METRIC_ZH[metric]
                        signals.append({
                            "code": "CAREER_MILESTONE_COUNTDOWN",
                            "summary_zh": f"{pnm}{m_zh}达{cur_val}{unit}，距{thr}{unit}里程碑仅差{thr - cur_val}{unit}",
                            "details": {"person_uid": uid, "player_name": pnm, "metric": metric, "current_total": cur_val, "remaining": thr - cur_val, "threshold": thr, "career_totals_complete": True},
                        })
                        break
    return signals


def compute_team_season_advanced_factors(dataset: Any, org_id: str, season: Optional[str] = None) -> Dict[str, Any]:
    """Aggregate season-level Four Factors, Pace_40, and ORtg/DRtg/NetRtg for a club."""
    game_logs = getattr(dataset, "game_logs", ()) or ()
    keys = ("pace_40", "ortg", "drtg", "net_rtg", "efg_pct", "tov_pct", "oreb_pct", "ft_rate")
    buckets: Dict[str, List[float]] = {k: [] for k in keys}
    sampled = 0
    for m in getattr(dataset, "match_results", ()) or ():
        if not isinstance(m, Mapping) or str(m.get("status") or "").strip().upper() != "FINAL":
            continue
        if season and str(m.get("season") or "").strip() != season:
            continue
        h_oid, a_oid = str(m.get("home_org_id") or "").strip(), str(m.get("away_org_id") or "").strip()
        if org_id not in (h_oid, a_oid):
            continue
        adv, _ = compute_advanced_team_factors(m, game_logs)
        if not adv:
            continue
        side = adv["home"] if h_oid == org_id else adv["away"]
        sampled += 1
        if adv.get("pace_40") is not None:
            buckets["pace_40"].append(float(adv["pace_40"]))
        for k in keys[1:]:
            if side.get(k) is not None:
                buckets[k].append(float(side[k]))
    return {
        "organization_id": org_id, "season": season, "games_sampled": sampled,
        **{k: (round(sum(buckets[k]) / len(buckets[k]), 1 if k in ("pace_40", "ortg", "drtg", "net_rtg") else 4) if buckets[k] else None) for k in keys},
    }


def enrich_game_with_stage61_context(
    dataset: Any,
    match: Mapping[str, Any],
    game_row: Dict[str, Any],
    *,
    target_date: str,
    season: str,
    home_name: str = "",
    away_name: str = "",
) -> Dict[str, Any]:
    """Attach REQ-293 Stage 6.1 semantic fields & AFUs onto a daily_slate or game_dossier dict."""
    gid = str(match.get("game_id") or game_row.get("game_id") or "").strip()
    h_oid = str(match.get("home_org_id") or game_row.get("home_org_id") or "").strip()
    a_oid = str(match.get("away_org_id") or game_row.get("away_org_id") or "").strip()
    h_disp = home_name or str(game_row.get("home_team_name") or match.get("home_team_name") or h_oid)
    a_disp = away_name or str(game_row.get("away_team_name") or match.get("away_team_name") or a_oid)

    adv, adv_afus = compute_advanced_team_factors(match, getattr(dataset, "game_logs", ()) or (), home_name=h_disp, away_name=a_disp)
    fatigue = compute_schedule_fatigue(getattr(dataset, "match_results", ()) or (), home_oid=h_oid, away_oid=a_oid, target_date=target_date, target_game_id=gid, season=season, home_name=h_disp, away_name=a_disp)
    absent_items = [
        it for sig in (game_row.get("news_value_signals") or ()) if isinstance(sig, Mapping) and sig.get("code") == "KEY_INJURY_MATCHUP"
        for it in ((sig.get("details") or {}).get("injuries_and_absences") or ()) if isinstance(it, Mapping)
    ]
    redist, redist_afus = compute_without_star_redistribution(dataset, match, target_date=target_date, target_game_id=gid, season=season, absent_items=absent_items, home_name=h_disp, away_name=a_disp)
    hist_sigs = compute_historical_context_signals(dataset, match, target_date=target_date, target_game_id=gid, season=season, home_name=h_disp, away_name=a_disp)

    game_row["advanced_team_factors"] = adv
    game_row["schedule_fatigue"] = fatigue
    game_row["without_star_redistribution"] = redist
    game_row["historical_context_signals"] = hist_sigs
    if adv_afus or redist_afus:
        existing = list(game_row.get("atomic_fact_units") or [])
        seen = {(u.get("entity_id"), u.get("metric_family"), u.get("game_id")) for u in existing if isinstance(u, Mapping)}
        for u in (*adv_afus, *redist_afus):
            k = (u.get("entity_id"), u.get("metric_family"), u.get("game_id"))
            if k not in seen:
                seen.add(k)
                existing.append(u)
        game_row["atomic_fact_units"] = existing
    return game_row
