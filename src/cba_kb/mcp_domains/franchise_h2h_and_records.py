"""32-season cross-cold/hot H2H & controlled franchise leaderboard chase (REQ-295 ENG-295-E2).

100% Python stdlib, deterministic, causal, tier-isolated, and strictly enforces:
- ORG-CBA-SHENZHEN (29131) merges 2005-2015 Dongguan + 2015-present Shenzhen.
- 100002945 (2001-2002 深圳润讯易康) is 100% physically isolated.
- NO_BOXSCORE_OR_FORFEIT games are excluded from score/margin extremes.
- Unknown != 0: unmerged homonyms never merge; blocked ranks suppress fake "队史第 N 位".
"""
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

__all__ = [
    "build_game_historical_h2h_and_chase", "collect_game_focus_person_uids", "compare_entities",
    "compute_franchise_leaderboard_chase", "compute_historical_h2h_summary",
    "get_historical_archive_context",
]

_METRICS: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    ("points", "队史总得分", ("points",)),
    ("rebounds", "队史总篮板", ("rebounds",)),
    ("assists", "队史总助攻", ("assists",)),
    ("three_point_made", "队史三分命中数", ("three_point_made", "fg3m")),
)


def get_historical_archive_context(dataset: Any, *, history_snapshot_dir: Optional[Any] = None) -> Dict[str, Any]:
    """Return materialized historical_archive projection or load live (?mode=ro) once."""
    if history_snapshot_dir is None:
        mat = getattr(dataset, "materialized_analytics", None)
        if isinstance(mat, Mapping) and isinstance(mat.get("historical_archive"), Mapping):
            return dict(mat["historical_archive"])
        cached = getattr(dataset, "_live_historical_archive_cache", None)
        if isinstance(cached, Mapping):
            return dict(cached)
    proj = build_historical_archive_projection(
        shard_dir=getattr(dataset, "_shard_dir", None),
        history_snapshot_dir=history_snapshot_dir or getattr(dataset, "_history_snapshot_dir", None),
    )
    if history_snapshot_dir is None:
        try:
            setattr(dataset, "_live_historical_archive_cache", proj)
        except Exception:
            pass
    return proj


_CBA_TZ = timezone(timedelta(hours=8))
_SEASON_SPAN_RE = re.compile(r"^(19|20)\d{2}-(19|20)\d{2}$")


def _is_valid_season(s: str) -> bool:
    return bool(_SEASON_SPAN_RE.match(s) and int(s[5:]) == int(s[:4]) + 1)


def _match_ts_raw(m: Mapping[str, Any]) -> str:
    return str(m.get("tipoff_at") or m.get("scheduled_at") or m.get("schedule_time") or m.get("start_time") or m.get("game_time") or "").strip()


def _parse_match_ts(val: Any) -> Optional[float]:
    s = str(val or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_CBA_TZ)
    return dt.timestamp()


def _is_game_included(
    gdate: str, gid: str, *, cutoff_date: Optional[str], target_game_id: Optional[str],
    target_status: Optional[str], match_ts: Optional[str] = None, target_timestamp: Optional[str] = None,
) -> bool:
    t_stat = str(target_status or "").strip().upper()
    if target_game_id and gid == target_game_id:
        return t_stat == "FINAL"
    if not cutoff_date:
        return True
    if gdate != cutoff_date:
        return gdate < cutoff_date
    if not target_game_id:
        return True
    m_ep, t_ep = _parse_match_ts(match_ts), _parse_match_ts(target_timestamp)
    if m_ep is not None and t_ep is not None:
        return (m_ep, gid) < (t_ep, target_game_id)
    return False


def _game_summary_ref(g: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "game_id": g["game_id"], "date": g["date"], "season": g["season"], "match_type": g["match_type"],
        "home_org_id": g["home_org_id"], "away_org_id": g["away_org_id"],
        "home_team": g["home_team"], "away_team": g["away_team"],
        "home_score": g["home_score"], "away_score": g["away_score"],
        "score": f"{g['home_score']}:{g['away_score']}",
        "winner_org_id": g["winner_org_id"], "layer": g["layer"], "boxscore_quality": g["boxscore_quality"],
    }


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
            "excluded_forfeit_or_disputed_count": 0, "franchise_scope_note_zh": _scope_note_zh(subj_oid, opp_oid),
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
                "match_type": "PLAYOFF" if mt_code == "P" else "REGULAR",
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
        "franchise_scope_note_zh": _scope_note_zh(subj_oid, opp_oid),
        "all_franchise_h2h": all_b, "since_2015_shenzhen_era_h2h": sz_2015_b,
        "regular_season_total": reg_b, "playoff_total": po_b,
        "last_5_meetings": [_game_summary_ref(g) for g in reversed(ordered[-5:])],
        "most_recent_road_meeting": (_game_summary_ref(road_games[-1]) if road_games else None),
        "summary_zh": summary_zh,
    }


def compute_franchise_leaderboard_chase(
    dataset: Any,
    org_id: Any,
    *,
    active_person_uids: Optional[Sequence[str]] = None,
    cutoff_date: Optional[str] = None,
    target_game_id: Optional[str] = None,
    target_status: Optional[str] = None,
    target_timestamp: Optional[str] = None,
    visible_season_stats: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_logs: Optional[Sequence[Mapping[str, Any]]] = None,
    tier: str = "public",
    history_snapshot_dir: Optional[Any] = None,
    career_scope: str = "ALL",
) -> List[Dict[str, Any]]:
    """Compute 7-metric franchise leaderboard chase admitting retired legends & dual-track calibration."""
    from .alltime_rank_and_calibration import compute_franchise_leaderboard_chase_v2
    return compute_franchise_leaderboard_chase_v2(
        dataset, org_id, active_person_uids=active_person_uids, cutoff_date=cutoff_date,
        target_game_id=target_game_id, target_status=target_status, target_timestamp=target_timestamp,
        visible_season_stats=visible_season_stats, visible_logs=visible_logs, tier=tier,
        history_snapshot_dir=history_snapshot_dir, career_scope=career_scope,
    )


def compare_entities(
    dataset: Any,
    entity_a: Any,
    entity_b: Any,
    *,
    season: Optional[str] = None,
    as_of: Optional[str] = None,
    tier: str = "public",
    history_snapshot_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Compare two organizations with 32-season H2H & franchise leaderboard chase."""
    lookup = build_team_org_resolver(getattr(dataset, "organizations", ()) or ())
    oid_a = resolve_team_org_id(entity_a, resolver=lookup) or str(entity_a or "").strip()
    oid_b = resolve_team_org_id(entity_b, resolver=lookup) or str(entity_b or "").strip()
    return {
        "entity_a": oid_a, "entity_b": oid_b, "season": season, "as_of": as_of,
        "historical_h2h_summary": compute_historical_h2h_summary(dataset, oid_a, oid_b, cutoff_date=as_of, tier=tier, history_snapshot_dir=history_snapshot_dir),
        "franchise_leaderboard_chase": [
            *compute_franchise_leaderboard_chase(dataset, oid_a, cutoff_date=as_of, tier=tier, history_snapshot_dir=history_snapshot_dir),
            *compute_franchise_leaderboard_chase(dataset, oid_b, cutoff_date=as_of, tier=tier, history_snapshot_dir=history_snapshot_dir),
        ],
        "alltime_league_leaderboard_chase": __import__("cba_kb.mcp_domains.alltime_rank_and_calibration", fromlist=["compute_alltime_league_leaderboard_chase"]).compute_alltime_league_leaderboard_chase(
            dataset, cutoff_date=as_of, tier=tier, history_snapshot_dir=history_snapshot_dir,
        ),
    }


def collect_game_focus_person_uids(
    dataset: Any, *, home_oid: str, away_oid: str, game_id: str, visible_logs: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[str]:
    """Collect active players of the two matchup clubs plus game participants, Shenzhen-first."""
    from .alltime_rank_and_calibration import resolve_person_active_org_id
    lookup = build_team_org_resolver(getattr(dataset, "organizations", ()) or () if dataset is not None else ())
    h_oid = normalize_historical_org_id(resolve_team_org_id(home_oid, resolver=lookup) or home_oid, home_oid, home_oid)
    a_oid = normalize_historical_org_id(resolve_team_org_id(away_oid, resolver=lookup) or away_oid, away_oid, away_oid)
    subj_oid = SHENZHEN_ORG_ID if SHENZHEN_ORG_ID in (h_oid, a_oid) else h_oid
    opp_oid = a_oid if subj_oid == h_oid else h_oid
    team_order = [o for o in dict.fromkeys((subj_oid, opp_oid)) if o and o != YIKANG_ORG_ID]
    by_team: Dict[str, List[str]] = {o: [] for o in team_order}
    for p in getattr(dataset, "persons", ()) or () if dataset is not None else ():
        if not isinstance(p, Mapping) or not p.get("person_uid"):
            continue
        p_oid = resolve_person_active_org_id(dataset, p, org_resolver=lookup)
        if p_oid in by_team:
            by_team[p_oid].append(str(p["person_uid"]).strip())
    uids = [u for o in team_order for u in by_team[o]]
    eff_logs = visible_logs if visible_logs is not None else (getattr(dataset, "game_logs", ()) or () if dataset is not None else ())
    for gl in eff_logs:
        if isinstance(gl, Mapping) and str(gl.get("game_id") or "").strip() == game_id:
            if u := str(gl.get("person_uid") or gl.get("player_uid") or "").strip():
                uids.append(u)
    return list(dict.fromkeys(u for u in uids if u))


def build_game_historical_h2h_and_chase(
    dataset: Any,
    match: Mapping[str, Any],
    *,
    target_date: str,
    target_game_id: str,
    home_oid: str,
    away_oid: str,
    home_name: str = "",
    away_name: str = "",
    visible_matches: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_logs: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_season_stats: Optional[Sequence[Mapping[str, Any]]] = None,
    tier: str = "public",
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Compute historical_h2h_summary, franchise_leaderboard_chase & AFUs for a game dossier."""
    subj_oid = SHENZHEN_ORG_ID if SHENZHEN_ORG_ID in (home_oid, away_oid) else home_oid
    opp_oid = away_oid if subj_oid == home_oid else home_oid
    t_status = str(match.get("status") or "").strip().upper()
    t_ts = _match_ts_raw(match)
    h2h = compute_historical_h2h_summary(
        dataset, subj_oid, opp_oid, cutoff_date=target_date, target_game_id=target_game_id,
        target_status=t_status, target_timestamp=t_ts, visible_matches=visible_matches, tier=tier,
    )
    chase: List[Dict[str, Any]] = []
    for oid in dict.fromkeys(o for o in (subj_oid, opp_oid) if o):
        team_chase = compute_franchise_leaderboard_chase(
            dataset, oid, cutoff_date=target_date, target_game_id=target_game_id,
            target_status=t_status, target_timestamp=t_ts, visible_season_stats=visible_season_stats, visible_logs=visible_logs, tier=tier,
        )
        team_chase.sort(key=lambda c: (c.get("gap_to_next") is None, 0 if c.get("gap_to_next") is None else int(c["gap_to_next"]), str(c.get("metric") or "")))
        chase.extend(team_chase)
    afus: List[Dict[str, Any]] = []
    all_b = h2h.get("all_franchise_h2h") or {}
    if int(all_b.get("total_games") or 0) > 0:
        subj_nm = (home_name if subj_oid == home_oid else away_name) or subj_oid
        opp_nm = (away_name if subj_oid == home_oid else home_name) or opp_oid
        afus.append({
            "entity_id": f"{subj_oid}:{opp_oid}", "entity_name": f"{subj_nm}对阵{opp_nm}",
            "metric_family": "historical_h2h.all_franchise", "numeric_value": all_b["total_games"],
            "numbers": [all_b["total_games"], all_b["subject_wins"], all_b["opponent_wins"]],
            "canonical_phrase_zh": f"{subj_nm}与{opp_nm}历史交锋{all_b['total_games']}场（{all_b['subject_wins']}胜{all_b['opponent_wins']}负）",
            "accepted_variants_zh": [f"交锋{all_b['total_games']}场{all_b['subject_wins']}胜{all_b['opponent_wins']}负"],
            "game_id": target_game_id,
        })
    from .alltime_rank_and_calibration import build_milestone_chase_afus
    afus.extend(build_milestone_chase_afus(chase, game_id=target_game_id))
    return h2h, chase, afus
