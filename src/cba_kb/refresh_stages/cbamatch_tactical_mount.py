"""Read-only 5th SQLite mount for cbamatch tactical attribution & score-flow archive (REQ-299 ENG-299-E4).

100% Python stdlib. Enforces:
- Strictly read-only immutable SQLite URI: ``file:<path>?mode=ro&immutable=1``.
- Rejects symlinks, ``-wal``/``-shm`` sidecars, and WAL-mode SQLite headers.
- Zero bytes materialized into ``shared_core.tar.gz`` and zero ``.sqlite3`` files in ``shards/*.tar.gz``.
- Graceful degradation (``mount_status="NOT_FOUND"|"WAL_BLOCKED"|"CORRUPT"``) so missing/corrupt
  tactical archives never block basic boxscores or refresh publication.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set
from urllib.parse import quote

__all__ = [
    "TACTICAL_DB_FILENAME",
    "TACTICAL_ENV_VAR",
    "TACTICAL_MANIFEST_FILENAME",
    "TACTICAL_PROJECTION_VERSION",
    "discover_approved_tactical_dir",
    "extract_tactical_summary_fields",
    "is_public_tactical_row",
    "open_tactical_sqlite_ro",
    "pick_col",
    "probe_approved_tactical_mount",
    "table_cols",
    "tactical_mount_matches_published",
]

TACTICAL_DB_FILENAME = "cbamatch_tactical_index.sqlite3"
TACTICAL_MANIFEST_FILENAME = "tactical_manifest.json"
TACTICAL_ENV_VAR = "CBA_KB_APPROVED_TACTICAL_DIR"
TACTICAL_PROJECTION_VERSION = "v2.9.9-r1"

_PRIVATE_VISIBILITIES = frozenset({
    "internal",
    "internal_full",
    "internal_only",
    "restricted",
    "restricted_internal",
    "private",
    "confidential",
    "do_not_export",
    "redacted",
})


def _safe_resolve_path(p: Path) -> Optional[Path]:
    try:
        return p.resolve(strict=True)
    except OSError:
        return None


def _is_valid_tactical_leaf(cand: Path) -> Optional[Path]:
    res = _safe_resolve_path(cand)
    if res is None or not res.is_dir():
        return None
    db_p = res / TACTICAL_DB_FILENAME
    man_p = res / TACTICAL_MANIFEST_FILENAME
    try:
        if (
            db_p.is_symlink()
            or not db_p.is_file()
            or man_p.is_symlink()
            or not man_p.is_file()
            or not db_p.resolve(strict=True).is_relative_to(res)
            or not man_p.resolve(strict=True).is_relative_to(res)
        ):
            return None
        return res
    except OSError:
        return None


def _probe_explicit_candidates(base: Path) -> Optional[Path]:
    for cand in (
        base,
        base / "current",
        base / "approved_cbamatch_tactical" / "current",
        base / "runtime" / "approved_cbamatch_tactical" / "current",
    ):
        hit = _is_valid_tactical_leaf(cand)
        if hit is not None:
            return hit
    return None


def _read_receipt_tactical_hint(shard_dir: Path | str) -> Tuple_Hint:
    """Return (receipt_present, mounted_flag, leaf_path_or_none) from sibling refresh_receipt.json."""
    try:
        sdir = Path(shard_dir).resolve(strict=True)
    except OSError:
        return False, False, None
    for cand_parent in (sdir.parent, sdir):
        rec_p = cand_parent / "refresh_receipt.json"
        if rec_p.is_symlink() or not rec_p.is_file():
            continue
        try:
            doc = json.loads(rec_p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(doc, Mapping) or "tactical_archive_mounted" not in doc:
            continue
        mounted = bool(doc.get("tactical_archive_mounted"))
        if not mounted:
            return True, False, None
        raw_dir = str(doc.get("tactical_dir") or "").strip()
        if raw_dir:
            hit = _is_valid_tactical_leaf(Path(raw_dir))
            if hit is not None:
                return True, True, hit
        raw_db = str(doc.get("tactical_db_path") or "").strip()
        if raw_db:
            hit = _is_valid_tactical_leaf(Path(raw_db).parent)
            if hit is not None:
                return True, True, hit
        return True, True, None
    return False, False, None


Tuple_Hint = tuple[bool, bool, Optional[Path]]


def discover_approved_tactical_dir(
    instance_dir: Optional[Path | str] = None,
    *,
    tactical_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Optional[Path]:
    """Discover approved_cbamatch_tactical/current strictly read-only.

    Precedence:
    1. Explicit ``tactical_snapshot_dir`` argument.
    2. Environment variable ``CBA_KB_APPROVED_TACTICAL_DIR``.
    3. Sibling ``refresh_receipt.json`` alongside ``shard_dir`` (honoring explicit unmounted publications).
    4. Nearby ``approved_cbamatch_tactical/current`` (depth 0..3) or
       ``runtime/approved_cbamatch_tactical/current`` (depth 0..2) from ``instance_dir``/``shard_dir``.
    """
    if tactical_snapshot_dir is not None and str(tactical_snapshot_dir).strip():
        return _probe_explicit_candidates(Path(tactical_snapshot_dir))

    env_val = str(os.environ.get(TACTICAL_ENV_VAR) or "").strip()
    if env_val:
        hit = _probe_explicit_candidates(Path(env_val))
        if hit is not None:
            return hit

    if shard_dir is not None and str(shard_dir).strip():
        has_rec, rec_mounted, rec_leaf = _read_receipt_tactical_hint(shard_dir)
        if has_rec:
            if not rec_mounted:
                return None
            if rec_leaf is not None:
                return rec_leaf

    seen_bases: List[tuple[Path, int]] = []
    seen_set: Set[Path] = set()
    for raw in (instance_dir, shard_dir):
        if not raw or not str(raw).strip():
            continue
        p = Path(raw)
        res = _safe_resolve_path(p)
        starts = [p] + ([res] if res is not None and res != p else [])
        for start in starts:
            cur = start
            for depth in range(4):
                if cur not in seen_set:
                    seen_set.add(cur)
                    seen_bases.append((cur, depth))
                if cur.parent == cur:
                    break
                cur = cur.parent

    for base, depth in seen_bases:
        rels = ("approved_cbamatch_tactical/current", "runtime/approved_cbamatch_tactical/current") if depth <= 2 else ("approved_cbamatch_tactical/current",)
        for rel in rels:
            hit = _is_valid_tactical_leaf(base / rel)
            if hit is not None:
                return hit
    return None


def _validate_sqlite_single_file_header(resolved: Path) -> None:
    if Path(f"{resolved}-wal").exists() or Path(f"{resolved}-shm").exists():
        raise sqlite3.DatabaseError("WAL sidecars forbidden for immutable read-only tactical mount")
    with resolved.open("rb") as fh:
        hdr = fh.read(20)
    if len(hdr) < 20 or hdr[:16] != b"SQLite format 3\x00" or hdr[18] == 2 or hdr[19] == 2:
        raise sqlite3.DatabaseError("WAL-mode or non-standard SQLite header blocked")


def open_tactical_sqlite_ro(db_path: Path | str) -> sqlite3.Connection:
    """Open cbamatch_tactical_index.sqlite3 strictly read-only via ?mode=ro&immutable=1."""
    raw_p = Path(db_path)
    if raw_p.is_symlink():
        raise sqlite3.DatabaseError("Symlink SQLite target forbidden for immutable read-only mount")
    resolved = _safe_resolve_path(raw_p)
    if resolved is None or not resolved.is_file():
        raise FileNotFoundError(f"Tactical SQLite not found: {db_path}")
    _validate_sqlite_single_file_header(resolved)
    uri = f"file:{quote(resolved.as_posix(), safe='/:')}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def table_cols(conn: sqlite3.Connection, table: str) -> Set[str]:
    """Return column name set for a SQLite table."""
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def pick_col(row: sqlite3.Row, cols: Set[str], *names: str, default: Any = None) -> Any:
    """Return the first present non-None column value from candidate alias names."""
    return next((row[n] for n in names if n in cols and row[n] is not None), default)


def is_public_tactical_row(row: Mapping[str, Any] | sqlite3.Row, cols: Optional[Set[str]] = None) -> bool:
    """Map SQLite visibility='public' (or absent) cleanly to public-safe; block private visibilities."""
    if cols is not None:
        if "visibility" not in cols:
            return True
        vis = str(row["visibility"] or "public").strip().lower()
    else:
        vis = str(row.get("visibility") or "public").strip().lower()
    return vis not in _PRIVATE_VISIBILITIES


def _file_sha256(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _empty_probe(status: str = "NOT_FOUND") -> Dict[str, Any]:
    return {
        "tactical_archive_mounted": False,
        "mount_status": status,
        "tactical_dir": None,
        "tactical_db_path": None,
        "tactical_manifest_sha256": None,
        "tactical_match_count": 0,
        "tactical_score_process_games": 0,
        "tables": [],
    }


def probe_approved_tactical_mount(
    instance_dir: Optional[Path | str] = None,
    *,
    tactical_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Fast (<5ms) validation probe for approved_cbamatch_tactical/current mount & manifest sha256."""
    leaf = discover_approved_tactical_dir(
        instance_dir, tactical_snapshot_dir=tactical_snapshot_dir, shard_dir=shard_dir
    )
    if leaf is None:
        return _empty_probe("NOT_FOUND")
    db_p = leaf / TACTICAL_DB_FILENAME
    man_p = leaf / TACTICAL_MANIFEST_FILENAME
    if Path(f"{db_p}-wal").exists() or Path(f"{db_p}-shm").exists():
        return _empty_probe("WAL_BLOCKED")
    try:
        man_bytes = man_p.read_bytes()
        man_sha = hashlib.sha256(man_bytes).hexdigest()
        man_doc = json.loads(man_bytes.decode("utf-8"))
        if not isinstance(man_doc, Mapping):
            return _empty_probe("CORRUPT")
    except (OSError, UnicodeDecodeError, ValueError):
        return _empty_probe("CORRUPT")

    raw_db_sha = next(
        (man_doc[k] for k in ("sqlite_sha256", "db_sha256", "tactical_db_sha256") if k in man_doc and man_doc[k] is not None),
        "",
    )
    if not isinstance(raw_db_sha, str):
        return _empty_probe("CORRUPT")
    if expected_sha := raw_db_sha.strip().lower():
        try:
            if _file_sha256(db_p).lower() != expected_sha:
                return _empty_probe("CORRUPT")
        except OSError:
            return _empty_probe("CORRUPT")

    trc = man_doc.get("table_row_counts") if isinstance(man_doc.get("table_row_counts"), Mapping) else {}
    raw_mc = next(
        (v for v in (man_doc.get("match_count"), man_doc.get("tactical_match_count"), man_doc.get("total_games"), trc.get("tactical_games"), trc.get("tactical_matches")) if isinstance(v, int) and not isinstance(v, bool)),
        None,
    )
    match_count: Optional[int] = int(raw_mc) if raw_mc is not None else None
    raw_sp = next(
        (v for v in (man_doc.get("score_process_games"), man_doc.get("tactical_score_process_games"), trc.get("tactical_score_process")) if isinstance(v, int) and not isinstance(v, bool)),
        None,
    )
    sp_games: Optional[int] = int(raw_sp) if raw_sp is not None else None
    try:
        conn = open_tactical_sqlite_ro(db_p)
        try:
            tables = sorted(str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
            tset = set(tables)
            if not (tset & {"tactical_games", "tactical_matches", "tactical_team_metrics", "tactical_team_stats", "tactical_team_advanced_stats", "tactical_score_process"}):
                return _empty_probe("CORRUPT")
            gid_cands = ("canonical_game_id", "game_id", "cba_net_cn_game_id", "match_id", "schedule_id")
            if match_count is None:
                gtbl = next((t for t in ("tactical_games", "tactical_matches") if t in tset), None)
                if gtbl is not None:
                    match_count = int(conn.execute(f"SELECT COUNT(*) FROM {gtbl}").fetchone()[0] or 0)
                else:
                    mtbl = next((t for t in ("tactical_team_metrics", "tactical_team_stats", "tactical_team_advanced_stats") if t in tset), None)
                    if mtbl is not None:
                        gcol = next((c for c in gid_cands if c in table_cols(conn, mtbl)), "game_id")
                        match_count = int(conn.execute(f"SELECT COUNT(DISTINCT {gcol}) FROM {mtbl}").fetchone()[0] or 0)
                    else:
                        match_count = 0
            if sp_games is None:
                if "tactical_score_process" in tset:
                    gcol = next((c for c in gid_cands if c in table_cols(conn, "tactical_score_process")), "game_id")
                    sp_games = int(conn.execute(f"SELECT COUNT(DISTINCT {gcol}) FROM tactical_score_process").fetchone()[0] or 0)
                else:
                    sp_games = 0
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return _empty_probe("CORRUPT")

    return {
        "tactical_archive_mounted": True,
        "mount_status": "MOUNTED",
        "tactical_dir": str(leaf),
        "tactical_db_path": str(db_p),
        "tactical_manifest_sha256": man_sha,
        "tactical_match_count": int(match_count or 0),
        "tactical_score_process_games": int(sp_games or 0),
        "tables": tables,
    }


def tactical_mount_matches_published(
    prev_doc: Optional[Mapping[str, Any]],
    cur_probe: Optional[Mapping[str, Any]],
) -> bool:
    """Return True iff published receipt's tactical mount state and manifest SHA match current probe."""
    prev_mounted = bool((prev_doc or {}).get("tactical_archive_mounted", False))
    cur_mounted = bool((cur_probe or {}).get("tactical_archive_mounted", False))
    if prev_mounted != cur_mounted:
        return False
    if not cur_mounted:
        return True
    prev_sha = str((prev_doc or {}).get("tactical_manifest_sha256") or "").strip()
    cur_sha = str((cur_probe or {}).get("tactical_manifest_sha256") or "").strip()
    return bool(cur_sha) and prev_sha == cur_sha


def extract_tactical_summary_fields(
    doc: Optional[Mapping[str, Any]],
    probe: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Extract canonical 5th-mount tactical summary fields for refresh_receipt.json & short-circuit."""
    src = probe if isinstance(probe, Mapping) else (doc if isinstance(doc, Mapping) else {})
    mounted = bool(src.get("tactical_archive_mounted", False))
    return {
        "tactical_archive_mounted": mounted,
        "tactical_manifest_sha256": src.get("tactical_manifest_sha256") if mounted else None,
        "tactical_db_path": str(src.get("tactical_db_path")).strip() if (mounted and src.get("tactical_db_path")) else None,
        "tactical_dir": str(src.get("tactical_dir")).strip() if (mounted and src.get("tactical_dir")) else None,
        "tactical_match_count": int(src.get("tactical_match_count") or 0) if mounted else 0,
    }
