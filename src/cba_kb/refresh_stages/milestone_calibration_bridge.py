"""Read-only 7-metric retired-legend projection & dual-track calibration bridge (REQ-297 ENG-297-E2/E3).

100% Python stdlib. Strictly read-only:
- Projects 7 metrics (points, rebounds, assists, three_point_made, steals, blocks, games_played)
  from Round 3 SQLite (preferring historical_player_boxscore_rollup, falling back to
  historical_player_season_stats).
- Admits non-conflicting retired legends as stable ``PERS-HIST-<provider_player_id>`` seats into
  franchise & all-time league boards instead of trapping them in ``unmerged_summary``.
- Loads optional ``data/career_calibration_ledger.jsonl`` read-only without mutating raw boxscores.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

__all__ = [
    "CALIBRATION_LEDGER_FILENAMES", "EARLY_ERA_COVERAGE_NOTE_ZH", "EARLY_ERA_CUTOFF_SEASON",
    "MILESTONE_METRICS", "RETIRED_LEGEND_PREFIX", "build_calibration_mv_state",
    "build_career_calibration_index", "calibration_matches_published", "discover_calibration_ledger_path",
    "load_career_calibration_ledger", "probe_career_calibration_ledger", "project_historical_player_totals_v2",
]

MILESTONE_METRICS: Tuple[str, ...] = ("points", "rebounds", "assists", "three_point_made", "steals", "blocks", "games_played")
CALIBRATION_LEDGER_FILENAMES: Tuple[str, ...] = ("data/career_calibration_ledger.jsonl", "career_calibration_ledger.jsonl")
RETIRED_LEGEND_PREFIX = "PERS-HIST-"
EARLY_ERA_CUTOFF_SEASON = "2004-2005"
EARLY_ERA_COVERAGE_NOTE_ZH = "含常规赛与季后赛；1995-2005 早期保级/排位附加赛未计入原始盒分"

_APPROVED_LINK_STATUSES = frozenset({"LINK_APPROVED_AUTO", "LINK_APPROVED_HUMAN"})
_SYNTHETIC_SUM_TEAMS = frozenset({"总和", "合计", "总计", "TOTAL", "ALL"})
_BLOCKED_CAL_STATUSES = frozenset({"REVOKED", "REJECTED", "DISPUTED", "RETRACTED", "INVALID"})


def _zero_metrics() -> Dict[str, int]:
    return {m: 0 for m in MILESTONE_METRICS}


def _empty_org_cold_v2() -> Dict[str, Any]:
    return {
        "approved_players": [],
        "retired_legends": [],
        "unmerged_summary": {
            "count": 0, "max_totals": _zero_metrics(),
            "max_regular_totals": _zero_metrics(), "max_playoff_totals": _zero_metrics(),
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


def _norm_mt_key(raw: Any) -> str:
    s = str(raw or "REGULAR").strip().upper()
    return "PLAYOFF" if s in ("PLAYOFF", "PLAYOFFS", "季后赛", "2") else "REGULAR"


def _is_early_era(season: str) -> bool:
    s = str(season or "").strip()
    return len(s) == 9 and s[:4].isdigit() and s <= EARLY_ERA_CUTOFF_SEASON


def _filter_cold_sum_rows(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    has_concrete: Set[Tuple[str, str, str]] = set()
    for r in rows:
        if not r["is_sum"]:
            has_concrete.add((r["pid"], r["season"], r["mt"]))
    return [r for r in rows if not (r["is_sum"] and (r["pid"], r["season"], r["mt"]) in has_concrete)]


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
    """Project 7-metric franchise & league cold totals admitting non-conflicting retired legends."""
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

    s_cols = _table_cols(conn, src_table)
    parsed: List[Dict[str, Any]] = []
    for row in raw_rows:
        if not row_public_fn(row, s_cols):
            continue
        pid = str(_pick(row, s_cols, "provider_player_id", default="") or "").strip()
        if not pid:
            continue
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
        mt = _norm_mt_key(_pick(row, s_cols, "match_type", default="REGULAR"))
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

    def _add_player(bucket: Dict[Any, Dict[str, Any]], key: Any, *, puid: str, pid: str, pname: str, lstatus: str, season: str, mt: str, metrics: Mapping[str, int]) -> None:
        ent = bucket.setdefault(key, {
            "person_uid": puid, "provider_player_id": pid,
            "player_name": pname or puid, "link_status": lstatus,
            "seasons": [], "has_early_era_1995_2005": False,
            "regular_totals": _zero_metrics(), "playoff_totals": _zero_metrics(),
            **_zero_metrics(),
        })
        if pname and (not ent["player_name"] or ent["player_name"] == puid):
            ent["player_name"] = pname
        if season and season not in ent["seasons"]:
            ent["seasons"].append(season)
        if _is_early_era(season):
            ent["has_early_era_1995_2005"] = True
        scope_bucket = ent["playoff_totals" if mt == "PLAYOFF" else "regular_totals"]
        for m in MILESTONE_METRICS:
            val = int(metrics.get(m) or 0)
            ent[m] += val
            scope_bucket[m] += val

    def _add_unmerged(bucket: Dict[Any, Dict[str, Dict[str, int]]], key: Any, mt: str, metrics: Mapping[str, int]) -> None:
        uent = bucket.setdefault(key, {"ALL": _zero_metrics(), "REGULAR": _zero_metrics(), "PLAYOFF": _zero_metrics()})
        sk = "PLAYOFF" if mt == "PLAYOFF" else "REGULAR"
        for m in MILESTONE_METRICS:
            val = int(metrics.get(m) or 0)
            uent["ALL"][m] += val
            uent[sk][m] += val

    for r in clean_rows:
        pid, oid, season, mt, pname, metrics = r["pid"], r["oid"], r["season"], r["mt"], r["pname"], r["metrics"]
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
            disp = pname or hist_uid
            if oid:
                _add_player(f_retired, (oid, hist_uid), puid=hist_uid, pid=pid, pname=disp, lstatus="RETIRED_HISTORICAL_LEGEND", season=season, mt=mt, metrics=metrics)
            _add_player(l_retired, hist_uid, puid=hist_uid, pid=pid, pname=disp, lstatus="RETIRED_HISTORICAL_LEGEND", season=season, mt=mt, metrics=metrics)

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
    for org_blk in franchise_cold_totals.values():
        org_blk["approved_players"].sort(key=lambda r: (-int(r["points"]), str(r["person_uid"])))
        org_blk["retired_legends"].sort(key=lambda r: (-int(r["points"]), str(r["person_uid"])))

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
    league_cold_totals["approved_players"].sort(key=lambda r: (-int(r["points"]), str(r["person_uid"])))
    league_cold_totals["retired_legends"].sort(key=lambda r: (-int(r["points"]), str(r["person_uid"])))
    league_cold_totals["source_table"] = src_table
    return franchise_cold_totals, league_cold_totals


def _safe_regular_file(cand: Path, root_res: Path) -> Optional[Path]:
    if cand.is_symlink() or not cand.is_file():
        return None
    try:
        res = cand.resolve(strict=True)
    except OSError:
        return None
    return res if res.is_relative_to(root_res) else None


def _resolve_snap_candidates(raw: Optional[Path | str]) -> List[Path]:
    if raw is None or not str(raw).strip():
        return []
    p = Path(raw)
    if not p.exists():
        return []
    if p.is_file() and not p.is_symlink():
        return [p]
    try:
        root_res = p.resolve(strict=True)
    except OSError:
        return []
    out: List[Path] = []
    cur_link = root_res / "current"
    if cur_link.is_symlink() or cur_link.is_dir():
        try:
            cand = cur_link.resolve(strict=True)
            if cand.is_dir() and cand.is_relative_to(root_res):
                out.append(cand)
        except OSError:
            pass
    snaps = root_res / "snapshots"
    if snaps.is_dir() and not snaps.is_symlink():
        batches = sorted(
            (d for d in snaps.iterdir() if d.is_dir() and not d.is_symlink() and d.name.startswith("batch-")),
            key=lambda x: x.name,
        )
        if batches:
            try:
                out.append(batches[-1].resolve(strict=True))
            except OSError:
                pass
    out.append(root_res)
    return out


def discover_calibration_ledger_path(
    root_dir: Optional[Path | str] = None,
    *,
    ledger_path: Optional[Path | str] = None,
    history_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Optional[Path]:
    """Locate optional career_calibration_ledger.jsonl strictly read-only without symlink escape."""
    if ledger_path is not None and str(ledger_path).strip():
        lp = Path(ledger_path)
        if not lp.is_symlink() and lp.is_file():
            try:
                return lp.resolve(strict=True)
            except OSError:
                return None
        return None
    from .historical_mount_bridge import discover_approved_history_dir
    eff_hist = history_snapshot_dir or discover_approved_history_dir(root_dir, shard_dir=shard_dir)
    for src in (root_dir, eff_hist, shard_dir):
        for base in _resolve_snap_candidates(src):
            if base.is_file():
                return base
            for rel in CALIBRATION_LEDGER_FILENAMES:
                hit = _safe_regular_file(base / rel, base)
                if hit is not None:
                    return hit
    return None


def _normalize_calibration_entry(raw: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    status = str(raw.get("status") or raw.get("evidence_status") or "CONFIRMED").strip().upper()
    if status in _BLOCKED_CAL_STATUSES:
        return None
    metric = str(raw.get("metric") or "").strip().lower()
    if metric not in MILESTONE_METRICS:
        return None
    raw_delta = raw.get("delta") if "delta" in raw else raw.get("calibration_delta")
    if isinstance(raw_delta, bool) or raw_delta is None:
        return None
    try:
        delta = int(round(float(raw_delta)))
    except (TypeError, ValueError):
        return None
    puid = str(raw.get("person_uid") or "").strip()
    pid = str(raw.get("provider_player_id") or raw.get("player_id") or "").strip()
    pname = str(raw.get("player_name") or "").strip()
    if not (puid or pid or pname):
        return None
    scope = str(raw.get("scope") or raw.get("career_scope") or "ALL").strip().upper()
    if scope not in ("ALL", "REGULAR", "PLAYOFFS", "PLAYOFF", "FRANCHISE"):
        scope = "ALL"
    if scope == "PLAYOFF":
        scope = "PLAYOFFS"
    org_id = str(raw.get("organization_id") or "").strip().upper()
    note_zh = str(raw.get("note_zh") or raw.get("calibration_note_zh") or raw.get("reason") or f"官方取证历史校准偏移{delta:+d}").strip()
    return {
        "person_uid": puid, "provider_player_id": pid, "player_name": pname,
        "organization_id": org_id, "scope": scope, "metric": metric,
        "delta": delta, "status": status, "note_zh": note_zh,
    }


def load_career_calibration_ledger(
    root_dir: Optional[Path | str] = None,
    *,
    ledger_path: Optional[Path | str] = None,
    history_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> List[Dict[str, Any]]:
    """Read-only JSONL loader for optional career_calibration_ledger.jsonl."""
    path = discover_calibration_ledger_path(
        root_dir, ledger_path=ledger_path, history_snapshot_dir=history_snapshot_dir, shard_dir=shard_dir,
    )
    if path is None:
        return []
    entries: List[Dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                continue
            if isinstance(obj, Mapping):
                norm = _normalize_calibration_entry(obj)
                if norm is not None:
                    entries.append(norm)
    except OSError:
        return []
    return entries


def probe_career_calibration_ledger(
    instance_dir: Optional[Path | str] = None,
    *,
    ledger_path: Optional[Path | str] = None,
    history_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Fast <5ms probe returning sha256 and valid entry count for short-circuit fingerprinting."""
    path = discover_calibration_ledger_path(
        instance_dir, ledger_path=ledger_path, history_snapshot_dir=history_snapshot_dir, shard_dir=shard_dir,
    )
    if path is None:
        return {"present": False, "path": None, "sha256": None, "entry_count": 0}
    try:
        raw = path.read_bytes()
    except OSError:
        return {"present": False, "path": None, "sha256": None, "entry_count": 0}
    sha = hashlib.sha256(raw).hexdigest()
    entries = load_career_calibration_ledger(ledger_path=path)
    return {"present": True, "path": str(path), "sha256": sha, "entry_count": len(entries)}


def build_career_calibration_index(entries: Sequence[Mapping[str, Any]], *, ledger_sha256: Optional[str] = None) -> Dict[str, Any]:
    """Build deterministic read-only lookup index for materialized_analytics_v1.json."""
    norm_entries: List[Dict[str, Any]] = []
    by_uid: Dict[str, List[Dict[str, Any]]] = {}
    by_pid: Dict[str, List[Dict[str, Any]]] = {}
    by_name: Dict[str, List[Dict[str, Any]]] = {}
    for raw in entries or ():
        if not isinstance(raw, Mapping):
            continue
        ent = _normalize_calibration_entry(raw)
        if ent is None:
            continue
        norm_entries.append(ent)
        if ent["person_uid"]:
            by_uid.setdefault(ent["person_uid"], []).append(ent)
        if ent["provider_player_id"]:
            by_pid.setdefault(ent["provider_player_id"], []).append(ent)
        if ent["player_name"]:
            by_name.setdefault(ent["player_name"], []).append(ent)
    return {
        "schema": "cba-kb.career-calibration-index.v1",
        "ledger_sha256": ledger_sha256,
        "entry_count": len(norm_entries),
        "entries": norm_entries,
        "by_person_uid": by_uid,
        "by_provider_player_id": by_pid,
        "by_player_name": by_name,
    }


def build_calibration_mv_state(
    staging_dir: Path,
    instance_dir: Optional[Path | str],
    history_snapshot_dir: Optional[Path | str],
    sanitize_fn: Callable[[Any, str], Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Load calibration ledger for materialized_views and return (sanitized_index, summary_fields)."""
    probe = probe_career_calibration_ledger(staging_dir)
    if not probe["present"] and instance_dir is not None and Path(instance_dir) != staging_dir:
        probe = probe_career_calibration_ledger(instance_dir, history_snapshot_dir=history_snapshot_dir)
    elif not probe["present"] and history_snapshot_dir is not None:
        probe = probe_career_calibration_ledger(history_snapshot_dir=history_snapshot_dir)
    entries = load_career_calibration_ledger(ledger_path=probe["path"]) if probe["present"] else []
    idx = sanitize_fn(build_career_calibration_index(entries, ledger_sha256=probe["sha256"]), "public")
    summary = {
        "career_calibration_ledger_sha256": probe["sha256"],
        "career_calibration_entry_count": len(entries),
    }
    return idx, summary


def calibration_matches_published(prev_doc: Optional[Mapping[str, Any]], cur_probe: Optional[Mapping[str, Any]]) -> bool:
    """Return True iff published receipt's calibration ledger SHA matches current probe."""
    prev_sha = str((prev_doc or {}).get("career_calibration_ledger_sha256") or "").strip()
    cur_sha = str((cur_probe or {}).get("sha256") or "").strip()
    return prev_sha == cur_sha
