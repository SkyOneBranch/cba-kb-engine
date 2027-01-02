"""Read-only 7-metric retired-legend projection & dual-track calibration bridge (REQ-297/REQ-298).

100% Python stdlib. Strictly read-only:
- Projects 7 metrics (points, rebounds, assists, three_point_made, steals, blocks, games_played)
  from Round 3 SQLite (preferring historical_player_boxscore_rollup, falling back to
  historical_player_season_stats).
- Admits non-conflicting retired legends & CONFIRMED_DISTINCT_RETIRED rows as stable
  ``PERS-HIST-<canonical_pid>`` seats into franchise & all-time league boards instead of
  trapping them in ``unmerged_summary``.
- Resolves D3 split-ID merges from ``historical_split_id_merges`` so split provider IDs
  collapse into a single canonical seat.
- Re-exports calibration ledger helpers from ``milestone_ledger_helpers``.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .historical_mount_bridge import normalize_match_type
from .milestone_ledger_helpers import (
    CALIBRATION_LEDGER_FILENAMES,
    MILESTONE_METRICS,
    _normalize_calibration_entry,
    build_calibration_mv_state,
    build_career_calibration_index,
    calibration_matches_published,
    discover_calibration_ledger_path,
    load_career_calibration_ledger,
    probe_career_calibration_ledger,
)

__all__ = [
    "CALIBRATION_LEDGER_FILENAMES", "EARLY_ERA_COVERAGE_NOTE_ZH", "EARLY_ERA_CUTOFF_SEASON",
    "EARLY_ERA_RELEGATION_PATCHED_NOTE_ZH", "MILESTONE_METRICS", "RETIRED_LEGEND_PREFIX",
    "build_calibration_mv_state", "build_career_calibration_index", "calibration_matches_published",
    "discover_calibration_ledger_path", "load_career_calibration_ledger",
    "probe_career_calibration_ledger", "project_historical_player_totals_v2",
]

RETIRED_LEGEND_PREFIX = "PERS-HIST-"
EARLY_ERA_CUTOFF_SEASON = "2004-2005"
EARLY_ERA_COVERAGE_NOTE_ZH = "含常规赛与季后赛；1995-2005 早期保级/排位附加赛未计入原始盒分"
EARLY_ERA_RELEGATION_PATCHED_NOTE_ZH = "含常规赛、季后赛及1995-2005早期保级赛补丁盒分口径（三阶段合并）"

_APPROVED_LINK_STATUSES = frozenset({"LINK_APPROVED_AUTO", "LINK_APPROVED_HUMAN"})
_SYNTHETIC_SUM_TEAMS = frozenset({"总和", "合计", "总计", "TOTAL", "ALL"})


def _zero_metrics() -> Dict[str, int]:
    return {m: 0 for m in MILESTONE_METRICS}


def _empty_org_cold_v2() -> Dict[str, Any]:
    return {
        "approved_players": [],
        "retired_legends": [],
        "players_by_uid": {},
        "has_relegation_patch": False,
        "relegation_rows_count": 0,
        "relegation_seasons": [],
        "unmerged_summary": {
            "count": 0, "max_totals": _zero_metrics(),
            "max_regular_totals": _zero_metrics(), "max_playoff_totals": _zero_metrics(),
            "max_relegation_totals": _zero_metrics(),
        },
    }


def _table_cols(conn: sqlite3.Connection, table: str) -> Set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _pick(row: sqlite3.Row, cols: Set[str], *names: str, default: Any = None) -> Any:
    for n in names:
        if n in cols and row[n] is not None:
            return row[n]
    return default


def _extract_7_metrics(row: sqlite3.Row, cols: Set[str], safe_int_fn: Callable[[Any], int]) -> Dict[str, int]:
    return {
        "points": safe_int_fn(_pick(row, cols, "points_total", "points", default=0)),
        "rebounds": safe_int_fn(_pick(row, cols, "rebounds_total", "rebounds", default=0)),
        "assists": safe_int_fn(_pick(row, cols, "assists_total", "assists", default=0)),
        "three_point_made": safe_int_fn(_pick(row, cols, "tpm_total", "three_point_made_total", "three_point_made", default=0)),
        "steals": safe_int_fn(_pick(row, cols, "steals_total", "steals", default=0)),
        "blocks": safe_int_fn(_pick(row, cols, "blocks_total", "blocks", default=0)),
        "games_played": safe_int_fn(_pick(row, cols, "games_played", "gp", "games_total", default=0)),
    }


def _norm_mt_key(raw: Any, match_type_id: Any = None) -> str:
    return normalize_match_type(raw, match_type_id)


def _is_early_era(season: str) -> bool:
    s = str(season or "").strip()
    return len(s) == 9 and s[:4].isdigit() and s <= EARLY_ERA_CUTOFF_SEASON


def _filter_cold_sum_rows(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    has_concrete: Set[Tuple[str, str, str]] = set()
    for r in rows:
        if not r["is_sum"]:
            has_concrete.add((r["pid"], r["season"], r["mt"]))
    return [r for r in rows if not (r["is_sum"] and (r["pid"], r["season"], r["mt"]) in has_concrete)]


def _load_split_id_alias_map(conn: sqlite3.Connection, tables: Set[str]) -> Dict[str, str]:
    """Load optional D3 split-ID merge table mapping alias_provider_player_id -> canonical_provider_player_id."""
    if "historical_split_id_merges" not in tables:
        return {}
    cols = _table_cols(conn, "historical_split_id_merges")
    if "alias_provider_player_id" not in cols or "canonical_provider_player_id" not in cols:
        return {}
    raw_map: Dict[str, str] = {}
    for row in conn.execute("SELECT * FROM historical_split_id_merges").fetchall():
        alias = str(_pick(row, cols, "alias_provider_player_id", default="") or "").strip()
        canon = str(_pick(row, cols, "canonical_provider_player_id", default="") or "").strip()
        if alias and canon and alias != canon:
            raw_map[alias] = canon
    resolved: Dict[str, str] = {}
    for alias in raw_map:
        cur = alias
        seen: Set[str] = {cur}
        while cur in raw_map:
            nxt = raw_map[cur]
            if nxt in seen:
                break
            seen.add(nxt)
            cur = nxt
        resolved[alias] = cur
    return resolved


def project_historical_player_totals_v2(
    conn: sqlite3.Connection,
    tables: Set[str],
    links_by_pid: Mapping[str, Mapping[str, str]],
    poisoned_pids: Set[str],
    *,
    normalize_org_fn: Callable[[Any, Any, Any], str],
    yikang_org_id: str,
    row_public_fn: Callable[[sqlite3.Row, Set[str]], bool],
    safe_int_fn: Callable[[Any], int],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Project 7-metric franchise & league cold totals admitting retired legends & D3 split-ID merges."""
    franchise_cold_totals: Dict[str, Dict[str, Any]] = {}
    league_cold_totals: Dict[str, Any] = _empty_org_cold_v2()

    src_table: Optional[str] = None
    raw_rows: List[sqlite3.Row] = []
    if "historical_player_boxscore_rollup" in tables:
        raw_rows = conn.execute("SELECT * FROM historical_player_boxscore_rollup").fetchall()
        if raw_rows:
            src_table = "historical_player_boxscore_rollup"
    if src_table is None and "historical_player_season_stats" in tables:
        raw_rows = conn.execute("SELECT * FROM historical_player_season_stats").fetchall()
        if raw_rows:
            src_table = "historical_player_season_stats"
    if src_table is None:
        return franchise_cold_totals, league_cold_totals

    split_alias_map = _load_split_id_alias_map(conn, tables)
    s_cols = _table_cols(conn, src_table)
    parsed: List[Dict[str, Any]] = []
    for row in raw_rows:
        if not row_public_fn(row, s_cols):
            continue
        raw_pid = str(_pick(row, s_cols, "provider_player_id", default="") or "").strip()
        if not raw_pid:
            continue
        pid = split_alias_map.get(raw_pid, raw_pid)
        t_name = str(_pick(row, s_cols, "team_name", default="") or "").strip()
        oid = normalize_org_fn(
            _pick(row, s_cols, "organization_id", "canonical_org_id"),
            _pick(row, s_cols, "team_id", "provider_team_id"),
            t_name,
        )
        if oid == yikang_org_id:
            continue
        is_sum = (t_name.upper() in _SYNTHETIC_SUM_TEAMS) or (
            safe_int_fn(_pick(row, s_cols, "is_synthetic_season_sum", default=0)) != 0
        )
        season = str(_pick(row, s_cols, "season", default="") or "").strip()
        mt = _norm_mt_key(_pick(row, s_cols, "match_type", default="REGULAR"), _pick(row, s_cols, "match_type_id", default=None))
        pname = str(_pick(row, s_cols, "player_name", default="") or "").strip()
        metrics = _extract_7_metrics(row, s_cols, safe_int_fn)
        parsed.append({
            "pid": pid, "oid": oid, "t_name": t_name, "is_sum": is_sum,
            "season": season, "mt": mt, "pname": pname, "metrics": metrics,
        })

    clean_rows = _filter_cold_sum_rows(parsed)

    f_approved: Dict[Tuple[str, str], Dict[str, Any]] = {}
    f_retired: Dict[Tuple[str, str], Dict[str, Any]] = {}
    f_unmerged: Dict[Tuple[str, str], Dict[str, Dict[str, int]]] = {}
    l_approved: Dict[str, Dict[str, Any]] = {}
    l_retired: Dict[str, Dict[str, Any]] = {}
    l_unmerged: Dict[str, Dict[str, Dict[str, int]]] = {}

    f_releg_rows: Dict[str, int] = {}
    f_releg_seasons: Dict[str, Set[str]] = {}
    l_releg_rows = 0
    l_releg_seasons: Set[str] = set()

    def _add_player(bucket: Dict[Any, Dict[str, Any]], key: Any, *, puid: str, pid: str, pname: str, lstatus: str, season: str, mt: str, metrics: Mapping[str, int]) -> None:
        ent = bucket.setdefault(key, {
            "person_uid": puid, "provider_player_id": pid,
            "player_name": pname or puid, "link_status": lstatus,
            "seasons": [], "has_early_era_1995_2005": False, "has_relegation_games": False,
            "regular_totals": _zero_metrics(), "playoff_totals": _zero_metrics(),
            "relegation_totals": _zero_metrics(),
            **_zero_metrics(),
        })
        if pname and (not ent["player_name"] or ent["player_name"] == puid):
            ent["player_name"] = pname
        if season and season not in ent["seasons"]:
            ent["seasons"].append(season)
        if _is_early_era(season):
            ent["has_early_era_1995_2005"] = True
        if mt == "RELEGATION":
            ent["has_relegation_games"] = True
            scope_bucket = ent["relegation_totals"]
        elif mt == "PLAYOFF":
            scope_bucket = ent["playoff_totals"]
        else:
            scope_bucket = ent["regular_totals"]
        for m in MILESTONE_METRICS:
            val = int(metrics.get(m) or 0)
            ent[m] += val
            scope_bucket[m] += val

    def _add_unmerged(bucket: Dict[Any, Dict[str, Dict[str, int]]], key: Any, mt: str, metrics: Mapping[str, int]) -> None:
        uent = bucket.setdefault(key, {
            "ALL": _zero_metrics(), "REGULAR": _zero_metrics(),
            "PLAYOFF": _zero_metrics(), "RELEGATION": _zero_metrics(),
        })
        sk = "RELEGATION" if mt == "RELEGATION" else ("PLAYOFF" if mt == "PLAYOFF" else "REGULAR")
        for m in MILESTONE_METRICS:
            val = int(metrics.get(m) or 0)
            uent["ALL"][m] += val
            uent[sk][m] += val

    for r in clean_rows:
        pid, oid, season, mt, pname, metrics = r["pid"], r["oid"], r["season"], r["mt"], r["pname"], r["metrics"]
        if mt == "RELEGATION":
            l_releg_rows += 1
            if season:
                l_releg_seasons.add(season)
            if oid:
                f_releg_rows[oid] = f_releg_rows.get(oid, 0) + 1
                if season:
                    f_releg_seasons.setdefault(oid, set()).add(season)
        lk = links_by_pid.get(pid)
        lstatus = lk["link_status"] if lk else ""
        puid = lk["person_uid"] if lk else ""
        is_approved = bool(lstatus in _APPROVED_LINK_STATUSES and puid and not puid.startswith("PERS-HIST-RAW-"))
        is_conflict = bool(pid in poisoned_pids)

        if is_approved:
            disp = pname or (lk.get("historical_name") if lk else "") or puid
            if oid:
                _add_player(f_approved, (oid, puid), puid=puid, pid=pid, pname=disp, lstatus=lstatus, season=season, mt=mt, metrics=metrics)
            _add_player(l_approved, puid, puid=puid, pid=pid, pname=disp, lstatus=lstatus, season=season, mt=mt, metrics=metrics)
        elif is_conflict:
            if oid:
                _add_unmerged(f_unmerged, (oid, pid), mt, metrics)
            _add_unmerged(l_unmerged, pid, mt, metrics)
        else:
            hist_uid = f"{RETIRED_LEGEND_PREFIX}{pid}"
            disp = pname or (lk.get("historical_name") if lk else "") or hist_uid
            eff_lstatus = "CONFIRMED_DISTINCT_RETIRED" if lstatus == "CONFIRMED_DISTINCT_RETIRED" else "RETIRED_HISTORICAL_LEGEND"
            if oid:
                _add_player(f_retired, (oid, hist_uid), puid=hist_uid, pid=pid, pname=disp, lstatus=eff_lstatus, season=season, mt=mt, metrics=metrics)
            _add_player(l_retired, hist_uid, puid=hist_uid, pid=pid, pname=disp, lstatus=eff_lstatus, season=season, mt=mt, metrics=metrics)

    for (oid, _), ent in f_approved.items():
        ent["seasons"].sort()
        franchise_cold_totals.setdefault(oid, _empty_org_cold_v2())["approved_players"].append(ent)
    for (oid, _), ent in f_retired.items():
        ent["seasons"].sort()
        franchise_cold_totals.setdefault(oid, _empty_org_cold_v2())["retired_legends"].append(ent)
    for (oid, _), uent in f_unmerged.items():
        us = franchise_cold_totals.setdefault(oid, _empty_org_cold_v2())["unmerged_summary"]
        us["count"] += 1
        for m in MILESTONE_METRICS:
            us["max_totals"][m] = max(us["max_totals"][m], uent["ALL"][m])
            us["max_regular_totals"][m] = max(us["max_regular_totals"][m], uent["REGULAR"][m])
            us["max_playoff_totals"][m] = max(us["max_playoff_totals"][m], uent["PLAYOFF"][m])
            us["max_relegation_totals"][m] = max(us["max_relegation_totals"][m], uent["RELEGATION"][m])
    for oid, org_blk in franchise_cold_totals.items():
        org_blk["approved_players"].sort(key=lambda r: (-int(r["points"]), str(r["person_uid"])))
        org_blk["retired_legends"].sort(key=lambda r: (-int(r["points"]), str(r["person_uid"])))
        org_blk["players_by_uid"] = {
            **{str(r["person_uid"]): r for r in org_blk["retired_legends"]},
            **{str(r["person_uid"]): r for r in org_blk["approved_players"]},
        }
        org_blk["relegation_rows_count"] = f_releg_rows.get(oid, 0)
        org_blk["has_relegation_patch"] = org_blk["relegation_rows_count"] > 0
        org_blk["relegation_seasons"] = sorted(f_releg_seasons.get(oid, ()))

    for ent in l_approved.values():
        ent["seasons"].sort()
        league_cold_totals["approved_players"].append(ent)
    for ent in l_retired.values():
        ent["seasons"].sort()
        league_cold_totals["retired_legends"].append(ent)
    for uent in l_unmerged.values():
        lus = league_cold_totals["unmerged_summary"]
        lus["count"] += 1
        for m in MILESTONE_METRICS:
            lus["max_totals"][m] = max(lus["max_totals"][m], uent["ALL"][m])
            lus["max_regular_totals"][m] = max(lus["max_regular_totals"][m], uent["REGULAR"][m])
            lus["max_playoff_totals"][m] = max(lus["max_playoff_totals"][m], uent["PLAYOFF"][m])
            lus["max_relegation_totals"][m] = max(lus["max_relegation_totals"][m], uent["RELEGATION"][m])
    league_cold_totals["approved_players"].sort(key=lambda r: (-int(r["points"]), str(r["person_uid"])))
    league_cold_totals["retired_legends"].sort(key=lambda r: (-int(r["points"]), str(r["person_uid"])))
    league_cold_totals["players_by_uid"] = {
        **{str(r["person_uid"]): r for r in league_cold_totals["retired_legends"]},
        **{str(r["person_uid"]): r for r in league_cold_totals["approved_players"]},
    }
    league_cold_totals["relegation_rows_count"] = l_releg_rows
    league_cold_totals["has_relegation_patch"] = l_releg_rows > 0
    league_cold_totals["relegation_seasons"] = sorted(l_releg_seasons)
    league_cold_totals["source_table"] = src_table
    return franchise_cold_totals, league_cold_totals
