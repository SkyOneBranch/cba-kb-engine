"""Postgame recap stat-diff synthesis, injury-rotation separation, and canonical team display (REQ-292).

Modular helper for Phase 3 Stage 6 (v2.9.2) keeping all mcp_domains/*.py safely under 950 lines.
100% Python stdlib, deterministic, strict Unknown != 0 semantics.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..game_analytics import _metric_of, normalize_competition_phase
from .availability_calculators import _row_positive_minutes
from .dataset_optional_domains import query_dataset_injury_events
from .fact_unit_helpers import collect_active_roster_uids_for_side, is_active_player_for_injury_signal
from .team_names_and_resolution import CORPORATE_NAME_BY_ORG, SHORT_TAG_BY_ORG

_TERMINAL_INJURY_STATUSES = frozenset({
    "RESOLVED", "SUPERSEDED_BY_APPEARANCE", "RETURNED", "RETURNED_TO_PLAY", "CLEARED", "INACTIVE",
})
_TERMINAL_AVAIL_CODES = frozenset({"RETURNED_TO_PLAY", "RETURNED", "CLEARED", "ACTIVE_HEALTHY"})


def _exact_int_or_none(v: Any) -> Optional[int]:
    if v is None or isinstance(v, bool): return None
    if isinstance(v, int): return v
    return int(v) if (isinstance(v, float) and math.isfinite(v) and v.is_integer()) else None


def _finite_float_or_none(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool): return None
    return float(v) if (isinstance(v, (int, float)) and math.isfinite(float(v))) else None


def resolve_canonical_season_team_display(
    dataset: Any, org_id: Optional[str], team_names_side: Optional[Mapping[str, Any]] = None,
    *, season: Optional[str] = None, fallback_primary: Any = None, fallback_alt: Any = None,
) -> Optional[str]:
    """Return a single canonical club display name per (org_id, season) for slate headers, signals & H2H."""
    oid = str(org_id or "").strip().upper()
    sea = str(season or "").strip()
    if oid and dataset is not None:
        org_rec = (getattr(dataset, "by_org_id", None) or {}).get(oid)
        if isinstance(org_rec, Mapping):
            for k in ("short_name", "canonical_name"):
                val = str(org_rec.get(k) or "").strip()
                if val and not val.upper().startswith("ORG-"):
                    return val
        club_reg = getattr(dataset, "club_registry", None)
        spec = club_reg.get_spec(oid) if club_reg is not None else None
        if spec is not None:
            for val in (spec.short_name, spec.canonical_name):
                s = str(val or "").strip()
                if s and not s.upper().startswith("ORG-"):
                    return s
    if oid:
        for tbl in (CORPORATE_NAME_BY_ORG, SHORT_TAG_BY_ORG):
            if tbl.get(oid):
                return tbl[oid]
    if isinstance(team_names_side, Mapping) and sea:
        hist_m = team_names_side.get("historical_names")
        if isinstance(hist_m, Mapping):
            hv = str(hist_m.get(sea) or "").strip()
            if hv and not hv.upper().startswith("ORG-"): return hv
    # Deterministic per-(org_id, season) majority vote across dataset.match_results before raw fallback tags
    if oid and sea and dataset is not None:
        counts: Dict[str, int] = {}
        for mr in getattr(dataset, "match_results", ()) or ():
            if not isinstance(mr, Mapping) or str(mr.get("season") or "").strip() != sea:
                continue
            for o_k, n_keys in (("home_org_id", ("home_team", "home_team_name")), ("away_org_id", ("away_team", "away_team_name"))):
                if str(mr.get(o_k) or "").strip().upper() == oid:
                    for nk in n_keys:
                        nv = str(mr.get(nk) or "").strip()
                        if nv and not nv.upper().startswith("ORG-"):
                            counts[nv] = counts.get(nv, 0) + 1
                            break
        if counts:
            return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    if isinstance(team_names_side, Mapping):
        for cand in (team_names_side.get("short_tag"), team_names_side.get("competition_name"), team_names_side.get("display_competition_name")):
            s = str(cand or "").strip()
            if s and not s.upper().startswith("ORG-"): return s
    for cand in (fallback_primary, fallback_alt):
        s = str(cand or "").strip()
        if s and not s.upper().startswith("ORG-"):
            return s
    return oid or None


def enrich_quarter_scores_with_flow(norm_qs: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Attach deterministic flow_summary to normalized quarter_scores (returns None if unavailable)."""
    if not isinstance(norm_qs, Mapping):
        return None
    hq, aq = norm_qs.get("home"), norm_qs.get("away")
    if not isinstance(hq, list) or not isinstance(aq, list) or len(hq) < 4 or len(hq) != len(aq):
        return None
    h_ints = [_exact_int_or_none(x) for x in hq]
    a_ints = [_exact_int_or_none(x) for x in aq]
    if any(x is None for x in h_ints) or any(x is None for x in a_ints):
        return None
    h_vals = [int(x) for x in h_ints if x is not None]
    a_vals = [int(x) for x in a_ints if x is not None]
    ot_periods = _exact_int_or_none(norm_qs.get("overtime_periods"))
    if ot_periods is None:
        ot_periods = max(0, len(h_vals) - 4)
    h_h1, a_h1 = h_vals[0] + h_vals[1], a_vals[0] + a_vals[1]
    h_q3, a_q3 = h_h1 + h_vals[2], a_h1 + a_vals[2]
    out = dict(norm_qs)
    out["overtime_periods"] = ot_periods
    out["flow_summary"] = {
        "first_half_score": {"home": h_h1, "away": a_h1, "margin": h_h1 - a_h1},
        "third_quarter_cum_score": {"home": h_q3, "away": a_q3, "margin": h_q3 - a_q3},
        "final_margin": sum(h_vals) - sum(a_vals),
        "is_overtime": bool(ot_periods > 0),
    }
    return out


def _sum_box_metric(entries: Sequence[Mapping[str, Any]], key: str) -> Optional[int]:
    if not entries:
        return None
    vals: List[int] = []
    for e in entries:
        iv = _exact_int_or_none(e.get(key))
        if iv is None:
            return None
        vals.append(iv)
    return sum(vals)


def build_slate_team_totals(
    raw_team_totals: Optional[Mapping[str, Any]],
    boxscore: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Build spec-normalized team_totals for FINAL daily_slate games (Unknown != 0)."""
    if not isinstance(raw_team_totals, Mapping):
        return None
    status = str(raw_team_totals.get("status") or "").strip().upper()
    if status != "AVAILABLE":
        return {"status": status or "UNAVAILABLE", "roster_logged_counts": dict(raw_team_totals.get("roster_logged_counts") or {}), "home": None, "away": None}

    def _norm_side(side: str) -> Optional[Dict[str, Any]]:
        src = raw_team_totals.get(side)
        if not isinstance(src, Mapping):
            return None
        b_rows = [r for r in ((boxscore or {}).get(side) or ()) if isinstance(r, Mapping)]
        fgm = _exact_int_or_none(src.get("fgm"))
        fga = _exact_int_or_none(src.get("fga"))
        if fgm is None and b_rows:
            fgm = _sum_box_metric(b_rows, "fgm")
        if fga is None and b_rows:
            fga = _sum_box_metric(b_rows, "fga")
        return {
            "logged_players": _exact_int_or_none(src.get("logged_players")),
            "points": _exact_int_or_none(src.get("pts") if "pts" in src else src.get("points")),
            "fgm": fgm, "fga": fga,
            "tpm": _exact_int_or_none(src.get("fg3m") if "fg3m" in src else src.get("tpm")),
            "tpa": _exact_int_or_none(src.get("fg3a") if "fg3a" in src else src.get("tpa")),
            "ftm": _exact_int_or_none(src.get("ftm")), "fta": _exact_int_or_none(src.get("fta")),
            "rebounds": _exact_int_or_none(src.get("reb") if "reb" in src else src.get("rebounds")),
            "oreb": _exact_int_or_none(src.get("oreb")), "dreb": _exact_int_or_none(src.get("dreb")),
            "assists": _exact_int_or_none(src.get("ast") if "ast" in src else src.get("assists")),
            "turnovers": _exact_int_or_none(src.get("tov") if "tov" in src else src.get("turnovers")),
            "steals": _exact_int_or_none(src.get("stl") if "stl" in src else src.get("steals")),
            "blocks": _exact_int_or_none(src.get("blk") if "blk" in src else src.get("blocks")),
        }

    out: Dict[str, Any] = {
        "status": "AVAILABLE",
        "roster_logged_counts": dict(raw_team_totals.get("roster_logged_counts") or {}),
        "home": _norm_side("home"),
        "away": _norm_side("away"),
    }
    if "pts_reconciled" in raw_team_totals:
        out["pts_reconciled"] = raw_team_totals["pts_reconciled"]
    return out


def build_key_stat_diffs_and_afus(
    *, h_oid: str, a_oid: str, h_name: str, a_name: str,
    team_totals: Optional[Mapping[str, Any]], quarter_scores: Optional[Mapping[str, Any]],
    game_id: str = "",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deterministically extract top 2-3 team stat diffs and entity/game-bound AFUs for a FINAL game."""
    cands: List[Tuple[float, int, Dict[str, Any], List[Any]]] = []
    tt_h = (team_totals or {}).get("home") if isinstance(team_totals, Mapping) else None
    tt_a = (team_totals or {}).get("away") if isinstance(team_totals, Mapping) else None

    if isinstance(tt_h, Mapping) and isinstance(tt_a, Mapping):
        h_tpm, a_tpm = _exact_int_or_none(tt_h.get("tpm")), _exact_int_or_none(tt_a.get("tpm"))
        if h_tpm is not None and a_tpm is not None and h_tpm != a_tpm:
            h_tp, a_tp = 3 * h_tpm, 3 * a_tpm
            pd = h_tp - a_tp
            s = f"{h_name}三分命中{h_tpm}记对阵{a_name}{a_tpm}记，{h_name if pd > 0 else a_name}外线净胜{abs(pd)}分"
            cands.append((abs(pd) * 1.2, 0, {"metric": "three_point_points_diff", "unit": "points", "home_val": h_tp, "away_val": a_tp, "home_tpm": h_tpm, "away_tpm": a_tpm, "diff": pd, "summary_zh": s}, [h_tpm, a_tpm, abs(pd)]))

        for rank, key, metric_id, weight, fmt_fn in (
            (1, "rebounds", "rebounds_diff", 1.5, lambda hv, av, d: f"总篮板{h_name}{hv}比{av}{a_name}，{h_name if d > 0 else a_name}净胜{abs(d)}个篮板"),
            (2, "oreb", "oreb_diff", 2.0, lambda hv, av, d: f"前场篮板{h_name}{hv}比{av}{a_name}，{h_name if d > 0 else a_name}多抢{abs(d)}个前场板"),
            (3, "turnovers", "turnovers_diff", 1.8, lambda hv, av, d: f"失误{h_name}{hv}次对阵{a_name}{av}次，{h_name if d < 0 else a_name}少失误{abs(d)}次"),
            (4, "assists", "assists_diff", 1.3, lambda hv, av, d: f"助攻{h_name}{hv}比{av}{a_name}，{h_name if d > 0 else a_name}多出{abs(d)}次助攻"),
        ):
            hv, av = _exact_int_or_none(tt_h.get(key)), _exact_int_or_none(tt_a.get(key))
            if hv is not None and av is not None and hv != av:
                d = hv - av
                cands.append((abs(d) * weight, rank, {"metric": metric_id, "home_val": hv, "away_val": av, "diff": d, "summary_zh": fmt_fn(hv, av, d)}, [hv, av, abs(d)]))

    flow = (quarter_scores or {}).get("flow_summary") if isinstance(quarter_scores, Mapping) else None
    fh = flow.get("first_half_score") if isinstance(flow, Mapping) else None
    if isinstance(fh, Mapping):
        h1, a1, m1 = _exact_int_or_none(fh.get("home")), _exact_int_or_none(fh.get("away")), _exact_int_or_none(fh.get("margin"))
        if h1 is not None and a1 is not None and m1 is not None and m1 != 0:
            s = f"半场比分{h_name}{h1}比{a1}{a_name}，{h_name if m1 > 0 else a_name}半场领先{abs(m1)}分"
            cands.append((abs(m1) * 1.0, 5, {"metric": "first_half_margin", "unit": "points", "home_val": h1, "away_val": a1, "diff": m1, "summary_zh": s}, [h1, a1, abs(m1)]))

    cands.sort(key=lambda t: (-t[0], t[1]))
    diffs, afus = [], []
    eid = f"{h_oid}:{a_oid}" if (h_oid and a_oid) else (h_oid or a_oid or "MATCH")
    ename = f"{h_name}对阵{a_name}"
    for _, _, item, nums in cands[:3]:
        diffs.append(item)
        afu: Dict[str, Any] = {
            "entity_id": eid, "entity_name": ename, "metric_family": f"key_stat_diff_{item['metric']}",
            "canonical_phrase_zh": item["summary_zh"], "accepted_variants_zh": [item["summary_zh"]], "numbers": nums,
        }
        if game_id:
            afu["game_id"] = game_id
        afus.append(afu)
    return diffs, afus


def _prev_season_span(season: str) -> Optional[str]:
    s = str(season or "").strip()
    if len(s) == 9 and s[4] == "-" and s[:4].isdigit() and s[5:].isdigit():
        return f"{int(s[:4]) - 1}-{int(s[:4])}"
    return None


def _compute_rotation_baseline(
    idx: Mapping[str, Any], uid: str, m_season: str, p_only_logs: Sequence[Mapping[str, Any]],
) -> Tuple[bool, float, float]:
    """Return (qualifies_rotation, sort_mpg, sort_ppg) deterministically with strict REGULAR prior phase."""
    cur_mpg: Optional[float] = None
    cur_ppg: Optional[float] = None
    cur_qual = False
    if p_only_logs:
        mins_vals = [v for g in p_only_logs if (v := _finite_float_or_none(_metric_of(g, "minutes_played") if _metric_of(g, "minutes_played") is not None else _metric_of(g, "minutes"))) is not None]
        pts_vals = [v for g in p_only_logs if (v := _finite_float_or_none(_metric_of(g, "points"))) is not None]
        cur_mpg = (sum(mins_vals) / len(mins_vals)) if mins_vals else None
        cur_ppg = (sum(pts_vals) / len(pts_vals)) if pts_vals else None
        cur_qual = (cur_mpg is not None and cur_mpg >= 10.0) or (cur_mpg is None and cur_ppg is not None and cur_ppg >= 6.0)
        if cur_qual:
            return True, round(cur_mpg or 0.0, 2), round(cur_ppg or 0.0, 2)

    prev_sea = _prev_season_span(m_season)
    prior_cands: List[Tuple[int, float, float, bool]] = []
    if prev_sea:
        for sr in idx.get("sstats_by_uid", {}).get(uid, ()) or ():
            if not isinstance(sr, Mapping) or str(sr.get("season") or "").strip() != prev_sea:
                continue
            if normalize_competition_phase(sr) != "REGULAR":
                continue
            gp = _exact_int_or_none(sr.get("games_played") if "games_played" in sr else sr.get("gp")) or 0
            mpg = _finite_float_or_none(sr.get("minutes_per_game") if "minutes_per_game" in sr else sr.get("mpg"))
            if mpg is None and gp > 0:
                mtot = _finite_float_or_none(sr.get("minutes_total") if "minutes_total" in sr else sr.get("minutes"))
                mpg = (mtot / gp) if mtot is not None else None
            ppg = _finite_float_or_none(sr.get("points_per_game") if "points_per_game" in sr else sr.get("ppg"))
            if ppg is None and gp > 0:
                ptot = _finite_float_or_none(sr.get("points_total") if "points_total" in sr else sr.get("points"))
                ppg = (ptot / gp) if ptot is not None else None
            p_qual = gp >= 15 and ((mpg is not None and mpg >= 12.0) or (ppg is not None and ppg >= 8.0))
            prior_cands.append((gp, mpg if mpg is not None else -1.0, ppg if ppg is not None else -1.0, p_qual))

    if prior_cands:
        prior_cands.sort(key=lambda t: (-t[0], -t[1], -t[2]))
        _, p_mpg_raw, p_ppg_raw, p_qual = prior_cands[0]
        p_mpg, p_ppg = max(0.0, p_mpg_raw), max(0.0, p_ppg_raw)
        return p_qual, round(cur_mpg if cur_mpg is not None else p_mpg, 2), round(cur_ppg if cur_ppg is not None else p_ppg, 2)
    return False, round(cur_mpg or 0.0, 2), round(cur_ppg or 0.0, 2)


def _format_injury_item_zh(item: Mapping[str, Any]) -> str:
    team_nm, pname = str(item.get("team_name") or "").strip(), str(item.get("player_name") or "").strip()
    tier, missed = str(item.get("qualification_tier") or "").strip().upper(), int(item.get("consecutive_team_games_missed") or 0)
    if tier == "ROTATION_ABSENCE":
        detail = f"连续缺席{missed}场"
    else:
        base = str(item.get("summary_zh") or item.get("availability_code") or "伤停").strip()
        detail = f"{base}，连缺{missed}场" if (missed > 0 and "缺席" not in base and "连缺" not in base) else base
    return f"{team_nm}·{pname}（{detail}）"


def _is_strictly_prior(gd: str, gid: str, t_date: str, target_game_id: str) -> bool:
    if not t_date or not gd: return False
    return gd < t_date or (gd == t_date and bool(target_game_id) and bool(gid) and gid < target_game_id)


def _causal_prior_entries(idx: Mapping[str, Any], uid: str, m_season: str, t_date: str, target_game_id: str) -> List[Tuple[str, str, Mapping[str, Any]]]:
    if not t_date: return []
    raw = idx.get("logs_by_uid_season", {}).get((uid, m_season), ()) or ()
    return [(gd, gid, gl) for gd, gid, gl in raw if _is_strictly_prior(gd, gid, t_date, target_game_id)]


def build_key_injury_matchup_signal(
    dataset: Any, idx: Mapping[str, Any], *, h_oid: str, a_oid: str, h_disp: str, a_disp: str,
    m_season: str, t_date: str, all_matches: Sequence[Mapping[str, Any]], tier: str = "public",
    max_per_team: int = 3, target_game_id: str = "", out_diag: Optional[Dict[str, int]] = None,
) -> Optional[Dict[str, Any]]:
    """Build Tier-1/Tier-2 separated KEY_INJURY_MATCHUP signal with causal cutoff, per-player dedup & Top-3 cap."""
    if not (h_oid and a_oid and dataset is not None): return None
    p_by_uid = getattr(dataset, "by_person_uid", None) or getattr(dataset, "_person_by_uid", None) or {}
    strict_prior_matches = [m for m in all_matches if isinstance(m, Mapping) and str(m.get("status") or "").strip().upper() == "FINAL" and _is_strictly_prior(str(m.get("game_date") or "").strip()[:10], str(m.get("game_id") or "").strip(), t_date, target_game_id)]
    final_prior_gids = {str(m.get("game_id") or "").strip() for m in strict_prior_matches} | {str(g).strip() for g, d in (idx.get("final_date_by_gid") or {}).items() if _is_strictly_prior(str(d or "")[:10], str(g or "").strip(), t_date, target_game_id)}
    final_items: List[Dict[str, Any]] = []
    inj_eids: List[str] = [h_oid, a_oid]
    folded_zero_gp_count = 0

    for side_oid, side_nm in ((h_oid, h_disp), (a_oid, a_disp)):
        side_items: List[Tuple[int, float, float, int, str, Dict[str, Any]]] = []
        best_ev_by_key: Dict[str, Tuple[Tuple[str, str], Dict[str, Any]]] = {}
        active_uids_side = collect_active_roster_uids_for_side(dataset, idx, side_oid, m_season, ref_date=t_date or None)
        org_injs = query_dataset_injury_events(dataset, organization_id=side_oid, season=m_season or None, as_of_ymd=t_date or None, match_results=strict_prior_matches, tier=tier)
        for ev in org_injs:
            if str(ev.get("resolution_status") or "ACTIVE").strip().upper() in _TERMINAL_INJURY_STATUSES or str(ev.get("availability_code") or "").strip().upper() in _TERMINAL_AVAIL_CODES:
                continue
            pu = str(ev.get("person_uid") or "").strip()
            if not is_active_player_for_injury_signal(pu, p_by_uid, active_uids_side, season=m_season, ref_date=t_date or None):
                continue
            ev_date = str(ev.get("event_date") or "").strip()[:10]
            prior_e = _causal_prior_entries(idx, pu, m_season, t_date, target_game_id) if pu else []
            has_midx = bool(all_matches or idx.get("final_date_by_gid"))
            if ev_date and any(ev_date < gd < t_date and (gid in final_prior_gids if has_midx else str(gl.get("status") or gl.get("game_status") or "").strip().upper() in ("", "FINAL")) and _row_positive_minutes(gl) for gd, gid, gl in prior_e):
                continue  # Superseded by prior-day FINAL appearance with positive minutes
            dedup_k = pu or str(ev.get("player_name") or "").strip()
            ev_rank = (ev_date, str(ev.get("event_id") or "").strip())
            if dedup_k not in best_ev_by_key or ev_rank > best_ev_by_key[dedup_k][0]:
                best_ev_by_key[dedup_k] = (ev_rank, ev)

        confirmed_by_uid: Dict[str, Dict[str, Any]] = {}
        for _, ev in best_ev_by_key.values():
            pu = str(ev.get("person_uid") or "").strip()
            pnm = str(ev.get("player_name") or (dataset._person_display_name(pu) if pu and hasattr(dataset, "_person_display_name") else pu)).strip()
            p_logs = [gl for _, _, gl in _causal_prior_entries(idx, pu, m_season, t_date, target_game_id)] if pu else []
            _, r_mpg, r_ppg = _compute_rotation_baseline(idx, pu, m_season, p_logs) if pu else (False, 0.0, 0.0)
            rec = {
                "organization_id": side_oid, "team_name": side_nm, "person_uid": pu or None, "player_name": pnm,
                "availability_code": ev.get("availability_code"), "summary_zh": ev.get("summary_zh"), "qualification_tier": "CONFIRMED_INJURY",
            }
            if pu:
                confirmed_by_uid[pu] = rec
            _out_pri = 0 if str(ev.get("availability_code") or "").upper() == "OUT_INDEFINITE" else 1
            side_items.append((0, _out_pri, -r_mpg, -r_ppg, pu or pnm, rec))

        if hasattr(dataset, "_club_roster_uids") and hasattr(dataset, "_compute_person_form_and_injuries"):
            for r_uid in dataset._club_roster_uids(side_oid, m_season or None):
                if not r_uid or not is_active_player_for_injury_signal(str(r_uid), p_by_uid, active_uids_side, season=m_season, ref_date=t_date or None):
                    continue
                p_logs = [gl for _, _, gl in _causal_prior_entries(idx, str(r_uid), m_season, t_date, target_game_id)]
                raw_f, _ = dataset._compute_person_form_and_injuries(r_uid, vis_logs=p_logs, match_results_override=strict_prior_matches, season=m_season or None, as_of=t_date or None, explicit_club_id=side_oid, tier=tier)
                missed = int((raw_f.get("availability_status") or {}).get("consecutive_team_games_missed") or 0)
                if r_uid in confirmed_by_uid:
                    if missed > 0:
                        confirmed_by_uid[r_uid]["consecutive_team_games_missed"] = missed
                    continue
                if missed < 3: continue
                qualifies, r_mpg, r_ppg = _compute_rotation_baseline(idx, str(r_uid), m_season, p_logs)
                if not qualifies: continue
                avail_st = raw_f.get("availability_status") or {}
                _club_done = sum(1 for m in strict_prior_matches if (not m_season or str(m.get("season") or "").strip() == m_season) and side_oid in (str(m.get("home_org_id") or "").strip(), str(m.get("away_org_id") or "").strip()))
                if max(_club_done, int(avail_st.get("team_completed_games") or 0)) >= 10 and int(avail_st.get("player_games_played") or 0) == 0:
                    folded_zero_gp_count += 1; continue
                rec = {
                    "organization_id": side_oid, "team_name": side_nm, "person_uid": r_uid, "player_name": dataset._person_display_name(r_uid),
                    "availability_code": "LONG_ABSENCE_WARNING", "consecutive_team_games_missed": missed,
                    "summary_zh": f"连续缺席{missed}场", "qualification_tier": "ROTATION_ABSENCE",
                }
                side_items.append((1, 0, -r_mpg, -r_ppg, str(r_uid), rec))

        side_items.sort(key=lambda t: (t[0], t[1], t[2], t[3], t[4]))
        for _, _, _, _, _, rec in side_items[:max_per_team]:
            final_items.append(rec)
            if rec.get("person_uid") and rec["person_uid"] not in inj_eids:
                inj_eids.append(rec["person_uid"])

    if out_diag is not None: out_diag["folded_season_zero_gp_inactive_count"] = folded_zero_gp_count
    if not final_items: return None
    pair_h2h = idx["h2h_by_pair"].get((m_season, min(h_oid, a_oid), max(h_oid, a_oid)), ())
    prior_h2h = [g for g in pair_h2h if _is_strictly_prior(str(g.get("game_date") or "")[:10], str(g.get("game_id") or "").strip(), t_date, target_game_id)]
    p_desc = "；".join(_format_injury_item_zh(x) for x in final_items[: max_per_team * 2])
    h2h_desc = ""
    if prior_h2h:
        last_h = prior_h2h[-1]
        lh_nm = h_disp if last_h["home_org_id"] == h_oid else a_disp
        la_nm = a_disp if last_h["away_org_id"] == a_oid else h_disp
        h2h_desc = f"；本季前序交手{lh_nm}{last_h['home_score']}比{last_h['away_score']}{la_nm}"
    return {"code": "KEY_INJURY_MATCHUP", "weight": 22, "entity_ids": inj_eids, "summary_zh": f"赛前伤停对位：{p_desc}{h2h_desc}", "details": {"injuries_and_absences": final_items, "prior_h2h_games": prior_h2h, "folded_season_zero_gp_inactive_count": folded_zero_gp_count}}
