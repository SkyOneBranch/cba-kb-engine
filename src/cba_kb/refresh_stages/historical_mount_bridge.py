"""Read-only O(1) discovery & projection bridge for 30-season approved_history (REQ-295 ENG-295-E1).

100% Python stdlib. Opens ``history_index_1995_2025.sqlite3`` strictly via
``file:<path>?mode=ro`` URI (never writes -wal/-shm, never packs .sqlite3 into
shards/*.tar.gz), and degrades gracefully when absent or unreadable.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple
from urllib.parse import quote

__all__ = [
    "ENV_APPROVED_HISTORY_DIR", "HISTORICAL_PROJECTION_VERSION",
    "HISTORY_DB_FILENAME", "HISTORY_MANIFEST_FILENAME",
    "SHENZHEN_ORG_ID", "YIKANG_ORG_ID", "YIKANG_ORG_IDS",
    "build_historical_archive_projection", "discover_approved_history_dir",
    "normalize_historical_org_id", "normalize_match_type",
    "open_history_sqlite_ro", "probe_approved_history_mount",
]

HISTORICAL_PROJECTION_VERSION = "v2.9.5-r1"
HISTORY_DB_FILENAME = "history_index_1995_2025.sqlite3"
HISTORY_MANIFEST_FILENAME = "history_manifest.json"
ENV_APPROVED_HISTORY_DIR = "CBA_KB_APPROVED_HISTORY_DIR"
SHENZHEN_ORG_ID = "ORG-CBA-SHENZHEN"
SHENZHEN_PROVIDER_TEAM_ID = "29131"
YIKANG_PROVIDER_TEAM_ID = "100002945"
YIKANG_ORG_ID = "ORG-CBA-HIST-SHENZHEN-YIKANG"
YIKANG_ORG_IDS = frozenset({YIKANG_ORG_ID, "ORG-CBA-HIST-SHENZHEN-RUNXUN"})
_APPROVED_LINK_STATUSES = frozenset({"LINK_APPROVED_AUTO", "LINK_APPROVED_HUMAN"})


def _is_valid_history_leaf(cand: Path) -> Optional[Path]:
    """Return resolved leaf dir iff it contains regular history_manifest.json and sqlite3."""
    try:
        res = cand.resolve(strict=True)
    except OSError:
        return None
    if not res.is_dir():
        return None
    man_p, db_p = res / HISTORY_MANIFEST_FILENAME, res / HISTORY_DB_FILENAME
    if man_p.is_symlink() or not man_p.is_file() or db_p.is_symlink() or not db_p.is_file():
        return None
    try:
        if not man_p.resolve(strict=True).is_relative_to(res) or not db_p.resolve(strict=True).is_relative_to(res):
            return None
    except OSError:
        return None
    return res


def discover_approved_history_dir(
    instance_dir: Optional[Path | str] = None,
    *,
    history_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Optional[Path]:
    """Discover approved_history/current in precedence: explicit -> env -> sibling."""
    if history_snapshot_dir is not None and str(history_snapshot_dir).strip():
        explicit = Path(history_snapshot_dir)
        for cand in (explicit, explicit / "current", explicit / "approved_history" / "current"):
            if (hit := _is_valid_history_leaf(cand)) is not None:
                return hit
        return None

    if env_val := os.environ.get(ENV_APPROVED_HISTORY_DIR, "").strip():
        env_p = Path(env_val)
        for cand in (env_p, env_p / "current", env_p / "approved_history" / "current"):
            if (hit := _is_valid_history_leaf(cand)) is not None:
                return hit

    bases: List[Path] = []
    for raw in (instance_dir, shard_dir):
        if raw is None or not str(raw).strip():
            continue
        p = Path(raw)
        candidates = [p]
        try:
            candidates.append(p.resolve(strict=True))
        except OSError:
            pass
        for root in candidates:
            cur = root
            for _ in range(5):
                if cur not in bases:
                    bases.append(cur)
                cur = cur.parent

    for b in bases:
        for cand in (b / "approved_history" / "current", b / "runtime" / "approved_history" / "current", b / "current", b):
            if (hit := _is_valid_history_leaf(cand)) is not None:
                return hit
    return None


def _validate_sqlite_single_file_header(resolved: Path) -> None:
    if Path(f"{resolved}-wal").exists() or Path(f"{resolved}-shm").exists():
        raise sqlite3.DatabaseError("WAL sidecars forbidden for immutable read-only mount")
    with resolved.open("rb") as fh:
        hdr = fh.read(20)
    if len(hdr) < 20 or hdr[:16] != b"SQLite format 3\x00" or hdr[18] == 2 or hdr[19] == 2:
        raise sqlite3.DatabaseError("WAL-mode or non-standard SQLite header blocked")


def open_history_sqlite_ro(db_path: Path) -> sqlite3.Connection:
    """Open history_index_1995_2025.sqlite3 strictly read-only via immutable URI."""
    resolved = db_path.resolve(strict=True)
    _validate_sqlite_single_file_header(resolved)
    uri = f"file:{quote(resolved.as_posix(), safe='/:')}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def normalize_historical_org_id(raw_org_id: Any, provider_team_id: Any = None, team_name: Any = None) -> str:
    """Enforce 29131 Dongguan+Shenzhen lineage & 100002945 Yikang isolation."""
    pid, oid, tname = str(provider_team_id or "").strip(), str(raw_org_id or "").strip().upper(), str(team_name or "").strip()
    if pid == YIKANG_PROVIDER_TEAM_ID or oid in YIKANG_ORG_IDS or "润讯" in tname or "易康" in tname:
        return YIKANG_ORG_ID
    if pid == SHENZHEN_PROVIDER_TEAM_ID or oid == SHENZHEN_ORG_ID:
        return SHENZHEN_ORG_ID
    return oid


def normalize_match_type(raw_mt: Any, match_type_id: Any = None) -> str:
    """Normalize historical/hot match type tokens to REGULAR or PLAYOFF."""
    s = str(raw_mt or "").strip().upper()
    return "PLAYOFF" if (s in ("PLAYOFF", "PLAYOFFS", "季后赛") or str(match_type_id or "").strip() == "2") else "REGULAR"


def probe_approved_history_mount(
    instance_dir: Optional[Path | str] = None,
    *,
    history_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Fast <5ms validation probe for approved_history/current mount & manifest sha256."""
    empty: Dict[str, Any] = {
        "historical_archive_mounted": False, "mount_status": "NOT_FOUND",
        "history_dir": None, "db_path": None, "history_manifest_sha256": None,
        "cutoff_season": None, "quality_counts": {}, "metric_coverage_bounds": {},
    }
    leaf = discover_approved_history_dir(instance_dir, history_snapshot_dir=history_snapshot_dir, shard_dir=shard_dir)
    if leaf is None:
        return empty
    man_p, db_p = leaf / HISTORY_MANIFEST_FILENAME, leaf / HISTORY_DB_FILENAME
    try:
        man_bytes = man_p.read_bytes()
        man_sha = hashlib.sha256(man_bytes).hexdigest()
        man_doc = json.loads(man_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {**empty, "mount_status": "CORRUPT"}
    if not isinstance(man_doc, Mapping):
        return {**empty, "mount_status": "CORRUPT"}
    raw_sha = next((man_doc[k] for k in ("sqlite_sha256", "db_sha256", "history_db_sha256") if k in man_doc and man_doc[k] is not None), "")
    raw_cutoff = man_doc.get("cutoff_season")
    raw_qc = man_doc.get("quality_counts")
    raw_cb = man_doc.get("metric_coverage_bounds")
    if (
        not isinstance(raw_sha, str)
        or (raw_cutoff is not None and not isinstance(raw_cutoff, str))
        or (raw_qc is not None and not isinstance(raw_qc, Mapping))
        or (raw_cb is not None and not isinstance(raw_cb, Mapping))
    ):
        return {**empty, "mount_status": "CORRUPT"}
    expected_db_sha = raw_sha.strip().lower()
    if expected_db_sha:
        try:
            if hashlib.sha256(db_p.read_bytes()).hexdigest().lower() != expected_db_sha:
                return {**empty, "mount_status": "CORRUPT"}
        except OSError:
            return {**empty, "mount_status": "CORRUPT"}
    try:
        conn = open_history_sqlite_ro(db_p)
        try:
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "historical_matches" not in tables:
                return {**empty, "mount_status": "CORRUPT"}
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return {**empty, "mount_status": "CORRUPT"}
    return {
        "historical_archive_mounted": True, "mount_status": "MOUNTED",
        "history_dir": str(leaf), "db_path": str(db_p), "history_manifest_sha256": man_sha,
        "cutoff_season": (raw_cutoff or "2024-2025").strip() or "2024-2025",
        "quality_counts": dict(raw_qc or {}),
        "metric_coverage_bounds": dict(raw_cb or {}),
    }


def _table_cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _pick(row: sqlite3.Row, cols: set[str], *names: str, default: Any = None) -> Any:
    for n in names:
        if n in cols and row[n] is not None:
            return row[n]
    return default


def _safe_int_val(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return 0


def _empty_org_cold() -> Dict[str, Any]:
    return {
        "approved_players": [],
        "unmerged_summary": {"count": 0, "max_totals": {"points": 0, "rebounds": 0, "assists": 0, "three_point_made": 0}},
    }


def _row_is_public_safe(row: sqlite3.Row, cols: set[str]) -> bool:
    vis = _pick(row, cols, "visibility", default=None)
    if vis is not None and str(vis).strip().lower() not in ("", "public_safe", "public"):
        return False
    pub_ok = _pick(row, cols, "public_export_allowed", default=None)
    if pub_ok is not None and (pub_ok is False or str(pub_ok).strip().lower() in ("0", "false", "no")):
        return False
    return True


def build_historical_archive_projection(
    instance_dir: Optional[Path | str] = None,
    *,
    history_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
    precomputed_probe: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Read approved_history SQLite (?mode=ro) once and build compact public projection."""
    probe = dict(precomputed_probe) if precomputed_probe is not None else probe_approved_history_mount(instance_dir, history_snapshot_dir=history_snapshot_dir, shard_dir=shard_dir)
    if not probe.get("historical_archive_mounted") or not probe.get("db_path"):
        return {
            "projection_version": HISTORICAL_PROJECTION_VERSION,
            "mounted": False, "mount_status": probe.get("mount_status", "NOT_FOUND"), "history_manifest_sha256": None,
            "cutoff_season": None, "quality_counts": {}, "metric_coverage_bounds": {},
            "total_cold_matches": 0, "h2h_pairs": {}, "franchise_cold_totals": {},
        }

    h2h_pairs: Dict[str, Dict[str, Any]] = {}
    franchise_cold_totals: Dict[str, Dict[str, Any]] = {}
    total_cold_matches = 0
    observed_q_counts: Dict[str, int] = {}

    conn = open_history_sqlite_ro(Path(probe["db_path"]))
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        m_cols = _table_cols(conn, "historical_matches")
        for row in conn.execute("SELECT * FROM historical_matches").fetchall():
            if not _row_is_public_safe(row, m_cols):
                continue
            gid = str(_pick(row, m_cols, "game_id", "schedule_id", default="") or "").strip()
            if not gid:
                continue
            season = str(_pick(row, m_cols, "season", default="") or "").strip()
            date_s = str(_pick(row, m_cols, "date", "game_date", default="") or "").strip()[:10]
            ts_s = str(_pick(row, m_cols, "tipoff_at", "scheduled_at", "schedule_time", "start_time", "game_time", default="") or "").strip()
            h_name = str(_pick(row, m_cols, "home_team_name", "home_team", default="") or "").strip()
            a_name = str(_pick(row, m_cols, "away_team_name", "away_team", default="") or "").strip()
            h_oid = normalize_historical_org_id(_pick(row, m_cols, "home_org_id", "home_canonical_org_id"), _pick(row, m_cols, "home_team_id", "home_provider_team_id"), h_name)
            a_oid = normalize_historical_org_id(_pick(row, m_cols, "away_org_id", "away_canonical_org_id"), _pick(row, m_cols, "away_team_id", "away_provider_team_id"), a_name)
            if not h_oid or not a_oid or h_oid == a_oid:
                continue
            mt = normalize_match_type(_pick(row, m_cols, "match_type"), _pick(row, m_cols, "match_type_id"))
            hs, as_ = _safe_int_val(_pick(row, m_cols, "home_score", default=0)), _safe_int_val(_pick(row, m_cols, "away_score", default=0))
            bq = str(_pick(row, m_cols, "boxscore_quality", default="CONSERVED") or "CONSERVED").strip().upper()
            excl = 1 if (_safe_int_val(_pick(row, m_cols, "exclude_from_score_extremes", default=0)) != 0 or bq == "NO_BOXSCORE_OR_FORFEIT") else 0
            observed_q_counts[bq] = observed_q_counts.get(bq, 0) + 1
            total_cold_matches += 1
            org_left, org_right = (h_oid, a_oid) if h_oid < a_oid else (a_oid, h_oid)
            pair_entry = h2h_pairs.setdefault(f"{org_left}|{org_right}", {"orgs": [org_left, org_right], "games": []})
            h_idx = 0 if h_oid == org_left else 1
            mt_code = "P" if mt == "PLAYOFF" else "R"
            bq_code = "F" if bq == "NO_BOXSCORE_OR_FORFEIT" else ("D" if bq == "HISTORICAL_BOX_DIFF" else "C")
            pair_entry["games"].append([gid, date_s, season, mt_code, h_idx, hs, as_, excl, bq_code, h_name, a_name, ts_s])

        for pe in h2h_pairs.values():
            pe["games"].sort(key=lambda g: (g[1], g[11] if len(g) > 11 else "", g[0]))

        links_by_pid: Dict[str, Dict[str, str]] = {}
        poisoned_pids: Set[str] = set()
        if "curated_person_links" in tables:
            l_cols = _table_cols(conn, "curated_person_links")
            for row in conn.execute("SELECT * FROM curated_person_links").fetchall():
                pid = str(_pick(row, l_cols, "provider_player_id", default="") or "").strip()
                if not pid:
                    continue
                is_rev = _safe_int_val(_pick(row, l_cols, "is_revoked", "revoked", default=0)) != 0
                lstatus = "UNMERGED_ISOLATED" if is_rev else str(_pick(row, l_cols, "link_status", "status", default="UNMERGED_ISOLATED") or "UNMERGED_ISOLATED").strip().upper()
                puid = str(_pick(row, l_cols, "person_uid", "candidate_person_uid", "target_person_uid", default="") or "").strip()
                hname = str(_pick(row, l_cols, "historical_name", "player_name", default="") or "").strip()
                if is_rev or lstatus not in _APPROVED_LINK_STATUSES or not puid or puid.startswith("PERS-HIST-RAW-"):
                    poisoned_pids.add(pid)
                elif pid in links_by_pid and links_by_pid[pid]["person_uid"] != puid:
                    poisoned_pids.add(pid)
                else:
                    links_by_pid[pid] = {"person_uid": puid, "link_status": lstatus, "historical_name": hname}
            for pid in poisoned_pids:
                links_by_pid[pid] = {"person_uid": "", "link_status": "UNMERGED_ISOLATED", "historical_name": ""}

        if "historical_player_season_stats" in tables:
            s_cols = _table_cols(conn, "historical_player_season_stats")
            approved_acc: Dict[Tuple[str, str], Dict[str, Any]] = {}
            unmerged_acc: Dict[Tuple[str, str], Dict[str, int]] = {}
            for row in conn.execute("SELECT * FROM historical_player_season_stats").fetchall():
                if not _row_is_public_safe(row, s_cols):
                    continue
                pid = str(_pick(row, s_cols, "provider_player_id", default="") or "").strip()
                if not pid:
                    continue
                t_name = str(_pick(row, s_cols, "team_name", default="") or "").strip()
                oid = normalize_historical_org_id(_pick(row, s_cols, "organization_id", "canonical_org_id"), _pick(row, s_cols, "team_id", "provider_team_id"), t_name)
                if not oid or oid == YIKANG_ORG_ID:
                    continue
                season = str(_pick(row, s_cols, "season", default="") or "").strip()
                pname = str(_pick(row, s_cols, "player_name", default="") or "").strip()
                pts = _safe_int_val(_pick(row, s_cols, "points_total", "points", default=0))
                reb = _safe_int_val(_pick(row, s_cols, "rebounds_total", "rebounds", default=0))
                ast = _safe_int_val(_pick(row, s_cols, "assists_total", "assists", default=0))
                tpm = _safe_int_val(_pick(row, s_cols, "tpm_total", "three_point_made_total", "three_point_made", default=0))
                lk = links_by_pid.get(pid)
                lstatus, puid = (lk["link_status"], lk["person_uid"]) if lk else ("UNMERGED_ISOLATED", "")
                if lstatus in _APPROVED_LINK_STATUSES and puid and not puid.startswith("PERS-HIST-RAW-"):
                    ent = approved_acc.setdefault((oid, puid), {
                        "person_uid": puid, "provider_player_id": pid,
                        "player_name": pname or (lk["historical_name"] if lk else puid),
                        "link_status": lstatus, "seasons": [],
                        "points": 0, "rebounds": 0, "assists": 0, "three_point_made": 0,
                    })
                    if season and season not in ent["seasons"]:
                        ent["seasons"].append(season)
                    ent["points"] += pts
                    ent["rebounds"] += reb
                    ent["assists"] += ast
                    ent["three_point_made"] += tpm
                else:
                    uent = unmerged_acc.setdefault((oid, pid), {"points": 0, "rebounds": 0, "assists": 0, "three_point_made": 0})
                    uent["points"] += pts
                    uent["rebounds"] += reb
                    uent["assists"] += ast
                    uent["three_point_made"] += tpm

            for (oid, _), ent in approved_acc.items():
                ent["seasons"].sort()
                franchise_cold_totals.setdefault(oid, _empty_org_cold())["approved_players"].append(ent)
            for (oid, _), uent in unmerged_acc.items():
                us = franchise_cold_totals.setdefault(oid, _empty_org_cold())["unmerged_summary"]
                us["count"] += 1
                for mk in ("points", "rebounds", "assists", "three_point_made"):
                    us["max_totals"][mk] = max(us["max_totals"][mk], uent[mk])
            for org_blk in franchise_cold_totals.values():
                org_blk["approved_players"].sort(key=lambda r: (-int(r["points"]), str(r["person_uid"])))
    finally:
        conn.close()

    return {
        "projection_version": HISTORICAL_PROJECTION_VERSION,
        "mounted": True, "mount_status": "MOUNTED",
        "history_manifest_sha256": probe["history_manifest_sha256"],
        "cutoff_season": probe["cutoff_season"],
        "quality_counts": dict(probe["quality_counts"]) if probe["quality_counts"] else observed_q_counts,
        "metric_coverage_bounds": dict(probe["metric_coverage_bounds"]),
        "total_cold_matches": total_cold_matches,
        "h2h_pairs": h2h_pairs,
        "franchise_cold_totals": franchise_cold_totals,
    }
