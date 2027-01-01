"""Deterministic Four Factors, Pace/ORtg/DRtg, Fatigue, Without-X & Historical Context Engine (REQ-293).
100% pure stdlib, deterministic, causal (strictly prior to target game), tier-isolated
(never leaks internal_full into public views), and strictly enforces ``Unknown != 0``.
"""
from __future__ import annotations

from datetime import date
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .postgame_recap_and_injury_quality import _finite_float_or_none, _metric_of, _row_positive_minutes
from .tier_guardrails import stat_visible_to_tier

__all__ = ["aggregate_career_totals_dedup", "compute_advanced_team_factors", "compute_historical_context_signals", "compute_schedule_fatigue", "compute_team_season_advanced_factors", "compute_without_star_redistribution", "enrich_game_with_stage61_context"]

_CAREER_MILESTONES: Dict[str, Tuple[int, ...]] = {"points": (5000, 6000, 7000, 8000, 9000, 10000, 11000, 12000), "rebounds": (2000, 3000, 4000, 5000), "assists": (1000, 1500, 2000, 2500), "three_point_made": (500, 800, 1000, 1200)}
_COUNTDOWN_WINDOWS = {"points": 25, "rebounds": 12, "assists": 10, "three_point_made": 5}
_METRIC_ZH = {"points": ("生涯总得分", "分"), "rebounds": ("生涯总篮板", "篮板"), "assists": ("生涯总助攻", "助攻"), "three_point_made": ("生涯三分命中数", "记三分"),}
_CORE_COMPLETE_METRICS = ("points", "rebounds", "assists", "three_point_made")
_SEASON_TOTAL_KEYS = {"points": ("points_total", "points"), "rebounds": ("rebounds_total", "rebounds"), "assists": ("assists_total", "assists"), "three_point_made": ("tpm_total", "three_point_made_total", "three_point_made"), "steals": ("steals_total", "steals"), "blocks": ("blocks_total", "blocks"), "games_played": ("games_played", "games")}
_LOG_METRIC_KEYS = {"points": ("points",), "rebounds": ("rebounds",), "assists": ("assists",), "three_point_made": ("three_point_made", "fg3m", "tpm"), "steals": ("steals", "stl"), "blocks": ("blocks", "blk")}
_BOX_FIELDS = {"pts": ("points",), "fgm": ("field_goals_made", "fgm"), "fga": ("field_goals_attempted", "fga"), "fg3m": ("three_point_made", "fg3m"), "fta": ("free_throws_attempted", "fta"), "oreb": ("offensive_rebounds", "oreb"), "dreb": ("defensive_rebounds", "dreb"), "tov": ("turnovers", "tov")}
_HIST_WEIGHTS = {"CAREER_MILESTONE_REACHED": 18, "TEAM_HISTORICAL_EXTREME": 14, "CAREER_MILESTONE_COUNTDOWN": 12, "PLAYER_SEASON_HIGH": 10, "TEAM_SEASON_EXTREME": 8,}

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

def _match_sort_time(m: Mapping[str, Any]) -> str:
    return str(m.get("tipoff_at") or m.get("scheduled_at") or m.get("schedule_time") or m.get("start_time") or "").strip()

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

def _vis_filter(rows: Sequence[Mapping[str, Any]], tier: str) -> List[Mapping[str, Any]]:
    return [r for r in (rows or ()) if isinstance(r, Mapping) and stat_visible_to_tier(r, tier)]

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

def _poss_est_raw(box: Mapping[str, Optional[float]]) -> Optional[float]:
    fga, fta, oreb, tov = box["fga"], box["fta"], box["oreb"], box["tov"]
    if None in (fga, fta, oreb, tov) or float(fga) <= 0.0:
        return None
    raw = float(fga) + 0.44 * float(fta) - float(oreb) + float(tov)
    return raw if (raw > 0.0 and math.isfinite(raw)) else None

def _side_factors(box: Mapping[str, Optional[float]], opp_box: Mapping[str, Optional[float]], score: Optional[float], opp_score: Optional[float]) -> Tuple[Dict[str, Any], Optional[float]]:
    fgm, fga, fg3m, fta, oreb, tov = box["fgm"], box["fga"], box["fg3m"], box["fta"], box["oreb"], box["tov"]
    opp_dreb = opp_box["dreb"]
    poss_raw, opp_poss_raw = _poss_est_raw(box), _poss_est_raw(opp_box)
    poss = round(poss_raw, 2) if poss_raw is not None else None
    efg = round((fgm + 0.5 * fg3m) / fga, 4) if (fgm is not None and fg3m is not None and fga is not None and fga > 0) else None
    tov_pct = round(tov / poss_raw, 4) if (tov is not None and poss_raw is not None and poss_raw > 0) else None
    oreb_pct = round(oreb / (oreb + opp_dreb), 4) if (oreb is not None and opp_dreb is not None and (oreb + opp_dreb) > 0) else None
    ft_rate = round(fta / fga, 4) if (fta is not None and fga is not None and fga > 0) else None
    pts_val = score if score is not None else box["pts"]
    opp_pts = opp_score if opp_score is not None else opp_box["pts"]
    ortg = round(pts_val / poss_raw * 100.0, 1) if (pts_val is not None and poss_raw is not None and poss_raw > 0) else None
    drtg = round(opp_pts / opp_poss_raw * 100.0, 1) if (opp_pts is not None and opp_poss_raw is not None and opp_poss_raw > 0) else None
    net_rtg = round(ortg - drtg, 1) if (ortg is not None and drtg is not None) else None
    complete = all(x is not None for x in (poss, ortg, drtg, efg, tov_pct, oreb_pct, ft_rate))
    return {"possessions_est": poss, "ortg": ortg, "drtg": drtg, "net_rtg": net_rtg, "efg_pct": efg, "tov_pct": tov_pct, "oreb_pct": oreb_pct, "ft_rate": ft_rate, "data_completeness": "COMPLETE" if complete else "PARTIAL"}, poss_raw

def compute_advanced_team_factors(match: Mapping[str, Any], game_logs: Sequence[Mapping[str, Any]], *, home_name: str = "", away_name: str = "", tier: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Compute Dean Oliver Four Factors, Pace (40 + 5*OT), ORtg/DRtg/NetRtg and AFUs."""
    if str(match.get("status") or "").strip().upper() != "FINAL":
        return None, []
    gid = str(match.get("game_id") or "").strip()
    h_oid, a_oid = str(match.get("home_org_id") or "").strip(), str(match.get("away_org_id") or "").strip()
    if not gid or not h_oid or not a_oid:
        return None, []
    eff_logs = _vis_filter(game_logs, tier) if tier else [r for r in game_logs if isinstance(r, Mapping)]
    h_logs = [r for r in eff_logs if str(r.get("game_id") or "").strip() == gid and _log_oid(r) == h_oid]
    a_logs = [r for r in eff_logs if str(r.get("game_id") or "").strip() == gid and _log_oid(r) == a_oid]
    ot = _overtime_periods_of(match)
    game_minutes = 40 + 5 * ot
    h_box, a_box = _sum_team_box(h_logs), _sum_team_box(a_logs)
    h_fac, hp_raw = _side_factors(h_box, a_box, _finite_float_or_none(match.get("home_score")), _finite_float_or_none(match.get("away_score")))
    a_fac, ap_raw = _side_factors(a_box, h_box, _finite_float_or_none(match.get("away_score")), _finite_float_or_none(match.get("home_score")))
    game_poss = round(0.5 * (hp_raw + ap_raw), 2) if (hp_raw is not None and ap_raw is not None) else None
    pace_40 = round(game_poss * (40.0 / float(game_minutes)), 1) if (game_poss is not None and game_minutes > 0) else None
    h_disp = home_name or str(match.get("home_team_name") or h_oid)
    a_disp = away_name or str(match.get("away_team_name") or a_oid)
    # Pick top 1-2 decisive Four Factors by absolute home-vs-away gap
    ff_meta = (("efg_pct", "有效命中率", "eFG%"), ("tov_pct", "失误率", "TOV%"), ("oreb_pct", "前场篮板率", "OREB%"), ("ft_rate", "罚球率", "FTr"))
    ranked_ff = sorted([(abs(h_fac[k] - a_fac[k]), k, zh, short) for k, zh, short in ff_meta if h_fac[k] is not None and a_fac[k] is not None], key=lambda t: (-t[0], t[1]))
    top_drivers = [t for t in ranked_ff if t[0] > 0.0][:2] or ranked_ff[:2]
    parts: List[str] = []
    if pace_40 is not None:
        parts.append(f"40分钟节奏{pace_40}回合")
    if h_fac["ortg"] is not None and a_fac["ortg"] is not None:
        parts.append(f"{h_disp}进攻效率{h_fac['ortg']}/{a_disp}{a_fac['ortg']}")
    for _, fk, fzh, _ in top_drivers:
        parts.append(f"{fzh}{round(h_fac[fk] * 100, 1)}%比{round(a_fac[fk] * 100, 1)}%")
    summary_zh = "；".join(parts) if parts else f"{h_disp}与{a_disp}部分高阶统计缺失"
    payload: Dict[str, Any] = {"game_minutes": game_minutes, "overtime_periods": ot, "game_possessions": game_poss, "pace_40": pace_40, "home": h_fac, "away": a_fac, "four_factors_summary_zh": summary_zh,}
    afus: List[Dict[str, Any]] = []
    if pace_40 is not None:
        afus.append({
            "entity_id": f"{h_oid}:{a_oid}", "entity_name": f"{h_disp}对阵{a_disp}",
            "metric_family": "advanced_team_factors.pace_40", "numeric_value": pace_40, "numbers": [pace_40],
            "canonical_phrase_zh": f"{h_disp}对阵{a_disp}40分钟节奏{pace_40}回合",
            "accepted_variants_zh": [f"节奏{pace_40}回合", f"40分钟节奏{pace_40}"], "game_id": gid,
        })
    emit_keys = {fk for _, fk, _, _ in top_drivers} | {"efg_pct"}
    for oid, nm, fac in ((h_oid, h_disp, h_fac), (a_oid, a_disp, a_fac)):
        if fac["ortg"] is not None:
            afus.append({"entity_id": oid, "entity_name": nm, "metric_family": "advanced_team_factors.ortg", "numeric_value": fac["ortg"], "numbers": [fac["ortg"]], "canonical_phrase_zh": f"{nm}进攻效率{fac['ortg']}", "accepted_variants_zh": [f"{nm}ORtg{fac['ortg']}", f"{nm}百回合得分{fac['ortg']}"], "game_id": gid})
        for fk, fzh, fshort in ff_meta:
            if fk in emit_keys and fac[fk] is not None:
                pct = round(fac[fk] * 100.0, 1)
                afus.append({"entity_id": oid, "entity_name": nm, "metric_family": f"four_factors.{fk}", "numeric_value": fac[fk], "numbers": [fac[fk], pct], "canonical_phrase_zh": f"{nm}{fzh}{pct}%", "accepted_variants_zh": [f"{nm}{fshort}{pct}%", f"{fzh}{pct}%"], "game_id": gid})
    return payload, afus

def _side_fatigue(all_matches: Sequence[Mapping[str, Any]], org_id: str, target_date_str: str, target_game_id: str, season: str, *, is_road_target: bool) -> Dict[str, Any]:
    t_dt = _parse_ymd(target_date_str)
    prior: List[Tuple[str, str, str, date, bool]] = []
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
            prior.append((gd, _match_sort_time(m), gid, dt, a_id == org_id))
    prior.sort(key=lambda x: (x[0], x[1], x[2]))
    if not prior or t_dt is None:
        return {"rest_days": None, "is_back_to_back": False, "games_in_last_5d": 1, "games_in_last_7d": 1, "consecutive_road_games": 1 if is_road_target else 0}
    rest_days = max(0, (t_dt - prior[-1][3]).days - 1)
    road_streak = 0
    if is_road_target:
        road_streak = 1
        for _, _, _, _, was_road in reversed(prior):
            if was_road:
                road_streak += 1
            else:
                break
    return {"rest_days": rest_days, "is_back_to_back": rest_days == 0, "games_in_last_5d": 1 + sum(1 for _, _, _, dt, _ in prior if 0 <= (t_dt - dt).days <= 4), "games_in_last_7d": 1 + sum(1 for _, _, _, dt, _ in prior if 0 <= (t_dt - dt).days <= 6), "consecutive_road_games": road_streak}

def compute_schedule_fatigue(all_matches: Sequence[Mapping[str, Any]], *, home_oid: str, away_oid: str, target_date: str, target_game_id: str, season: str, home_name: str = "", away_name: str = "") -> Dict[str, Any]:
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
    hr, ar = h_fat["rest_days"], a_fat["rest_days"]
    if hr is not None and ar is not None and abs(hr - ar) >= 2:
        hi_nm, lo_nm, diff = (h_disp, a_disp, hr - ar) if hr > ar else (a_disp, h_disp, ar - hr)
        tags.append(f"{hi_nm}较{lo_nm}多休{diff}天")
    return {"home": h_fat, "away": a_fat, "fatigue_summary_zh": "；".join(tags) if tags else None}

def _lower_median(vals: Sequence[float]) -> float:
    s = sorted(vals)
    return s[(len(s) - 1) // 2]

def compute_without_star_redistribution(
    dataset: Any, match: Mapping[str, Any], *, target_date: str, target_game_id: str,
    season: str, absent_items: Sequence[Mapping[str, Any]], home_name: str = "", away_name: str = "",
    visible_matches: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_logs: Optional[Sequence[Mapping[str, Any]]] = None,
    tier: str = "public",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Compute deterministic Without-X teammate usage/scoring surges (G_on >= 3, G_off >= 2, max 2)."""
    if not absent_items:
        return [], []
    h_oid, a_oid = str(match.get("home_org_id") or "").strip(), str(match.get("away_org_id") or "").strip()
    name_by_oid = {h_oid: home_name or h_oid, a_oid: away_name or a_oid}
    eff_matches = visible_matches if visible_matches is not None else _vis_filter(getattr(dataset, "match_results", ()) or (), tier)
    eff_logs = visible_logs if visible_logs is not None else _vis_filter(getattr(dataset, "game_logs", ()) or (), tier)
    raw_prior_gids: Dict[str, Set[str]] = {h_oid: set(), a_oid: set()}
    for m in eff_matches:
        if str(m.get("status") or "").strip().upper() != "FINAL":
            continue
        if season and str(m.get("season") or "").strip() != season:
            continue
        gd, gid = str(m.get("game_date") or "").strip()[:10], str(m.get("game_id") or "").strip()
        if not gid or not _is_prior(gd, gid, target_date, target_game_id):
            continue
        for k in ("home_org_id", "away_org_id"):
            oid = str(m.get(k) or "").strip()
            if oid in raw_prior_gids:
                raw_prior_gids[oid].add(gid)
    logs_by_tp: Dict[Tuple[str, str], Dict[str, Mapping[str, Any]]] = {}
    logged_gids_by_team: Dict[str, Set[str]] = {h_oid: set(), a_oid: set()}
    player_names: Dict[str, str] = {}
    for gl in eff_logs:
        if season and str(gl.get("season") or "").strip() != season:
            continue
        oid, gid, uid = _log_oid(gl), str(gl.get("game_id") or "").strip(), _log_uid(gl)
        if oid in raw_prior_gids and gid in raw_prior_gids[oid] and uid:
            logged_gids_by_team[oid].add(gid)
            if _row_positive_minutes(gl):
                logs_by_tp.setdefault((oid, uid), {})[gid] = gl
                if gl.get("player_name"):
                    player_names[uid] = str(gl["player_name"]).strip()
    results: List[Dict[str, Any]] = []
    afus: List[Dict[str, Any]] = []
    seen_stars: Set[Tuple[str, str]] = set()
    for item in absent_items:
        star_uid, oid = str(item.get("person_uid") or "").strip(), str(item.get("organization_id") or "").strip()
        if not star_uid or oid not in logged_gids_by_team or (oid, star_uid) in seen_stars:
            continue
        seen_stars.add((oid, star_uid))
        team_gids = logged_gids_by_team[oid]  # Only completed games with collected boxscores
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
            min_on = [v for r in m_on if (v := _log_num(r, "minutes_played", "minutes")) is not None]
            min_off = [v for r in m_off if (v := _log_num(r, "minutes_played", "minutes")) is not None]
            if len(pts_on) < 2 or len(pts_off) < 2:
                continue
            ppg_on, ppg_off = round(sum(pts_on) / len(pts_on), 1), round(sum(pts_off) / len(pts_off), 1)
            ppg_delta = round(ppg_off - ppg_on, 1)
            fga_ok = len(fga_on) >= 2 and len(fga_off) >= 2
            fga_avg_on = round(sum(fga_on) / len(fga_on), 1) if fga_ok else None
            fga_avg_off = round(sum(fga_off) / len(fga_off), 1) if fga_ok else None
            fga_delta = round(fga_avg_off - fga_avg_on, 1) if (fga_avg_on is not None and fga_avg_off is not None) else None
            min_ok = len(min_on) >= 2 and len(min_off) >= 2
            mpg_delta = round((sum(min_off) / len(min_off)) - (sum(min_on) / len(min_on)), 1) if min_ok else None
            pts_pass = ppg_delta >= 3.0 and (_lower_median(pts_off) - _lower_median(pts_on)) >= 2.0
            fga_pass = (fga_delta is not None and fga_delta >= 2.5 and (_lower_median(fga_off) - _lower_median(fga_on)) >= 2.0)
            if not (pts_pass or fga_pass):
                continue
            mate_nm = player_names.get(mate_uid) or (dataset._person_display_name(mate_uid) if hasattr(dataset, "_person_display_name") else mate_uid)
            beneficiaries.append({
                "person_uid": mate_uid, "player_name": mate_nm, "games_with_star": len(m_on), "games_without_star": len(m_off),
                "ppg_with_star": ppg_on, "ppg_without_star": ppg_off, "ppg_delta": ppg_delta,
                "fga_with_star": fga_avg_on, "fga_without_star": fga_avg_off, "fga_delta": fga_delta,
                "mpg_delta": mpg_delta, "_trigger": "ppg" if pts_pass else "fga",
            })
        if not beneficiaries:
            continue
        beneficiaries.sort(key=lambda b: (-float(b["ppg_delta"] if b["_trigger"] == "ppg" else (b["fga_delta"] or 0.0)), -float(b["ppg_delta"]), str(b["person_uid"])))
        beneficiaries = beneficiaries[:2]
        star_nm = str(item.get("player_name") or player_names.get(star_uid) or star_uid)
        team_nm = str(item.get("team_name") or name_by_oid.get(oid) or oid)
        top_b = beneficiaries[0]
        trig = top_b.pop("_trigger", "ppg")
        for b in beneficiaries[1:]:
            b.pop("_trigger", None)
        if trig == "ppg":
            sum_zh = f"{team_nm}在{star_nm}缺阵的{len(off_gids)}场中（在场{len(on_gids)}场），{top_b['player_name']}场均得分由{top_b['ppg_with_star']}升至{top_b['ppg_without_star']}（+{top_b['ppg_delta']}分）"
            afu_fam, afu_val = "without_star_redistribution.ppg_delta", top_b["ppg_delta"]
            afu_nums = [top_b["ppg_with_star"], top_b["ppg_without_star"], top_b["ppg_delta"]]
            afu_var = f"{top_b['player_name']}场均增幅+{top_b['ppg_delta']}分"
        else:
            sum_zh = f"{team_nm}在{star_nm}缺阵的{len(off_gids)}场中（在场{len(on_gids)}场），{top_b['player_name']}场均出手由{top_b['fga_with_star']}次增至{top_b['fga_without_star']}次（+{top_b['fga_delta']}次）"
            afu_fam, afu_val = "without_star_redistribution.fga_delta", top_b["fga_delta"]
            afu_nums = [top_b["fga_with_star"], top_b["fga_without_star"], top_b["fga_delta"]]
            afu_var = f"{top_b['player_name']}场均出手增幅+{top_b['fga_delta']}次"
        results.append({"organization_id": oid, "team_name": team_nm, "absent_person_uid": star_uid, "absent_player_name": star_nm, "games_with_star": len(on_gids), "games_without_star": len(off_gids), "beneficiaries": beneficiaries, "summary_zh": sum_zh})
        afus.append({"entity_id": top_b["person_uid"], "entity_name": top_b["player_name"], "metric_family": afu_fam, "numeric_value": afu_val, "numbers": afu_nums, "canonical_phrase_zh": sum_zh, "accepted_variants_zh": [afu_var], "game_id": target_game_id})
    return results, afus

def aggregate_career_totals_dedup(season_stats: Sequence[Mapping[str, Any]], game_logs: Sequence[Mapping[str, Any]], *, person_uid: str, target_season: str, cutoff_date: str, cutoff_game_id: str = "", match_type: str = "REGULAR", as_of: Optional[str] = None, career_scope: Optional[str] = None) -> Dict[str, Any]:
    """Aggregate career totals strictly deduplicated by (season, match_type, team); never double-count target_season or '总和'."""
    from .alltime_rank_and_calibration import filter_synthetic_season_sum_rows
    _norm_mt = lambda x: "PLAYOFF" if str(x or "REGULAR").strip().upper() in ("PLAYOFF", "PLAYOFFS", "季后赛", "2") else "REGULAR"
    eff_scope = "PLAYOFF" if str(career_scope if career_scope is not None else (match_type or "REGULAR")).strip().upper() in ("PLAYOFF", "PLAYOFFS") else str(career_scope if career_scope is not None else (match_type or "REGULAR")).strip().upper()
    clean_ss = filter_synthetic_season_sum_rows([r for r in (season_stats or ()) if isinstance(r, Mapping) and str(r.get("person_uid") or r.get("player_uid") or "").strip() == person_uid])
    prior_by_key, cur_season_row = {}, None
    for row in clean_ss:
        r_season, r_mt = str(row.get("season") or "").strip(), _norm_mt(row.get("match_type"))
        if not r_season or (eff_scope != "ALL" and r_mt != eff_scope) or r_season > target_season:
            continue
        if r_season == target_season:
            if cur_season_row is None or (cur_season_row.get("season_totals") is None and row.get("season_totals") is not None):
                cur_season_row = row
            continue
        key = (r_season, r_mt, str(row.get("organization_id") or row.get("team_id") or row.get("team_name") or "").strip())
        if key not in prior_by_key or (prior_by_key[key].get("season_totals") is None and row.get("season_totals") is not None):
            prior_by_key[key] = row
    def _season_metric_val(row_obj: Mapping[str, Any], st_obj: Mapping[str, Any], m_name: str, aliases: Sequence[str]) -> Optional[float]:
        fv = next((v for a in aliases if (v := _finite_float_or_none(st_obj.get(a))) is not None), None)
        if fv is None and m_name == "games_played":
            ms = row_obj.get("metrics") if isinstance(row_obj.get("metrics"), Mapping) else {}
            fv = v0 if (v0 := _finite_float_or_none(row_obj.get("games_played"))) is not None else _finite_float_or_none(ms.get("games_played"))
        return fv
    prior_totals, metric_completeness, prior_seasons_counted = {m: 0 for m in _SEASON_TOTAL_KEYS}, {m: True for m in _SEASON_TOTAL_KEYS}, []
    for (r_season, _, _), row in sorted(prior_by_key.items()):
        st = row.get("season_totals")
        if not isinstance(st, Mapping):
            metric_completeness.update({m: False for m in _SEASON_TOTAL_KEYS})
            continue
        row_had_any = False
        for m, aliases in _SEASON_TOTAL_KEYS.items():
            fv = _season_metric_val(row, st, m, aliases)
            if fv is None: metric_completeness[m] = False
            else: prior_totals[m] += int(round(fv)); row_had_any = True
        if row_had_any:
            prior_seasons_counted.append(r_season)
    before_cur, in_cur = {m: 0 for m in _SEASON_TOTAL_KEYS}, {m: 0 for m in _SEASON_TOTAL_KEYS}
    seen_gids: Set[str] = set()
    cur_logs_matched = 0
    for gl in game_logs or ():
        if not isinstance(gl, Mapping) or _log_uid(gl) != person_uid:
            continue
        if str(gl.get("season") or "").strip() != target_season or (eff_scope != "ALL" and _norm_mt(gl.get("match_type")) != eff_scope):
            continue
        gid, gd = str(gl.get("game_id") or "").strip(), str(gl.get("game_date") or "").strip()[:10]
        if not gid or gid in seen_gids:
            continue
        seen_gids.add(gid)
        bucket = in_cur if (cutoff_game_id and gid == cutoff_game_id) else (before_cur if _is_prior(gd, gid, cutoff_date, cutoff_game_id) else None)
        if bucket is None:
            continue
        cur_logs_matched += 1
        bucket["games_played"] += 1
        for m, aliases in _LOG_METRIC_KEYS.items():
            v = _log_num(gl, *aliases)
            if v is None: metric_completeness[m] = False
            else: bucket[m] += int(round(v))
    # Spec fallback: only when no current-season logs exist AND no as_of / cutoff_game_id
    st_cur = cur_season_row.get("season_totals") if (cur_logs_matched == 0 and as_of is None and not cutoff_game_id and isinstance(cur_season_row, Mapping)) else None
    if isinstance(st_cur, Mapping) and isinstance(cur_season_row, Mapping):
        for m, aliases in _SEASON_TOTAL_KEYS.items():
            fv = _season_metric_val(cur_season_row, st_cur, m, aliases)
            if fv is None: metric_completeness[m] = False
            else: before_cur[m] += int(round(fv))
    career_complete = all(metric_completeness[m] for m in _CORE_COMPLETE_METRICS)
    before_totals = {m: prior_totals[m] + before_cur[m] for m in _SEASON_TOTAL_KEYS}
    return {"person_uid": person_uid, "career_totals_complete": career_complete, "metric_completeness": metric_completeness, "prior_seasons_counted": prior_seasons_counted, "before_totals": before_totals, "after_totals": {m: before_totals[m] + in_cur[m] for m in _SEASON_TOTAL_KEYS}, "current_game_totals": in_cur}

def compute_historical_context_signals(
    dataset: Any, match: Mapping[str, Any], *, target_date: str, target_game_id: str,
    season: str, home_name: str = "", away_name: str = "",
    visible_matches: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_logs: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_season_stats: Optional[Sequence[Mapping[str, Any]]] = None,
    tier: str = "public",
) -> List[Dict[str, Any]]:
    """Compute 10-year historical & career milestone signals with strict anti-double-counting & tier isolation."""
    signals: List[Dict[str, Any]] = []
    status = str(match.get("status") or "").strip().upper()
    mt_norm = str(match.get("match_type") or "REGULAR").strip().upper()
    mt_zh = "季后赛" if mt_norm == "PLAYOFF" else "常规赛"
    h_oid, a_oid = str(match.get("home_org_id") or "").strip(), str(match.get("away_org_id") or "").strip()
    h_disp, a_disp = home_name or str(match.get("home_team_name") or h_oid), away_name or str(match.get("away_team_name") or a_oid)
    season_stats = visible_season_stats if visible_season_stats is not None else _vis_filter(getattr(dataset, "season_stats", ()) or (), tier)
    game_logs = visible_logs if visible_logs is not None else _vis_filter(getattr(dataset, "game_logs", ()) or (), tier)
    all_matches = visible_matches if visible_matches is not None else _vis_filter(getattr(dataset, "match_results", ()) or (), tier)
    if status == "FINAL":
        logs_by_uid: Dict[str, List[Mapping[str, Any]]] = {}
        cur_logs: List[Mapping[str, Any]] = []
        for gl in game_logs:
            if not isinstance(gl, Mapping):
                continue
            _u = _log_uid(gl)
            if _u:
                logs_by_uid.setdefault(_u, []).append(gl)
            if str(gl.get("game_id") or "").strip() == target_game_id:
                cur_logs.append(gl)
        ss_by_uid: Dict[str, List[Mapping[str, Any]]] = {}
        for ss_row in season_stats:
            if isinstance(ss_row, Mapping):
                _su = _log_uid(ss_row)
                if _su:
                    ss_by_uid.setdefault(_su, []).append(ss_row)
        for gl in cur_logs:
            uid = _log_uid(gl)
            if not uid:
                continue
            u_logs = logs_by_uid.get(uid, ())
            u_ss = ss_by_uid.get(uid, ())
            pnm = str(gl.get("player_name") or (dataset._person_display_name(uid) if hasattr(dataset, "_person_display_name") else uid))
            from .alltime_rank_and_calibration import apply_calibration_to_career_agg
            agg = aggregate_career_totals_dedup(u_ss, u_logs, person_uid=uid, target_season=season, cutoff_date=target_date, cutoff_game_id=target_game_id, match_type=mt_norm, career_scope="ALL")
            if agg["career_totals_complete"]:
                cal_b, cal_a, _ = apply_calibration_to_career_agg(dataset, person_uid=uid, player_name=pnm, before_totals=agg["before_totals"], after_totals=agg["after_totals"], scope="ALL")
                for metric, thresholds in _CAREER_MILESTONES.items():
                    b_val, a_val = cal_b[metric], cal_a[metric]
                    for thr in thresholds:
                        if b_val < thr <= a_val:
                            m_zh, unit = _METRIC_ZH[metric]
                            signals.append({
                                "code": "CAREER_MILESTONE_REACHED", "weight": _HIST_WEIGHTS["CAREER_MILESTONE_REACHED"],
                                "entity_ids": [uid],
                                "summary_zh": f"{pnm}{m_zh}突破{thr}{unit}大关（赛前{b_val}→赛后{a_val}）",
                                "details": {"person_uid": uid, "player_name": pnm, "metric": metric, "match_type": mt_norm, "career_scope": "ALL", "before_total": b_val, "after_total": a_val, "threshold": thr, "career_totals_complete": True},
                            })
            prior_p = [r for r in u_logs if str(r.get("season") or "").strip() == season and str(r.get("match_type") or "REGULAR").strip().upper() == mt_norm and _is_prior(str(r.get("game_date") or "")[:10], str(r.get("game_id") or "").strip(), target_date, target_game_id)]
            if prior_p:
                for m_key, floor_val, unit in (("points", 25, "分"), ("rebounds", 14, "篮板"), ("assists", 10, "助攻")):
                    cur_v = _log_num(gl, m_key)
                    prev_vals = [v for r in prior_p if (v := _log_num(r, m_key)) is not None]
                    if cur_v is not None and cur_v >= floor_val and prev_vals and cur_v > max(prev_vals):
                        signals.append({
                            "code": "PLAYER_SEASON_HIGH", "weight": _HIST_WEIGHTS["PLAYER_SEASON_HIGH"],
                            "entity_ids": [uid],
                            "summary_zh": f"{pnm}砍下本赛季个人新高{int(round(cur_v))}{unit}",
                            "details": {"person_uid": uid, "player_name": pnm, "metric": m_key, "value": int(round(cur_v)), "prior_high": int(round(max(prev_vals)))},
                        })
        # Team extremes (highest score, lowest points allowed, largest win margin) isolated by match_type
        hs, as_ = _finite_float_or_none(match.get("home_score")), _finite_float_or_none(match.get("away_score"))
        for oid, nm, sc, opp_sc in ((h_oid, h_disp, hs, as_), (a_oid, a_disp, as_, hs)):
            if sc is None or opp_sc is None:
                continue
            by_sea: Dict[str, Dict[str, float]] = {}
            for m in all_matches:
                if str(m.get("status") or "").strip().upper() != "FINAL" or str(m.get("match_type") or "REGULAR").strip().upper() != mt_norm:
                    continue
                ms = str(m.get("season") or "").strip()
                if not ms or ms > season or (ms == season and not _is_prior(str(m.get("game_date") or "")[:10], str(m.get("game_id") or "").strip(), target_date, target_game_id)):
                    continue
                m_h, m_a = str(m.get("home_org_id") or "").strip(), str(m.get("away_org_id") or "").strip()
                mhs, mas = _finite_float_or_none(m.get("home_score")), _finite_float_or_none(m.get("away_score"))
                if mhs is None or mas is None or oid not in (m_h, m_a):
                    continue
                t_sc, o_sc = (mhs, mas) if m_h == oid else (mas, mhs)
                b = by_sea.setdefault(ms, {"hi_pts": -1.0, "lo_allowed": 9999.0, "hi_margin": -9999.0})
                b["hi_pts"] = max(b["hi_pts"], t_sc)
                b["lo_allowed"] = min(b["lo_allowed"], o_sc)
                b["hi_margin"] = max(b["hi_margin"], t_sc - o_sc)
            cur_b = by_sea.get(season)
            for m_key, val, is_max, desc_hi in (("points", sc, True, f"单场轰下{int(round(sc))}分"), ("points_allowed", opp_sc, False, f"单场仅失{int(round(opp_sc))}分"), ("win_margin", sc - opp_sc, True, f"单场净胜{int(round(sc - opp_sc))}分")):
                if m_key == "win_margin" and val <= 0:
                    continue
                cmp_k = {"points": "hi_pts", "points_allowed": "lo_allowed", "win_margin": "hi_margin"}[m_key]
                if cur_b is None or (val <= cur_b[cmp_k] if is_max else val >= cur_b[cmp_k]):
                    continue
                since_s = season
                for ps in sorted((s for s in by_sea if s < season), reverse=True):
                    if (val > by_sea[ps][cmp_k]) if is_max else (val < by_sea[ps][cmp_k]):
                        since_s = ps
                    else:
                        break
                lbl = "新高" if is_max else "新低"
                if since_s < season:
                    signals.append({
                        "code": "TEAM_HISTORICAL_EXTREME", "weight": _HIST_WEIGHTS["TEAM_HISTORICAL_EXTREME"],
                        "entity_ids": [oid],
                        "summary_zh": f"{nm}{desc_hi}，刷新自{since_s}赛季以来队史{mt_zh}单场{lbl}",
                        "details": {"organization_id": oid, "team_name": nm, "metric": m_key, "match_type": mt_norm, "value": int(round(val)), "since_season": since_s},
                    })
                else:
                    signals.append({
                        "code": "TEAM_SEASON_EXTREME", "weight": _HIST_WEIGHTS["TEAM_SEASON_EXTREME"],
                        "entity_ids": [oid],
                        "summary_zh": f"{nm}{desc_hi}，创本赛季{mt_zh}单场{lbl}",
                        "details": {"organization_id": oid, "team_name": nm, "metric": m_key, "match_type": mt_norm, "value": int(round(val)), "season": season},
                    })
    else:
        seen_u: Set[str] = set()
        candidates: List[Tuple[str, str]] = []
        for gl in game_logs:
            gd, gid = str(gl.get("game_date") or "")[:10], str(gl.get("game_id") or "").strip()
            if (str(gl.get("season") or "").strip() == season and str(gl.get("match_type") or "REGULAR").strip().upper() == mt_norm and _log_oid(gl) in (h_oid, a_oid) and _is_prior(gd, gid, target_date, target_game_id)):
                uid = _log_uid(gl)
                if uid and uid not in seen_u:
                    seen_u.add(uid)
                    candidates.append((uid, str(gl.get("player_name") or uid)))
        for uid, pnm in sorted(candidates):
            from .alltime_rank_and_calibration import apply_calibration_to_career_agg
            agg = aggregate_career_totals_dedup(season_stats, game_logs, person_uid=uid, target_season=season, cutoff_date=target_date, cutoff_game_id=target_game_id, match_type=mt_norm, career_scope="ALL")
            if not agg["career_totals_complete"]:
                continue
            cal_b, _, _ = apply_calibration_to_career_agg(dataset, person_uid=uid, player_name=pnm, before_totals=agg["before_totals"], after_totals=agg["after_totals"], scope="ALL")
            for metric, thresholds in _CAREER_MILESTONES.items():
                cur_val, win = cal_b[metric], _COUNTDOWN_WINDOWS[metric]
                for thr in thresholds:
                    if 0 < (thr - cur_val) <= win:
                        m_zh, unit = _METRIC_ZH[metric]
                        signals.append({
                            "code": "CAREER_MILESTONE_COUNTDOWN", "weight": _HIST_WEIGHTS["CAREER_MILESTONE_COUNTDOWN"],
                            "entity_ids": [uid],
                            "summary_zh": f"{pnm}{m_zh}达{cur_val}{unit}，距{thr}{unit}里程碑仅差{thr - cur_val}{unit}",
                            "details": {"person_uid": uid, "player_name": pnm, "metric": metric, "match_type": mt_norm, "career_scope": "ALL", "current_total": cur_val, "remaining": thr - cur_val, "threshold": thr, "career_totals_complete": True},
                        })
                        break
    return signals

def compute_team_season_advanced_factors(dataset: Any, org_id: str, season: Optional[str] = None, *, visible_matches: Optional[Sequence[Mapping[str, Any]]] = None, visible_logs: Optional[Sequence[Mapping[str, Any]]] = None, tier: str = "public") -> Dict[str, Any]:
    """Aggregate season-level Four Factors, Pace_40, and ORtg/DRtg/NetRtg for a club (tier-isolated)."""
    eff_logs = visible_logs if visible_logs is not None else _vis_filter(getattr(dataset, "game_logs", ()) or (), tier)
    eff_matches = visible_matches if visible_matches is not None else _vis_filter(getattr(dataset, "match_results", ()) or (), tier)
    logs_by_gid: Dict[str, List[Mapping[str, Any]]] = {}
    for _gl in eff_logs:
        if isinstance(_gl, Mapping):
            _gid = str(_gl.get("game_id") or "").strip()
            if _gid:
                logs_by_gid.setdefault(_gid, []).append(_gl)
    keys = ("pace_40", "ortg", "drtg", "net_rtg", "efg_pct", "tov_pct", "oreb_pct", "ft_rate")
    buckets: Dict[str, List[float]] = {k: [] for k in keys}
    sampled = 0
    for m in eff_matches:
        if str(m.get("status") or "").strip().upper() != "FINAL":
            continue
        if season and str(m.get("season") or "").strip() != season:
            continue
        h_oid, a_oid = str(m.get("home_org_id") or "").strip(), str(m.get("away_org_id") or "").strip()
        if org_id not in (h_oid, a_oid):
            continue
        m_gid = str(m.get("game_id") or "").strip()
        adv, _ = compute_advanced_team_factors(m, logs_by_gid.get(m_gid, ()))
        if not adv:
            continue
        side = adv["home"] if h_oid == org_id else adv["away"]
        sampled += 1
        if adv.get("pace_40") is not None:
            buckets["pace_40"].append(float(adv["pace_40"]))
        for k in keys[1:]:
            if side.get(k) is not None:
                buckets[k].append(float(side[k]))
    return {"organization_id": org_id, "season": season, "games_sampled": sampled, **{k: (round(sum(buckets[k]) / len(buckets[k]), 1 if k in ("pace_40", "ortg", "drtg", "net_rtg") else 4) if buckets[k] else None) for k in keys}}

def enrich_game_with_stage61_context(
    dataset: Any, match: Mapping[str, Any], game_row: Dict[str, Any], *,
    target_date: str, season: str, home_name: str = "", away_name: str = "",
    visible_matches: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_logs: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_season_stats: Optional[Sequence[Mapping[str, Any]]] = None,
    tier: str = "public",
) -> Dict[str, Any]:
    """Attach REQ-293 Stage 6.1 semantic fields, AFUs & historical news signals onto daily_slate / game_dossier."""
    gid = str(match.get("game_id") or game_row.get("game_id") or "").strip()
    h_oid = str(match.get("home_org_id") or game_row.get("home_org_id") or "").strip()
    a_oid = str(match.get("away_org_id") or game_row.get("away_org_id") or "").strip()
    h_disp = home_name or str(game_row.get("home_team_name") or match.get("home_team_name") or h_oid)
    a_disp = away_name or str(game_row.get("away_team_name") or match.get("away_team_name") or a_oid)
    eff_matches = visible_matches if visible_matches is not None else _vis_filter(getattr(dataset, "match_results", ()) or (), tier)
    eff_logs = visible_logs if visible_logs is not None else _vis_filter(getattr(dataset, "game_logs", ()) or (), tier)
    eff_ss = visible_season_stats if visible_season_stats is not None else _vis_filter(getattr(dataset, "season_stats", ()) or (), tier)
    adv, adv_afus = compute_advanced_team_factors(match, eff_logs, home_name=h_disp, away_name=a_disp)
    fatigue = compute_schedule_fatigue(eff_matches, home_oid=h_oid, away_oid=a_oid, target_date=target_date, target_game_id=gid, season=season, home_name=h_disp, away_name=a_disp)
    absent_items = [it for sig in (game_row.get("news_value_signals") or ()) if isinstance(sig, Mapping) and sig.get("code") == "KEY_INJURY_MATCHUP" for it in ((sig.get("details") or {}).get("injuries_and_absences") or ()) if isinstance(it, Mapping)]
    redist, redist_afus = compute_without_star_redistribution(dataset, match, target_date=target_date, target_game_id=gid, season=season, absent_items=absent_items, home_name=h_disp, away_name=a_disp, visible_matches=eff_matches, visible_logs=eff_logs, tier=tier)
    hist_sigs = compute_historical_context_signals(dataset, match, target_date=target_date, target_game_id=gid, season=season, home_name=h_disp, away_name=a_disp, visible_matches=eff_matches, visible_logs=eff_logs, visible_season_stats=eff_ss, tier=tier)
    from .franchise_h2h_and_records import build_game_historical_h2h_and_chase, collect_game_focus_person_uids
    _hist_h2h, _franchise_chase, _h2h_afus = build_game_historical_h2h_and_chase(
        dataset, match, target_date=target_date, target_game_id=gid, home_oid=h_oid, away_oid=a_oid,
        home_name=h_disp, away_name=a_disp, visible_matches=eff_matches, visible_logs=eff_logs,
        visible_season_stats=eff_ss, tier=tier,
    )
    from .stats_revision_lineage import compute_game_stats_revision_sha256, lookup_game_stat_correction
    _rev_sha = compute_game_stats_revision_sha256(match, [g for g in eff_logs if str(g.get("game_id") or "").strip() == gid])
    _is_corr, _prior_rev_sha = lookup_game_stat_correction(dataset, match, stats_revision_sha256=_rev_sha)
    game_row["stats_revision_sha256"] = _rev_sha
    game_row["is_stat_correction"] = _is_corr
    game_row["prior_stats_revision_sha256"] = _prior_rev_sha
    game_row["advanced_team_factors"] = adv
    game_row["schedule_fatigue"] = fatigue
    game_row["without_star_redistribution"] = redist
    game_row["historical_context_signals"] = hist_sigs
    game_row["historical_h2h_summary"] = _hist_h2h
    game_row["franchise_leaderboard_chase"] = _franchise_chase
    from .alltime_rank_and_calibration import build_milestone_chase_afus, compute_alltime_league_leaderboard_chase
    _focus_uids = collect_game_focus_person_uids(dataset, home_oid=h_oid, away_oid=a_oid, game_id=gid, visible_logs=eff_logs)
    _alltime_chase = compute_alltime_league_leaderboard_chase(dataset, person_uids=_focus_uids, cutoff_date=target_date, target_game_id=gid, target_status=str(match.get("status") or "").strip().upper(), visible_season_stats=eff_ss, visible_logs=eff_logs, tier=tier)
    game_row["alltime_league_leaderboard_chase"] = _alltime_chase; game_row["alltime_leaderboard_chase"] = list(_alltime_chase)
    _h2h_afus = [*_h2h_afus, *build_milestone_chase_afus((), _alltime_chase, game_id=gid)]
    if str(match.get("status") or game_row.get("status") or "").strip().upper() != "FINAL":
        nv_sigs = game_row.get("news_value_signals") or ()
        folded_diag = sum(int((s.get("details") or {}).get("folded_season_zero_gp_inactive_count") or 0) for s in nv_sigs if isinstance(s, Mapping))
        if folded_diag == 0 and h_oid and a_oid and dataset is not None and not any(isinstance(s, Mapping) and s.get("code") == "KEY_INJURY_MATCHUP" for s in nv_sigs):
            from .news_signals_and_facts import _get_or_build_signals_index
            from .postgame_recap_and_injury_quality import build_key_injury_matchup_signal
            _diag: Dict[str, int] = {}
            build_key_injury_matchup_signal(dataset, _get_or_build_signals_index(dataset, eff_matches, eff_logs, eff_ss, tier), h_oid=h_oid, a_oid=a_oid, h_disp=h_disp, a_disp=a_disp, m_season=season, t_date=target_date, all_matches=eff_matches, tier=tier, target_game_id=gid, out_diag=_diag)
            folded_diag = int(_diag.get("folded_season_zero_gp_inactive_count") or 0)
        if folded_diag > 0:
            game_row["folded_season_zero_gp_inactive_count"] = folded_diag
    if hist_sigs:
        nv_list = list(game_row.get("news_value_signals") or [])
        existing_keys = {(s.get("code"), s.get("summary_zh")) for s in nv_list if isinstance(s, Mapping)}
        boost = 0
        for hs in hist_sigs:
            hk = (hs.get("code"), hs.get("summary_zh"))
            if hk not in existing_keys:
                existing_keys.add(hk)
                nv_list.append(hs)
                boost = max(boost, int(hs.get("weight") or 0))
        nv_list.sort(key=lambda s: -int(s.get("weight") or 0) if isinstance(s, Mapping) else 0)
        game_row["news_value_signals"] = nv_list
        if boost > 0:
            game_row["news_value_score"] = min(100, int(game_row.get("news_value_score") or 0) + boost)
    if adv_afus or redist_afus or _h2h_afus:
        existing = list(game_row.get("atomic_fact_units") or []); seen = {(u.get("entity_id"), u.get("metric_family"), u.get("game_id")) for u in existing if isinstance(u, Mapping)}
        for u in (*adv_afus, *redist_afus, *_h2h_afus):
            k = (u.get("entity_id"), u.get("metric_family"), u.get("game_id"))
            if k not in seen:
                seen.add(k)
                existing.append(u)
        game_row["atomic_fact_units"] = existing
    return game_row
