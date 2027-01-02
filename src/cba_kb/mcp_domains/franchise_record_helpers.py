"""Historical H2H summary helpers for franchise_h2h_and_records (ENG-298-E1 refactor)."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from ..game_stats import build_team_org_resolver, resolve_team_org_id
from ..refresh_stages.historical_mount_bridge import (
    SHENZHEN_ORG_ID, YIKANG_ORG_ID, build_historical_archive_projection,
    normalize_historical_org_id, normalize_match_type,
)
from .postgame_recap_and_injury_quality import _finite_float_or_none, _metric_of
from .tier_guardrails import stat_visible_to_tier
from .franchise_h2h_and_records import (
    _game_summary_ref,
    _is_game_included,
    _match_ts_raw,
    _parse_match_ts,
    get_historical_archive_context,
)

def _summarize_bucket(items: Sequence[Mapping[str, Any]], subj_oid: str) -> Dict[str, Any]:
    s_wins = o_wins = h_wins = h_losses = r_wins = r_losses = 0
    max_margin_rec: Optional[Tuple[int, str, Mapping[str, Any]]] = None
    max_score_rec: Optional[Tuple[int, str, Mapping[str, Any]]] = None
    min_score_rec: Optional[Tuple[int, str, Mapping[str, Any]]] = None
    for g in items:
        hs, as_ = int(g["home_score"]), int(g["away_score"])
        is_home = g["home_org_id"] == subj_oid
        s_sc, o_sc = (hs, as_) if is_home else (as_, hs)
        if s_sc > o_sc:
            s_wins += 1
            h_wins += 1 if is_home else 0
            r_wins += 0 if is_home else 1
        elif o_sc > s_sc:
            o_wins += 1
            h_losses += 1 if is_home else 0
            r_losses += 0 if is_home else 1
        if int(g.get("exclude_from_score_extremes") or 0) == 0:
            margin = s_sc - o_sc
            if margin > 0 and (max_margin_rec is None or (margin, g["date"]) > (max_margin_rec[0], max_margin_rec[1])):
                max_margin_rec = (margin, g["date"], g)
            hi_sc, lo_sc = max(hs, as_), min(hs, as_)
            if max_score_rec is None or (hi_sc, g["date"]) > (max_score_rec[0], max_score_rec[1]):
                max_score_rec = (hi_sc, g["date"], g)
            if min_score_rec is None or (lo_sc, g["date"]) < (min_score_rec[0], min_score_rec[1]):
                min_score_rec = (lo_sc, g["date"], g)
    return {
        "total_games": len(items), "subject_wins": s_wins, "opponent_wins": o_wins,
        "home_wins": h_wins, "home_losses": h_losses, "road_wins": r_wins, "road_losses": r_losses,
        "max_win_margin": (max_margin_rec[0] if max_margin_rec else None),
        "max_win_margin_game": (_game_summary_ref(max_margin_rec[2]) if max_margin_rec else None),
        "max_score_game": (_game_summary_ref(max_score_rec[2]) if max_score_rec else None),
        "min_score_game": (_game_summary_ref(min_score_rec[2]) if min_score_rec else None),
    }


def _scope_note_zh(subj_oid: str, opp_oid: str) -> str:
    if SHENZHEN_ORG_ID in (subj_oid, opp_oid):
        return "深圳新世纪队史（含2005-2015东莞新世纪时期，已物理隔离2001-2002深圳润讯易康100002945）"
    return "CBA官方冷热双层合并历史交锋口径（按game_id精确去重）"


def compute_historical_h2h_summary(
    dataset: Any,
    subject_org_id: Any,
    opponent_org_id: Any,
    *,
    cutoff_date: Optional[str] = None,
    target_game_id: Optional[str] = None,
    target_status: Optional[str] = None,
    target_timestamp: Optional[str] = None,
    visible_matches: Optional[Sequence[Mapping[str, Any]]] = None,
    tier: str = "public",
    history_snapshot_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Compute deduplicated 32-season cold+hot H2H summary between two clubs."""
    lookup = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    raw_subj = resolve_team_org_id(subject_org_id, resolver=lookup) or str(subject_org_id or "").strip()
    raw_opp = resolve_team_org_id(opponent_org_id, resolver=lookup) or str(opponent_org_id or "").strip()
    subj_oid = normalize_historical_org_id(raw_subj, raw_subj, subject_org_id)
    opp_oid = normalize_historical_org_id(raw_opp, raw_opp, opponent_org_id)
    hist_ctx = get_historical_archive_context(dataset, history_snapshot_dir=history_snapshot_dir)
    mounted, cutoff_season = bool(hist_ctx.get("mounted")), hist_ctx.get("cutoff_season")

    if not subj_oid or not opp_oid or subj_oid == opp_oid:
        empty_b = _summarize_bucket((), subj_oid)
        return {
            "mounted": mounted, "subject_org_id": subj_oid, "opponent_org_id": opp_oid,
            "cutoff_date": cutoff_date, "cutoff_season": cutoff_season, "yikang_100002945_isolated": True,
            "excluded_forfeit_or_disputed_count": 0, "franchise_scope_note_zh": __import__("cba_kb.mcp_domains.franchise_h2h_and_records", fromlist=["_scope_note_zh"])._scope_note_zh(subj_oid, opp_oid),
            "all_franchise_h2h": empty_b, "since_2015_shenzhen_era_h2h": None,
            "regular_season_total": dict(empty_b), "playoff_total": dict(empty_b),
            "last_5_meetings": [], "most_recent_road_meeting": None, "summary_zh": "暂无有效交锋数据",
        }

    pair_key = "|".join(sorted((subj_oid, opp_oid)))
    merged_by_gid: Dict[str, Dict[str, Any]] = {}
    pair_blk = (hist_ctx.get("h2h_pairs") or {}).get(pair_key)
    if isinstance(pair_blk, Mapping) and len(pair_blk.get("orgs") or ()) == 2:
        orgs = pair_blk["orgs"]
        for row in pair_blk.get("games") or ():
            gid, gdate, season, mt_code, h_idx, hs, as_, excl, bq_code, h_nm, a_nm = row[:11]
            row_ts = str(row[11]) if len(row) > 11 else ""
            if not _is_game_included(str(gdate), str(gid), cutoff_date=cutoff_date, target_game_id=target_game_id, target_status=target_status, match_ts=row_ts, target_timestamp=target_timestamp):
                continue
            h_oid, a_oid = str(orgs[int(h_idx)]), str(orgs[1 - int(h_idx)])
            if YIKANG_ORG_ID in (h_oid, a_oid):
                continue
            hs_i, as_i = int(hs), int(as_)
            merged_by_gid[str(gid)] = {
                "game_id": str(gid), "date": str(gdate), "season": str(season),
                "match_type": "PLAYOFF" if mt_code == "P" else ("RELEGATION" if mt_code == "L" else "REGULAR"),
                "home_org_id": h_oid, "away_org_id": a_oid,
                "home_team": str(h_nm or h_oid), "away_team": str(a_nm or a_oid),
                "home_score": hs_i, "away_score": as_i,
                "winner_org_id": h_oid if hs_i > as_i else (a_oid if as_i > hs_i else None),
                "exclude_from_score_extremes": int(excl),
                "boxscore_quality": ("NO_BOXSCORE_OR_FORFEIT" if bq_code == "F" else ("HISTORICAL_BOX_DIFF" if bq_code == "D" else "CONSERVED")),
                "layer": "cold_1995_2025", "sort_ts": row_ts,
            }

    eff_matches = visible_matches if visible_matches is not None else [
        m for m in (getattr(dataset, "match_results", ()) or ()) if isinstance(m, Mapping) and stat_visible_to_tier(m, tier)
    ]
    for m in eff_matches:
        if str(m.get("status") or "").strip().upper() != "FINAL":
            continue
        gid, gdate = str(m.get("game_id") or "").strip(), str(m.get("game_date") or m.get("date") or "").strip()[:10]
        m_ts = _match_ts_raw(m)
        if not gid or not _is_game_included(gdate, gid, cutoff_date=cutoff_date, target_game_id=target_game_id, target_status=target_status, match_ts=m_ts, target_timestamp=target_timestamp):
            continue
        raw_h = resolve_team_org_id(m.get("home_org_id"), m.get("home_team"), m.get("home_team_name"), resolver=lookup) or str(m.get("home_org_id") or "").strip()
        raw_a = resolve_team_org_id(m.get("away_org_id"), m.get("away_team"), m.get("away_team_name"), resolver=lookup) or str(m.get("away_org_id") or "").strip()
        h_oid = normalize_historical_org_id(raw_h, m.get("home_team_id"), m.get("home_team_name") or m.get("home_team"))
        a_oid = normalize_historical_org_id(raw_a, m.get("away_team_id"), m.get("away_team_name") or m.get("away_team"))
        if {h_oid, a_oid} != {subj_oid, opp_oid}:
            continue
        hs_f, as_f = _finite_float_or_none(m.get("home_score")), _finite_float_or_none(m.get("away_score"))
        if hs_f is None or as_f is None:
            continue
        hs_i, as_i = int(round(hs_f)), int(round(as_f))
        bq = str(m.get("boxscore_quality") or "CONSERVED").strip().upper()
        merged_by_gid[gid] = {
            "game_id": gid, "date": gdate, "season": str(m.get("season") or "").strip(),
            "match_type": normalize_match_type(m.get("match_type") or m.get("phase"), m.get("match_type_id")),
            "home_org_id": h_oid, "away_org_id": a_oid,
            "home_team": str(m.get("home_team_name") or m.get("home_team") or h_oid),
            "away_team": str(m.get("away_team_name") or m.get("away_team") or a_oid),
            "home_score": hs_i, "away_score": as_i,
            "winner_org_id": h_oid if hs_i > as_i else (a_oid if as_i > hs_i else None),
            "exclude_from_score_extremes": 1 if (m.get("exclude_from_score_extremes") or bq == "NO_BOXSCORE_OR_FORFEIT") else 0,
            "boxscore_quality": bq, "layer": "hot_2025_2027", "sort_ts": m_ts,
        }

    ordered = sorted(merged_by_gid.values(), key=lambda g: (g["date"], _parse_match_ts(g.get("sort_ts")) or 0.0, g["game_id"]))
    excluded_cnt = sum(1 for g in ordered if int(g.get("exclude_from_score_extremes") or 0) != 0)
    all_b = _summarize_bucket(ordered, subj_oid)
    reg_b = _summarize_bucket([g for g in ordered if g["match_type"] == "REGULAR"], subj_oid)
    po_b = _summarize_bucket([g for g in ordered if g["match_type"] == "PLAYOFF"], subj_oid)
    sz_2015_b = _summarize_bucket([g for g in ordered if g["season"] >= "2015-2016"], subj_oid) if SHENZHEN_ORG_ID in (subj_oid, opp_oid) else None
    road_games = [g for g in ordered if g["away_org_id"] == subj_oid]
    summary_zh = (
        f"历史交锋共{all_b['total_games']}场（{all_b['subject_wins']}胜{all_b['opponent_wins']}负；常规赛{reg_b['total_games']}场、季后赛{po_b['total_games']}场）"
        if all_b["total_games"] > 0 else "暂无历史交锋记录"
    )
    return {
        "mounted": mounted, "subject_org_id": subj_oid, "opponent_org_id": opp_oid,
        "cutoff_date": cutoff_date, "cutoff_season": cutoff_season, "yikang_100002945_isolated": True,
        "excluded_forfeit_or_disputed_count": excluded_cnt,
        "franchise_scope_note_zh": __import__("cba_kb.mcp_domains.franchise_h2h_and_records", fromlist=["_scope_note_zh"])._scope_note_zh(subj_oid, opp_oid),
        "all_franchise_h2h": all_b, "since_2015_shenzhen_era_h2h": sz_2015_b,
        "regular_season_total": reg_b, "playoff_total": po_b,
        "last_5_meetings": [_game_summary_ref(g) for g in reversed(ordered[-5:])],
        "most_recent_road_meeting": (_game_summary_ref(road_games[-1]) if road_games else None),
        "summary_zh": summary_zh,
    }

