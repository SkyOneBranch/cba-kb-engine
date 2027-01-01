"""7-metric franchise & all-time league chase, tie/sole semantics, dual-track calibration & 167-milestone eval (REQ-297).

100% Python stdlib, deterministic, causal, tier-isolated, and read-only.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..game_stats import build_team_org_resolver, resolve_team_org_id
from ..refresh_stages.historical_mount_bridge import SHENZHEN_ORG_ID, YIKANG_ORG_ID, build_historical_archive_projection, normalize_historical_org_id, normalize_match_type
from ..refresh_stages.milestone_calibration_bridge import EARLY_ERA_COVERAGE_NOTE_ZH, MILESTONE_METRICS, build_career_calibration_index, load_career_calibration_ledger
from .postgame_recap_and_injury_quality import _finite_float_or_none, _metric_of
from .tier_guardrails import stat_visible_to_tier

__all__ = [
    "ALLTIME_METRICS", "SYNTHETIC_SUM_TEAM_NAMES", "apply_dual_track_calibration",
    "build_milestone_chase_afus", "build_person_alltime_and_franchise_chase",
    "classify_tie_semantics", "compute_alltime_league_leaderboard_chase",
    "compute_franchise_leaderboard_chase_v2", "evaluate_milestone_parity_suite",
    "filter_synthetic_season_sum_rows", "get_career_calibration_index",
    "is_synthetic_season_sum_row", "lookup_career_calibration", "resolve_person_active_org_id",
]

ALLTIME_METRICS: Tuple[Tuple[str, str, str, str, Tuple[str, ...], Tuple[str, ...]], ...] = (
    ("points", "队史总得分", "CBA历史总得分", "分", ("points",), ("points_total", "points")),
    ("rebounds", "队史总篮板", "CBA历史总篮板", "篮板", ("rebounds",), ("rebounds_total", "rebounds")),
    ("assists", "队史总助攻", "CBA历史总助攻", "助攻", ("assists",), ("assists_total", "assists")),
    ("three_point_made", "队史三分命中数", "CBA历史三分命中数", "记三分", ("three_point_made", "fg3m"), ("three_point_made_total", "tpm_total", "three_point_made")),
    ("steals", "队史总抢断", "CBA历史总抢断", "抢断", ("steals", "stl"), ("steals_total", "steals")),
    ("blocks", "队史总盖帽", "CBA历史总盖帽", "盖帽", ("blocks", "blk"), ("blocks_total", "blocks")),
    ("games_played", "队史出场数", "CBA历史出场数", "场", ("games_played",), ("games_played", "gp", "games_total")),
)
SYNTHETIC_SUM_TEAM_NAMES = frozenset({"总和", "合计", "总计", "TOTAL", "ALL"})
_INACTIVE_PERSON_STATUSES = frozenset({"RETIRED", "INACTIVE", "DECEASED", "FORMER"})
_CBA_TZ = timezone(timedelta(hours=8))
_SEASON_SPAN_RE = re.compile(r"^(19|20)\d{2}-(19|20)\d{2}$")

def resolve_person_active_org_id(dataset: Any, person: Mapping[str, Any], *, org_resolver: Any = None) -> str:
    """Resolve an active person's canonical ORG-CBA-* from explicit org fields, role_tenures, or current_club."""
    if not isinstance(person, Mapping) or str(person.get("status") or "").strip().upper() in _INACTIVE_PERSON_STATUSES:
        return ""
    resolver = org_resolver if org_resolver is not None else build_team_org_resolver(getattr(dataset, "organizations", ()) or () if dataset is not None else ())
    def _norm_org(*cands: Any) -> str:
        for c in cands:
            s = str(c or "").strip()
            if not s or s.upper() == "ORG-UNKNOWN":
                continue
            h_chk = normalize_historical_org_id(s, s, s)
            if h_chk == YIKANG_ORG_ID:
                return ""
            if res := resolve_team_org_id(s, resolver=resolver):
                if (oid := normalize_historical_org_id(res, s, s)) and oid != YIKANG_ORG_ID:
                    return oid
            elif h_chk.startswith("ORG-") and h_chk != "ORG-UNKNOWN":
                return h_chk
        return ""
    for k in ("primary_organization_id", "current_organization_id", "organization_id", "last_registered_organization_id"):
        if oid := _norm_org(person.get(k)):
            return oid
    tenures = sorted(
        (t for t in (person.get("role_tenures") or ()) if isinstance(t, Mapping) and str(t.get("role") or "").strip().upper() in ("", "PLAYER")),
        key=lambda t: (t.get("end_date") in (None, ""), str(t.get("season_end") or t.get("season") or ""), str(t.get("season_start") or "")),
        reverse=True,
    )
    for t in tenures:
        if oid := _norm_org(t.get("organization_id"), t.get("organization_name"), t.get("club")):
            return oid
    return _norm_org(person.get("current_club"))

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
    return (dt.replace(tzinfo=_CBA_TZ) if dt.tzinfo is None else dt).timestamp()

def _is_game_included(gdate: str, gid: str, *, cutoff_date: Optional[str], target_game_id: Optional[str], target_status: Optional[str], match_ts: Optional[str] = None, target_timestamp: Optional[str] = None) -> bool:
    if target_game_id and gid == target_game_id:
        return str(target_status or "").strip().upper() == "FINAL"
    if not cutoff_date:
        return True
    if gdate != cutoff_date:
        return gdate < cutoff_date
    if not target_game_id:
        return False
    m_ep, t_ep = _parse_match_ts(match_ts), _parse_match_ts(target_timestamp)
    return (m_ep, gid) < (t_ep, target_game_id) if (m_ep is not None and t_ep is not None) else False

def is_synthetic_season_sum_row(row: Mapping[str, Any]) -> bool:
    """Return True if a season_stats row is a synthetic cross-team season summary row ('总和')."""
    if row.get("is_synthetic_season_sum") is True:
        return True
    return str(row.get("team_name") or row.get("team") or "").strip().upper() in SYNTHETIC_SUM_TEAM_NAMES

def filter_synthetic_season_sum_rows(rows: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """Drop synthetic '总和' rows when concrete team rows exist for the same (person_uid, season, match_type)."""
    valid_rows = [r for r in (rows or ()) if isinstance(r, Mapping)]
    concrete_keys: Set[Tuple[str, str, str]] = {
        (str(r.get("person_uid") or r.get("player_uid") or "").strip(), str(r.get("season") or "").strip(), normalize_match_type(r.get("match_type"), r.get("match_type_id")))
        for r in valid_rows
        if not is_synthetic_season_sum_row(r) and (r.get("person_uid") or r.get("player_uid")) and r.get("season")
    }
    return [
        r for r in valid_rows
        if not (is_synthetic_season_sum_row(r) and (
            str(r.get("person_uid") or r.get("player_uid") or "").strip(),
            str(r.get("season") or "").strip(),
            normalize_match_type(r.get("match_type"), r.get("match_type_id")),
        ) in concrete_keys)
    ]

def _scope_allows_mt(career_scope: str, raw_mt: Any, match_type_id: Any = None) -> bool:
    sc = str(career_scope or "ALL").strip().upper()
    if sc == "ALL":
        return True
    mt = normalize_match_type(raw_mt, match_type_id)
    return (mt == "PLAYOFF") if sc in ("PLAYOFF", "PLAYOFFS") else (mt == "REGULAR")

def get_career_calibration_index(dataset: Any, *, calibration_ledger_path: Optional[Any] = None) -> Dict[str, Any]:
    """Return materialized career_calibration_index or load read-only once."""
    if calibration_ledger_path is not None:
        return build_career_calibration_index(load_career_calibration_ledger(ledger_path=calibration_ledger_path))
    if dataset is not None:
        live = getattr(dataset, "_live_career_calibration_cache", None)
        if isinstance(live, Mapping):
            return dict(live)
        mat = getattr(dataset, "materialized_analytics", None)
        if isinstance(mat, Mapping) and isinstance(mat.get("career_calibration_index"), Mapping):
            return dict(mat["career_calibration_index"])
        entries = load_career_calibration_ledger(
            getattr(dataset, "_instance_dir", None),
            history_snapshot_dir=getattr(dataset, "_history_snapshot_dir", None),
            shard_dir=getattr(dataset, "_shard_dir", None),
        )
        idx = build_career_calibration_index(entries)
        try:
            setattr(dataset, "_live_career_calibration_cache", idx)
        except Exception:
            pass
        return idx
    return build_career_calibration_index(())

def lookup_career_calibration(cal_index: Mapping[str, Any], *, person_uid: str = "", provider_player_id: str = "", player_name: str = "", scope: str = "ALL", metric: str = "points", org_id: str = "") -> Dict[str, Any]:
    """Look up verified calibration delta for (player, scope, metric) without mutating source stats."""
    m_low, sc_up, oid_up = str(metric or "").strip().lower(), str(scope or "ALL").strip().upper(), str(org_id or "").strip().upper()
    cands: List[Mapping[str, Any]] = []
    for k, val in (("by_person_uid", person_uid), ("by_provider_player_id", provider_player_id), ("by_player_name", player_name)):
        if not cands and val and isinstance(cal_index.get(k), Mapping):
            cands.extend(cal_index[k].get(val) or ())
    total_delta, notes, cause_codes, cause_expls, matched = 0, [], [], [], False
    for ent in cands:
        if not isinstance(ent, Mapping) or str(ent.get("metric") or "").lower() != m_low:
            continue
        ent_sc = str(ent.get("scope") or "ALL").upper()
        if ent_sc != sc_up and not (oid_up and ent_sc == "FRANCHISE"):
            continue
        ent_oid = str(ent.get("organization_id") or "").upper()
        if ent_oid and oid_up and ent_oid != oid_up:
            continue
        total_delta += int(ent.get("delta") or 0)
        matched = True
        if ent.get("note_zh"):
            notes.append(str(ent["note_zh"]))
        if ent.get("cause_code"):
            cause_codes.append(str(ent["cause_code"]))
        if ent.get("cause_explanation_zh"):
            cause_expls.append(str(ent["cause_explanation_zh"]))
    return {
        "calibration_applied": matched and total_delta != 0,
        "calibration_delta": total_delta if matched else 0,
        "calibration_note_zh": "；".join(dict.fromkeys(notes)) if notes else None,
        "cause_code": cause_codes[0] if cause_codes else None,
        "cause_explanation_zh": "；".join(dict.fromkeys(cause_expls)) if cause_expls else None,
    }

def apply_dual_track_calibration(boxscore_audited_total: int, cal_info: Mapping[str, Any]) -> Dict[str, Any]:
    """Return dual-track totals (official_display_total + boxscore_audited_total)."""
    delta = int(cal_info.get("calibration_delta") or 0)
    applied = bool(cal_info.get("calibration_applied")) and delta != 0
    return {
        "boxscore_audited_total": int(boxscore_audited_total),
        "official_display_total": int(boxscore_audited_total) + (delta if applied else 0),
        "calibration_applied": applied,
        "calibration_delta": delta if applied else 0,
        "calibration_note_zh": cal_info.get("calibration_note_zh") if applied else None,
        "cause_code": cal_info.get("cause_code") if applied else None,
        "cause_explanation_zh": cal_info.get("cause_explanation_zh") if applied else None,
    }

def classify_tie_semantics(cur_val: int, board: Sequence[Tuple[int, str, str, str, bool]], cur_uid: str, *, unit: str = "") -> Dict[str, Any]:
    """Distinguish TIE_RISE_TO (追平升至) vs BREAK_TIE_SOLE (已并列、差1独占) vs SOLE_LEADER."""
    tied_peers = [item for item in board if item[0] == cur_val and item[1] != cur_uid]
    higher_items = [item for item in board if item[0] > cur_val]
    cur_rank = 1 + len(higher_items)
    if tied_peers:
        peer = tied_peers[0]
        next_val = cur_val + 1
        tied_at_next = [item for item in board if item[0] == next_val and item[1] != cur_uid]
        if tied_at_next:
            nxt = tied_at_next[0]
            nxt_rank = 1 + sum(1 for item in board if item[0] > next_val)
            return {
                "tie_semantics": "TIE_RISE_TO", "current_rank": cur_rank, "target_rank": nxt_rank,
                "target_person_uid": nxt[1], "target_player_name": nxt[2], "target_total": nxt[0],
                "target_has_early_era": bool(nxt[4] or peer[4]), "gap_to_next": 1,
                "chase_phrase_zh": f"已与{peer[2]}并列第{cur_rank}位（{cur_val}{unit}），再添1{unit}追平{nxt[2]}升至第{nxt_rank}位",
            }
        return {
            "tie_semantics": "BREAK_TIE_SOLE", "current_rank": cur_rank, "target_rank": cur_rank,
            "target_person_uid": peer[1], "target_player_name": peer[2], "target_total": peer[0],
            "target_has_early_era": bool(peer[4]), "gap_to_next": 1,
            "chase_phrase_zh": f"已与{peer[2]}并列第{cur_rank}位（{cur_val}{unit}），再添1{unit}独占第{cur_rank}位",
        }
    if higher_items:
        target = min(higher_items, key=lambda item: (item[0], item[1]))
        target_rank = 1 + sum(1 for item in board if item[0] > target[0])
        gap = target[0] - cur_val
        return {
            "tie_semantics": "TIE_RISE_TO", "current_rank": cur_rank, "target_rank": target_rank,
            "target_person_uid": target[1], "target_player_name": target[2], "target_total": target[0],
            "target_has_early_era": bool(target[4]), "gap_to_next": gap,
            "chase_phrase_zh": f"距第{target_rank}位{target[2]}（{target[0]}{unit}）差{gap}{unit}，追平升至第{target_rank}位",
        }
    return {
        "tie_semantics": "SOLE_LEADER", "current_rank": 1, "target_rank": 1,
        "target_person_uid": None, "target_player_name": None, "target_total": None,
        "target_has_early_era": False, "gap_to_next": None,
        "chase_phrase_zh": f"独占第1位（{cur_val}{unit}）",
    }

def _get_hist_ctx(dataset: Any, *, history_snapshot_dir: Optional[Any] = None) -> Dict[str, Any]:
    if history_snapshot_dir is None and dataset is not None:
        mat = getattr(dataset, "materialized_analytics", None)
        if isinstance(mat, Mapping):
            ha = mat.get("historical_archive") or mat.get("historical_archive_projection")
            if isinstance(ha, Mapping):
                return dict(ha)
        cached = getattr(dataset, "_live_historical_archive_cache", None)
        if isinstance(cached, Mapping):
            return dict(cached)
    proj = build_historical_archive_projection(
        shard_dir=getattr(dataset, "_shard_dir", None) if dataset is not None else None,
        history_snapshot_dir=history_snapshot_dir or (getattr(dataset, "_history_snapshot_dir", None) if dataset is not None else None),
    )
    if history_snapshot_dir is None and dataset is not None:
        try:
            setattr(dataset, "_live_historical_archive_cache", proj)
        except Exception:
            pass
    return proj

def _infer_active_season(dataset: Any, target_game_id: Optional[str], cutoff_date: Optional[str], eff_logs: Sequence[Mapping[str, Any]], eff_ss: Sequence[Mapping[str, Any]]) -> str:
    if target_game_id and dataset is not None:
        for m in getattr(dataset, "match_results", ()) or ():
            if isinstance(m, Mapping) and str(m.get("game_id") or "").strip() == target_game_id and str(m.get("season") or "").strip():
                return str(m["season"]).strip()
    cp = getattr(dataset, "operational_checkpoint", None) if dataset is not None else None
    if isinstance(cp, Mapping) and str(cp.get("target_season") or "").strip():
        return str(cp["target_season"]).strip()
    if cutoff_date and len(cutoff_date) >= 7 and cutoff_date[:4].isdigit() and cutoff_date[5:7].isdigit():
        yr, mo = int(cutoff_date[:4]), int(cutoff_date[5:7])
        return f"{yr}-{yr + 1}" if mo >= 9 else f"{yr - 1}-{yr}"
    seasons = [str(r.get("season") or "").strip() for r in (*(eff_logs or ()), *(eff_ss or ())) if isinstance(r, Mapping) and str(r.get("season") or "").strip()]
    return max(seasons) if seasons else "2026-2027"

def _log_is_effective_gp(gl: Mapping[str, Any]) -> bool:
    for mk in ("minutes_played", "minutes"):
        if (v := _finite_float_or_none(_metric_of(gl, mk))) is not None and v > 0:
            return True
    return any(
        (v := _finite_float_or_none(_metric_of(gl, a))) is not None and v > 0
        for _, _, _, _, aliases, _ in ALLTIME_METRICS[:6] for a in aliases
    )

def _aggregate_hot_metrics_by_uid(dataset: Any, *, allowed_uids: Set[str], org_filter: Optional[str], cutoff_season: str, active_season: str, cutoff_date: Optional[str], target_game_id: Optional[str], target_status: Optional[str], target_timestamp: Optional[str], eff_logs: Sequence[Mapping[str, Any]], eff_ss: Sequence[Mapping[str, Any]], career_scope: str, org_resolver: Optional[Any] = None) -> Dict[str, Dict[str, int]]:
    eff_res = org_resolver if org_resolver is not None else build_team_org_resolver(getattr(dataset, "organizations", ()) or () if dataset is not None else ())
    match_ts_by_gid = {
        str(m.get("game_id") or "").strip(): _match_ts_raw(m)
        for m in (getattr(dataset, "match_results", ()) or ())
        if isinstance(m, Mapping) and m.get("game_id") and _match_ts_raw(m)
    } if dataset is not None else {}

    log_by_us: Dict[Tuple[str, str], Dict[str, int]] = {}
    log_gp_by_us: Dict[Tuple[str, str], int] = {}
    seen_gids: Dict[Tuple[str, str], Set[str]] = {}
    for gl in eff_logs:
        uid = str(gl.get("person_uid") or gl.get("player_uid") or "").strip()
        if uid not in allowed_uids or not _scope_allows_mt(career_scope, gl.get("match_type"), gl.get("match_type_id")):
            continue
        g_raw = resolve_team_org_id(gl.get("organization_id"), gl.get("team_id"), gl.get("team_name"), resolver=eff_res) or gl.get("organization_id") or gl.get("team_id")
        g_oid = normalize_historical_org_id(g_raw, gl.get("team_id"), gl.get("team_name"))
        season, gid, gdate = str(gl.get("season") or "").strip(), str(gl.get("game_id") or "").strip(), str(gl.get("game_date") or gl.get("date") or "").strip()[:10]
        if g_oid == YIKANG_ORG_ID or (org_filter and g_oid and g_oid != org_filter) or not season or season <= cutoff_season or season > active_season or not gid:
            continue
        if gid in seen_gids.setdefault((uid, season), set()):
            continue
        if not _is_game_included(gdate, gid, cutoff_date=cutoff_date, target_game_id=target_game_id, target_status=target_status, match_ts=match_ts_by_gid.get(gid) or _match_ts_raw(gl), target_timestamp=target_timestamp):
            continue
        seen_gids[(uid, season)].add(gid)
        acc = log_by_us.setdefault((uid, season), {m: 0 for m in MILESTONE_METRICS})
        if _log_is_effective_gp(gl):
            acc["games_played"] += 1
            log_gp_by_us[(uid, season)] = log_gp_by_us.get((uid, season), 0) + 1
        for m, _, _, _, aliases, _ in ALLTIME_METRICS[:6]:
            for a in aliases:
                if (fv := _finite_float_or_none(_metric_of(gl, a))) is not None:
                    acc[m] += int(round(fv))
                    break

    ss_by_us: Dict[Tuple[str, str], Dict[str, int]] = {}
    for ss in filter_synthetic_season_sum_rows(eff_ss):
        uid = str(ss.get("person_uid") or ss.get("player_uid") or "").strip()
        if uid not in allowed_uids or not _scope_allows_mt(career_scope, ss.get("match_type"), ss.get("match_type_id")):
            continue
        s_raw = resolve_team_org_id(ss.get("organization_id"), ss.get("team_id"), ss.get("team_name"), resolver=eff_res) or ss.get("organization_id") or ss.get("team_id")
        s_oid = normalize_historical_org_id(s_raw, ss.get("team_id"), ss.get("team_name"))
        season, st = str(ss.get("season") or "").strip(), ss.get("season_totals")
        if s_oid == YIKANG_ORG_ID or (org_filter and s_oid and s_oid != org_filter) or not season or season <= cutoff_season or season > active_season or not isinstance(st, Mapping):
            continue
        acc = ss_by_us.setdefault((uid, season), {m: 0 for m in MILESTONE_METRICS})
        for m, _, _, _, _, s_aliases in ALLTIME_METRICS:
            fv = next((v for a in s_aliases if (v := _finite_float_or_none(st.get(a))) is not None), None)
            if fv is None and m == "games_played":
                m_sub = ss.get("metrics") if isinstance(ss.get("metrics"), Mapping) else {}
                fv = _finite_float_or_none(ss.get("games_played"))
                if fv is None:
                    fv = _finite_float_or_none(m_sub.get("games_played"))
            if fv is not None:
                acc[m] += int(round(fv))

    hot_totals: Dict[str, Dict[str, int]] = {}
    for uid, season in sorted(set(log_by_us) | set(ss_by_us)):
        l_acc, s_acc = log_by_us.get((uid, season)), ss_by_us.get((uid, season))
        if season < active_season:
            l_gp, s_gp = log_gp_by_us.get((uid, season), 0), int((s_acc or {}).get("games_played") or 0)
            chosen = s_acc if (s_acc is not None and (l_acc is None or (s_gp > 0 and l_gp < s_gp))) else l_acc
        else:
            chosen = l_acc
        if chosen is not None:
            dest = hot_totals.setdefault(uid, {m: 0 for m in MILESTONE_METRICS})
            for m in MILESTONE_METRICS:
                dest[m] += int(chosen.get(m) or 0)
    return hot_totals

def _norm_career_scope(career_scope: str) -> str:
    sc = str(career_scope or "ALL").strip().upper()
    return "PLAYOFF" if sc in ("PLAYOFF", "PLAYOFFS") else ("REGULAR" if sc == "REGULAR" else "ALL")

def _pick_unmerged_max_map(unmerged_summary: Mapping[str, Any], eff_scope: str) -> Mapping[str, Any]:
    if not isinstance(unmerged_summary, Mapping):
        return {}
    key = "max_regular_totals" if eff_scope == "REGULAR" else ("max_playoff_totals" if eff_scope == "PLAYOFF" else "max_totals")
    cand = unmerged_summary.get(key)
    return cand if isinstance(cand, Mapping) else (unmerged_summary.get("max_totals") or {})

def _resolve_cov_bounds(cov_bounds: Mapping[str, Any], m: str, cutoff_season: str) -> Tuple[str, str, str, Mapping[str, Any]]:
    m_cov = (cov_bounds[m] if isinstance(cov_bounds.get(m), Mapping) else (cov_bounds[f"{m}_total"] if isinstance(cov_bounds.get(f"{m}_total"), Mapping) else {})) if isinstance(cov_bounds, Mapping) else {}
    if not m_cov:
        return "", "", "", m_cov
    if "from_season" in m_cov or "to_season" in m_cov:
        cf, ct = str(m_cov.get("from_season") or "").strip(), str(m_cov.get("to_season") or "").strip()
        return cf, ct, str(m_cov.get("complete_for_franchise_since") or cf).strip(), m_cov
    if m_cov.get("boxscore_rollup_available") is True and not isinstance(m_cov.get("boxscore_rollup_rows"), bool) and int(m_cov.get("boxscore_rollup_rows") or 0) > 0 and m_cov.get("is_complete") is not False and m_cov.get("partial") is not True:
        return "1995-1996", cutoff_season, "1995-1996", m_cov
    return "", "", "", m_cov

def _scope_note_zh(eff_scope: str, has_early: bool) -> str:
    if eff_scope == "REGULAR":
        return "仅常规赛口径（1995-2005 早期保级/排位附加赛未计入原始盒分）" if has_early else "仅常规赛口径"
    if eff_scope == "PLAYOFF":
        return "仅季后赛口径（1995-2005 早期保级/排位附加赛未计入原始盒分）" if has_early else "仅季后赛口径"
    return EARLY_ERA_COVERAGE_NOTE_ZH if has_early else "含常规赛与季后赛合并口径"

def _build_chase_entries(
    *, board_players: Mapping[str, Mapping[str, Any]], hot_by_uid: Mapping[str, Mapping[str, int]],
    subject_uids: Set[str], unmerged_max_map: Mapping[str, Any], cov_bounds: Mapping[str, Any],
    cutoff_season: str, expected_start: str, cal_index: Mapping[str, Any],
    career_scope: str, org_id: Optional[str], top_n: int,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    is_franchise, eff_scope = org_id is not None, _norm_career_scope(career_scope)
    cold_key = "regular_totals" if eff_scope == "REGULAR" else ("playoff_totals" if eff_scope == "PLAYOFF" else "")
    for m, f_zh, l_zh, unit, _, _ in ALLTIME_METRICS:
        board: List[Tuple[int, str, str, str, bool]] = []
        cal_by_uid: Dict[str, Dict[str, Any]] = {}
        for uid, cr in board_players.items():
            sub_map = cr.get(cold_key) if cold_key else None
            cold_v = int(sub_map.get(m) or 0) if isinstance(sub_map, Mapping) else int(cr.get(m) or 0)
            audited_v = cold_v + int((hot_by_uid.get(uid) or {}).get(m) or 0)
            cal_info = lookup_career_calibration(
                cal_index, person_uid=uid, provider_player_id=str(cr.get("provider_player_id") or ""),
                player_name=str(cr.get("player_name") or ""), scope=career_scope, metric=m, org_id=org_id or "",
            )
            dual = apply_dual_track_calibration(audited_v, cal_info)
            cal_by_uid[uid] = dual
            board.append((dual["official_display_total"], uid, str(cr.get("player_name") or uid), str(cr.get("link_status") or ""), bool(cr.get("has_early_era_1995_2005"))))
        board.sort(key=lambda x: (-x[0], x[1]))
        cov_from, cov_to, complete_since, m_cov = _resolve_cov_bounds(cov_bounds, m, cutoff_season)
        coverage_complete = (
            _is_valid_season(cutoff_season) and _is_valid_season(cov_from) and _is_valid_season(cov_to)
            and _is_valid_season(complete_since) and m_cov.get("is_complete") is not False
            and m_cov.get("partial") is not True and cov_from <= expected_start
            and complete_since <= expected_start and cov_to >= cutoff_season
        )
        unmerged_max = int(unmerged_max_map.get(m) or 0)

        for cur_tot, uid, pname, lstatus, subj_early in board:
            if uid not in subject_uids:
                continue
            tie_info = classify_tie_semantics(cur_tot, board, uid, unit=unit)
            if top_n > 0 and int(tie_info["target_rank"]) > top_n and int(tie_info["current_rank"]) > top_n:
                continue
            rank_allowed = bool(coverage_complete and unmerged_max < cur_tot)
            dual = cal_by_uid[uid]
            base_cov = (
                f"已核实口径覆盖{expected_start}至{cov_to or '未知'}冷归档及2025-2027热层（深圳队史含东莞新世纪时期，已隔离100002945）"
                if org_id == SHENZHEN_ORG_ID else f"已核实口径覆盖{cov_from or '未知'}至{cov_to or '未知'}冷归档及2025-2027热层"
            )
            row: Dict[str, Any] = {
                "person_uid": uid, "player_name": pname, "link_status": lstatus,
                "metric": m, "metric_zh": f_zh if is_franchise else l_zh, "career_scope": career_scope,
                "current_total": dual["official_display_total"], "official_display_total": dual["official_display_total"],
                "boxscore_audited_total": dual["boxscore_audited_total"], "calibration_applied": dual["calibration_applied"],
                "calibration_delta": dual["calibration_delta"], "calibration_note_zh": dual["calibration_note_zh"],
                "cause_code": dual.get("cause_code"), "cause_explanation_zh": dual.get("cause_explanation_zh"),
                "target_person_uid": tie_info["target_person_uid"], "target_player_name": tie_info["target_player_name"],
                "target_total": tie_info["target_total"], "gap_to_next": tie_info["gap_to_next"], "tie_semantics": tie_info["tie_semantics"],
                "target_rank": tie_info["target_rank"] if rank_allowed else None,
                "chase_phrase_zh": tie_info["chase_phrase_zh"] if rank_allowed else f"当前累计{dual['official_display_total']}{unit}（存在未消歧历史候选或数据缺口，暂不输出绝对名次）",
                "rank_claim_allowed": rank_allowed, "rank_verified": rank_allowed,
                "current_rank": tie_info["current_rank"] if rank_allowed else None,
                "coverage_note_zh": base_cov if rank_allowed else f"{base_cov}；因存在未消歧历史同队高分候选或早期数据缺口（Unknown != 0），暂不输出绝对名次",
                "coverage_scope_note_zh": _scope_note_zh(eff_scope, bool(subj_early or tie_info["target_has_early_era"])),
            }
            if is_franchise:
                row["organization_id"] = org_id
                row["verified_franchise_rank"] = tie_info["current_rank"] if rank_allowed else None
                row["signal_code"] = "FRANCHISE_RANK_CHASE"
            else:
                row["verified_alltime_rank"] = tie_info["current_rank"] if rank_allowed else None
                row["signal_code"] = "ALL_TIME_RANK_CHASE"
            out.append(row)
    return out

def _default_subject_uids(
    dataset: Any, org_id: Optional[str], active_season: str, approved_uids: Set[str],
    eff_logs: Sequence[Mapping[str, Any]], eff_ss: Sequence[Mapping[str, Any]],
) -> Set[str]:
    org_res = build_team_org_resolver(getattr(dataset, "organizations", ()) or () if dataset is not None else ())
    persons = getattr(dataset, "persons", ()) or () if dataset is not None else ()
    if org_id is None:
        return {
            str(p.get("person_uid") or "").strip() for p in persons
            if isinstance(p, Mapping) and p.get("person_uid")
            and str(p.get("status") or "").strip().upper() not in _INACTIVE_PERSON_STATUSES
            and (p.get("current_club") or resolve_person_active_org_id(dataset, p, org_resolver=org_res))
        }
    active_set = {
        str(p.get("person_uid") or "").strip() for p in persons
        if isinstance(p, Mapping) and p.get("person_uid") and resolve_person_active_org_id(dataset, p, org_resolver=org_res) == org_id
    }
    for row in (*eff_logs, *eff_ss):
        if isinstance(row, Mapping) and str(row.get("season") or "").strip() == active_season:
            uid = str(row.get("person_uid") or row.get("player_uid") or "").strip()
            r_raw = resolve_team_org_id(row.get("organization_id"), row.get("team_id"), row.get("team_name"), resolver=org_res) or str(row.get("organization_id") or "").strip()
            if uid in approved_uids and normalize_historical_org_id(r_raw, row.get("team_id"), row.get("team_name")) == org_id:
                active_set.add(uid)
    return active_set

def _compute_chase_core(
    dataset: Any, org_id: Optional[str], subject_uids: Optional[Sequence[str]], *,
    cutoff_date: Optional[str], target_game_id: Optional[str], target_status: Optional[str],
    target_timestamp: Optional[str], visible_season_stats: Optional[Sequence[Mapping[str, Any]]],
    visible_logs: Optional[Sequence[Mapping[str, Any]]], tier: str,
    history_snapshot_dir: Optional[Any], career_scope: str, top_n: int, calibration_ledger_path: Optional[Any],
) -> List[Dict[str, Any]]:
    oid = normalize_historical_org_id(org_id, org_id, org_id) if org_id is not None else None
    if org_id is not None and (not oid or oid == YIKANG_ORG_ID):
        return []
    hist_ctx = _get_hist_ctx(dataset, history_snapshot_dir=history_snapshot_dir)
    cold_blk = ((hist_ctx.get("franchise_cold_totals") or {}).get(oid) if oid else hist_ctx.get("league_cold_totals")) if hist_ctx.get("mounted") else None
    if not isinstance(cold_blk, Mapping):
        return []
    approved_rows = [r for r in (cold_blk.get("approved_players") or ()) if isinstance(r, Mapping) and r.get("person_uid")]
    retired_rows = [r for r in (cold_blk.get("retired_legends") or ()) if isinstance(r, Mapping) and r.get("person_uid")]
    if not approved_rows:
        return []
    board_players = {str(r["person_uid"]): r for r in retired_rows}
    board_players.update({str(r["person_uid"]): r for r in approved_rows})
    eff_logs = visible_logs if visible_logs is not None else [r for r in (getattr(dataset, "game_logs", ()) or ()) if isinstance(r, Mapping) and stat_visible_to_tier(r, tier)]
    eff_ss = visible_season_stats if visible_season_stats is not None else [r for r in (getattr(dataset, "season_stats", ()) or ()) if isinstance(r, Mapping) and stat_visible_to_tier(r, tier)]
    cutoff_season, active_season = str(hist_ctx.get("cutoff_season") or "2024-2025").strip(), _infer_active_season(dataset, target_game_id, cutoff_date, eff_logs, eff_ss)
    approved_uids = {str(r["person_uid"]) for r in approved_rows}
    hot_by_uid = _aggregate_hot_metrics_by_uid(
        dataset, allowed_uids=approved_uids, org_filter=oid, cutoff_season=cutoff_season, active_season=active_season,
        cutoff_date=cutoff_date, target_game_id=target_game_id, target_status=target_status,
        target_timestamp=target_timestamp, eff_logs=eff_logs, eff_ss=eff_ss, career_scope=career_scope,
        org_resolver=build_team_org_resolver(getattr(dataset, "organizations", ()) or () if dataset is not None else ()),
    )
    subj_set = {str(u).strip() for u in subject_uids if str(u).strip()} if subject_uids is not None else _default_subject_uids(dataset, oid, active_season, approved_uids, eff_logs, eff_ss)
    return _build_chase_entries(
        board_players=board_players, hot_by_uid=hot_by_uid, subject_uids=subj_set,
        unmerged_max_map=_pick_unmerged_max_map(cold_blk.get("unmerged_summary") or {}, _norm_career_scope(career_scope)),
        cov_bounds=hist_ctx.get("metric_coverage_bounds") or {}, cutoff_season=cutoff_season,
        expected_start="2005-2006" if oid == SHENZHEN_ORG_ID else "1995-1996",
        cal_index=get_career_calibration_index(dataset, calibration_ledger_path=calibration_ledger_path),
        career_scope=career_scope, org_id=oid, top_n=top_n,
    )

def compute_franchise_leaderboard_chase_v2(
    dataset: Any, org_id: Any = None, *, organization_id: Optional[str] = None,
    active_person_uids: Optional[Sequence[str]] = None, person_uid: Optional[str] = None,
    cutoff_date: Optional[str] = None, target_game_id: Optional[str] = None,
    target_status: Optional[str] = None, target_timestamp: Optional[str] = None,
    visible_season_stats: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_logs: Optional[Sequence[Mapping[str, Any]]] = None, tier: str = "public",
    history_snapshot_dir: Optional[Any] = None, career_scope: str = "ALL",
    top_n: int = 15, calibration_ledger_path: Optional[Any] = None,
) -> Any:
    """Compute 7-metric franchise leaderboard chase admitting retired legends & dual-track calibration."""
    eff_org = org_id if org_id is not None else organization_id
    eff_uids = active_person_uids if active_person_uids is not None else ([person_uid] if person_uid else None)
    rows = _compute_chase_core(
        dataset, eff_org, eff_uids, cutoff_date=cutoff_date, target_game_id=target_game_id,
        target_status=target_status, target_timestamp=target_timestamp, visible_season_stats=visible_season_stats,
        visible_logs=visible_logs, tier=tier, history_snapshot_dir=history_snapshot_dir,
        career_scope=career_scope, top_n=top_n, calibration_ledger_path=calibration_ledger_path,
    )
    return {"person_uid": person_uid, "organization_id": eff_org, "career_scope": career_scope, "metrics": rows} if (person_uid and active_person_uids is None) else rows

def compute_alltime_league_leaderboard_chase(
    dataset: Any, *, person_uids: Optional[Sequence[str]] = None, person_uid: Optional[str] = None,
    cutoff_date: Optional[str] = None, target_game_id: Optional[str] = None,
    target_status: Optional[str] = None, target_timestamp: Optional[str] = None,
    visible_season_stats: Optional[Sequence[Mapping[str, Any]]] = None,
    visible_logs: Optional[Sequence[Mapping[str, Any]]] = None, tier: str = "public",
    history_snapshot_dir: Optional[Any] = None, career_scope: str = "ALL",
    top_n: int = 30, calibration_ledger_path: Optional[Any] = None,
) -> Any:
    """Compute 7-metric CBA all-time league Top-30 chase admitting retired legends & dual-track calibration."""
    eff_uids = person_uids if person_uids is not None else ([person_uid] if person_uid else None)
    rows = _compute_chase_core(
        dataset, None, eff_uids, cutoff_date=cutoff_date, target_game_id=target_game_id,
        target_status=target_status, target_timestamp=target_timestamp, visible_season_stats=visible_season_stats,
        visible_logs=visible_logs, tier=tier, history_snapshot_dir=history_snapshot_dir,
        career_scope=career_scope, top_n=top_n, calibration_ledger_path=calibration_ledger_path,
    )
    return {"person_uid": person_uid, "career_scope": career_scope, "metrics": rows} if (person_uid and person_uids is None) else rows

def build_milestone_chase_afus(franchise_chase: Sequence[Mapping[str, Any]], alltime_chase: Sequence[Mapping[str, Any]] = (), *, game_id: str = "") -> List[Dict[str, Any]]:
    """Register official_display_total, boxscore_audited_total, gap & target_rank into AFUs."""
    afus: List[Dict[str, Any]] = []
    for kind, items in (("franchise_leaderboard_chase", franchise_chase), ("alltime_league_leaderboard_chase", alltime_chase)):
        for c in items or ():
            if not isinstance(c, Mapping):
                continue
            allowed = c.get("rank_claim_allowed") is not False
            num_keys = ("official_display_total", "boxscore_audited_total", "target_total", "gap_to_next", "target_rank", "verified_franchise_rank", "verified_alltime_rank") if allowed else ("official_display_total", "boxscore_audited_total")
            nums = list(dict.fromkeys(c[k] for k in num_keys if isinstance(c.get(k), (int, float)) and not isinstance(c.get(k), bool)))
            if not nums:
                continue
            uid, pnm, m_zh = str(c.get("person_uid") or ""), str(c.get("player_name") or c.get("person_uid") or ""), str(c.get("metric_zh") or c.get("metric") or "")
            phrase = str(c.get("chase_phrase_zh") or "") if allowed else "存在未消歧历史候选或数据缺口，暂不输出绝对名次"
            afus.append({
                "entity_id": uid, "entity_name": pnm, "metric_family": f"{kind}.{c.get('metric')}",
                "numeric_value": c.get("official_display_total"), "numbers": nums,
                "canonical_phrase_zh": f"{pnm}{m_zh}{c.get('official_display_total')}（{phrase}）",
                "accepted_variants_zh": [f"{pnm}{m_zh}{c.get('boxscore_audited_total')}"], "game_id": game_id,
            })
    return afus

def build_person_alltime_and_franchise_chase(dataset: Any, person_uid: str, *, org_id: Optional[str] = None, as_of: Optional[str] = None, tier: str = "public") -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Read-only helper attaching franchise & all-time league chase to get_person_dossier."""
    f_chase = compute_franchise_leaderboard_chase_v2(dataset, org_id, active_person_uids=[person_uid], cutoff_date=as_of, tier=tier) if org_id else []
    a_chase = compute_alltime_league_leaderboard_chase(dataset, person_uids=[person_uid], cutoff_date=as_of, tier=tier)
    return f_chase, a_chase

def apply_calibration_to_career_agg(dataset: Any, *, person_uid: str, player_name: str, before_totals: Mapping[str, int], after_totals: Mapping[str, int], scope: str = "ALL") -> Tuple[Dict[str, int], Dict[str, int], Dict[str, Dict[str, Any]]]:
    """Apply confirmed career calibration deltas read-only to pre/post-game milestone totals."""
    cal_idx = get_career_calibration_index(dataset)
    b_out, a_out, meta = dict(before_totals), dict(after_totals), {}
    for m in before_totals:
        ci = lookup_career_calibration(cal_idx, person_uid=person_uid, player_name=player_name, scope=scope, metric=m)
        delta = int(ci.get("calibration_delta") or 0) if ci.get("calibration_applied") else 0
        b_out[m] = int(before_totals[m]) + delta
        a_out[m] = int(after_totals.get(m, before_totals[m])) + delta
        meta[m] = {"calibration_applied": delta != 0, "calibration_delta": delta, "boxscore_audited_before": int(before_totals[m]), "boxscore_audited_after": int(after_totals.get(m, before_totals[m]))}
    return b_out, a_out, meta

def evaluate_milestone_parity_suite(*, calibration_ledger_path: Optional[Any] = None, golden_dataset_path: Optional[Any] = None) -> Dict[str, Any]:
    """Evaluate 167 frozen milestone golden cases across 30 posters using the real calibration ledger."""
    import hashlib as _hl, json as _js
    from pathlib import Path as _P
    data_dir = _P(__file__).resolve().parent.parent / "data"
    g_path = _P(golden_dataset_path) if golden_dataset_path else (data_dir / "milestone_golden_167.json")
    c_path = _P(calibration_ledger_path) if calibration_ledger_path else (data_dir / "default_career_calibration_ledger.jsonl")
    raw_g = g_path.read_bytes()
    g_doc = _js.loads(raw_g.decode("utf-8"))
    cases = list(g_doc.get("cases") or [])
    cal_entries = load_career_calibration_ledger(ledger_path=c_path) if c_path.is_file() else []
    cal_idx = build_career_calibration_index(cal_entries)
    cal_sha = _hl.sha256(c_path.read_bytes()).hexdigest() if c_path.is_file() else None
    exact_ok = within_2_ok = active_total = tie_ok = typo_count = 0
    posters: Set[str] = set()
    for c in cases:
        posters.add(str(c.get("poster_id") or ""))
        ci = lookup_career_calibration(
            cal_idx, person_uid=str(c.get("person_uid") or ""), provider_player_id=str(c.get("provider_player_id") or ""),
            player_name=str(c.get("player_name") or ""), scope=str(c.get("scope") or "ALL"),
            metric=str(c.get("metric") or "points"), org_id=str(c.get("organization_id") or ""),
        )
        dual = apply_dual_track_calibration(int(c["boxscore_audited_total"]), ci)
        uid = str(c["person_uid"])
        board = sorted(
            [(dual["official_display_total"] if row[1] == uid else int(row[0]), str(row[1]), str(row[2]), str(row[3]), bool(row[4])) for row in c["board_context"]],
            key=lambda x: (-x[0], x[1]),
        )
        t_res = classify_tie_semantics(dual["official_display_total"], board, uid)
        if t_res["tie_semantics"] == c["expected_tie_semantics"] and t_res["target_rank"] == c["expected_target_rank"] and t_res["gap_to_next"] == c["expected_gap_to_next"]:
            tie_ok += 1
        if c.get("poster_classification") == "POSTER_TEXT_TYPO":
            typo_count += 1
            if t_res["target_rank"] == c["expected_target_rank"] and t_res["target_rank"] != c.get("poster_claimed_rank"):
                exact_ok += 1
            continue
        active_total += 1
        if dual["official_display_total"] == int(c["expected_official_total"]):
            exact_ok += 1
        if abs(dual["boxscore_audited_total"] - int(c["expected_official_total"])) <= 2:
            within_2_ok += 1
    n_cases = len(cases)
    parity_rate = round(exact_ok / max(1, n_cases), 4)
    box_within_2_rate = round(within_2_ok / max(1, active_total), 4)
    tie_acc = round(tie_ok / max(1, n_cases), 4)
    return {
        "schema": "cba-kb.milestone-parity-eval.v1",
        "passed": bool(n_cases == 167 and len(posters) == 30 and typo_count == 2 and parity_rate >= 0.99 and box_within_2_rate == 1.0 and tie_acc == 1.0),
        "total_cases": n_cases, "posters_covered": len(posters), "poster_text_typo_count": typo_count,
        "official_display_parity_rate": parity_rate,
        "pure_boxscore_active_within_2_rate": box_within_2_rate,
        "tie_semantics_accuracy": tie_acc,
        "golden_dataset_sha256": _hl.sha256(raw_g).hexdigest(),
        "calibration_ledger_sha256": cal_sha,
        "calibration_ledger_path": str(c_path) if c_path.is_file() else (str(calibration_ledger_path) if calibration_ledger_path else None),
    }
