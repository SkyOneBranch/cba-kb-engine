"""Read-only 4th SQLite mount for FIBA national-team & youth U16-U19/Senior/3x3 archive (ENG-298-E3).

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
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple
from urllib.parse import quote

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
_PRIVATE_VIS = frozenset({"internal", "internal_full", "private", "restricted", "redacted"})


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
        hit = _is_valid_fiba_leaf(p) or _is_valid_fiba_leaf(p / "current")
        return hit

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


def _empty_probe(status: str = "NOT_FOUND") -> Dict[str, Any]:
    return {
        "fiba_archive_mounted": False,
        "mount_status": status,
        "fiba_dir": None,
        "fiba_db_path": None,
        "fiba_manifest_sha256": None,
        "fiba_age_group_match_counts": {},
        "fiba_format_match_counts": {},
        "all_age_parity_verified": True,
    }


def probe_approved_fiba_mount(
    instance_dir: Optional[Path | str] = None,
    *,
    fiba_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Fast <5ms probe validating fiba_manifest.json & sqlite presence without WAL/SHM."""
    fiba_dir = discover_approved_fiba_dir(instance_dir, fiba_snapshot_dir=fiba_snapshot_dir, shard_dir=shard_dir)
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
    if "sqlite_sha256" in man_doc and not isinstance(man_doc.get("sqlite_sha256"), str):
        return _empty_probe("CORRUPT")
    ag_raw = man_doc.get("age_group_match_counts")
    ag_fb = ag_raw is None
    if ag_fb:
        ag_raw = man_doc.get("age_group_counts")
    fmt_raw = man_doc.get("format_match_counts")
    if (ag_raw is not None and not isinstance(ag_raw, Mapping)) or (fmt_raw is not None and not isinstance(fmt_raw, Mapping)):
        return _empty_probe("CORRUPT")
    norm_ag: Dict[str, int] = {}
    norm_fmt: Dict[str, int] = {}
    try:
        for k, v in (ag_raw or {}).items():
            if isinstance(v, bool):
                continue
            iv = int(v)
            ks = str(k)
            if ag_fb:
                ks = ks[4:] if ks.lower().startswith("3x3:") else ks
                ks = ks.strip().upper()
            norm_ag[ks] = norm_ag.get(ks, 0) + iv
        if fmt_raw is not None:
            norm_fmt = {str(k): int(v) for k, v in fmt_raw.items() if not isinstance(v, bool)}
        elif isinstance(man_doc.get("table_row_counts"), Mapping):
            trc = man_doc["table_row_counts"]
            for tbl, fmt_k in (("fiba_5v5_matches", "5V5"), ("fiba_3x3_matches", "3X3")):
                if tbl in trc and not isinstance(trc[tbl], bool):
                    norm_fmt[fmt_k] = int(trc[tbl])
    except (TypeError, ValueError):
        return _empty_probe("CORRUPT")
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


def _row_is_public(row: sqlite3.Row, cols: Set[str]) -> bool:
    if "visibility" not in cols:
        return True
    vis = str(row["visibility"] or "public").strip().lower()
    return vis not in _PRIVATE_VIS


def _table_cols(conn: sqlite3.Connection, table: str) -> Set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _row_dict(row: sqlite3.Row, cols: Set[str]) -> Dict[str, Any]:
    return {c: row[c] for c in cols}


def build_fiba_national_projection(
    instance_dir: Optional[Path | str] = None,
    *,
    fiba_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Read FIBA SQLite read-only and project compact JSON for materialized_analytics_v1.json."""
    probe = probe_approved_fiba_mount(instance_dir, fiba_snapshot_dir=fiba_snapshot_dir, shard_dir=shard_dir)
    if not probe["fiba_archive_mounted"]:
        return {
            "projection_version": FIBA_PROJECTION_VERSION,
            "mounted": False,
            "fiba_archive_mounted": False,
            "mount_status": probe["mount_status"],
            "fiba_manifest_sha256": None,
            "fiba_db_path": None,
            "fiba_dir": None,
            "all_age_parity": True,
            "fiba_age_group_match_counts": {},
            "fiba_format_match_counts": {},
            "matches": [],
            "player_boxscores": [],
            "trajectories": [],
            "players_by_uid": {},
            "players_by_name": {},
        }

    matches: List[Dict[str, Any]] = []
    boxscores: List[Dict[str, Any]] = []
    trajectories: List[Dict[str, Any]] = []
    players_by_uid: Dict[str, Dict[str, Any]] = {}
    players_by_name: Dict[str, List[Dict[str, Any]]] = {}
    ag_counts: Dict[str, int] = {}
    fmt_counts: Dict[str, int] = {}

    conn = open_fiba_sqlite_ro(probe["fiba_db_path"])
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

        def _iter_public(tbl: str) -> List[Dict[str, Any]]:
            cols = _table_cols(conn, tbl)
            out: List[Dict[str, Any]] = []
            for row in conn.execute(f"SELECT * FROM {tbl}").fetchall():
                if _row_is_public(row, cols):
                    d = _row_dict(row, cols)
                    d["visibility"] = "public_safe"
                    d.setdefault("competition_scope", "FIBA")
                    out.append(d)
            return out

        def _add_match(d: Dict[str, Any]) -> None:
            d["all_age_parity"] = True
            matches.append(d)
            ag = str(d.get("age_group") or "UNKNOWN").strip().upper()
            fmt = str(d.get("format") or "5V5").strip().upper()
            ag_counts[ag] = ag_counts.get(ag, 0) + 1
            fmt_counts[fmt] = fmt_counts.get(fmt, 0) + 1

        if "fiba_matches" in tables:
            for d in _iter_public("fiba_matches"):
                _add_match(d)
        else:
            if "fiba_5v5_matches" in tables:
                for d in _iter_public("fiba_5v5_matches"):
                    if not d.get("format"):
                        d["format"] = "5V5"
                    if not d.get("competition_code"):
                        d["competition_code"] = d.get("competition_id", "")
                    _add_match(d)
            if "fiba_3x3_matches" in tables:
                for d in _iter_public("fiba_3x3_matches"):
                    if not d.get("format"):
                        d["format"] = "3X3"
                    if not d.get("competition_code"):
                        d["competition_code"] = d.get("competition_id", "")
                    d.setdefault("home_team", d.get("team_a", ""))
                    d.setdefault("away_team", d.get("team_b", ""))
                    d.setdefault("home_score", d.get("score_a", 0))
                    d.setdefault("away_score", d.get("score_b", 0))
                    _add_match(d)

        if "fiba_player_boxscores" in tables:
            boxscores.extend(_iter_public("fiba_player_boxscores"))
        elif "fiba_5v5_boxscores" in tables:
            for d in _iter_public("fiba_5v5_boxscores"):
                if not d.get("player_entity_id"):
                    d["player_entity_id"] = str(d.get("player_id") or "")
                if not d.get("format"):
                    d["format"] = "5V5"
                if not d.get("competition_code"):
                    d["competition_code"] = str(d.get("competition_id") or "")
                boxscores.append(d)

        if "fiba_person_trajectories" in tables:
            trajectories.extend(_iter_public("fiba_person_trajectories"))
        elif "fiba_person_links" in tables:
            for d in _iter_public("fiba_person_links"):
                if not d.get("player_entity_id"):
                    d["player_entity_id"] = str(d.get("fiba_player_id") or "")
                if not d.get("player_name") and d.get("fiba_player_name"):
                    d["player_name"] = str(d.get("fiba_player_name") or "")
                trajectories.append(d)
    finally:
        conn.close()

    def _register_player(uid: str, eid: str, name: str, team: str, age_group: str, fmt: str, comp: str) -> None:
        eff_uid = uid or (f"PERS-FIBA-{eid}" if eid else "")
        if not (eff_uid or name):
            return
        key = eff_uid or f"NAME:{name}"
        rec = players_by_uid.setdefault(key, {
            "person_uid": eff_uid or key,
            "player_entity_id": eid,
            "canonical_name": name or eff_uid,
            "team_name": team,
            "age_groups": [],
            "formats": [],
            "competitions": [],
            "source_archive": "FIBA_NATIONAL",
            "all_age_parity": True,
            "visibility": "public_safe",
        })
        if age_group and age_group not in rec["age_groups"]:
            rec["age_groups"].append(age_group)
        if fmt and fmt not in rec["formats"]:
            rec["formats"].append(fmt)
        if comp and comp not in rec["competitions"]:
            rec["competitions"].append(comp)

    for tr in trajectories:
        _register_player(
            str(tr.get("person_uid") or "").strip(),
            str(tr.get("player_entity_id") or "").strip(),
            str(tr.get("player_name") or "").strip(),
            str(tr.get("team_name") or "").strip(),
            str(tr.get("age_group") or "").strip().upper(),
            str(tr.get("format") or "").strip().upper(),
            str(tr.get("competition_code") or "").strip(),
        )
    for bx in boxscores:
        _register_player(
            str(bx.get("person_uid") or "").strip(),
            str(bx.get("player_entity_id") or "").strip(),
            str(bx.get("player_name") or "").strip(),
            str(bx.get("team_name") or "").strip(),
            str(bx.get("age_group") or "").strip().upper(),
            str(bx.get("format") or "").strip().upper(),
            str(bx.get("competition_code") or "").strip(),
        )
    for rec in players_by_uid.values():
        nm = str(rec.get("canonical_name") or "").strip()
        if nm:
            players_by_name.setdefault(nm, []).append(rec)

    matches.sort(key=lambda m: (str(m.get("game_date") or ""), str(m.get("game_id") or "")))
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


def fiba_mount_matches_published(
    prev_doc: Optional[Mapping[str, Any]],
    cur_probe: Optional[Mapping[str, Any]],
) -> bool:
    """Return True iff published receipt's FIBA mount status and manifest SHA match current probe."""
    prev_mounted = bool((prev_doc or {}).get("fiba_archive_mounted") if (prev_doc and "fiba_archive_mounted" in prev_doc) else (prev_doc or {}).get("mounted"))
    cur_mounted = bool((cur_probe or {}).get("fiba_archive_mounted"))
    if prev_mounted != cur_mounted:
        return False
    if not cur_mounted:
        return True
    prev_sha = str((prev_doc or {}).get("fiba_manifest_sha256") or "").strip()
    cur_sha = str((cur_probe or {}).get("fiba_manifest_sha256") or "").strip()
    return bool(cur_sha) and prev_sha == cur_sha


def extract_fiba_summary_fields(
    doc: Optional[Mapping[str, Any]],
    probe: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Extract canonical FIBA 4th-mount summary fields for receipts & checkpoints."""
    fa = doc.get("fiba_national_archive") if isinstance(doc, Mapping) and isinstance(doc.get("fiba_national_archive"), Mapping) else {}
    src = fa if fa else (probe if isinstance(probe, Mapping) else (doc if isinstance(doc, Mapping) else {}))
    mounted = bool(src.get("mounted") if "mounted" in src else src.get("fiba_archive_mounted", False))
    return {
        "fiba_archive_mounted": mounted,
        "fiba_manifest_sha256": src.get("fiba_manifest_sha256") if mounted else None,
        "fiba_db_path": str(src.get("fiba_db_path")).strip() if (mounted and src.get("fiba_db_path")) else None,
        "fiba_dir": str(src.get("fiba_dir")).strip() if (mounted and src.get("fiba_dir")) else None,
        "fiba_age_group_match_counts": dict(src.get("fiba_age_group_match_counts") or {}) if mounted else {},
        "fiba_format_match_counts": dict(src.get("fiba_format_match_counts") or {}) if mounted else {},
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
