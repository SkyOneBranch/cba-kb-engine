"""Read-only O(1) discovery & projection bridge for Round 4 approved_cbanet_non_cba (REQ-296 ENG-296-E1).

100% stdlib. Opens ``cbanet_non_cba_index.sqlite3`` strictly via ``mode=ro&immutable=1`` URI
(blocking symlinks, -wal/-shm sidecars, WAL headers; never packing .sqlite3 into shards/*.tar.gz)
and loads optional ``data/fan_pulse.jsonl`` under forced COMMUNITY_SENTIMENT / Grade D isolation.
"""
from __future__ import annotations

import hashlib, json, os, sqlite3
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import quote

__all__ = [
    "CANONICAL_CBANET_SUBSYSTEMS", "CBANET_DB_FILENAME", "CBANET_MANIFEST_FILENAME",
    "CBANET_PROJECTION_VERSION", "ENV_APPROVED_CBANET_DIR", "FAN_PULSE_EPISTEMIC_STATUS",
    "FAN_PULSE_EVIDENCE_GRADE", "FAN_PULSE_FILENAMES", "RIGHTS_PUBLIC_FACTUAL_STATS",
    "build_cbanet_multi_projection", "build_cbanet_mv_state", "build_fan_pulse_index",
    "cbanet_mount_locator_key", "cbanet_mount_matches_published", "cbanet_mv_fingerprint_token",
    "discover_approved_cbanet_dir", "extract_cbanet_summary_fields", "load_fan_pulse_rows",
    "normalize_cbanet_subsystem", "normalize_fan_pulse_row", "open_cbanet_sqlite_ro",
    "pick_col", "probe_approved_cbanet_mount", "table_cols",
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
    "subject_name", "player_name", "entity_name", "player_label_zh", "entity_type",
    "organization_id", "club", "team_name", "season", "phase", "card_tag_zh", "summary_zh",
    "sentiment", "attitude", "fan_rating", "rating_avg", "score", "channel",
    "observed_at", "captured_at", "published_at", "locker_room_safe",
)

def _empty_subsystem_counts() -> Dict[str, int]:
    return {k: 0 for k in CANONICAL_CBANET_SUBSYSTEMS}

def _norm_opt_str(val: Any) -> Optional[str]:
    return (s := str(val).strip()) or None if val is not None else None

def _resolve_regular_file(raw: Optional[str]) -> Optional[str]:
    try:
        p = Path(raw) if raw else None
        return str(p.resolve(strict=True)) if (p is not None and not p.is_symlink() and p.is_file()) else None
    except OSError:
        return None

def normalize_cbanet_subsystem(raw: Any) -> Optional[str]:
    """Normalize Round 4 subsystem aliases to canonical tokens (SDZQ/WCBA/NBL/YOUTH_U_SERIES/3X3/CBA/ALL)."""
    if raw is None or not (s := str(raw).strip()):
        return None
    norm = s.upper().replace("-", "_").replace(" ", "_")
    if (hit := _SUBSYSTEM_ALIAS_MAP.get(norm) or _SUBSYSTEM_ALIAS_MAP.get(s)) is not None:
        return hit
    if "三大球" in s:
        return "SDZQ"
    if "青少年" in s or "U系列" in norm:
        return "YOUTH_U_SERIES"
    return "3X3" if ("超三" in s or "三人" in s) else None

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
        man_p, db_p = res / CBANET_MANIFEST_FILENAME, res / CBANET_DB_FILENAME
        if (not res.is_dir() or man_p.is_symlink() or not man_p.is_file() or db_p.is_symlink() or not db_p.is_file()
                or not man_p.resolve(strict=True).is_relative_to(res) or not db_p.resolve(strict=True).is_relative_to(res)):
            return None
        return res
    except OSError:
        return None

def _probe_cbanet_candidates(base: Path, *, sibling_order: bool = False) -> Optional[Path]:
    order = (
        (base / "approved_cbanet_non_cba" / "current", base / "runtime" / "approved_cbanet_non_cba" / "current", base / "current", base)
        if sibling_order
        else (base, base / "current", base / "approved_cbanet_non_cba" / "current", base / "runtime" / "approved_cbanet_non_cba" / "current")
    )
    return next((hit for cand in order if (hit := _is_valid_cbanet_leaf(cand)) is not None), None)

def discover_approved_cbanet_dir(
    instance_dir: Optional[Path | str] = None, *, cbanet_snapshot_dir: Optional[Path | str] = None, shard_dir: Optional[Path | str] = None,
) -> Optional[Path]:
    """Discover approved_cbanet_non_cba/current in precedence: explicit -> env -> sibling."""
    if cbanet_snapshot_dir is not None and str(cbanet_snapshot_dir).strip():
        return _probe_cbanet_candidates(Path(cbanet_snapshot_dir))
    if (env_val := os.environ.get(ENV_APPROVED_CBANET_DIR, "").strip()) and (hit := _probe_cbanet_candidates(Path(env_val))) is not None:
        return hit
    bases: List[Path] = []
    for raw in (instance_dir, shard_dir):
        if not raw or not str(raw).strip():
            continue
        p = Path(raw)
        roots = [p] + ([r] if (r := _safe_resolve_path(p)) is not None else [])
        for cur in roots:
            for _ in range(5):
                if cur not in bases:
                    bases.append(cur)
                cur = cur.parent
    return next((hit for b in bases if (hit := _probe_cbanet_candidates(b, sibling_order=True)) is not None), None)

def _safe_resolve_path(p: Path) -> Optional[Path]:
    try:
        return p.resolve(strict=True)
    except OSError:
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
    return next((row[n] for n in names if n in cols and row[n] is not None), default)

def _file_sha256(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()

def probe_approved_cbanet_mount(
    instance_dir: Optional[Path | str] = None, *, cbanet_snapshot_dir: Optional[Path | str] = None, shard_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Fast validation probe for approved_cbanet_non_cba/current mount & manifest sha256."""
    empty: Dict[str, Any] = {
        "cbanet_archive_mounted": False, "mount_status": "NOT_FOUND", "cbanet_dir": None, "cbanet_db_path": None,
        "cbanet_manifest_sha256": None, "cbanet_subsystem_match_counts": _empty_subsystem_counts(),
        "quality_counts": {}, "total_matches": 0, "cbanet_cross_person_trajectory_count": 0,
    }
    corrupt = {**empty, "mount_status": "CORRUPT"}
    leaf = discover_approved_cbanet_dir(instance_dir, cbanet_snapshot_dir=cbanet_snapshot_dir, shard_dir=shard_dir)
    if leaf is None:
        return empty
    man_p, db_p = leaf / CBANET_MANIFEST_FILENAME, leaf / CBANET_DB_FILENAME
    try:
        man_bytes = man_p.read_bytes()
        man_sha, man_doc = hashlib.sha256(man_bytes).hexdigest(), json.loads(man_bytes.decode("utf-8"))
        if not isinstance(man_doc, Mapping):
            return corrupt
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return corrupt
    raw_sha = next((man_doc[k] for k in ("sqlite_sha256", "db_sha256", "cbanet_db_sha256") if k in man_doc and man_doc[k] is not None), "")
    raw_qc, raw_sc = man_doc.get("quality_counts"), (man_doc.get("subsystem_match_counts") if "subsystem_match_counts" in man_doc else man_doc.get("subsystem_counts"))
    if not isinstance(raw_sha, str) or (raw_qc is not None and not isinstance(raw_qc, Mapping)) or (raw_sc is not None and not isinstance(raw_sc, Mapping)):
        return corrupt
    if expected_db_sha := raw_sha.strip().lower():
        try:
            if _file_sha256(db_p).lower() != expected_db_sha:
                return corrupt
        except OSError:
            return corrupt
    sub_counts = _normalize_subsystem_counts_map(raw_sc) if isinstance(raw_sc, Mapping) else _empty_subsystem_counts()
    has_manifest_counts = isinstance(raw_sc, Mapping) and len(raw_sc) > 0
    raw_traj = man_doc.get("cross_person_trajectory_count", man_doc.get("cbanet_cross_person_trajectory_count"))
    traj_cnt: Optional[int] = int(raw_traj) if isinstance(raw_traj, int) and not isinstance(raw_traj, bool) else None
    try:
        conn = open_cbanet_sqlite_ro(db_p)
        try:
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "cbanet_matches" not in tables:
                return corrupt
            if not has_manifest_counts:
                for row in conn.execute("SELECT subsystem, COUNT(*) FROM cbanet_matches GROUP BY subsystem").fetchall():
                    if (canon := normalize_cbanet_subsystem(row[0])) in sub_counts:
                        sub_counts[canon] += int(row[1] or 0)
            if traj_cnt is None:
                traj_cnt = int(conn.execute("SELECT COUNT(*) FROM cbanet_cross_person_trajectories").fetchone()[0] or 0) if "cbanet_cross_person_trajectories" in tables else 0
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return corrupt
    raw_total = man_doc.get("total_matches")
    total_matches = int(raw_total) if isinstance(raw_total, int) and not isinstance(raw_total, bool) else sum(sub_counts.values())
    return {
        "cbanet_archive_mounted": True, "mount_status": "MOUNTED", "cbanet_dir": str(leaf), "cbanet_db_path": str(db_p),
        "cbanet_manifest_sha256": man_sha, "cbanet_subsystem_match_counts": sub_counts, "quality_counts": dict(raw_qc or {}),
        "total_matches": total_matches, "cbanet_cross_person_trajectory_count": int(traj_cnt or 0),
    }

def build_cbanet_multi_projection(
    instance_dir: Optional[Path | str] = None, *, cbanet_snapshot_dir: Optional[Path | str] = None,
    shard_dir: Optional[Path | str] = None, precomputed_probe: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build compact public-safe cbanet_archive projection dict for materialized_analytics_v1.json."""
    probe = dict(precomputed_probe) if precomputed_probe is not None else probe_approved_cbanet_mount(
        instance_dir, cbanet_snapshot_dir=cbanet_snapshot_dir, shard_dir=shard_dir,
    )
    if not probe.get("cbanet_archive_mounted") or not probe.get("cbanet_db_path"):
        return {
            "projection_version": CBANET_PROJECTION_VERSION, "mounted": False, "cbanet_archive_mounted": False,
            "mount_status": str(probe.get("mount_status") or "NOT_FOUND"), "cbanet_dir": None, "cbanet_db_path": None,
            "cbanet_manifest_sha256": None, "cbanet_subsystem_match_counts": _empty_subsystem_counts(),
            "quality_counts": {}, "total_matches": 0, "cbanet_cross_person_trajectory_count": 0,
            "tables": [], "rights_classification": RIGHTS_PUBLIC_FACTUAL_STATS, "all_age_parity": True,
        }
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
        "projection_version": CBANET_PROJECTION_VERSION, "mounted": True, "cbanet_archive_mounted": True,
        "mount_status": "MOUNTED", "cbanet_dir": probe["cbanet_dir"], "cbanet_db_path": probe["cbanet_db_path"],
        "cbanet_manifest_sha256": probe["cbanet_manifest_sha256"], "cbanet_subsystem_match_counts": sub_counts,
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
    if vis in _RESTRICTED_VISIBILITIES or raw.get("public_export_allowed") is False or str(raw.get("person_uid") or "").strip().upper().startswith("PERS-GRASS-"):
        return None
    out: Dict[str, Any] = {k: raw[k] for k in _FAN_PULSE_ALLOWED_KEYS if k in raw and raw[k] is not None}
    out.setdefault("schema", "cba-kb.fan-pulse.v1")
    for dst, srcs in (("subject_name", ("player_name", "entity_name")), ("observed_at", ("captured_at", "published_at")), ("club", ("team_name",))):
        if not out.get(dst) and (v := next((out.get(s) for s in srcs if out.get(s)), None)) is not None:
            out[dst] = v
    if out.get("fan_rating") is None and (v := next((out[s] for s in ("rating_avg", "score") if out.get(s) is not None), None)) is not None:
        out["fan_rating"] = v
    out.update({"epistemic_status": FAN_PULSE_EPISTEMIC_STATUS, "evidence_grade": FAN_PULSE_EVIDENCE_GRADE, "visibility": "public_safe"})
    return out

def load_fan_pulse_rows(root_dir: Optional[Path | str]) -> List[Dict[str, Any]]:
    """Load optional data/fan_pulse.jsonl or fan_pulse.jsonl under forced epistemic isolation."""
    if not root_dir or not str(root_dir).strip() or not (root_res := _safe_resolve_path(Path(root_dir))) or not root_res.is_dir():
        return []
    rows, seen = [], set()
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
        for s in (ln.strip() for ln in text.splitlines() if ln.strip()):
            try:
                parsed = json.loads(s)
            except ValueError:
                continue
            if (norm := normalize_fan_pulse_row(parsed) if isinstance(parsed, Mapping) else None) is None:
                continue
            dk = str(norm.get("pulse_id") or norm.get("record_id") or json.dumps(norm, sort_keys=True, ensure_ascii=False))
            if dk not in seen:
                seen.add(dk); rows.append(norm)
    return rows

def build_fan_pulse_index(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Build compact deterministic fan_pulse index for materialized_analytics_v1.json."""
    norm_rows, by_game, by_person, by_subject = [], {}, {}, {}
    for item in (n for r in rows if (n := normalize_fan_pulse_row(r)) is not None):
        norm_rows.append(item)
        if gid := str(item.get("game_id") or "").strip(): by_game.setdefault(gid, []).append(item)
        if puid := str(item.get("person_uid") or "").strip(): by_person.setdefault(puid, []).append(item)
        if sname := str(item.get("subject_name") or item.get("player_name") or "").strip(): by_subject.setdefault(sname, []).append(item)
    return {"count": len(norm_rows), "rows": norm_rows, "by_game_id": by_game, "by_person_uid": by_person, "by_subject_name": by_subject}

def _same_existing_path(prev_raw: Optional[str], cur_res: str) -> bool:
    if not prev_raw: return False
    if prev_raw == cur_res: return True
    p = Path(prev_raw)
    return (not p.is_symlink()) and (res := _safe_resolve_path(p)) is not None and str(res) == cur_res

def cbanet_mount_locator_key(probe_or_doc: Optional[Mapping[str, Any]]) -> Tuple[bool, Optional[str], Optional[str]]:
    """Return (mounted, manifest_sha256_or_none, resolved_db_path_or_none) for a probe, receipt, or MV doc."""
    if not isinstance(probe_or_doc, Mapping):
        return (False, None, None)
    ca = probe_or_doc.get("cbanet_archive")
    src = ca if isinstance(ca, Mapping) else probe_or_doc
    if not bool(src.get("mounted") if "mounted" in src else src.get("cbanet_archive_mounted", False)):
        return (False, None, None)
    sha = _norm_opt_str(src.get("cbanet_manifest_sha256") or src.get("manifest_sha256"))
    raw_db = _norm_opt_str(src.get("cbanet_db_path") or src.get("db_path")) or (
        str(Path(d) / CBANET_DB_FILENAME) if (d := _norm_opt_str(src.get("cbanet_dir"))) else None
    )
    return (True, sha, _resolve_regular_file(raw_db) or raw_db)

def cbanet_mv_fingerprint_token(probe: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Return deterministic MV fingerprint token covering manifest SHA, mount status, db_path, and dir."""
    if not isinstance(probe, Mapping):
        return None
    if not probe.get("cbanet_archive_mounted"):
        st = str(probe.get("mount_status") or "NOT_FOUND")
        return None if st == "NOT_FOUND" else f"unmounted:{st}"
    return f"{probe.get('cbanet_manifest_sha256') or ''}|{probe.get('cbanet_db_path') or ''}|{probe.get('cbanet_dir') or ''}"

def _read_prev_mv_cbanet_archive(prev_output_dir: Optional[Path | str], prev_mv_doc: Optional[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    if isinstance(prev_mv_doc, Mapping) and isinstance(prev_mv_doc.get("cbanet_archive"), Mapping):
        return prev_mv_doc["cbanet_archive"]
    if prev_output_dir is None:
        return None
    base = Path(prev_output_dir)
    for cand in (base / "staging" / "materialized_analytics_v1.json", base / "shards" / "shared_core" / "materialized_analytics_v1.json", base / "materialized_analytics_v1.json"):
        if not cand.is_symlink() and cand.is_file():
            try:
                parsed = json.loads(cand.read_text(encoding="utf-8"))
                return parsed["cbanet_archive"] if isinstance(parsed, Mapping) and isinstance(parsed.get("cbanet_archive"), Mapping) else None
            except (OSError, UnicodeDecodeError, ValueError):
                return None
    return None

def cbanet_mount_matches_published(
    prev_doc: Optional[Mapping[str, Any]], cur_probe: Optional[Mapping[str, Any]],
    *, prev_output_dir: Optional[Path | str] = None, prev_mv_doc: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Return True iff published mount state + resolved SQLite locator exactly match cur_probe."""
    prev_m, prev_sha, prev_db = cbanet_mount_locator_key(prev_doc)
    cur_m, cur_sha, cur_db = cbanet_mount_locator_key(cur_probe)
    if prev_m != cur_m or prev_sha != cur_sha:
        return False
    mv_ca = _read_prev_mv_cbanet_archive(prev_output_dir, prev_mv_doc)
    if not cur_m:
        return mv_ca is None or not cbanet_mount_locator_key(mv_ca)[0]
    if not (cur_db_res := _resolve_regular_file(cur_db)):
        return False
    if mv_ca is not None:
        mv_m, mv_sha, mv_db = cbanet_mount_locator_key(mv_ca)
        if not mv_m or mv_sha != cur_sha or not _same_existing_path(mv_db, cur_db_res):
            return False
        prev_db = prev_db or mv_db
    if not _same_existing_path(prev_db, cur_db_res):
        return False
    prev_dir = _norm_opt_str((prev_doc or {}).get("cbanet_dir")) if isinstance(prev_doc, Mapping) else None
    cur_dir = _norm_opt_str((cur_probe or {}).get("cbanet_dir")) if isinstance(cur_probe, Mapping) else None
    if prev_dir and cur_dir:
        return (cur_dir_res := _safe_resolve_path(Path(cur_dir))) is not None and _same_existing_path(prev_dir, str(cur_dir_res))
    return True

def extract_cbanet_summary_fields(doc: Optional[Mapping[str, Any]], probe: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Extract canonical Round 4 + fan_pulse summary fields for receipts & checkpoints."""
    ca = doc.get("cbanet_archive") if isinstance(doc, Mapping) and isinstance(doc.get("cbanet_archive"), Mapping) else {}
    fp = doc.get("fan_pulse_index") if isinstance(doc, Mapping) and isinstance(doc.get("fan_pulse_index"), Mapping) else {}
    src = ca if ca else (probe if isinstance(probe, Mapping) else (doc if isinstance(doc, Mapping) else {}))
    mounted = bool(src.get("mounted") if "mounted" in src else src.get("cbanet_archive_mounted", False))
    return {
        "cbanet_archive_mounted": mounted, "cbanet_manifest_sha256": src.get("cbanet_manifest_sha256") if mounted else None,
        "cbanet_db_path": _norm_opt_str(src.get("cbanet_db_path")) if mounted else None,
        "cbanet_dir": _norm_opt_str(src.get("cbanet_dir")) if mounted else None,
        "cbanet_subsystem_match_counts": _normalize_subsystem_counts_map(src.get("cbanet_subsystem_match_counts")),
        "cbanet_cross_person_trajectory_count": int(src.get("cbanet_cross_person_trajectory_count") or 0) if mounted else 0,
        "fan_pulse_count": int((fp.get("count") if fp else (doc.get("fan_pulse_count") if isinstance(doc, Mapping) else 0)) or 0),
    }

def build_cbanet_mv_state(
    staging_dir: Path, instance_dir: Path | str, cbanet_snapshot_dir: Optional[Path | str],
    cbanet_probe: Mapping[str, Any], prev_mat_doc: Optional[Mapping[str, Any]],
    engine_version: str, sanitize_fn: Callable[[Any, str], Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build or reuse cbanet_archive projection and fan_pulse_index for materialized_views."""
    cbanet_proj_san: Optional[Dict[str, Any]] = None
    if isinstance(prev_mat_doc, Mapping) and isinstance((prev_ca := prev_mat_doc.get("cbanet_archive")), Mapping):
        if (prev_mat_doc.get("engine_version") == engine_version and prev_ca.get("projection_version") == CBANET_PROJECTION_VERSION
                and prev_ca.get("mount_status") == cbanet_probe.get("mount_status") and cbanet_mount_matches_published(prev_ca, cbanet_probe)):
            cbanet_proj_san = dict(prev_ca)
    if cbanet_proj_san is None:
        proj = build_cbanet_multi_projection(instance_dir=instance_dir, cbanet_snapshot_dir=cbanet_snapshot_dir, precomputed_probe=cbanet_probe)
        cbanet_proj_san = sanitize_fn(proj, "public")
    fp_rows = load_fan_pulse_rows(staging_dir) or (load_fan_pulse_rows(instance_dir) if Path(instance_dir) != staging_dir else [])
    return cbanet_proj_san, sanitize_fn(build_fan_pulse_index(fp_rows), "public")
