"""Helper functions for Round 4 cbanet mount & fan_pulse projection (ENG-298-E1 refactor)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .cbanet_multi_mount import (
    CBANET_PROJECTION_VERSION,
    FAN_PULSE_EPISTEMIC_STATUS,
    FAN_PULSE_EVIDENCE_GRADE,
    FAN_PULSE_FILENAMES,
    _FAN_PULSE_ALLOWED_KEYS,
    _RESTRICTED_VISIBILITIES,
    _empty_subsystem_counts,
    _norm_opt_str,
    _resolve_regular_file,
    build_cbanet_multi_projection,
)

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


def _safe_resolve_path(p: Path) -> Optional[Path]:
    try:
        return p.resolve()
    except OSError:
        return None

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
    from . import cbanet_multi_mount as _cmm
    mv_ca = _cmm._read_prev_mv_cbanet_archive(prev_output_dir, prev_mv_doc)
    if not cur_m:
        return mv_ca is None or not cbanet_mount_locator_key(mv_ca)[0]
    if not (cur_db_res := _resolve_regular_file(cur_db)):
        return False
    if mv_ca is not None:
        mv_m, mv_sha, mv_db = cbanet_mount_locator_key(mv_ca)
        if not mv_m or mv_sha != cur_sha or not _cmm._same_existing_path(mv_db, cur_db_res):
            return False
        prev_db = prev_db or mv_db
    if not _cmm._same_existing_path(prev_db, cur_db_res):
        return False
    prev_dir = _norm_opt_str((prev_doc or {}).get("cbanet_dir")) if isinstance(prev_doc, Mapping) else None
    cur_dir = _norm_opt_str((cur_probe or {}).get("cbanet_dir")) if isinstance(cur_probe, Mapping) else None
    if prev_dir and cur_dir:
        return (cur_dir_res := _safe_resolve_path(Path(cur_dir))) is not None and _cmm._same_existing_path(prev_dir, str(cur_dir_res))
    return True


def _normalize_subsystem_counts_map(raw_map: Any) -> Dict[str, int]:
    from .cbanet_multi_mount import _normalize_subsystem_counts_map as _fn
    return _fn(raw_map)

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
