"""Postgame recap stat-diff synthesis, injury-rotation separation, and canonical team display (REQ-292).

Modular helper for Phase 3 Stage 6 (v2.9.2) keeping all mcp_domains/*.py safely under 950 lines.
100% Python stdlib, deterministic, strict Unknown != 0 semantics.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..game_analytics import _metric_of, normalize_competition_phase
from .dataset_optional_domains import query_dataset_injury_events
from .fact_unit_helpers import collect_active_roster_uids_for_side, is_active_player_for_injury_signal
from .team_names_and_resolution import CORPORATE_NAME_BY_ORG, SHORT_TAG_BY_ORG

_TERMINAL_INJURY_STATUSES = frozenset({
    "RESOLVED", "SUPERSEDED_BY_APPEARANCE", "RETURNED", "RETURNED_TO_PLAY", "CLEARED", "INACTIVE",
})
_TERMINAL_AVAIL_CODES = frozenset({"RETURNED_TO_PLAY", "RETURNED", "CLEARED", "ACTIVE_HEALTHY"})


def _exact_int_or_none(v: Any) -> Optional[int]:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and math.isfinite(v) and v.is_integer():
        return int(v)
    return None


def _finite_float_or_none(v: Any) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and math.isfinite(float(v)):
        return float(v)
    return None


def resolve_canonical_season_team_display(
    dataset: Any,
    org_id: Optional[str],
    team_names_side: Optional[Mapping[str, Any]] = None,
    *,
    fallback_primary: Any = None,
    fallback_alt: Any = None,
) -> Optional[str]:
    """Return a single canonical club display name per (org_id, season) for slate headers, signals & H2H."""
    oid = str(org_id or "").strip().upper()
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
    cands: List[Any] = [fallback_primary, fallback_alt]
    if isinstance(team_names_side, Mapping):
        cands.extend((team_names_side.get("short_tag"), team_names_side.get("competition_name"), team_names_side.get("display_competition_name")))
    for cand in cands:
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
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deterministically extract top 2-3 team stat diffs and entity-bound AFUs for a FINAL game."""
    cands: List[Tuple[float, int, Dict[str, Any], List[Any]]] = []
    tt_h = (team_totals or {}).get("home") if isinstance(team_totals, Mapping) else None
    tt_a = (team_totals or {}).get("away") if isinstance(team_totals, Mapping) else None

    if isinstance(tt_h, Mapping) and isinstance(tt_a, Mapping):
        h_tpm, a_tpm = _exact_int_or_none(tt_h.get("tpm")), _exact_int_or_none(tt_a.get("tpm"))
        if h_tpm is not None and a_tpm is not None and h_tpm != a_tpm:
            pd = 3 * (h_tpm - a_tpm)
            s = f"{h_name}三分命中{h_tpm}记对阵{a_name}{a_tpm}记，{h_name if pd > 0 else a_name}外线净胜{abs(pd)}分"
            cands.append((abs(pd) * 1.2, 0, {"metric": "three_point_points_diff", "home_val": h_tpm, "away_val": a_tpm, "diff": pd, "summary_zh": s}, [h_tpm, a_tpm, abs(pd)]))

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
            cands.append((abs(m1) * 1.0, 5, {"metric": "first_half_margin", "home_val": h1, "away_val": a1, "diff": m1, "summary_zh": s}, [h1, a1, abs(m1)]))

    cands.sort(key=lambda t: (-t[0], t[1]))
    diffs, afus = [], []
    eid = f"{h_oid}:{a_oid}" if (h_oid and a_oid) else (h_oid or a_oid or "MATCH")
    ename = f"{h_name}对阵{a_name}"
    for _, _, item, nums in cands[:3]:
        diffs.append(item)
        afus.append({
            "entity_id": eid, "entity_name": ename, "metric_family": f"key_stat_diff_{item['metric']}",
            "canonical_phrase_zh": item["summary_zh"], "accepted_variants_zh": [item["summary_zh"]], "numbers": nums,
        })
    return diffs, afus


def _prev_season_span(season: str) -> Optional[str]:
    s = str(season or "").strip()
    if len(s) == 9 and s[4] == "-" and s[:4].isdigit() and s[5:].isdigit():
        return f"{int(s[:4]) - 1}-{int(s[:4])}"
    return None


def _compute_rotation_baseline(
    idx: Mapping[str, Any], uid: str, m_season: str, p_only_logs: Sequence[Mapping[str, Any]],
) -> Tuple[bool, float, float]:
    """Return (qualifies_rotation, sort_mpg, sort_ppg) for Tier-2 unexplained absence filtering."""
    if p_only_logs:
        mins_vals = [v for g in p_only_logs if (v := _finite_float_or_none(_metric_of(g, "minutes_played") if _metric_of(g, "minutes_played") is not None else _metric_of(g, "minutes"))) is not None]
        pts_vals = [v for g in p_only_logs if (v := _finite_float_or_none(_metric_of(g, "points"))) is not None]
        cur_mpg = (sum(mins_vals) / len(mins_vals)) if mins_vals else None
        cur_ppg = (sum(pts_vals) / len(pts_vals)) if pts_vals else None
        if cur_mpg is not None and cur_mpg >= 10.0:
            return True, round(cur_mpg, 2), round(cur_ppg or 0.0, 2)
        if cur_mpg is None and cur_ppg is not None and cur_ppg >= 6.0:
            return True, 0.0, round(cur_ppg, 2)

    prev_sea = _prev_season_span(m_season)
    best_mpg, best_ppg = 0.0, 0.0
    if prev_sea:
        for sr in idx.get("sstats_by_uid", {}).get(uid, ()) or ():
            if not isinstance(sr, Mapping) or str(sr.get("season") or "").strip() != prev_sea:
                continue
            phase = normalize_competition_phase(sr)
            if phase and phase not in ("REGULAR", "ALL", "UNKNOWN"):
                continue
            gp = _exact_int_or_none(sr.get("games_played") if "games_played" in sr else sr.get("gp")) or 0
            if gp < 15:
                continue
            mpg = _finite_float_or_none(sr.get("minutes_per_game") if "minutes_per_game" in sr else sr.get("mpg"))
            if mpg is None:
                mtot = _finite_float_or_none(sr.get("minutes_total") if "minutes_total" in sr else sr.get("minutes"))
                mpg = (mtot / gp) if (mtot is not None and gp > 0) else None
            ppg = _finite_float_or_none(sr.get("points_per_game") if "points_per_game" in sr else sr.get("ppg"))
            if ppg is None:
                ptot = _finite_float_or_none(sr.get("points_total") if "points_total" in sr else sr.get("points"))
                ppg = (ptot / gp) if (ptot is not None and gp > 0) else None
            best_mpg, best_ppg = max(best_mpg, mpg or 0.0), max(best_ppg, ppg or 0.0)
            if (mpg is not None and mpg >= 12.0) or (mpg is None and ppg is not None and ppg >= 8.0):
                return True, round(mpg or 0.0, 2), round(ppg or 0.0, 2)
    return False, round(best_mpg, 2), round(best_ppg, 2)


def _format_injury_item_zh(item: Mapping[str, Any]) -> str:
    team_nm, pname = str(item.get("team_name") or "").strip(), str(item.get("player_name") or "").strip()
    tier, missed = str(item.get("qualification_tier") or "").strip().upper(), int(item.get("consecutive_team_games_missed") or 0)
    if tier == "ROTATION_ABSENCE":
        detail = f"连续缺席{missed}场"
    else:
        base = str(item.get("summary_zh") or item.get("availability_code") or "伤停").strip()
        detail = f"{base}，连缺{missed}场" if (missed > 0 and "缺席" not in base and "连缺" not in base) else base
    return f"{team_nm}·{pname}（{detail}）"


def build_key_injury_matchup_signal(
    dataset: Any, idx: Mapping[str, Any], *, h_oid: str, a_oid: str, h_disp: str, a_disp: str,
    m_season: str, t_date: str, all_matches: Sequence[Mapping[str, Any]], tier: str = "public", max_per_team: int = 3,
) -> Optional[Dict[str, Any]]:
    """Build Tier-1/Tier-2 separated KEY_INJURY_MATCHUP signal with per-team cap and zero duplicate text."""
    if not (h_oid and a_oid and dataset is not None):
        return None
    p_by_uid = getattr(dataset, "by_person_uid", None) or getattr(dataset, "_person_by_uid", None) or {}
    final_items: List[Dict[str, Any]] = []
    inj_eids: List[str] = [h_oid, a_oid]

    for side_oid, side_nm in ((h_oid, h_disp), (a_oid, a_disp)):
        side_items: List[Tuple[int, float, float, int, str, Dict[str, Any]]] = []
        confirmed_by_uid: Dict[str, Dict[str, Any]] = {}
        active_uids_side = collect_active_roster_uids_for_side(dataset, idx, side_oid, m_season, ref_date=t_date or None)
        org_injs = query_dataset_injury_events(dataset, organization_id=side_oid, season=m_season or None, as_of_ymd=t_date or None, match_results=all_matches, tier=tier)
        for ev in org_injs:
            if str(ev.get("resolution_status") or "ACTIVE").strip().upper() in _TERMINAL_INJURY_STATUSES or str(ev.get("availability_code") or "").strip().upper() in _TERMINAL_AVAIL_CODES:
                continue
            pu = str(ev.get("person_uid") or "").strip()
            if not is_active_player_for_injury_signal(pu, p_by_uid, active_uids_side, season=m_season, ref_date=t_date or None):
                continue
            pnm = str(ev.get("player_name") or (dataset._person_display_name(pu) if pu and hasattr(dataset, "_person_display_name") else pu)).strip()
            p_logs = [gl for _, _, gl in idx["logs_by_uid_season"].get((pu, m_season), ())] if pu else []
            _, r_mpg, r_ppg = _compute_rotation_baseline(idx, pu, m_season, p_logs) if pu else (False, 0.0, 0.0)
            rec = {
                "organization_id": side_oid, "team_name": side_nm, "person_uid": pu or None, "player_name": pnm,
                "availability_code": ev.get("availability_code"), "summary_zh": ev.get("summary_zh"), "qualification_tier": "CONFIRMED_INJURY",
            }
            if pu:
                confirmed_by_uid[pu] = rec
            side_items.append((0, -r_mpg, -r_ppg, 0, pu or pnm, rec))

        if hasattr(dataset, "_club_roster_uids") and hasattr(dataset, "_compute_person_form_and_injuries"):
            for r_uid in dataset._club_roster_uids(side_oid, m_season or None):
                if not r_uid or not is_active_player_for_injury_signal(str(r_uid), p_by_uid, active_uids_side, season=m_season, ref_date=t_date or None):
                    continue
                p_logs = [gl for _, _, gl in idx["logs_by_uid_season"].get((r_uid, m_season), ())]
                raw_f, _ = dataset._compute_person_form_and_injuries(r_uid, vis_logs=p_logs, season=m_season or None, as_of=t_date or None, explicit_club_id=side_oid, tier=tier)
                missed = int((raw_f.get("availability_status") or {}).get("consecutive_team_games_missed") or 0)
                if r_uid in confirmed_by_uid:
                    if missed > 0:
                        confirmed_by_uid[r_uid]["consecutive_team_games_missed"] = missed
                    continue
                if missed < 3:
                    continue
                qualifies, r_mpg, r_ppg = _compute_rotation_baseline(idx, r_uid, m_season, p_logs)
                if not qualifies:
                    continue
                rec = {
                    "organization_id": side_oid, "team_name": side_nm, "person_uid": r_uid, "player_name": dataset._person_display_name(r_uid),
                    "availability_code": "LONG_ABSENCE_WARNING", "consecutive_team_games_missed": missed,
                    "summary_zh": f"连续缺席{missed}场", "qualification_tier": "ROTATION_ABSENCE",
                }
                side_items.append((1, -r_mpg, -r_ppg, -missed, r_uid, rec))

        side_items.sort(key=lambda t: (t[0], t[1], t[2], t[3], t[4]))
        for _, _, _, _, _, rec in side_items[:max_per_team]:
            final_items.append(rec)
            if rec.get("person_uid") and rec["person_uid"] not in inj_eids:
                inj_eids.append(rec["person_uid"])

    if not final_items:
        return None
    pair_h2h = idx["h2h_by_pair"].get((m_season, min(h_oid, a_oid), max(h_oid, a_oid)), ())
    prior_h2h = [g for g in pair_h2h if not t_date or g["game_date"] <= t_date]
    p_desc = "；".join(_format_injury_item_zh(x) for x in final_items[: max_per_team * 2])
    h2h_desc = ""
    if prior_h2h:
        last_h = prior_h2h[-1]
        lh_nm = h_disp if last_h["home_org_id"] == h_oid else a_disp
        la_nm = a_disp if last_h["away_org_id"] == a_oid else h_disp
        h2h_desc = f"；本季前序交手{lh_nm}{last_h['home_score']}比{last_h['away_score']}{la_nm}"
    return {
        "code": "KEY_INJURY_MATCHUP", "weight": 22, "entity_ids": inj_eids,
        "summary_zh": f"赛前伤停对位：{p_desc}{h2h_desc}",
        "details": {"injuries_and_absences": final_items, "prior_h2h_games": prior_h2h},
    }
