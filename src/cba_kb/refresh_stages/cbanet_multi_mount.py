"""Read-only O(1) discovery & projection bridge for Round 4 approved_cbanet_non_cba (REQ-296 ENG-296-E1).

100% Python stdlib. Opens ``cbanet_non_cba_index.sqlite3`` strictly via
``file:<path>?mode=ro&immutable=1`` URI (blocking symlinks, -wal/-shm sidecars,
and WAL-mode SQLite headers; never packing .sqlite3 into shards/*.tar.gz),
degrades gracefully when absent/corrupt, and loads optional ``data/fan_pulse.jsonl``
under forced ``COMMUNITY_SENTIMENT`` / Grade ``D`` epistemic isolation.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import quote

__all__ = [
    "CANONICAL_CBANET_SUBSYSTEMS", "CBANET_DB_FILENAME", "CBANET_MANIFEST_FILENAME",
    "CBANET_PROJECTION_VERSION", "ENV_APPROVED_CBANET_DIR",
    "FAN_PULSE_EPISTEMIC_STATUS", "FAN_PULSE_EVIDENCE_GRADE", "FAN_PULSE_FILENAMES",
    "RIGHTS_PUBLIC_FACTUAL_STATS", "build_cbanet_multi_projection",
    "build_cbanet_mv_state", "build_fan_pulse_index", "discover_approved_cbanet_dir",
    "extract_cbanet_summary_fields", "load_fan_pulse_rows",
    "normalize_cbanet_subsystem", "normalize_fan_pulse_row",
    "open_cbanet_sqlite_ro", "pick_col", "probe_approved_cbanet_mount", "table_cols",
]

CBANET_PROJECTION_VERSION = "v2.9.6-r1"
CBANET_DB_FILENAME = "cbanet_non_cba_index.sqlite3"
CBANET_MANIFEST_FILENAME = "cbanet_manifest.json"
ENV_APPROVED_CBANET_DIR = "CBA_KB_APPROVED_CBANET_DIR"
CANONICAL_CBANET_SUBSYSTEMS: Tuple[str, ...] = ("SDZQ", "WCBA", "NBL", "YOUTH_U_SERIES", "3X3")
FAN_PULSE_FILENAMES: Tuple[str, ...] = ("data/fan_pulse.jsonl", "fan_pulse.jsonl")
FAN_PULSE_EPISTEMIC_STATUS = "COMMUNITY_SENTIMENT"
FAN_PULSE_EVIDENCE_GRADE = "D"
RIGHTS_PUBLIC_FACTUAL_STATS = "PUBLIC_FACTUAL_STATS"

_SUBSYSTEM_ALIAS_MAP: Dict[str, str] = {
    "SDZQ": "SDZQ", "THREE_BIG_BALL": "SDZQ", "SAN_DA_QIU": "SDZQ", "SANDAQIU": "SDZQ",
    "三大球": "SDZQ", "全国三大球运动会": "SDZQ", "WCBA": "WCBA", "NBL": "NBL",
    "YOUTH_U_SERIES": "YOUTH_U_SERIES", "YOUTH": "YOUTH_U_SERIES", "U_SERIES": "YOUTH_U_SERIES",
    "YOUTH_U": "YOUTH_U_SERIES", "青少年": "YOUTH_U_SERIES", "U系列": "YOUTH_U_SERIES",
    "3X3": "3X3", "THREE_ON_THREE": "3X3", "3V3": "3X3", "超三": "3X3", "超三联赛": "3X3",
    "三人": "3X3", "三人篮球": "3X3", "CBA": "CBA", "ALL": "ALL", "*": "ALL",
}
_RESTRICTED_VISIBILITIES = frozenset({
    "internal_full", "internal_only", "restricted_internal",
    "do_not_export", "club_media", "private", "confidential",
})
_FAN_PULSE_ALLOWED_KEYS = (
    "schema", "pulse_id", "record_id", "game_id", "person_uid",
    "subject_name", "player_name", "organization_id", "club", "season",
    "phase", "card_tag_zh", "summary_zh", "sentiment", "attitude",
    "fan_rating", "score", "channel", "observed_at", "published_at", "locker_room_safe",
)


def _empty_subsystem_counts() -> Dict[str, int]:
    return {k: 0 for k in CANONICAL_CBANET_SUBSYSTEMS}


def normalize_cbanet_subsystem(raw: Any) -> Optional[str]:
    """Normalize Round 4 subsystem aliases to canonical tokens (SDZQ/WCBA/NBL/YOUTH_U_SERIES/3X3/CBA/ALL)."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    norm = s.upper().replace("-", "_").replace(" ", "_")
    if norm in _SUBSYSTEM_ALIAS_MAP:
        return _SUBSYSTEM_ALIAS_MAP[norm]
    if s in _SUBSYSTEM_ALIAS_MAP:
        return _SUBSYSTEM_ALIAS_MAP[s]
    if "三大球" in s:
        return "SDZQ"
    if "青少年" in s or "U系列" in norm:
        return "YOUTH_U_SERIES"
    if "超三" in s or "三人" in s:
        return "3X3"
    return None


def _normalize_subsystem_counts_map(raw_map: Any) -> Dict[str, int]:
    out = _empty_subsystem_counts()
    if isinstance(raw_map, Mapping):
        for k, v in raw_map.items():
            if (canon := normalize_cbanet_subsystem(k)) in out:
                try:
                    out[canon] += int(v)
                except (TypeError, ValueError):
                    pass
    return out


def _is_valid_cbanet_leaf(cand: Path) -> Optional[Path]:
    try:
        res = cand.resolve(strict=True)
    except OSError:
        return None
    if not res.is_dir():
        return None
    man_p, db_p = res / CBANET_MANIFEST_FILENAME, res / CBANET_DB_FILENAME
    if man_p.is_symlink() or not man_p.is_file() or db_p.is_symlink() or not db_p.is_file():
        return None
    try:
        if not man_p.resolve(strict=True).is_relative_to(res) or not db_p.resolve(strict=True).is_relative_to(res):
            return None
    except OSError:
        return None
    return res


def discover_approved_cbanet_dir(
    instance_dir: Optional[Path | str] = None,
    *,
    cbanet_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Optional[Path]:
    """Discover approved_cbanet_non_cba/current in precedence: explicit -> env -> sibling."""
    if cbanet_snapshot_dir is not None and str(cbanet_snapshot_dir).strip():
        exp = Path(cbanet_snapshot_dir)
        for cand in (exp, exp / "current", exp / "approved_cbanet_non_cba" / "current", exp / "runtime" / "approved_cbanet_non_cba" / "current"):
            if (hit := _is_valid_cbanet_leaf(cand)) is not None:
                return hit
        return None
    if env_val := os.environ.get(ENV_APPROVED_CBANET_DIR, "").strip():
        ep = Path(env_val)
        for cand in (ep, ep / "current", ep / "approved_cbanet_non_cba" / "current", ep / "runtime" / "approved_cbanet_non_cba" / "current"):
            if (hit := _is_valid_cbanet_leaf(cand)) is not None:
                return hit
    bases: List[Path] = []
    for raw in (instance_dir, shard_dir):
        if raw is None or not str(raw).strip():
            continue
        p = Path(raw)
        roots = [p]
        try:
            roots.append(p.resolve(strict=True))
        except OSError:
            pass
        for root in roots:
            cur = root
            for _ in range(5):
                if cur not in bases:
                    bases.append(cur)
                cur = cur.parent
    for b in bases:
        for cand in (b / "approved_cbanet_non_cba" / "current", b / "runtime" / "approved_cbanet_non_cba" / "current", b / "current", b):
            if (hit := _is_valid_cbanet_leaf(cand)) is not None:
                return hit
    return None


def _validate_sqlite_single_file_header(resolved: Path) -> None:
    if Path(f"{resolved}-wal").exists() or Path(f"{resolved}-shm").exists():
        raise sqlite3.DatabaseError("WAL sidecars forbidden for immutable read-only mount")
    with resolved.open("rb") as fh:
        hdr = fh.read(20)
    if len(hdr) < 20 or hdr[:16] != b"SQLite format 3\x00" or hdr[18] == 2 or hdr[19] == 2:
        raise sqlite3.DatabaseError("WAL-mode or non-standard SQLite header blocked")


def open_cbanet_sqlite_ro(db_path: Path | str) -> sqlite3.Connection:
    """Open cbanet_non_cba_index.sqlite3 strictly read-only via immutable URI."""
    raw_p = Path(db_path)
    if raw_p.is_symlink():
        raise sqlite3.DatabaseError("Symlink SQLite target forbidden for immutable read-only mount")
    resolved = raw_p.resolve(strict=True)
    _validate_sqlite_single_file_header(resolved)
    conn = sqlite3.connect(f"file:{quote(resolved.as_posix(), safe='/:')}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def table_cols(conn: sqlite3.Connection, table: str) -> Set[str]:
    """Return column name set for a SQLite table."""
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def pick_col(row: sqlite3.Row, cols: Set[str], *names: str, default: Any = None) -> Any:
    """Return the first present non-None column value from alias names."""
    for name in names:
        if name in cols and row[name] is not None:
            return row[name]
    return default


def _file_sha256(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def probe_approved_cbanet_mount(
    instance_dir: Optional[Path | str] = None,
    *,
    cbanet_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Fast validation probe for approved_cbanet_non_cba/current mount & manifest sha256."""
    empty: Dict[str, Any] = {
        "cbanet_archive_mounted": False, "mount_status": "NOT_FOUND",
        "cbanet_dir": None, "cbanet_db_path": None, "cbanet_manifest_sha256": None,
        "cbanet_subsystem_match_counts": _empty_subsystem_counts(),
        "quality_counts": {}, "total_matches": 0, "cbanet_cross_person_trajectory_count": 0,
    }
    leaf = discover_approved_cbanet_dir(instance_dir, cbanet_snapshot_dir=cbanet_snapshot_dir, shard_dir=shard_dir)
    if leaf is None:
        return empty
    man_p, db_p = leaf / CBANET_MANIFEST_FILENAME, leaf / CBANET_DB_FILENAME
    try:
        man_bytes = man_p.read_bytes()
        man_sha = hashlib.sha256(man_bytes).hexdigest()
        man_doc = json.loads(man_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {**empty, "mount_status": "CORRUPT"}
    if not isinstance(man_doc, Mapping):
        return {**empty, "mount_status": "CORRUPT"}
    raw_sha = next((man_doc[k] for k in ("sqlite_sha256", "db_sha256", "cbanet_db_sha256") if k in man_doc and man_doc[k] is not None), "")
    raw_qc = man_doc.get("quality_counts")
    raw_sc = man_doc.get("subsystem_match_counts") if "subsystem_match_counts" in man_doc else man_doc.get("subsystem_counts")
    if not isinstance(raw_sha, str) or (raw_qc is not None and not isinstance(raw_qc, Mapping)) or (raw_sc is not None and not isinstance(raw_sc, Mapping)):
        return {**empty, "mount_status": "CORRUPT"}
    if expected_db_sha := raw_sha.strip().lower():
        try:
            if _file_sha256(db_p).lower() != expected_db_sha:
                return {**empty, "mount_status": "CORRUPT"}
        except OSError:
            return {**empty, "mount_status": "CORRUPT"}
    sub_counts = _normalize_subsystem_counts_map(raw_sc) if isinstance(raw_sc, Mapping) else _empty_subsystem_counts()
    has_manifest_counts = isinstance(raw_sc, Mapping) and len(raw_sc) > 0
    raw_traj = man_doc.get("cross_person_trajectory_count", man_doc.get("cbanet_cross_person_trajectory_count"))
    traj_cnt: Optional[int] = int(raw_traj) if isinstance(raw_traj, int) and not isinstance(raw_traj, bool) else None
    try:
        conn = open_cbanet_sqlite_ro(db_p)
        try:
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "cbanet_matches" not in tables:
                return {**empty, "mount_status": "CORRUPT"}
            if not has_manifest_counts:
                for row in conn.execute("SELECT subsystem, COUNT(*) FROM cbanet_matches GROUP BY subsystem").fetchall():
                    if (canon := normalize_cbanet_subsystem(row[0])) in sub_counts:
                        sub_counts[canon] += int(row[1] or 0)
            if traj_cnt is None:
                traj_cnt = int(conn.execute("SELECT COUNT(*) FROM cbanet_cross_person_trajectories").fetchone()[0] or 0) if "cbanet_cross_person_trajectories" in tables else 0
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return {**empty, "mount_status": "CORRUPT"}
    raw_total = man_doc.get("total_matches")
    total_matches = int(raw_total) if isinstance(raw_total, int) and not isinstance(raw_total, bool) else sum(sub_counts.values())
    return {
        "cbanet_archive_mounted": True, "mount_status": "MOUNTED",
        "cbanet_dir": str(leaf), "cbanet_db_path": str(db_p), "cbanet_manifest_sha256": man_sha,
        "cbanet_subsystem_match_counts": sub_counts, "quality_counts": dict(raw_qc or {}),
        "total_matches": total_matches, "cbanet_cross_person_trajectory_count": int(traj_cnt or 0),
    }


def build_cbanet_multi_projection(
    instance_dir: Optional[Path | str] = None,
    *,
    cbanet_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
    precomputed_probe: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build compact public-safe cbanet_archive projection dict for materialized_analytics_v1.json."""
    probe = dict(precomputed_probe) if precomputed_probe is not None else probe_approved_cbanet_mount(
        instance_dir, cbanet_snapshot_dir=cbanet_snapshot_dir, shard_dir=shard_dir,
    )
    if not probe.get("cbanet_archive_mounted") or not probe.get("cbanet_db_path"):
        return {
            "projection_version": CBANET_PROJECTION_VERSION,
            "mounted": False, "cbanet_archive_mounted": False,
            "mount_status": str(probe.get("mount_status") or "NOT_FOUND"),
            "cbanet_dir": None, "cbanet_db_path": None, "cbanet_manifest_sha256": None,
            "cbanet_subsystem_match_counts": _empty_subsystem_counts(),
            "quality_counts": {}, "total_matches": 0, "cbanet_cross_person_trajectory_count": 0,
            "tables": [], "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "all_age_parity": True,
        }
    tables_list: List[str] = []
    obs_qc: Dict[str, int] = {}
    conn = open_cbanet_sqlite_ro(Path(str(probe["cbanet_db_path"])))
    try:
        tables_list = sorted(str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
        if not probe.get("quality_counts") and "cbanet_matches" in tables_list and "boxscore_quality" in table_cols(conn, "cbanet_matches"):
            for row in conn.execute("SELECT COALESCE(boxscore_quality, 'CONSERVED'), COUNT(*) FROM cbanet_matches GROUP BY 1").fetchall():
                obs_qc[str(row[0]).strip().upper() or "CONSERVED"] = int(row[1] or 0)
    finally:
        conn.close()
    sub_counts = _normalize_subsystem_counts_map(probe.get("cbanet_subsystem_match_counts"))
    return {
        "projection_version": CBANET_PROJECTION_VERSION,
        "mounted": True, "cbanet_archive_mounted": True, "mount_status": "MOUNTED",
        "cbanet_dir": probe["cbanet_dir"], "cbanet_db_path": probe["cbanet_db_path"],
        "cbanet_manifest_sha256": probe["cbanet_manifest_sha256"],
        "cbanet_subsystem_match_counts": sub_counts,
        "quality_counts": dict(probe.get("quality_counts") or obs_qc),
        "total_matches": int(probe.get("total_matches") or sum(sub_counts.values())),
        "cbanet_cross_person_trajectory_count": int(probe.get("cbanet_cross_person_trajectory_count") or 0),
        "tables": tables_list, "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "all_age_parity": True,
    }


def normalize_fan_pulse_row(raw: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalize one fan_pulse record, strictly forcing COMMUNITY_SENTIMENT / Grade D / public_safe."""
    if not isinstance(raw, Mapping):
        return None
    vis = str(raw.get("visibility") or "").strip().lower()
    if vis in _RESTRICTED_VISIBILITIES or raw.get("public_export_allowed") is False:
        return None
    if str(raw.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-"):
        return None
    out: Dict[str, Any] = {k: raw[k] for k in _FAN_PULSE_ALLOWED_KEYS if k in raw and raw[k] is not None}
    out.setdefault("schema", "cba-kb.fan-pulse.v1")
    if not out.get("subject_name") and out.get("player_name"):
        out["subject_name"] = out["player_name"]
    out["epistemic_status"] = FAN_PULSE_EPISTEMIC_STATUS
    out["evidence_grade"] = FAN_PULSE_EVIDENCE_GRADE
    out["visibility"] = "public_safe"
    return out


def load_fan_pulse_rows(root_dir: Optional[Path | str]) -> List[Dict[str, Any]]:
    """Load optional data/fan_pulse.jsonl or fan_pulse.jsonl under forced epistemic isolation."""
    if root_dir is None or not str(root_dir).strip():
        return []
    try:
        root_res = Path(root_dir).resolve(strict=True)
    except OSError:
        return []
    if not root_res.is_dir():
        return []
    rows: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for rel in FAN_PULSE_FILENAMES:
        fp = root_res / rel
        if fp.is_symlink() or not fp.is_file():
            continue
        try:
            if not fp.resolve(strict=True).is_relative_to(root_res):
                continue
            text = fp.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            if not (s := line.strip()):
                continue
            try:
                parsed = json.loads(s)
            except ValueError:
                continue
            if (norm := normalize_fan_pulse_row(parsed) if isinstance(parsed, Mapping) else None) is None:
                continue
            dk = str(norm.get("pulse_id") or norm.get("record_id") or json.dumps(norm, sort_keys=True, ensure_ascii=False))
            if dk not in seen:
                seen.add(dk)
                rows.append(norm)
    return rows


def build_fan_pulse_index(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Build compact deterministic fan_pulse index for materialized_analytics_v1.json."""
    norm_rows, by_game, by_person, by_subject = [], {}, {}, {}
    for r in rows:
        if (item := normalize_fan_pulse_row(r)) is None:
            continue
        norm_rows.append(item)
        if gid := str(item.get("game_id") or "").strip():
            by_game.setdefault(gid, []).append(item)
        if puid := str(item.get("person_uid") or "").strip():
            by_person.setdefault(puid, []).append(item)
        if sname := str(item.get("subject_name") or item.get("player_name") or "").strip():
            by_subject.setdefault(sname, []).append(item)
    return {"count": len(norm_rows), "rows": norm_rows, "by_game_id": by_game, "by_person_uid": by_person, "by_subject_name": by_subject}


def extract_cbanet_summary_fields(doc: Optional[Mapping[str, Any]], probe: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Extract canonical Round 4 + fan_pulse summary fields for receipts & checkpoints."""
    ca = doc.get("cbanet_archive") if isinstance(doc, Mapping) and isinstance(doc.get("cbanet_archive"), Mapping) else {}
    fp = doc.get("fan_pulse_index") if isinstance(doc, Mapping) and isinstance(doc.get("fan_pulse_index"), Mapping) else {}
    src = ca if ca else (probe if isinstance(probe, Mapping) else {})
    mounted = bool(src.get("mounted") if "mounted" in src else src.get("cbanet_archive_mounted", False))
    return {
        "cbanet_archive_mounted": mounted,
        "cbanet_manifest_sha256": src.get("cbanet_manifest_sha256") if mounted else None,
        "cbanet_subsystem_match_counts": _normalize_subsystem_counts_map(src.get("cbanet_subsystem_match_counts")),
        "cbanet_cross_person_trajectory_count": int(src.get("cbanet_cross_person_trajectory_count") or 0) if mounted else 0,
        "fan_pulse_count": int(fp.get("count") or 0),
    }


def build_cbanet_mv_state(
    staging_dir: Path, instance_dir: Path | str, cbanet_snapshot_dir: Optional[Path | str],
    cbanet_probe: Mapping[str, Any], prev_mat_doc: Optional[Mapping[str, Any]],
    engine_version: str, sanitize_fn: Callable[[Any, str], Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build or reuse cbanet_archive projection and fan_pulse_index for materialized_views."""
    cbanet_proj_san: Optional[Dict[str, Any]] = None
    if isinstance(prev_mat_doc, Mapping) and isinstance((prev_ca := prev_mat_doc.get("cbanet_archive")), Mapping):
        if (
            prev_mat_doc.get("engine_version") == engine_version
            and prev_ca.get("projection_version") == CBANET_PROJECTION_VERSION
            and bool(prev_ca.get("mounted")) == bool(cbanet_probe.get("cbanet_archive_mounted"))
            and prev_ca.get("cbanet_manifest_sha256") == cbanet_probe.get("cbanet_manifest_sha256")
            and prev_ca.get("mount_status") == cbanet_probe.get("mount_status")
            and prev_ca.get("cbanet_db_path") == cbanet_probe.get("cbanet_db_path")
        ):
            cbanet_proj_san = dict(prev_ca)
    if cbanet_proj_san is None:
        proj = build_cbanet_multi_projection(
            instance_dir=instance_dir, cbanet_snapshot_dir=cbanet_snapshot_dir, precomputed_probe=cbanet_probe,
        )
        cbanet_proj_san = sanitize_fn(proj, "public")
    fp_rows = load_fan_pulse_rows(staging_dir) or (load_fan_pulse_rows(instance_dir) if Path(instance_dir) != staging_dir else [])
    return cbanet_proj_san, sanitize_fn(build_fan_pulse_index(fp_rows), "public")
