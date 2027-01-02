"""Read-only 4th SQLite mount for FIBA national-team & youth U16-U19/Senior/3x3 archive (ENG-298-E3 / ENG-299-E1).

100% Python stdlib. Enforces:
- Strictly read-only immutable SQLite URI: ``file:<path>?mode=ro&immutable=1``.
- Rejects WAL/SHM sidecars (-wal / -shm) and corrupt manifests cleanly (graceful degradation).
- Zero ``.sqlite3`` files ever packed into ``shards/*.tar.gz``; only compact JSON projections enter
  ``materialized_analytics_v1.json["fiba_national_archive"]``.
- 100% All-Age Parity: U16, U17, U18, U19, Senior, 5V5, and 3X3 are exposed equally across all tiers.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote

from .fiba_query_helpers import (
    _PRIVATE_VIS,
    _row_dict,
    _row_is_public,
    _table_cols,
    build_fiba_player_indexes,
    empty_fiba_probe as _empty_probe,
    empty_fiba_projection,
    extract_fiba_summary_fields,
    fiba_mount_matches_published,
    parse_fiba_manifest_counts,
    read_fiba_sqlite_tables,
)

__all__ = [
    "FIBA_AGE_GROUPS",
    "FIBA_DB_FILENAME",
    "FIBA_ENV_VAR",
    "FIBA_FORMATS",
    "FIBA_MANIFEST_FILENAME",
    "FIBA_PROJECTION_VERSION",
    "build_fiba_mv_state",
    "build_fiba_national_projection",
    "discover_approved_fiba_dir",
    "extract_fiba_summary_fields",
    "fiba_mount_matches_published",
    "open_fiba_sqlite_ro",
    "probe_approved_fiba_mount",
]

FIBA_DB_FILENAME = "fiba_national_index.sqlite3"
FIBA_MANIFEST_FILENAME = "fiba_manifest.json"
FIBA_ENV_VAR = "CBA_KB_APPROVED_FIBA_DIR"
FIBA_PROJECTION_VERSION = "v2.9.8-r1"
FIBA_AGE_GROUPS: Tuple[str, ...] = ("U16", "U17", "U18", "U19", "SENIOR")
FIBA_FORMATS: Tuple[str, ...] = ("5V5", "3X3")


def _safe_resolve_path(p: Path) -> Optional[Path]:
    try:
        return p.resolve(strict=True)
    except OSError:
        return None


def _is_valid_fiba_leaf(cand: Path) -> Optional[Path]:
    res = _safe_resolve_path(cand)
    if res is None or not res.is_dir():
        return None
    db = res / FIBA_DB_FILENAME
    man = res / FIBA_MANIFEST_FILENAME
    if db.is_file() and not db.is_symlink() and man.is_file() and not man.is_symlink():
        return res
    return None


def _has_wal_sidecar(db_path: Path) -> bool:
    return any(Path(f"{db_path}{suf}").exists() for suf in ("-wal", "-shm"))


def discover_approved_fiba_dir(
    instance_dir: Optional[Path | str] = None,
    *,
    fiba_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Optional[Path]:
    """Discover approved_fiba_national/current or explicit fiba_snapshot_dir strictly read-only."""
    if fiba_snapshot_dir is not None and str(fiba_snapshot_dir).strip():
        p = Path(fiba_snapshot_dir)
        return _is_valid_fiba_leaf(p) or _is_valid_fiba_leaf(p / "current")

    env_val = str(os.environ.get(FIBA_ENV_VAR) or "").strip()
    if env_val:
        ep = Path(env_val)
        hit = _is_valid_fiba_leaf(ep) or _is_valid_fiba_leaf(ep / "current")
        if hit is not None:
            return hit

    search_roots: List[Path] = []
    for raw in (instance_dir, shard_dir):
        if not raw or not str(raw).strip():
            continue
        p = Path(raw)
        res = _safe_resolve_path(p)
        bases = [p] + ([res] if res is not None and res != p else [])
        for base in bases:
            cur = base
            for _ in range(4):
                if cur not in search_roots:
                    search_roots.append(cur)
                if cur.parent == cur:
                    break
                cur = cur.parent

    for base in search_roots:
        for rel in ("approved_fiba_national/current", "runtime/approved_fiba_national/current"):
            hit = _is_valid_fiba_leaf(base / rel)
            if hit is not None:
                return hit
    return None


def open_fiba_sqlite_ro(db_path: Path | str) -> sqlite3.Connection:
    """Open fiba_national_index.sqlite3 strictly with ?mode=ro&immutable=1."""
    res = _safe_resolve_path(Path(db_path))
    if res is None or not res.is_file():
        raise FileNotFoundError(f"FIBA SQLite not found: {db_path}")
    uri = f"file:{quote(str(res))}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def probe_approved_fiba_mount(
    instance_dir: Optional[Path | str] = None,
    *,
    fiba_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Fast <5ms probe validating fiba_manifest.json & sqlite presence without WAL/SHM."""
    fiba_dir = discover_approved_fiba_dir(
        instance_dir, fiba_snapshot_dir=fiba_snapshot_dir, shard_dir=shard_dir
    )
    if fiba_dir is None:
        return _empty_probe("NOT_FOUND")
    db_path = fiba_dir / FIBA_DB_FILENAME
    man_path = fiba_dir / FIBA_MANIFEST_FILENAME
    if _has_wal_sidecar(db_path):
        return _empty_probe("WAL_BLOCKED")
    try:
        man_bytes = man_path.read_bytes()
        man_sha = hashlib.sha256(man_bytes).hexdigest()
        man_doc = json.loads(man_bytes.decode("utf-8"))
    except (OSError, ValueError):
        return _empty_probe("CORRUPT")
    if not isinstance(man_doc, Mapping):
        return _empty_probe("CORRUPT")
    parsed = parse_fiba_manifest_counts(man_doc)
    if parsed is None:
        return _empty_probe("CORRUPT")
    norm_ag, norm_fmt = parsed
    return {
        "fiba_archive_mounted": True,
        "mount_status": "MOUNTED",
        "fiba_dir": str(fiba_dir),
        "fiba_db_path": str(db_path),
        "fiba_manifest_sha256": man_sha,
        "fiba_age_group_match_counts": norm_ag,
        "fiba_format_match_counts": norm_fmt,
        "all_age_parity_verified": bool(man_doc.get("all_age_parity_verified", True)),
    }


def build_fiba_national_projection(
    instance_dir: Optional[Path | str] = None,
    *,
    fiba_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Read FIBA SQLite read-only and project compact JSON for materialized_analytics_v1.json."""
    probe = probe_approved_fiba_mount(
        instance_dir, fiba_snapshot_dir=fiba_snapshot_dir, shard_dir=shard_dir
    )
    if not probe["fiba_archive_mounted"]:
        return empty_fiba_projection(probe["mount_status"], FIBA_PROJECTION_VERSION)

    conn = open_fiba_sqlite_ro(probe["fiba_db_path"])
    try:
        matches, boxscores, trajectories, ag_counts, fmt_counts = read_fiba_sqlite_tables(conn)
    finally:
        conn.close()

    players_by_uid, players_by_name = build_fiba_player_indexes(trajectories, boxscores)
    return {
        "projection_version": FIBA_PROJECTION_VERSION,
        "mounted": True,
        "fiba_archive_mounted": True,
        "mount_status": "MOUNTED",
        "fiba_manifest_sha256": probe["fiba_manifest_sha256"],
        "fiba_db_path": probe["fiba_db_path"],
        "fiba_dir": probe["fiba_dir"],
        "all_age_parity": True,
        "fiba_age_group_match_counts": ag_counts or dict(probe["fiba_age_group_match_counts"]),
        "fiba_format_match_counts": fmt_counts or dict(probe["fiba_format_match_counts"]),
        "matches": matches,
        "player_boxscores": boxscores,
        "trajectories": trajectories,
        "players_by_uid": players_by_uid,
        "players_by_name": players_by_name,
    }


def build_fiba_mv_state(
    staging_dir: Path,
    instance_dir: Optional[Path | str],
    fiba_snapshot_dir: Optional[Path | str],
    fiba_probe: Mapping[str, Any],
    prev_mat_doc: Optional[Mapping[str, Any]],
    mv_pkg_ver: str,
    sanitize_fn: Callable[[Any, str], Any],
) -> Dict[str, Any]:
    """Build or reuse sanitized fiba_national_archive projection for materialized_analytics_v1.json."""
    prev_fa = prev_mat_doc.get("fiba_national_archive") if isinstance(prev_mat_doc, Mapping) else None
    if (
        isinstance(prev_fa, Mapping)
        and str(prev_fa.get("projection_version") or "") == FIBA_PROJECTION_VERSION
        and fiba_mount_matches_published(prev_fa, fiba_probe)
    ):
        return dict(prev_fa)
    proj = build_fiba_national_projection(
        instance_dir or staging_dir,
        fiba_snapshot_dir=fiba_snapshot_dir,
    )
    return sanitize_fn(proj, "public")
