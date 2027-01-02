"""Pure deterministic score-flow operator, AFU minting & SQLite row helpers (REQ-299 ENG-299-E4)."""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..refresh_stages.cbamatch_tactical_mount import pick_col

__all__ = [
    "FORFEIT_OR_NON_FINAL_STATUS",
    "NON_ADDITIVE_OVERLAP_WARNING_ZH",
    "SCORE_FLOW_METHODOLOGY_NOTE_ZH",
    "SWING_DISCLAIMER_ZH",
    "TACTICAL_METRIC_KEYS",
    "compute_score_flow_analysis",
    "mint_tactical_atomic_fact_units",
]

FORFEIT_OR_NON_FINAL_STATUS = "FORFEIT_OR_NON_FINAL_NO_STATS"
NON_ADDITIVE_OVERLAP_WARNING_ZH = (
    "注意：快攻得分(fast_break_points)与利用失误得分(turnovers_points)"
    "在活球抢断打快攻场景下存在统计口径重叠，严禁直接相加。"
)
SCORE_FLOW_METHODOLOGY_NOTE_ZH = "基于分钟级领先分差曲线计算的净分差波动，不代表未经核验的逐回合(PBP)无失分攻击波。"
SWING_DISCLAIMER_ZH = "分钟级净分差波动区间，非逐回合(PBP)无失分攻击波"
_GID_COLS = ("canonical_game_id", "game_id", "cba_net_cn_game_id", "match_id", "schedule_id")
_ORG_COLS = ("organization_id", "team_org_id", "org_id")
_DATE_COLS = ("game_date", "match_date", "date")
_TEAM_NAME_COLS = ("team_name", "organization_name", "team_name_source")

TACTICAL_METRIC_KEYS: Tuple[str, ...] = (
    "fast_break_points", "painted_area_points", "second_attack", "turnovers_points",
    "attack_ratio", "defend_ratio", "real_ratio", "valid_ratio",
    "offensive_rebound_ratio", "defensive_rebound_ratio", "assists_turnover", "lead_time_seconds",
)
_CORE_SCORING_LABELS_ZH: Tuple[Tuple[str, str, str], ...] = (
    ("fast_break_points", "快攻得分", "快攻"),
    ("painted_area_points", "内线得分", "禁区得分"),
    ("second_attack", "二次进攻得分", "二次进攻"),
    ("turnovers_points", "利用失误得分", "失误转化得分"),
)


def _to_float_opt(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return None
    if ":" in s:
        p = s.split(":")
        if len(p) == 2 and p[0].isdigit() and p[1].isdigit():
            return float(int(p[0]) * 60 + int(p[1]))
    try:
        return float(s.rstrip("%"))
    except ValueError:
        return None


def _to_int_opt(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return None


def _none_metrics_map() -> Dict[str, Optional[float]]:
    return {k: None for k in TACTICAL_METRIC_KEYS}


def _period_label_for_minute(minute: float) -> str:
    if minute <= 0:
        return "TIPOFF"
    if minute <= 48:
        return f"Q{min(4, int((minute - 1e-9) // 12) + 1)}"
    return f"OT{max(1, int((minute - 48 - 1e-9) // 5) + 1)}"


def _normalize_minute(val: Any) -> Optional[int | float]:
    f = _to_float_opt(val)
    return None if f is None else (int(f) if f.is_integer() else round(f, 2))


def _gid_where(cols: Set[str], gid: str) -> Tuple[str, List[Any]]:
    cands = [c for c in _GID_COLS if c in cols] or ["game_id"]
    return " OR ".join(f"{c} = ?" for c in cands), [gid] * len(cands)


def _metrics_table_name(tables: Set[str]) -> Optional[str]:
    return next((t for t in ("tactical_team_metrics", "tactical_team_stats", "tactical_team_advanced_stats") if t in tables), None)


def _games_table_names(tables: Set[str]) -> Tuple[str, ...]:
    return tuple(t for t in ("tactical_matches", "tactical_games") if t in tables)


def _row_side_norm(row: sqlite3.Row, cols: Set[str]) -> str:
    raw = pick_col(row, cols, "side", "home_away")
    if raw is not None:
        s = str(raw).strip().lower()
        if s in ("home", "h", "主", "主队"):
            return "home"
        if s in ("away", "a", "客", "客队"):
            return "away"
    if "is_home" in cols and row["is_home"] is not None:
        ih = row["is_home"]
        if isinstance(ih, bool):
            return "home" if ih else "away"
        if isinstance(ih, (int, float)):
            return "home" if int(ih) == 1 else "away"
        s = str(ih).strip().lower()
        if s in ("1", "true", "yes", "home"):
            return "home"
        if s in ("0", "false", "no", "away"):
            return "away"
    return ""


def _parse_score_process_rows(rows: Sequence[sqlite3.Row], sp_cols: Set[str]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for r in rows:
        raw_pts = pick_col(r, sp_cols, "points_json", "points")
        if raw_pts is not None:
            parsed: Any = raw_pts
            if isinstance(raw_pts, (str, bytes, bytearray)):
                try:
                    parsed = json.loads(raw_pts)
                except (ValueError, UnicodeDecodeError):
                    parsed = None
            if isinstance(parsed, list):
                out.extend(dict(pt) for pt in parsed if isinstance(pt, Mapping))
                continue
        out.append({c: r[c] for c in sp_cols})
    return out


def _extract_team_aliases(
    dataset: Any, org_id: Optional[str], display_name: Optional[str], team_names_meta: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    seen: List[str] = []

    def _add(raw: Any) -> None:
        s = str(raw or "").strip()
        if s and not s.upper().startswith("ORG-") and s not in seen:
            seen.append(s)

    _add(display_name)
    name_keys = ("competition_name", "display_competition_name", "corporate_name", "short_tag", "canonical_name", "short_name")
    if isinstance(team_names_meta, Mapping):
        for k in name_keys:
            _add(team_names_meta.get(k))
        for al in (team_names_meta.get("aliases") or ()):
            _add(al)
    oid = str(org_id or "").strip().upper()
    org_rec = (getattr(dataset, "by_org_id", None) or {}).get(oid) if (dataset is not None and oid) else None
    if isinstance(org_rec, Mapping):
        for k in name_keys:
            _add(org_rec.get(k))
        for al in (org_rec.get("aliases") or ()):
            _add(al)
    club_reg = getattr(dataset, "club_registry", None) if dataset is not None else None
    spec = club_reg.get_spec(oid) if (club_reg is not None and oid) else None
    if spec is not None:
        _add(getattr(spec, "canonical_name", None))
        _add(getattr(spec, "short_name", None))
        for sp in (getattr(spec, "sponsors", ()) or ()):
            if isinstance(sp, (tuple, list)) and sp:
                _add(sp[0])
    return seen


def compute_score_flow_analysis(
    points: Sequence[Mapping[str, Any]],
    *,
    game_id: str = "",
    home_score: Optional[int] = None,
    away_score: Optional[int] = None,
    home_team_name: Optional[str] = None,
    away_team_name: Optional[str] = None,
    home_org_id: Optional[str] = None,
    away_org_id: Optional[str] = None,
    min_swing_points: int = 8,
    top_k: int = 3,
) -> Dict[str, Any]:
    """Deterministic score-flow & Top-K minute-level net_margin_swings operator."""
    by_min: Dict[float, Tuple[int | float, int, Optional[str]]] = {}
    for row in points or ():
        if not isinstance(row, Mapping):
            continue
        m_val = _normalize_minute(row.get("minute"))
        ls_val = _to_int_opt(row.get("lead_score") if "lead_score" in row else row.get("margin"))
        if m_val is not None and ls_val is not None:
            by_min[float(m_val)] = (m_val, ls_val, str(row.get("period_label") or "").strip() or None)

    exp_margin = (int(home_score) - int(away_score)) if (home_score is not None and away_score is not None) else None
    if not by_min:
        return {
            "tactical_status": "UNAVAILABLE", "game_id": game_id, "granularity": "MINUTE_LEVEL_NET_MARGIN_SWING",
            "methodology_note_zh": SCORE_FLOW_METHODOLOGY_NOTE_ZH, "virtual_anchor": {"minute": 0, "lead_score": 0},
            "sample_points_count": 0, "final_minute": None, "is_overtime": False, "end_lead_score": None,
            "expected_final_margin": exp_margin, "end_point_aligned": None, "end_point_discrepancy": None,
            "max_home_lead": None, "max_away_lead": None, "lead_changes": None, "ties": None,
            "winner_side": None, "winner_max_deficit_overcome": None, "tie_minutes": [],
            "lead_change_minutes": [], "inflection_events": [], "net_margin_swings": [],
            "lead_score_series": [],
        }

    by_min.setdefault(0.0, (0, 0, "TIPOFF"))
    ordered = [by_min[k] for k in sorted(by_min.keys())]
    final_minute, end_lead = ordered[-1][0], ordered[-1][1]
    discrepancy = (end_lead - exp_margin) if exp_margin is not None else None
    max_home_lead = max(0, max(s for _, s, _ in ordered))
    max_away_lead = max(0, max(-s for _, s, _ in ordered))

    ties = lead_changes = 0
    tie_minutes: List[int | float] = []
    lead_change_minutes: List[int | float] = []
    inflection_events: List[Dict[str, Any]] = []
    last_leader: Optional[str] = None
    for m_val, s_val, pl in ordered[1:]:
        p_lbl = pl or _period_label_for_minute(float(m_val))
        if s_val == 0:
            ties += 1
            tie_minutes.append(m_val)
            inflection_events.append({"minute": m_val, "period_label": p_lbl, "event": "TIE", "lead_score": 0})
        else:
            cur_leader = "home" if s_val > 0 else "away"
            if last_leader is not None and cur_leader != last_leader:
                lead_changes += 1
                lead_change_minutes.append(m_val)
                inflection_events.append({"minute": m_val, "period_label": p_lbl, "event": "LEAD_CHANGE", "new_leader": cur_leader, "lead_score": s_val})
            last_leader = cur_leader

    final_ref = exp_margin if exp_margin is not None else end_lead
    winner_side = "home" if final_ref > 0 else ("away" if final_ref < 0 else None)
    winner_max_deficit = max_away_lead if winner_side == "home" else (max_home_lead if winner_side == "away" else 0)

    raw_swings: List[Dict[str, Any]] = []
    seg_dir = seg_start = seg_end = 0

    def _flush(st_i: int, en_i: int, direction: int) -> None:
        if direction == 0 or en_i <= st_i:
            return
        while st_i < en_i and ordered[st_i + 1][1] == ordered[st_i][1]:
            st_i += 1
        while en_i > st_i and ordered[en_i - 1][1] == ordered[en_i][1]:
            en_i -= 1
        s0, s1 = ordered[st_i][1], ordered[en_i][1]
        mag = abs(s1 - s0)
        if mag < min_swing_points:
            return
        side = "home" if direction > 0 else "away"
        end_m = ordered[en_i][0]
        raw_swings.append({
            "side": side,
            "organization_id": home_org_id if side == "home" else away_org_id,
            "team_name": home_team_name if side == "home" else away_team_name,
            "start_minute": ordered[st_i][0],
            "end_minute": end_m,
            "period_label": ordered[en_i][2] or _period_label_for_minute(float(end_m)),
            "start_lead_score": s0,
            "end_lead_score": s1,
            "net_swing_points": mag,
            "swing_granularity": "MINUTE_LEVEL_NET_MARGIN_SWING",
            "disclaimer_zh": SWING_DISCLAIMER_ZH,
        })

    for idx in range(1, len(ordered)):
        delta = ordered[idx][1] - ordered[idx - 1][1]
        if delta == 0:
            if seg_dir != 0:
                seg_end = idx
            continue
        step_dir = 1 if delta > 0 else -1
        if seg_dir == 0:
            seg_dir, seg_start, seg_end = step_dir, idx - 1, idx
        elif step_dir == seg_dir:
            seg_end = idx
        else:
            _flush(seg_start, seg_end, seg_dir)
            seg_dir, seg_start, seg_end = step_dir, idx - 1, idx
    _flush(seg_start, seg_end, seg_dir)
    raw_swings.sort(key=lambda s: (-int(s["net_swing_points"]), float(s["start_minute"]), float(s["end_minute"]), str(s["side"])))

    return {
        "tactical_status": "AVAILABLE", "game_id": game_id, "granularity": "MINUTE_LEVEL_NET_MARGIN_SWING",
        "methodology_note_zh": SCORE_FLOW_METHODOLOGY_NOTE_ZH, "virtual_anchor": {"minute": 0, "lead_score": 0},
        "sample_points_count": len(ordered), "final_minute": final_minute,
        "is_overtime": any(float(m) > 48.0 for m, _, _ in ordered),
        "end_lead_score": end_lead, "expected_final_margin": exp_margin,
        "end_point_aligned": (discrepancy == 0) if discrepancy is not None else None,
        "end_point_discrepancy": discrepancy, "max_home_lead": max_home_lead, "max_away_lead": max_away_lead,
        "lead_changes": lead_changes, "ties": ties, "winner_side": winner_side,
        "winner_max_deficit_overcome": winner_max_deficit, "tie_minutes": tie_minutes,
        "lead_change_minutes": lead_change_minutes, "inflection_events": inflection_events,
        "net_margin_swings": raw_swings[: max(0, int(top_k))],
        "lead_score_series": [
            {"minute": m, "period_label": pl or _period_label_for_minute(float(m)), "lead_score": s}
            for m, s, pl in ordered
        ],
    }


def mint_tactical_atomic_fact_units(
    dataset: Any, *, game_id: str, tactical_attribution: Mapping[str, Any],
    score_flow_analysis: Mapping[str, Any], team_names: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Mint valid AFU entries for core tactical diffs & score-flow swing nodes with dual-name/3-state aliases."""
    if tactical_attribution.get("tactical_status") != "AVAILABLE":
        return []
    units: List[Dict[str, Any]] = []
    h_blk = tactical_attribution.get("home") if isinstance(tactical_attribution.get("home"), Mapping) else {}
    a_blk = tactical_attribution.get("away") if isinstance(tactical_attribution.get("away"), Mapping) else {}
    h_oid, a_oid = str(h_blk.get("organization_id") or "").strip(), str(a_blk.get("organization_id") or "").strip()
    tn_h = (team_names or {}).get("home") if isinstance(team_names, Mapping) else None
    tn_a = (team_names or {}).get("away") if isinstance(team_names, Mapping) else None
    h_name = str((tn_h.get("competition_name") if isinstance(tn_h, Mapping) else None) or h_blk.get("team_name") or h_oid).strip()
    a_name = str((tn_a.get("competition_name") if isinstance(tn_a, Mapping) else None) or a_blk.get("team_name") or a_oid).strip()
    h_als = _extract_team_aliases(dataset, h_oid, h_name, tn_h if isinstance(tn_h, Mapping) else None)
    a_als = _extract_team_aliases(dataset, a_oid, a_name, tn_a if isinstance(tn_a, Mapping) else None)
    h_met = h_blk.get("metrics") if isinstance(h_blk.get("metrics"), Mapping) else {}
    a_met = a_blk.get("metrics") if isinstance(a_blk.get("metrics"), Mapping) else {}
    hma = tactical_attribution.get("home_minus_away") if isinstance(tactical_attribution.get("home_minus_away"), Mapping) else {}

    fmt_n = lambda v: str(int(v)) if float(v).is_integer() else f"{float(v):.1f}"
    for key, label_zh, alt_zh in _CORE_SCORING_LABELS_ZH:
        hv, av, dv = h_met.get(key), a_met.get(key), hma.get(key)
        overlap = key in ("fast_break_points", "turnovers_points")
        for oid, nm, als, val, extra in (
            (h_oid, h_name, h_als, hv, [av, dv] if (av is not None and dv is not None) else []),
            (a_oid, a_name, a_als, av, []),
        ):
            if val is not None and oid:
                s_val = fmt_n(val)
                u: Dict[str, Any] = {
                    "entity_id": oid, "entity_name": nm, "team_name_aliases": list(als), "entity_aliases": list(als),
                    "metric_family": f"tactical_diff.{key}", "stat_key": key,
                    "canonical_phrase_zh": f"{nm}{label_zh}{s_val}分",
                    "accepted_variants_zh": list(dict.fromkeys([f"{a}{label_zh}{s_val}分" for a in als] + [f"{a}{alt_zh}{s_val}分" for a in als[:3]])),
                    "numbers": [val, *extra], "game_id": game_id,
                }
                if overlap:
                    u["non_additive_overlap_warning"] = True
                units.append(u)

    if score_flow_analysis.get("tactical_status") == "AVAILABLE":
        w_side, w_def = score_flow_analysis.get("winner_side"), _to_int_opt(score_flow_analysis.get("winner_max_deficit_overcome"))
        if w_side in ("home", "away") and w_def and w_def > 0:
            w_oid, w_nm, w_als = (h_oid, h_name, h_als) if w_side == "home" else (a_oid, a_name, a_als)
            if w_oid:
                units.append({
                    "entity_id": w_oid, "entity_name": w_nm, "team_name_aliases": list(w_als), "entity_aliases": list(w_als),
                    "metric_family": "tactical_score_flow.comeback", "canonical_phrase_zh": f"{w_nm}最多落后{w_def}分完成逆转",
                    "accepted_variants_zh": list(dict.fromkeys([f"{a}逆转{w_def}分" for a in w_als] + [f"{a}最多落后{w_def}分" for a in w_als])),
                    "numbers": [w_def], "game_id": game_id,
                })
        for sw in (score_flow_analysis.get("net_margin_swings") or ())[:3]:
            sw_oid, sw_nm, sw_als = (h_oid, h_name, h_als) if sw.get("side") == "home" else (a_oid, a_name, a_als)
            pts_n = _to_int_opt(sw.get("net_swing_points"))
            if sw_oid and pts_n is not None:
                st_m, en_m, p_lbl = sw.get("start_minute"), sw.get("end_minute"), sw.get("period_label")
                units.append({
                    "entity_id": sw_oid, "entity_name": sw_nm, "team_name_aliases": list(sw_als), "entity_aliases": list(sw_als),
                    "metric_family": "tactical_score_flow.net_margin_swing", "swing_granularity": "MINUTE_LEVEL_NET_MARGIN_SWING",
                    "canonical_phrase_zh": f"{sw_nm}在第{st_m}至{en_m}分钟({p_lbl})净分差净胜{pts_n}分",
                    "accepted_variants_zh": list(dict.fromkeys([f"{a}{p_lbl}净分差波动{pts_n}分" for a in sw_als] + [f"{a}第{st_m}至{en_m}分钟净胜{pts_n}分" for a in sw_als])),
                    "numbers": [pts_n, st_m, en_m], "game_id": game_id,
                })
    return units
