"""Extracted board, tie-semantics, unified career-parity & 80-card transition helpers (ENG-299-E1/E3).

100% Python stdlib, deterministic, causal, tier-isolated, and read-only.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..game_stats import build_team_org_resolver, resolve_team_org_id
from ..refresh_stages.historical_mount_bridge import (
    YIKANG_ORG_ID,
    build_historical_archive_projection,
    normalize_historical_org_id,
    normalize_match_type,
)
from ..refresh_stages.milestone_calibration_bridge import (
    EARLY_ERA_COVERAGE_NOTE_ZH,
    EARLY_ERA_RELEGATION_PATCHED_NOTE_ZH,
    MILESTONE_METRICS,
    build_career_calibration_index,
    load_career_calibration_ledger,
)
from .postgame_recap_and_injury_quality import _finite_float_or_none, _metric_of

__all__ = [
    "ALLTIME_METRICS",
    "SYNTHETIC_SUM_TEAM_NAMES",
    "aggregate_career_totals_unified",
    "apply_dual_track_calibration",
    "build_milestone_chase_afus",
    "classify_tie_semantics",
    "evaluate_milestone_parity_suite",
    "filter_synthetic_season_sum_rows",
    "get_career_calibration_index",
    "is_synthetic_season_sum_row",
    "lookup_career_calibration",
    "resolve_person_active_org_id",
]

ALLTIME_METRICS: Tuple[Tuple[str, str, str, str, Tuple[str, ...], Tuple[str, ...]], ...] = (
    ("points", "队史总得分", "CBA历史总得分", "分", ("points",), ("points_total", "points")),
    ("rebounds", "队史总篮板", "CBA历史总篮板", "篮板", ("rebounds",), ("rebounds_total", "rebounds")),
    ("assists", "队史总助攻", "CBA历史总助攻", "助攻", ("assists",), ("assists_total", "assists")),
    ("three_point_made", "队史三分命中数", "CBA历史三分命中数", "记三分", ("three_point_made", "fg3m", "tpm"), ("three_point_made_total", "tpm_total", "three_point_made")),
    ("steals", "队史总抢断", "CBA历史总抢断", "抢断", ("steals", "stl"), ("steals_total", "steals")),
    ("blocks", "队史总盖帽", "CBA历史总盖帽", "盖帽", ("blocks", "blk"), ("blocks_total", "blocks")),
    ("games_played", "队史出场数", "CBA历史出场数", "场", ("games_played",), ("games_played", "gp", "games_total", "games")),
)
SYNTHETIC_SUM_TEAM_NAMES = frozenset({"总和", "合计", "总计", "TOTAL", "ALL"})
_INACTIVE_PERSON_STATUSES = frozenset({"RETIRED", "INACTIVE", "DECEASED", "FORMER"})
_CBA_TZ = timezone(timedelta(hours=8))
_SEASON_SPAN_RE = re.compile(r"^(19|20)\d{2}-(19|20)\d{2}$")
_CORE_COMPLETE_METRICS = ("points", "rebounds", "assists", "three_point_made")
_LEAGUE_BOARD_KINDS = frozenset({"ALL_TIME", "LEAGUE_ALLTIME", "LEAGUE"})
_STALE_PRE_RELEGATION_CAUSE_CODES = frozenset({"HIST_GAP_OR_SPLIT", "EARLY_ERA_GAP"})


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


def _norm_career_scope(career_scope: str) -> str:
    sc = str(career_scope or "ALL").strip().upper()
    if sc in ("PLAYOFF", "PLAYOFFS", "季后赛"):
        return "PLAYOFF"
    if sc in ("REGULAR", "常规赛"):
        return "REGULAR"
    if sc in ("RELEGATION", "RELEGATION_ROUND", "RELEGATION_PLAYOFF", "保级赛", "保级附加赛", "排位赛") or "RELEGATION" in sc or "保级" in sc:
        return "RELEGATION"
    return "ALL"


def _scope_allows_mt(career_scope: str, raw_mt: Any, match_type_id: Any = None) -> bool:
    eff = _norm_career_scope(career_scope)
    if eff == "ALL":
        return True
    return normalize_match_type(raw_mt, match_type_id) == eff


def _pick_unmerged_max_map(unmerged_summary: Mapping[str, Any], eff_scope: str) -> Mapping[str, Any]:
    if not isinstance(unmerged_summary, Mapping):
        return {}
    key = {
        "REGULAR": "max_regular_totals",
        "PLAYOFF": "max_playoff_totals",
        "RELEGATION": "max_relegation_totals",
    }.get(eff_scope, "max_totals")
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


def _scope_note_zh(eff_scope: str, has_early: bool, *, has_relegation_patch: bool = False) -> str:
    if has_relegation_patch:
        if eff_scope == "REGULAR":
            return "仅常规赛口径（已隔离1995-2005保级赛/排位附加赛，0保级赛污染）" if has_early else "仅常规赛口径（已隔离保级赛，0保级赛污染）"
        if eff_scope == "PLAYOFF":
            return "仅季后赛口径（已隔离常规赛及1995-2005保级赛）" if has_early else "仅季后赛口径（已隔离常规赛及保级赛）"
        if eff_scope == "RELEGATION":
            return "仅保级赛口径（1995-2005保级/排位附加赛独立口径）" if has_early else "仅保级赛口径（独立于常规赛与季后赛）"
        return EARLY_ERA_RELEGATION_PATCHED_NOTE_ZH if has_early else "含常规赛、季后赛与保级赛三阶段合并口径"
    if eff_scope == "REGULAR":
        return "仅常规赛口径（1995-2005 早期保级/排位附加赛未计入原始盒分）" if has_early else "仅常规赛口径"
    if eff_scope == "PLAYOFF":
        return "仅季后赛口径（1995-2005 早期保级/排位附加赛未计入原始盒分）" if has_early else "仅季后赛口径"
    if eff_scope == "RELEGATION":
        return "仅保级赛口径（历史归档未挂载保级赛补丁）"
    return EARLY_ERA_COVERAGE_NOTE_ZH if has_early else "含常规赛与季后赛合并口径"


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


def lookup_career_calibration(
    cal_index: Mapping[str, Any],
    *,
    person_uid: str = "",
    provider_player_id: str = "",
    player_name: str = "",
    scope: str = "ALL",
    metric: str = "points",
    org_id: str = "",
    relegation_patch_present: bool = False,
) -> Dict[str, Any]:
    """Look up verified calibration delta for (player, scope, metric) without mutating source stats."""
    m_low, oid_up = str(metric or "").strip().lower(), str(org_id or "").strip().upper()
    sc_up = str(scope or "ALL").strip().upper()
    if sc_up == "PLAYOFF":
        sc_up = "PLAYOFFS"
    cands: List[Mapping[str, Any]] = []
    for k, val in (("by_person_uid", person_uid), ("by_provider_player_id", provider_player_id), ("by_player_name", player_name)):
        if not cands and val and isinstance(cal_index.get(k), Mapping):
            cands.extend(cal_index[k].get(val) or ())
    total_delta, notes, cause_codes, cause_expls, matched = 0, [], [], [], False
    for ent in cands:
        if not isinstance(ent, Mapping) or str(ent.get("metric") or "").lower() != m_low:
            continue
        ent_sc = str(ent.get("scope") or "ALL").upper()
        if ent_sc == "PLAYOFF":
            ent_sc = "PLAYOFFS"
        if ent_sc != sc_up and not (oid_up and ent_sc == "FRANCHISE"):
            continue
        ent_oid = str(ent.get("organization_id") or "").upper()
        if ent_oid and oid_up and ent_oid != oid_up:
            continue
        if relegation_patch_present and ent_sc == "ALL":
            ent_cause = str(ent.get("cause_code") or "").strip().upper()
            raw_prv = ent.get("post_relegation_verified")
            prv = (raw_prv.strip().lower() in ("1", "true", "yes")) if isinstance(raw_prv, str) else bool(raw_prv)
            if ent_cause in _STALE_PRE_RELEGATION_CAUSE_CODES and not prv:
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


def _find_cold_row(cold_blk: Optional[Mapping[str, Any]], person_uid: str) -> Optional[Mapping[str, Any]]:
    if not isinstance(cold_blk, Mapping):
        return None
    by_uid = cold_blk.get("players_by_uid")
    if isinstance(by_uid, Mapping) and isinstance(by_uid.get(person_uid), Mapping):
        return by_uid[person_uid]
    for grp in ("approved_players", "retired_legends"):
        for r in cold_blk.get(grp) or ():
            if isinstance(r, Mapping) and str(r.get("person_uid") or "").strip() == person_uid:
                return r
    return None


def _season_metric_val(row_obj: Mapping[str, Any], st_obj: Mapping[str, Any], m_name: str, aliases: Sequence[str]) -> Optional[float]:
    fv = next((v for a in aliases if (v := _finite_float_or_none(st_obj.get(a))) is not None), None)
    if fv is None and m_name == "games_played":
        ms = row_obj.get("metrics") if isinstance(row_obj.get("metrics"), Mapping) else {}
        fv = v0 if (v0 := _finite_float_or_none(row_obj.get("games_played"))) is not None else _finite_float_or_none(ms.get("games_played"))
    return fv


def _is_prior_game(gd: str, gid: str, target_date: str, target_game_id: str) -> bool:
    return gd < target_date or (gd == target_date and bool(target_game_id) and bool(gid) and gid < target_game_id)


def aggregate_career_totals_unified(
    season_stats: Sequence[Mapping[str, Any]],
    game_logs: Sequence[Mapping[str, Any]],
    *,
    person_uid: str,
    target_season: str,
    cutoff_date: str,
    cutoff_game_id: str = "",
    match_type: str = "REGULAR",
    as_of: Optional[str] = None,
    career_scope: Optional[str] = None,
    dataset: Any = None,
    include_calibration: Optional[bool] = None,
    history_snapshot_dir: Optional[Any] = None,
    calibration_ledger_path: Optional[Any] = None,
    player_name: str = "",
    provider_player_id: str = "",
    org_id: Optional[str] = None,
    target_status: Optional[str] = None,
) -> Dict[str, Any]:
    """Unified career totals matching all-time leaderboard (cold boxscore_rollup + hot past season_totals + active logs + calibration)."""
    raw_scope = str(career_scope if career_scope is not None else (match_type or "REGULAR")).strip().upper()
    eff_scope = _norm_career_scope(raw_scope)
    org_filter = normalize_historical_org_id(org_id, org_id, org_id) if org_id is not None else None
    org_res = build_team_org_resolver(getattr(dataset, "organizations", ()) or () if dataset is not None else ())
    clean_ss = filter_synthetic_season_sum_rows([
        r for r in (season_stats or ())
        if isinstance(r, Mapping) and str(r.get("person_uid") or r.get("player_uid") or "").strip() == person_uid
    ])
    u_logs = [
        gl for gl in (game_logs or ())
        if isinstance(gl, Mapping) and str(gl.get("person_uid") or gl.get("player_uid") or "").strip() == person_uid
    ]

    hist_ctx: Dict[str, Any] = _get_hist_ctx(dataset, history_snapshot_dir=history_snapshot_dir) if (dataset is not None or history_snapshot_dir is not None) else {"mounted": False}
    cold_blk = ((hist_ctx.get("franchise_cold_totals") or {}).get(org_filter) if org_filter else hist_ctx.get("league_cold_totals")) if hist_ctx.get("mounted") else None
    has_releg = bool(hist_ctx.get("has_relegation_patch") or (isinstance(cold_blk, Mapping) and cold_blk.get("has_relegation_patch")))
    cold_row = _find_cold_row(cold_blk, person_uid)
    cold_cutoff = str(hist_ctx.get("cutoff_season") or "2024-2025").strip() if cold_row is not None else None
    historical_source = str((hist_ctx.get("league_cold_totals") or {}).get("source_table") or "boxscore_rollup") if cold_row is not None else "in_memory_only"

    def _row_oid_ok(row: Mapping[str, Any]) -> bool:
        if org_filter is None and dataset is None:
            return True
        raw_o = resolve_team_org_id(row.get("organization_id"), row.get("team_id"), row.get("team_name"), resolver=org_res) or row.get("organization_id") or row.get("team_id")
        oid = normalize_historical_org_id(raw_o, row.get("team_id"), row.get("team_name"))
        if oid == YIKANG_ORG_ID:
            return False
        return not (org_filter and oid and oid != org_filter)

    relegation_totals: Dict[str, int] = {m: int(((cold_row.get("relegation_totals") or {}) if cold_row else {}).get(m) or 0) for m in MILESTONE_METRICS}
    for row in clean_ss:
        rs = str(row.get("season") or "").strip()
        if not rs or rs >= target_season or (cold_cutoff and rs <= cold_cutoff) or not _row_oid_ok(row):
            continue
        if normalize_match_type(row.get("match_type"), row.get("match_type_id")) == "RELEGATION" and isinstance(row.get("season_totals"), Mapping):
            for m, _, _, _, _, s_aliases in ALLTIME_METRICS:
                if (fv := _season_metric_val(row, row["season_totals"], m, s_aliases)) is not None:
                    relegation_totals[m] += int(round(fv))

    prior_totals: Dict[str, int] = {m: 0 for m in MILESTONE_METRICS}
    metric_completeness: Dict[str, bool] = {m: True for m in MILESTONE_METRICS}
    prior_seasons_counted: List[str] = []
    cur_season_row: Optional[Mapping[str, Any]] = None

    if cold_row is not None:
        cold_key = {"REGULAR": "regular_totals", "PLAYOFF": "playoff_totals", "RELEGATION": "relegation_totals"}.get(eff_scope, "")
        cold_src = cold_row.get(cold_key) if (cold_key and isinstance(cold_row.get(cold_key), Mapping)) else cold_row
        for m in MILESTONE_METRICS:
            prior_totals[m] += int((cold_src or {}).get(m) or 0)
        prior_seasons_counted.extend(str(s) for s in (cold_row.get("seasons") or ()))

        hot_ss_by_s: Dict[str, Dict[str, int]] = {}
        for row in clean_ss:
            rs = str(row.get("season") or "").strip()
            if not rs or rs <= (cold_cutoff or "") or rs >= target_season or not _scope_allows_mt(eff_scope, row.get("match_type"), row.get("match_type_id")) or not _row_oid_ok(row):
                continue
            st = row.get("season_totals")
            if not isinstance(st, Mapping):
                continue
            acc = hot_ss_by_s.setdefault(rs, {m: 0 for m in MILESTONE_METRICS})
            for m, _, _, _, _, s_aliases in ALLTIME_METRICS:
                if (fv := _season_metric_val(row, st, m, s_aliases)) is not None:
                    acc[m] += int(round(fv))
        hot_log_by_s: Dict[str, Dict[str, int]] = {}
        hot_log_gp: Dict[str, int] = {}
        seen_past: Dict[str, Set[str]] = {}
        for gl in u_logs:
            rs = str(gl.get("season") or "").strip()
            gid, gd = str(gl.get("game_id") or "").strip(), str(gl.get("game_date") or gl.get("date") or "").strip()[:10]
            if not rs or rs <= (cold_cutoff or "") or rs >= target_season or not gid or not _scope_allows_mt(eff_scope, gl.get("match_type"), gl.get("match_type_id")) or not _row_oid_ok(gl):
                continue
            if gid in seen_past.setdefault(rs, set()) or (cutoff_date and gd and not _is_prior_game(gd, gid, cutoff_date, cutoff_game_id)):
                continue
            seen_past[rs].add(gid)
            acc = hot_log_by_s.setdefault(rs, {m: 0 for m in MILESTONE_METRICS})
            if _log_is_effective_gp(gl):
                acc["games_played"] += 1
                hot_log_gp[rs] = hot_log_gp.get(rs, 0) + 1
            for m, _, _, _, aliases, _ in ALLTIME_METRICS[:6]:
                for a in aliases:
                    if (fv := _finite_float_or_none(_metric_of(gl, a))) is not None:
                        acc[m] += int(round(fv))
                        break
        for rs in sorted(set(hot_ss_by_s) | set(hot_log_by_s)):
            s_acc, l_acc = hot_ss_by_s.get(rs), hot_log_by_s.get(rs)
            l_gp, s_gp = hot_log_gp.get(rs, 0), int((s_acc or {}).get("games_played") or 0)
            chosen = s_acc if (s_acc is not None and (l_acc is None or (s_gp > 0 and l_gp < s_gp))) else l_acc
            if chosen is not None:
                for m in MILESTONE_METRICS:
                    prior_totals[m] += int(chosen.get(m) or 0)
                if rs not in prior_seasons_counted:
                    prior_seasons_counted.append(rs)
    else:
        prior_by_key: Dict[Tuple[str, str, str], Mapping[str, Any]] = {}
        for row in clean_ss:
            rs = str(row.get("season") or "").strip()
            rmt = normalize_match_type(row.get("match_type"), row.get("match_type_id"))
            if not rs or not _scope_allows_mt(eff_scope, rmt) or rs > target_season or not _row_oid_ok(row):
                continue
            if rs == target_season:
                if cur_season_row is None or (cur_season_row.get("season_totals") is None and row.get("season_totals") is not None):
                    cur_season_row = row
                continue
            key = (rs, rmt, str(row.get("organization_id") or row.get("team_id") or row.get("team_name") or "").strip())
            if key not in prior_by_key or (prior_by_key[key].get("season_totals") is None and row.get("season_totals") is not None):
                prior_by_key[key] = row
        for (rs, _, _), row in sorted(prior_by_key.items()):
            st = row.get("season_totals")
            if not isinstance(st, Mapping):
                metric_completeness.update({m: False for m in MILESTONE_METRICS})
                continue
            row_had_any = False
            for m, _, _, _, _, s_aliases in ALLTIME_METRICS:
                fv = _season_metric_val(row, st, m, s_aliases)
                if fv is None:
                    metric_completeness[m] = False
                else:
                    prior_totals[m] += int(round(fv))
                    row_had_any = True
            if row_had_any:
                prior_seasons_counted.append(rs)

    before_cur: Dict[str, int] = {m: 0 for m in MILESTONE_METRICS}
    in_cur: Dict[str, int] = {m: 0 for m in MILESTONE_METRICS}
    seen_gids: Set[str] = set()
    cur_logs_matched = 0
    is_scheduled = str(target_status or "").strip().upper() == "SCHEDULED"
    for gl in u_logs:
        if str(gl.get("season") or "").strip() != target_season or not _row_oid_ok(gl):
            continue
        gl_mt = normalize_match_type(gl.get("match_type"), gl.get("match_type_id"))
        gid, gd = str(gl.get("game_id") or "").strip(), str(gl.get("game_date") or gl.get("date") or "").strip()[:10]
        if not gid or gid in seen_gids:
            continue
        is_cur_target = bool(cutoff_game_id and gid == cutoff_game_id)
        is_prior = _is_prior_game(gd, gid, cutoff_date, cutoff_game_id) if cutoff_date else True
        if gl_mt == "RELEGATION" and ((is_cur_target and not is_scheduled) or (not is_cur_target and is_prior)):
            if _log_is_effective_gp(gl):
                relegation_totals["games_played"] += 1
            for m, _, _, _, aliases, _ in ALLTIME_METRICS[:6]:
                for a in aliases:
                    if (fv := _finite_float_or_none(_metric_of(gl, a))) is not None:
                        relegation_totals[m] += int(round(fv))
                        break
        if not _scope_allows_mt(eff_scope, gl_mt):
            continue
        seen_gids.add(gid)
        bucket = (None if is_scheduled else in_cur) if is_cur_target else (before_cur if is_prior else None)
        if bucket is None:
            continue
        cur_logs_matched += 1
        if dataset is None or _log_is_effective_gp(gl):
            bucket["games_played"] += 1
        for m, _, _, _, aliases, _ in ALLTIME_METRICS[:6]:
            fv = next((v for a in aliases if (v := _finite_float_or_none(_metric_of(gl, a))) is not None), None)
            if fv is None:
                metric_completeness[m] = False
            else:
                bucket[m] += int(round(fv))

    st_cur = cur_season_row.get("season_totals") if (cold_row is None and cur_logs_matched == 0 and as_of is None and not cutoff_game_id and isinstance(cur_season_row, Mapping)) else None
    if isinstance(st_cur, Mapping) and isinstance(cur_season_row, Mapping):
        for m, _, _, _, _, s_aliases in ALLTIME_METRICS:
            fv = _season_metric_val(cur_season_row, st_cur, m, s_aliases)
            if fv is None:
                metric_completeness[m] = False
            else:
                before_cur[m] += int(round(fv))

    before_totals = {m: prior_totals[m] + before_cur[m] for m in MILESTONE_METRICS}
    after_totals = {m: before_totals[m] + in_cur[m] for m in MILESTONE_METRICS}
    boxscore_audited = dict(before_totals if is_scheduled else after_totals)
    should_cal = (include_calibration is True) or (include_calibration is None and (calibration_ledger_path is not None or dataset is not None))
    eff_pid = provider_player_id or (str(cold_row.get("provider_player_id") or "") if cold_row else "")
    eff_pname = player_name or (str(cold_row.get("player_name") or "") if cold_row else "")
    official_display: Dict[str, int] = dict(boxscore_audited)
    official_before: Dict[str, int] = dict(before_totals)
    official_after: Dict[str, int] = dict(after_totals)
    cal_by_metric: Dict[str, Dict[str, Any]] = {}
    any_cal_applied = False
    if should_cal:
        cal_idx = get_career_calibration_index(dataset, calibration_ledger_path=calibration_ledger_path)
        cal_scope = raw_scope if career_scope is not None else eff_scope
        for m in MILESTONE_METRICS:
            ci = lookup_career_calibration(
                cal_idx, person_uid=person_uid, provider_player_id=eff_pid, player_name=eff_pname,
                scope=cal_scope, metric=m, org_id=org_filter or "", relegation_patch_present=has_releg,
            )
            dual = apply_dual_track_calibration(boxscore_audited[m], ci)
            delta = dual["calibration_delta"] if dual["calibration_applied"] else 0
            official_display[m] = dual["official_display_total"]
            official_before[m] = before_totals[m] + delta
            official_after[m] = after_totals[m] + delta
            cal_by_metric[m] = dual
            if dual["calibration_applied"]:
                any_cal_applied = True

    return {
        "person_uid": person_uid,
        "career_scope": eff_scope,
        "career_totals_complete": all(metric_completeness[m] for m in _CORE_COMPLETE_METRICS),
        "metric_completeness": metric_completeness,
        "prior_seasons_counted": prior_seasons_counted,
        "before_totals": before_totals,
        "after_totals": after_totals,
        "current_game_totals": in_cur,
        "boxscore_audited_totals": boxscore_audited,
        "official_display_totals": official_display,
        "official_display_before_totals": official_before,
        "official_display_after_totals": official_after,
        "calibration_applied": any_cal_applied,
        "calibration_by_metric": cal_by_metric,
        "relegation_totals": relegation_totals,
        "relegation_patch_present": has_releg,
        "historical_source": historical_source,
        "cold_cutoff_season": cold_cutoff,
    }


def evaluate_milestone_parity_suite(
    *,
    calibration_ledger_path: Optional[Any] = None,
    golden_dataset_path: Optional[Any] = None,
    include_card_transitions: bool = True,
    baseline_calibration_ledger_path: Optional[Any] = None,
    board_kind_filter: Optional[str] = None,
    relegation_patch_present: bool = False,
) -> Dict[str, Any]:
    """Evaluate frozen milestone golden cases & emit per-card before/after status transition table."""
    data_dir = Path(__file__).resolve().parent.parent / "data"
    is_default_golden = golden_dataset_path is None
    g_path = Path(golden_dataset_path) if golden_dataset_path else (data_dir / "milestone_golden_167.json")
    c_path = Path(calibration_ledger_path) if calibration_ledger_path else (data_dir / "default_career_calibration_ledger.jsonl")
    raw_g = g_path.read_bytes()
    g_doc = json.loads(raw_g.decode("utf-8"))
    cases = list(g_doc.get("cases") or [])
    cal_entries = load_career_calibration_ledger(ledger_path=c_path) if c_path.is_file() else []
    cal_idx = build_career_calibration_index(cal_entries)
    base_entries = load_career_calibration_ledger(ledger_path=Path(baseline_calibration_ledger_path)) if baseline_calibration_ledger_path else []
    base_cal_idx = build_career_calibration_index(base_entries)
    cal_sha = hashlib.sha256(c_path.read_bytes()).hexdigest() if c_path.is_file() else None

    exact_ok = within_2_ok = active_total = tie_ok = typo_count = 0
    posters: Set[str] = set()
    all_transitions: List[Dict[str, Any]] = []
    bk_filter = str(board_kind_filter or "").strip().upper()

    for c in cases:
        posters.add(str(c.get("poster_id") or ""))
        uid, pnm = str(c["person_uid"]), str(c.get("player_name") or "")
        pid, sc, metric, oid = str(c.get("provider_player_id") or ""), str(c.get("scope") or "ALL"), str(c.get("metric") or "points"), str(c.get("organization_id") or "")
        box_tot, exp_tot = int(c["boxscore_audited_total"]), int(c["expected_official_total"])
        case_releg = bool(relegation_patch_present or c.get("relegation_patch_present"))
        base_ci = lookup_career_calibration(base_cal_idx, person_uid=uid, provider_player_id=pid, player_name=pnm, scope=sc, metric=metric, org_id=oid, relegation_patch_present=case_releg)
        ci = lookup_career_calibration(cal_idx, person_uid=uid, provider_player_id=pid, player_name=pnm, scope=sc, metric=metric, org_id=oid, relegation_patch_present=case_releg)
        before_dual = apply_dual_track_calibration(box_tot, base_ci)
        after_dual = apply_dual_track_calibration(box_tot, ci)

        before_board = sorted([(before_dual["official_display_total"] if row[1] == uid else int(row[0]), str(row[1]), str(row[2]), str(row[3]), bool(row[4])) for row in c["board_context"]], key=lambda x: (-x[0], x[1]))
        after_board = sorted([(after_dual["official_display_total"] if row[1] == uid else int(row[0]), str(row[1]), str(row[2]), str(row[3]), bool(row[4])) for row in c["board_context"]], key=lambda x: (-x[0], x[1]))
        before_t = classify_tie_semantics(before_dual["official_display_total"], before_board, uid)
        after_t = classify_tie_semantics(after_dual["official_display_total"], after_board, uid)

        after_tie_match = after_t["tie_semantics"] == c["expected_tie_semantics"] and after_t["target_rank"] == c["expected_target_rank"] and after_t["gap_to_next"] == c["expected_gap_to_next"]
        if after_tie_match:
            tie_ok += 1

        is_typo = c.get("poster_classification") == "POSTER_TEXT_TYPO"
        if is_typo:
            typo_count += 1
            before_ok = before_t["target_rank"] == c["expected_target_rank"] and before_t["target_rank"] != c.get("poster_claimed_rank")
            after_ok = after_t["target_rank"] == c["expected_target_rank"] and after_t["target_rank"] != c.get("poster_claimed_rank")
            if after_ok:
                exact_ok += 1
            b_status = "POSTER_TEXT_TYPO_VERIFIED" if before_ok else "MISMATCH"
            a_status = "POSTER_TEXT_TYPO_VERIFIED" if after_ok else "MISMATCH"
        else:
            active_total += 1
            before_ok = before_dual["official_display_total"] == exp_tot
            after_ok = after_dual["official_display_total"] == exp_tot
            if after_ok:
                exact_ok += 1
            if abs(after_dual["boxscore_audited_total"] - exp_tot) <= 2:
                within_2_ok += 1
            b_status = "EXACT" if before_ok else ("DRIFT_WITHIN_2" if abs(before_dual["official_display_total"] - exp_tot) <= 2 else "MISMATCH")
            a_status = "EXACT" if after_ok else ("DRIFT_WITHIN_2" if abs(after_dual["official_display_total"] - exp_tot) <= 2 else "MISMATCH")

        bkind = str(c.get("board_kind") or "ALL_TIME").strip().upper()
        all_transitions.append({
            "case_id": str(c.get("case_id") or ""),
            "poster_id": str(c.get("poster_id") or ""),
            "board_kind": bkind,
            "person_uid": uid,
            "player_name": pnm,
            "organization_id": oid,
            "scope": sc,
            "metric": metric,
            "poster_classification": str(c.get("poster_classification") or "EXACT"),
            "expected_official_total": exp_tot,
            "boxscore_audited_total": box_tot,
            "before_total": int(before_dual["official_display_total"]),
            "after_total": int(after_dual["official_display_total"]),
            "calibration_delta": int(after_dual["calibration_delta"]),
            "calibration_applied": bool(after_dual["calibration_applied"]),
            "before_rank": before_t["target_rank"],
            "after_rank": after_t["target_rank"],
            "expected_target_rank": c["expected_target_rank"],
            "before_status": b_status,
            "after_status": a_status,
            "transition": f"{b_status}->{a_status}",
            "status_changed": b_status != a_status,
            "improved": (not before_ok) and after_ok,
            "regressed": before_ok and (not after_ok),
        })

    n_cases = len(cases)
    parity_rate = round(exact_ok / max(1, n_cases), 4)
    box_within_2_rate = round(within_2_ok / max(1, active_total), 4)
    tie_acc = round(tie_ok / max(1, n_cases), 4)
    passed = bool(
        (n_cases == 167 and len(posters) == 30 and typo_count == 2) if is_default_golden else (n_cases > 0)
    ) and bool(parity_rate >= 0.99 and box_within_2_rate == 1.0 and tie_acc == 1.0)

    filtered_rows = [r for r in all_transitions if not bk_filter or r["board_kind"] == bk_filter]
    league_rows = [r for r in all_transitions if r["board_kind"] in _LEAGUE_BOARD_KINDS]
    summary = {
        "total_cards": len(filtered_rows),
        "league_ranking_cards": len(league_rows),
        "franchise_ranking_cards": len(all_transitions) - len(league_rows),
        "improved_count": sum(1 for r in filtered_rows if r["improved"]),
        "regressed_count": sum(1 for r in filtered_rows if r["regressed"]),
        "unchanged_count": sum(1 for r in filtered_rows if not r["status_changed"]),
        "league_improved_count": sum(1 for r in league_rows if r["improved"]),
        "league_regressed_count": sum(1 for r in league_rows if r["regressed"]),
        "transition_counts": dict(sorted(Counter(r["transition"] for r in filtered_rows).items())),
        "league_transition_counts": dict(sorted(Counter(r["transition"] for r in league_rows).items())),
    }
    out: Dict[str, Any] = {
        "schema": "cba-kb.milestone-parity-eval.v1",
        "passed": passed,
        "total_cases": n_cases,
        "posters_covered": len(posters),
        "poster_text_typo_count": typo_count,
        "official_display_parity_rate": parity_rate,
        "pure_boxscore_active_within_2_rate": box_within_2_rate,
        "tie_semantics_accuracy": tie_acc,
        "golden_dataset_sha256": hashlib.sha256(raw_g).hexdigest(),
        "calibration_ledger_sha256": cal_sha,
        "calibration_ledger_path": str(c_path) if c_path.is_file() else (str(calibration_ledger_path) if calibration_ledger_path else None),
        "card_transition_summary": summary,
    }
    if include_card_transitions:
        out["card_transition_table"] = filtered_rows
        out["league_card_transition_table"] = league_rows
    return out
