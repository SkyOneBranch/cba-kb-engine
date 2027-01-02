"""Sub-200ms unchanged-batch hard short-circuit for CLI, systemd, and API (REQ-294 ENG-294-E1).

100% Python stdlib. Computes a fast (<30ms) deterministic snapshot fingerprint and
fail-closed eligibility check against ``previous_output_dir/refresh_receipt.json``
before loading full business tables.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "check_unchanged_batch_short_circuit",
    "compute_history_dirs_fingerprint",
    "compute_source_snapshot_fingerprint",
]

_LARGE_FILE_SHA_THRESHOLD = 4 * 1024 * 1024
_BOUNDARY_SLICE = 65536
_MV_HEADER_FAST_THRESHOLD = 2 * 1024 * 1024
_MV_HEADER_SLICE_BYTES = 16384


def _validate_mv_header_fast(
    mv_path: Path, expected_schema: str, expected_impl_version: str,
) -> Tuple[bool, Optional[Mapping[str, Any]]]:
    """Validate materialized_analytics_v1.json header via 16KB slice when >2 MiB (R1-5)."""
    try:
        st = mv_path.stat(follow_symlinks=False)
    except OSError:
        return False, None
    if st.st_size > _MV_HEADER_FAST_THRESHOLD:
        try:
            with mv_path.open("rb") as fh:
                head = fh.read(_MV_HEADER_SLICE_BYTES).decode("utf-8", errors="ignore")
            schema_ok = bool(re.search(r'"schema"\s*:\s*"' + re.escape(expected_schema) + r'"', head))
            ver_ok = bool(re.search(r'"impl_version"\s*:\s*"' + re.escape(expected_impl_version) + r'"', head))
            if schema_ok and ver_ok:
                return True, None
        except OSError:
            return False, None
    try:
        mv_doc = json.loads(mv_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False, None
    if (
        not isinstance(mv_doc, Mapping)
        or not isinstance(mv_doc.get("schema"), str)
        or mv_doc.get("schema") != expected_schema
        or not isinstance(mv_doc.get("impl_version"), str)
        or mv_doc.get("impl_version") != expected_impl_version
    ):
        return False, None
    return True, mv_doc


def _fast_manifest_sqlite_reuse(
    leaf: Optional[Path],
    *,
    db_filename: str,
    manifest_filename: str,
    expected_manifest_sha: str,
) -> Optional[Tuple[Path, Path, str, Mapping[str, Any]]]:
    """Reuse already-verified cold SQLite mount in <1ms when manifest SHA matches & header is non-WAL (R1-5)."""
    if leaf is None or not expected_manifest_sha:
        return None
    db_p = leaf / db_filename
    man_p = leaf / manifest_filename
    if db_p.is_symlink() or not db_p.is_file() or man_p.is_symlink() or not man_p.is_file():
        return None
    if Path(f"{db_p}-wal").exists() or Path(f"{db_p}-shm").exists():
        return None
    try:
        db_res = db_p.resolve(strict=True)
        man_res = man_p.resolve(strict=True)
        if not db_res.is_relative_to(leaf) or not man_res.is_relative_to(leaf):
            return None
        if db_res.stat(follow_symlinks=False).st_size < 20:
            return None
        with db_res.open("rb") as fh:
            hdr = fh.read(20)
        if len(hdr) < 20 or hdr[:16] != b"SQLite format 3\x00" or hdr[18] == 2 or hdr[19] == 2:
            return None
        man_bytes = man_res.read_bytes()
        man_sha = hashlib.sha256(man_bytes).hexdigest()
        if man_sha != expected_manifest_sha:
            return None
        man_doc = json.loads(man_bytes.decode("utf-8"))
        if not isinstance(man_doc, Mapping):
            return None
        return leaf, db_res, man_sha, man_doc
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def _probe_mounts_fast_for_short_circuit(
    instance_dir: Optional[Path | str],
    rec_doc: Mapping[str, Any],
    *,
    history_snapshot_dir: Optional[Path | str] = None,
    cbanet_snapshot_dir: Optional[Path | str] = None,
    fiba_snapshot_dir: Optional[Path | str] = None,
    tactical_snapshot_dir: Optional[Path | str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """Fast manifest-reuse probe across all 4 mounted SQLite archives (falls back to full probe on mismatch)."""
    from .cbamatch_tactical_mount import (
        TACTICAL_DB_FILENAME, TACTICAL_MANIFEST_FILENAME,
        discover_approved_tactical_dir, probe_approved_tactical_mount,
    )
    from .cbanet_multi_mount import (
        CBANET_DB_FILENAME, CBANET_MANIFEST_FILENAME,
        discover_approved_cbanet_dir, probe_approved_cbanet_mount,
    )
    from .fiba_national_mount import (
        FIBA_DB_FILENAME, FIBA_MANIFEST_FILENAME,
        discover_approved_fiba_dir, probe_approved_fiba_mount,
    )
    from .historical_mount_bridge import (
        HISTORY_DB_FILENAME, HISTORY_MANIFEST_FILENAME,
        discover_approved_history_dir, probe_approved_history_mount,
    )

    h_leaf = discover_approved_history_dir(instance_dir, history_snapshot_dir=history_snapshot_dir)
    h_exp = str(rec_doc.get("history_manifest_sha256") or "").strip() if rec_doc.get("historical_archive_mounted") else ""
    if h_leaf is None:
        hist_mount: Dict[str, Any] = {"historical_archive_mounted": False, "history_manifest_sha256": None}
    elif (h_fast := _fast_manifest_sqlite_reuse(h_leaf, db_filename=HISTORY_DB_FILENAME, manifest_filename=HISTORY_MANIFEST_FILENAME, expected_manifest_sha=h_exp)) is not None:
        hist_mount = {"historical_archive_mounted": True, "history_manifest_sha256": h_fast[2], "history_dir": str(h_fast[0]), "db_path": str(h_fast[1])}
    else:
        hist_mount = probe_approved_history_mount(instance_dir, history_snapshot_dir=history_snapshot_dir)

    c_leaf = discover_approved_cbanet_dir(instance_dir, cbanet_snapshot_dir=cbanet_snapshot_dir)
    c_exp = str(rec_doc.get("cbanet_manifest_sha256") or "").strip() if rec_doc.get("cbanet_archive_mounted") else ""
    if c_leaf is None:
        cbanet_mount: Dict[str, Any] = {
            "cbanet_archive_mounted": False, "cbanet_manifest_sha256": None,
            "cbanet_db_path": None, "cbanet_dir": None,
            "cbanet_subsystem_match_counts": {}, "cbanet_cross_person_trajectory_count": 0,
        }
    elif (c_fast := _fast_manifest_sqlite_reuse(c_leaf, db_filename=CBANET_DB_FILENAME, manifest_filename=CBANET_MANIFEST_FILENAME, expected_manifest_sha=c_exp)) is not None:
        cbanet_mount = {
            "cbanet_archive_mounted": True, "cbanet_manifest_sha256": c_fast[2],
            "cbanet_dir": str(c_fast[0]), "cbanet_db_path": str(c_fast[1]),
            "cbanet_subsystem_match_counts": dict(rec_doc.get("cbanet_subsystem_match_counts") or {}),
            "cbanet_cross_person_trajectory_count": int(rec_doc.get("cbanet_cross_person_trajectory_count") or 0),
        }
    else:
        cbanet_mount = probe_approved_cbanet_mount(instance_dir, cbanet_snapshot_dir=cbanet_snapshot_dir)

    f_leaf = discover_approved_fiba_dir(instance_dir, fiba_snapshot_dir=fiba_snapshot_dir)
    f_exp = str(rec_doc.get("fiba_manifest_sha256") or "").strip() if rec_doc.get("fiba_archive_mounted") else ""
    if f_leaf is None:
        fiba_mount: Dict[str, Any] = {"fiba_archive_mounted": False, "fiba_manifest_sha256": None, "fiba_db_path": None, "fiba_dir": None}
    elif (f_fast := _fast_manifest_sqlite_reuse(f_leaf, db_filename=FIBA_DB_FILENAME, manifest_filename=FIBA_MANIFEST_FILENAME, expected_manifest_sha=f_exp)) is not None:
        fiba_mount = {
            "fiba_archive_mounted": True, "fiba_manifest_sha256": f_fast[2],
            "fiba_dir": str(f_fast[0]), "fiba_db_path": str(f_fast[1]),
            "fiba_age_group_match_counts": dict(rec_doc.get("fiba_age_group_match_counts") or {}),
            "fiba_format_match_counts": dict(rec_doc.get("fiba_format_match_counts") or {}),
        }
    else:
        fiba_mount = probe_approved_fiba_mount(instance_dir, fiba_snapshot_dir=fiba_snapshot_dir)

    t_leaf = discover_approved_tactical_dir(instance_dir, tactical_snapshot_dir=tactical_snapshot_dir)
    t_exp = str(rec_doc.get("tactical_manifest_sha256") or "").strip() if rec_doc.get("tactical_archive_mounted") else ""
    if t_leaf is None:
        tactical_mount: Dict[str, Any] = {"tactical_archive_mounted": False, "tactical_manifest_sha256": None, "tactical_db_path": None, "tactical_dir": None, "tactical_match_count": 0}
    elif (t_fast := _fast_manifest_sqlite_reuse(t_leaf, db_filename=TACTICAL_DB_FILENAME, manifest_filename=TACTICAL_MANIFEST_FILENAME, expected_manifest_sha=t_exp)) is not None:
        tactical_mount = {
            "tactical_archive_mounted": True, "tactical_manifest_sha256": t_fast[2],
            "tactical_dir": str(t_fast[0]), "tactical_db_path": str(t_fast[1]),
            "tactical_match_count": int(rec_doc.get("tactical_match_count") or 0),
        }
    else:
        tactical_mount = probe_approved_tactical_mount(instance_dir, tactical_snapshot_dir=tactical_snapshot_dir)

    return hist_mount, cbanet_mount, fiba_mount, tactical_mount


def _safe_regular_file_inside(path: Path, root_res: Path) -> Optional[Path]:
    """Return resolved Path iff path is a regular non-symlink file contained inside root_res."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        res = path.resolve(strict=True)
    except OSError:
        return None
    if not res.is_relative_to(root_res):
        return None
    return res


def _fast_file_digest_token(path: Path) -> str:
    """Compute a fast deterministic digest token for snapshot files (full SHA-256 <= 4MB)."""
    st = path.stat(follow_symlinks=False)
    size = st.st_size
    if size <= _LARGE_FILE_SHA_THRESHOLD:
        return f"sha256:{size}:{hashlib.sha256(path.read_bytes()).hexdigest()}"
    with path.open("rb") as fh:
        head = fh.read(_BOUNDARY_SLICE)
        if size > _BOUNDARY_SLICE:
            fh.seek(max(0, size - _BOUNDARY_SLICE))
            tail = fh.read(_BOUNDARY_SLICE)
        else:
            tail = b""
    h_head = hashlib.sha256(head).hexdigest()
    h_tail = hashlib.sha256(tail).hexdigest()
    return f"fast:{size}:{st.st_mtime_ns}:{h_head}:{h_tail}"


def _resolve_snapshot_root(instance_dir: Path | str) -> Optional[Path]:
    """Resolve two-level or single-level snapshot root without following unsafe targets."""
    raw = Path(instance_dir)
    if not raw.exists() or not raw.is_dir():
        return None
    try:
        root_res = raw.resolve(strict=True)
    except OSError:
        return None
    cur_link = root_res / "current"
    if cur_link.is_symlink() or cur_link.is_dir():
        try:
            cand = cur_link.resolve(strict=True)
            if cand.is_dir() and cand.is_relative_to(root_res):
                return cand
        except OSError:
            pass
    snaps = root_res / "snapshots"
    if snaps.is_dir() and not snaps.is_symlink():
        batch_dirs = sorted(
            (d for d in snaps.iterdir() if d.is_dir() and not d.is_symlink() and d.name.startswith("batch-")),
            key=lambda p: p.name,
        )
        if batch_dirs:
            return batch_dirs[-1].resolve(strict=True)
    return root_res


def compute_source_snapshot_fingerprint(instance_dir: Path | str) -> Optional[Dict[str, Optional[str]]]:
    """Compute <30ms deterministic fingerprint of an approved collector snapshot directory."""
    snap_root = _resolve_snapshot_root(instance_dir)
    if snap_root is None or not snap_root.is_dir():
        return None

    h = hashlib.sha256()
    batch_id: Optional[str] = None
    manifest_sha: Optional[str] = None
    manifest_p = snap_root / "manifest.json"
    if manifest_p.is_file() and not manifest_p.is_symlink():
        try:
            m_bytes = manifest_p.read_bytes()
            manifest_sha = hashlib.sha256(m_bytes).hexdigest()
            m_doc = json.loads(m_bytes.decode("utf-8"))
            if isinstance(m_doc, Mapping) and m_doc.get("batch_id"):
                batch_id = str(m_doc["batch_id"]).strip()
            h.update(b"manifest:")
            h.update(manifest_sha.encode("ascii"))
            h.update(b"\n")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return None
    if not batch_id and snap_root.name.startswith("batch-"):
        batch_id = snap_root.name

    for p in sorted(snap_root.iterdir()):
        if p.is_symlink() or not p.is_file() or p.name == "manifest.json":
            continue
        if p.suffix.lower() in (".json", ".jsonl", ".csv"):
            try:
                tok = _fast_file_digest_token(p)
            except OSError:
                return None
            h.update(p.name.encode("utf-8"))
            h.update(b":")
            h.update(tok.encode("ascii"))
            h.update(b"\n")

    for subname in ("game_logs", "game_logs_by_season", "clubs", "data"):
        sub = snap_root / subname
        if not sub.is_dir() or sub.is_symlink():
            continue
        sub_files = sorted(
            p for p in sub.rglob("*")
            if not p.is_symlink() and p.is_file() and p.suffix.lower() in (".json", ".jsonl", ".csv")
        )
        h.update(f"dir:{subname}:count={len(sub_files)}\n".encode("utf-8"))
        if len(sub_files) <= 50:
            for p in sub_files:
                try:
                    tok = _fast_file_digest_token(p)
                except OSError:
                    return None
                h.update(p.relative_to(snap_root).as_posix().encode("utf-8"))
                h.update(b":")
                h.update(tok.encode("ascii"))
                h.update(b"\n")
        else:
            meta_rows: List[tuple[int, Path]] = []
            for p in sub_files:
                try:
                    st = p.stat(follow_symlinks=False)
                except OSError:
                    return None
                rel = p.relative_to(snap_root).as_posix()
                h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
                meta_rows.append((st.st_mtime_ns, p))
            meta_rows.sort(key=lambda item: (item[0], str(item[1])), reverse=True)
            for _, p in meta_rows[:10]:
                try:
                    tok = _fast_file_digest_token(p)
                except OSError:
                    return None
                h.update(b"newest:")
                h.update(p.relative_to(snap_root).as_posix().encode("utf-8"))
                h.update(b":")
                h.update(tok.encode("ascii"))
                h.update(b"\n")

    return {
        "batch_id": batch_id,
        "source_manifest_sha256": manifest_sha,
        "source_snapshot_fingerprint": h.hexdigest(),
    }


def compute_history_dirs_fingerprint(history_dirs: Sequence[Path | str]) -> str:
    """Compute a fast deterministic fingerprint over history_dirs list."""
    if not history_dirs:
        return "none"
    h = hashlib.sha256()
    for raw in history_dirs:
        p = Path(raw)
        try:
            res = str(p.resolve(strict=True))
        except OSError:
            res = str(p)
        h.update(res.encode("utf-8"))
        h.update(b"\n")
        man = p / "manifest.json"
        if man.is_file() and not man.is_symlink():
            try:
                h.update(hashlib.sha256(man.read_bytes()).hexdigest().encode("ascii"))
            except OSError:
                pass
        h.update(b"\n")
    return h.hexdigest()


def check_unchanged_batch_short_circuit(
    instance_dir: Path | str,
    previous_output_dir: Optional[Path | str],
    *,
    current_engine_version: str,
    history_dirs: Sequence[Path | str] = (),
    history_snapshot_dir: Optional[Path | str] = None,
    cbanet_snapshot_dir: Optional[Path | str] = None,
    fiba_snapshot_dir: Optional[Path | str] = None,
    tactical_snapshot_dir: Optional[Path | str] = None,
    reference_year: int = 2026,
    local_archive_viewer: bool = True,
    reject_synthetic_stubs: bool = True,
    build_single_bundle: bool = True,
    enforce_production_floors: bool = False,
    counter_baselines: Optional[Mapping[str, int]] = None,
    force_rebuild: bool = False,
    require_canonical_batch_id: bool = False,
) -> Optional[Dict[str, Any]]:
    """Fail-closed sub-200ms check for unchanged approved snapshot + identical engine/MV versions."""
    t0 = time.monotonic()
    if force_rebuild or not previous_output_dir:
        return None
    pdir = Path(previous_output_dir)
    if pdir.is_symlink() or not pdir.is_dir():
        return None
    try:
        pdir_res = pdir.resolve(strict=True)
    except OSError:
        return None

    rec_path = _safe_regular_file_inside(pdir_res / "refresh_receipt.json", pdir_res)
    shards_dir = pdir_res / "shards"
    staging_dir = pdir_res / "staging"
    if rec_path is None or shards_dir.is_symlink() or not shards_dir.is_dir() or staging_dir.is_symlink() or not staging_dir.is_dir():
        return None

    from .materialized_views import MATERIALIZED_VIEWS_FILENAME, MATERIALIZED_VIEWS_IMPL_VERSION, MATERIALIZED_VIEWS_SCHEMA

    man_path = _safe_regular_file_inside(shards_dir / "shard_manifest.json", pdir_res)
    mv_path = _safe_regular_file_inside(staging_dir / MATERIALIZED_VIEWS_FILENAME, pdir_res)
    if man_path is None or mv_path is None:
        return None

    try:
        rec_doc = json.loads(rec_path.read_text(encoding="utf-8"))
        man_raw = man_path.read_bytes()
        man_doc = json.loads(man_raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(rec_doc, Mapping) or not isinstance(man_doc, Mapping):
        return None

    mv_ok, mv_doc = _validate_mv_header_fast(mv_path, MATERIALIZED_VIEWS_SCHEMA, str(MATERIALIZED_VIEWS_IMPL_VERSION))
    if not mv_ok:
        return None

    if (rec_doc.get("replacement") or {}).get("stage") != "CONFIRMED":
        return None
    if rec_doc.get("semantic_invariants_passed") is not True or int(rec_doc.get("semantic_invariant_violations") or 0) != 0:
        return None
    if str(rec_doc.get("engine_version") or "") != str(current_engine_version):
        return None
    if str(rec_doc.get("materialized_views_impl_version") or "") != str(MATERIALIZED_VIEWS_IMPL_VERSION):
        return None
    if rec_doc.get("reference_year") != reference_year:
        return None
    if bool(rec_doc.get("local_archive_viewer", True)) != bool(local_archive_viewer):
        return None
    if reject_synthetic_stubs and rec_doc.get("reject_synthetic_stubs") is False:
        return None
    if enforce_production_floors and not bool(rec_doc.get("enforce_production_floors")):
        return None
    if build_single_bundle and not (pdir_res / "instance_bundle.tar.gz").is_file():
        return None

    src_fp = compute_source_snapshot_fingerprint(instance_dir)
    if not src_fp:
        return None
    if require_canonical_batch_id:
        _bid = src_fp.get("batch_id")
        if not (isinstance(_bid, str) and _bid.startswith("batch-") and bool(src_fp.get("source_manifest_sha256"))):
            return None
    prev_fp = str(rec_doc.get("source_snapshot_fingerprint") or "").strip()
    if not prev_fp or prev_fp != src_fp["source_snapshot_fingerprint"]:
        return None
    if src_fp["batch_id"] and str((rec_doc.get("inputs") or {}).get("batch_id") or rec_doc.get("batch_id") or "") != src_fp["batch_id"]:
        return None
    if src_fp["source_manifest_sha256"]:
        prev_man_sha = str(rec_doc.get("source_manifest_sha256") or (rec_doc.get("inputs") or {}).get("source_manifest_sha256") or "")
        if prev_man_sha != src_fp["source_manifest_sha256"]:
            return None

    hist_fp = compute_history_dirs_fingerprint(history_dirs)
    if str(rec_doc.get("history_dirs_fingerprint") or "") != hist_fp:
        return None

    from .cbamatch_tactical_mount import extract_tactical_summary_fields, tactical_mount_matches_published
    from .cbanet_multi_mount import cbanet_mount_matches_published
    from .fiba_national_mount import extract_fiba_summary_fields, fiba_mount_matches_published

    hist_mount, cbanet_mount, fiba_mount, tactical_mount = _probe_mounts_fast_for_short_circuit(
        instance_dir,
        rec_doc,
        history_snapshot_dir=history_snapshot_dir,
        cbanet_snapshot_dir=cbanet_snapshot_dir,
        fiba_snapshot_dir=fiba_snapshot_dir,
        tactical_snapshot_dir=tactical_snapshot_dir,
    )
    if bool(rec_doc.get("historical_archive_mounted", False)) != bool(hist_mount["historical_archive_mounted"]):
        return None
    if str(rec_doc.get("history_manifest_sha256") or "") != str(hist_mount.get("history_manifest_sha256") or ""):
        return None

    _cb_prev_dir = pdir_res if (mv_doc is not None or (cbanet_mount.get("cbanet_archive_mounted") and not rec_doc.get("cbanet_db_path"))) else None
    if not cbanet_mount_matches_published(rec_doc, cbanet_mount, prev_output_dir=_cb_prev_dir, prev_mv_doc=mv_doc):
        return None
    if not fiba_mount_matches_published(rec_doc, fiba_mount):
        return None
    if not tactical_mount_matches_published(rec_doc, tactical_mount):
        return None
    from .milestone_calibration_bridge import calibration_matches_published, probe_career_calibration_ledger
    cal_probe = probe_career_calibration_ledger(instance_dir, history_snapshot_dir=history_snapshot_dir)
    if not calibration_matches_published(rec_doc, cal_probe):
        return None

    if counter_baselines or enforce_production_floors:
        inv_path = _safe_regular_file_inside(pdir_res / "semantic_invariant_report.json", pdir_res)
        if inv_path is None:
            return None
        try:
            inv_doc = json.loads(inv_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (
            not isinstance(inv_doc, Mapping)
            or inv_doc.get("passed") is not True
            or int(inv_doc.get("total_violations") or 0) != 0
            or bool(inv_doc.get("counter_lock_failures"))
        ):
            return None
        if counter_baselines:
            metrics = inv_doc.get("counter_metrics") or {}
            for k, v in counter_baselines.items():
                if isinstance(v, int) and int(metrics.get(k, 0)) < v:
                    return None

    reused_gen_id = str(
        rec_doc.get("generation_id")
        or f"gen-{hashlib.sha256(man_raw).hexdigest()[:12]}"
    )
    elapsed_ms = max(1, int(round((time.monotonic() - t0) * 1000)))
    return {
        "schema": rec_doc.get("schema") or "cba-kb.refresh-receipt.v1",
        "engine_version": str(current_engine_version),
        "materialized_views_impl_version": str(MATERIALIZED_VIEWS_IMPL_VERSION),
        "release_id": rec_doc.get("release_id") or f"v{current_engine_version}",
        "observed_until": rec_doc.get("observed_until"),
        "batch_id": src_fp["batch_id"],
        "source_manifest_sha256": src_fp["source_manifest_sha256"],
        "source_snapshot_fingerprint": src_fp["source_snapshot_fingerprint"],
        "history_dirs_fingerprint": hist_fp,
        "historical_archive_mounted": bool(hist_mount["historical_archive_mounted"]),
        "history_manifest_sha256": hist_mount.get("history_manifest_sha256"),
        "cbanet_archive_mounted": bool(cbanet_mount["cbanet_archive_mounted"]),
        "cbanet_manifest_sha256": cbanet_mount.get("cbanet_manifest_sha256"),
        "cbanet_db_path": cbanet_mount.get("cbanet_db_path") if cbanet_mount["cbanet_archive_mounted"] else None,
        "cbanet_dir": cbanet_mount.get("cbanet_dir") if cbanet_mount["cbanet_archive_mounted"] else None,
        "cbanet_subsystem_match_counts": dict(cbanet_mount.get("cbanet_subsystem_match_counts") or {}),
        "cbanet_cross_person_trajectory_count": int(cbanet_mount.get("cbanet_cross_person_trajectory_count") or 0),
        "fan_pulse_count": int(rec_doc.get("fan_pulse_count") or 0),
        **extract_fiba_summary_fields(rec_doc, fiba_mount),
        **extract_tactical_summary_fields(rec_doc, tactical_mount),
        "career_calibration_ledger_sha256": cal_probe.get("sha256"),
        "career_calibration_entry_count": int(cal_probe.get("entry_count") or 0),
        "refresh_kind": "noop_same_batch_short_circuit",
        "noop_business_short_circuit": True,
        "reused_generation_id": reused_gen_id,
        "reused_output_dir": str(pdir_res),
        "semantic_invariants_passed": True,
        "semantic_invariant_violations": 0,
        "audit_passed": True,
        "materialized_views_reused": True,
        "shard_manifest_sha256": rec_doc.get("shard_manifest_sha256") or hashlib.sha256(man_raw).hexdigest(),
        "stage_timings_ms": {
            "same_batch_short_circuit_ms": elapsed_ms,
            "total_ms": elapsed_ms,
        },
    }
