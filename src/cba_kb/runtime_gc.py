"""Safe runtime directory GC with 5-layer whitelist and dry-run default (REQ-269 M4).

100% Python stdlib.
Never deletes symlinks or their resolved targets (at any depth, using atomic
rename-tombstone + post-rename re-verification + rollback under flock),
``approved``, ``snapshots``, ``v260_shards``, ``briefing_state``,
``engine_current``, ``seed_*``, recent N valid refresh generations, explicit/
pinned ledger predecessors, recent M backups, or foreign/collector directories.
"""
from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .refresh_stages.freshness_and_noop import (
    _is_valid_ledger_dir,
    _parse_iso_epoch,
    _resolve_ledger_previous_dir,
)

_CORE_PROTECTED_NAMES = frozenset({
    "approved",
    "snapshots",
    "v260_shards",
    "briefing_state",
    "engine_current",
})
_REFRESH_OUT_RE = re.compile(r"^(?!.*\.bak_)(?:v[0-9A-Za-z._-]+_refresh_out|engine_gen_[0-9A-Za-z._-]+)$")
_BACKUP_DIR_RE = re.compile(r"^(?:v[0-9A-Za-z._-]+_refresh_out|engine_gen_[0-9A-Za-z._-]+|v260_shards)\.bak_.*$")
_LEGACY_COLLECTOR_RE = re.compile(r"^v0\d+(?:[._-].*)?$")
_COLLECTOR_MARKERS = (
    "collector_state.json",
    "collector_shard_manifest.json",
    "runs",
    "runs.jsonl",
    "collector_receipt.json",
)
_PINNED_PREDECESSORS_FILE = ".gc_pinned_predecessors.json"


def _receipt_epoch(entry: Path) -> Optional[float]:
    receipt = entry / "refresh_receipt.json"
    if not receipt.is_file() or receipt.is_symlink():
        return None
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    raw = str(data.get("generated_at") or data.get("updated_at") or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _collect_symlink_protected_top_names(runtime_dir: Path) -> Tuple[Set[str], bool]:
    """Scan all depths under runtime_dir for symlinks and return (protected_top_names, scan_incomplete)."""
    protected: Set[str] = set()
    scan_incomplete = False
    try:
        runtime_resolved = runtime_dir.resolve()
    except OSError:
        return protected, True

    def _record_under_root(candidate_path: Path) -> None:
        try:
            rel = candidate_path.relative_to(runtime_dir)
            if rel.parts:
                protected.add(rel.parts[0])
        except ValueError:
            pass
        try:
            rel_res = candidate_path.relative_to(runtime_resolved)
            if rel_res.parts:
                protected.add(rel_res.parts[0])
        except ValueError:
            pass

    def _mark_path(p: Path) -> None:
        nonlocal scan_incomplete
        _record_under_root(p)
        try:
            raw_link = os.readlink(p)
            link_target = Path(raw_link) if os.path.isabs(raw_link) else (p.parent / raw_link)
            normalized_target = Path(os.path.normpath(str(link_target)))
            _record_under_root(normalized_target)
            _record_under_root(p.resolve(strict=False))
        except OSError:
            scan_incomplete = True

    def _on_walk_error(_err: OSError) -> None:
        nonlocal scan_incomplete
        scan_incomplete = True

    for root, dirs, files in os.walk(
        runtime_dir,
        topdown=True,
        followlinks=False,
        onerror=_on_walk_error,
    ):
        root_p = Path(root)
        for name in list(dirs) + list(files):
            candidate = root_p / name
            if candidate.is_symlink():
                _mark_path(candidate)
    return protected, scan_incomplete


def _collect_pinned_predecessors(
    runtime_dir: Path,
    protect_dirs: Sequence[Path | str] = (),
    *,
    active_targets: Sequence[str] = (),
) -> Set[str]:
    pinned: Set[str] = set()
    try:
        runtime_resolved = runtime_dir.resolve()
    except OSError:
        return pinned

    pin_file = runtime_dir / _PINNED_PREDECESSORS_FILE
    if pin_file.is_file() and not pin_file.is_symlink():
        try:
            data = json.loads(pin_file.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                edges = data.get("edges") if isinstance(data.get("edges"), Mapping) else {}
                matched_active = False
                for act in active_targets or ():
                    pred = edges.get(act)
                    if isinstance(pred, str) and pred.strip():
                        pinned.add(pred.strip())
                        matched_active = True
                if not matched_active:
                    lp = data.get("latest_predecessor")
                    if isinstance(lp, str) and lp.strip():
                        pinned.add(lp.strip())
            elif isinstance(data, list):
                clean_items = [str(item).strip() for item in data if isinstance(item, str) and str(item).strip()]
                if clean_items:
                    pinned.add(clean_items[-1])
        except (OSError, ValueError):
            pass

    for raw in protect_dirs or ():
        p = Path(raw)
        try:
            rel = p.resolve(strict=False).relative_to(runtime_resolved)
            if rel.parts:
                pinned.add(rel.parts[0])
        except (OSError, ValueError):
            pass
    return pinned


def _is_engine_owned_legacy_dir(entry: Path) -> bool:
    """Return True only if entry has clear Engine publication artifacts and zero Collector markers."""
    if not entry.is_dir() or entry.is_symlink():
        return False
    for marker in _COLLECTOR_MARKERS:
        if (entry / marker).exists() or (entry / marker).is_symlink():
            return False
    has_receipt = (entry / "refresh_receipt.json").is_file() and not (entry / "refresh_receipt.json").is_symlink()
    has_pub = (
        ((entry / "published_projection_view.json").is_file() and not (entry / "published_projection_view.json").is_symlink())
        or ((entry / "shards" / "shard_manifest.json").is_file() and not (entry / "shards" / "shard_manifest.json").is_symlink())
    )
    return has_receipt and has_pub


def _is_refresh_lock_held(runtime_dir: Path, name: str) -> bool:
    lock_path = runtime_dir / f".{name}.refresh-lock"
    if not lock_path.exists() or lock_path.is_symlink():
        return False
    try:
        fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        with os.fdopen(fd, "rb") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh, fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True
    except OSError:
        return False


def prune_instance_runtime(
    runtime_dir: Path | str,
    *,
    keep_generations: int = 3,
    keep_backups: int = 2,
    apply: bool = False,
    include_legacy_collector_dirs: bool = False,
    protect_dirs: Sequence[Path | str] = (),
) -> Dict[str, Any]:
    """Safely prune stale refresh_out and .bak_* directories under runtime_dir."""
    if int(keep_generations) < 1:
        raise ValueError("KEEP_GENERATIONS_MIN_1")
    if int(keep_backups) < 0:
        raise ValueError("KEEP_BACKUPS_MIN_0")

    root = Path(runtime_dir)
    if not root.is_dir() or root.is_symlink():
        raise ValueError("RUNTIME_DIR_NOT_FOUND")

    symlink_protected, scan_incomplete = _collect_symlink_protected_top_names(root)
    active_refresh_targets = sorted(n for n in symlink_protected if _REFRESH_OUT_RE.match(n))
    pinned_predecessors = _collect_pinned_predecessors(
        root,
        protect_dirs=protect_dirs,
        active_targets=active_refresh_targets,
    )
    children = sorted(
        (p for p in root.iterdir() if not p.name.startswith(".")),
        key=lambda p: p.name,
    )
    probe_sentinel = root / ".gc_ledger_probe_sentinel"
    active_ledger_prev = _resolve_ledger_previous_dir(probe_sentinel, root / ".nonexistent_tx_prev", None)
    active_ledger_prev_name: Optional[str] = None
    if active_ledger_prev is not None:
        try:
            if active_ledger_prev.parent.resolve() == root.resolve():
                active_ledger_prev_name = active_ledger_prev.name
        except OSError:
            pass

    valid_generations: List[Tuple[Tuple[float, float, str], Path]] = []
    incomplete_generations: List[Tuple[Tuple[float, float, str], Path]] = []
    backups: List[Tuple[Tuple[float, str], Path]] = []
    entries_by_name: Dict[str, Dict[str, Any]] = {}

    for entry in children:
        name = entry.name
        is_refresh_gen_dir = bool(not entry.is_symlink() and _REFRESH_OUT_RE.match(name) and entry.is_dir())
        if not is_refresh_gen_dir and (
            entry.is_symlink()
            or name in symlink_protected
            or name in pinned_predecessors
            or name in _CORE_PROTECTED_NAMES
            or name.startswith("seed_")
        ):
            if entry.is_symlink() or name in symlink_protected:
                reason = "symlink_or_target"
            elif name in pinned_predecessors:
                reason = "pinned_ledger_predecessor"
            else:
                reason = "core_protected"
            entries_by_name[name] = {"name": name, "action": "PROTECTED", "reason": reason}
            continue

        if is_refresh_gen_dir:
            mtime = entry.stat().st_mtime
            valid_info = (
                _is_valid_ledger_dir(entry, probe_sentinel.resolve(strict=False))
                if (name.startswith("v2") or name.startswith("engine_gen_"))
                else None
            )
            if valid_info is not None:
                _, cp_obj, cand_mtime = valid_info
                freshness = cp_obj.get("freshness") if isinstance(cp_obj.get("freshness"), Mapping) else {}
                cp_ts = _parse_iso_epoch(cp_obj.get("refreshed_at") or freshness.get("checked_at"))
                primary_ts = cp_ts if cp_ts is not None else cand_mtime
                valid_generations.append(((primary_ts, cand_mtime, name), entry))
            else:
                rec_ts = _receipt_epoch(entry)
                incomplete_generations.append(((rec_ts if rec_ts is not None else mtime, mtime, name), entry))
            continue

        if _BACKUP_DIR_RE.match(name) and entry.is_dir():
            mtime = entry.stat().st_mtime
            backups.append(((mtime, name), entry))
            continue

        if include_legacy_collector_dirs and _LEGACY_COLLECTOR_RE.match(name) and entry.is_dir():
            if _is_engine_owned_legacy_dir(entry):
                entries_by_name[name] = {
                    "name": name,
                    "action": "CANDIDATE_DELETE",
                    "reason": "legacy_engine_owned_dir_opted_in",
                }
            else:
                entries_by_name[name] = {
                    "name": name,
                    "action": "SKIPPED_FOREIGN_DOMAIN",
                    "reason": "collector_owned_directory_protected",
                }
            continue

        entries_by_name[name] = {
            "name": name,
            "action": "SKIPPED_FOREIGN_DOMAIN",
            "reason": "collector_or_unrecognized_entry",
        }

    if valid_generations:
        valid_generations.sort(key=lambda item: item[0], reverse=True)
        for idx, (_, entry) in enumerate(valid_generations):
            if entry.name in symlink_protected:
                entries_by_name[entry.name] = {
                    "name": entry.name,
                    "action": "PROTECTED",
                    "reason": "symlink_or_target",
                }
            elif entry.name in pinned_predecessors:
                entries_by_name[entry.name] = {
                    "name": entry.name,
                    "action": "PROTECTED",
                    "reason": "pinned_ledger_predecessor",
                }
            elif idx < int(keep_generations):
                entries_by_name[entry.name] = {
                    "name": entry.name,
                    "action": "KEEP_RECENT",
                    "reason": f"recent_valid_generation_rank_{idx + 1}",
                }
            else:
                entries_by_name[entry.name] = {
                    "name": entry.name,
                    "action": "CANDIDATE_DELETE",
                    "reason": f"stale_valid_generation_rank_{idx + 1}",
                }
        for _, entry in incomplete_generations:
            if entry.name in symlink_protected:
                entries_by_name[entry.name] = {
                    "name": entry.name,
                    "action": "PROTECTED",
                    "reason": "symlink_or_target",
                }
            elif entry.name in pinned_predecessors:
                entries_by_name[entry.name] = {
                    "name": entry.name,
                    "action": "PROTECTED",
                    "reason": "pinned_ledger_predecessor",
                }
            else:
                entries_by_name[entry.name] = {
                    "name": entry.name,
                    "action": "CANDIDATE_DELETE",
                    "reason": "incomplete_generation_superseded_by_valid",
                }
    else:
        incomplete_generations.sort(key=lambda item: item[0], reverse=True)
        for idx, (_, entry) in enumerate(incomplete_generations):
            if entry.name in symlink_protected:
                entries_by_name[entry.name] = {
                    "name": entry.name,
                    "action": "PROTECTED",
                    "reason": "symlink_or_target",
                }
            elif entry.name in pinned_predecessors:
                entries_by_name[entry.name] = {
                    "name": entry.name,
                    "action": "PROTECTED",
                    "reason": "pinned_ledger_predecessor",
                }
            elif idx < int(keep_generations):
                entries_by_name[entry.name] = {
                    "name": entry.name,
                    "action": "KEEP_RECENT",
                    "reason": f"recent_generation_rank_{idx + 1}",
                }
            else:
                entries_by_name[entry.name] = {
                    "name": entry.name,
                    "action": "CANDIDATE_DELETE",
                    "reason": f"stale_generation_rank_{idx + 1}",
                }

    if active_ledger_prev_name and active_ledger_prev_name in entries_by_name:
        if entries_by_name[active_ledger_prev_name]["action"] == "CANDIDATE_DELETE":
            entries_by_name[active_ledger_prev_name] = {
                "name": active_ledger_prev_name,
                "action": "KEEP_RECENT",
                "reason": "active_ledger_predecessor_protected",
            }

    backups.sort(key=lambda item: item[0], reverse=True)
    for idx, (_, entry) in enumerate(backups):
        if idx < int(keep_backups):
            entries_by_name[entry.name] = {
                "name": entry.name,
                "action": "KEEP_RECENT",
                "reason": f"recent_backup_rank_{idx + 1}",
            }
        else:
            entries_by_name[entry.name] = {
                "name": entry.name,
                "action": "CANDIDATE_DELETE",
                "reason": f"stale_backup_rank_{idx + 1}",
            }

    if scan_incomplete:
        for item in entries_by_name.values():
            if item["action"] == "CANDIDATE_DELETE":
                item["action"] = "PROTECTED"
                item["reason"] = "incomplete_reference_scan_fail_closed"

    deleted: List[str] = []
    if apply and not scan_incomplete:
        candidate_names = [
            name for name, item in sorted(entries_by_name.items())
            if item["action"] == "CANDIDATE_DELETE"
        ]
        gc_lock_path = root / ".runtime-gc.lock"
        gc_fd = os.open(gc_lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(gc_fd, "wb") as gc_lock:
            fcntl.flock(gc_lock, fcntl.LOCK_EX)
            for name in candidate_names:
                fresh_protected, fresh_incomplete = _collect_symlink_protected_top_names(root)
                if fresh_incomplete:
                    scan_incomplete = True
                    for rem_name in candidate_names:
                        if rem_name not in deleted and entries_by_name[rem_name]["action"] == "CANDIDATE_DELETE":
                            entries_by_name[rem_name]["action"] = "PROTECTED"
                            entries_by_name[rem_name]["reason"] = "incomplete_reference_scan_fail_closed"
                    break
                if name in fresh_protected:
                    entries_by_name[name]["action"] = "PROTECTED"
                    entries_by_name[name]["reason"] = "symlink_or_target_reverified"
                    continue
                if _is_refresh_lock_held(root, name):
                    entries_by_name[name]["action"] = "PROTECTED"
                    entries_by_name[name]["reason"] = "active_refresh_lock_held"
                    continue
                target = root / name
                if target.is_symlink() or not target.exists():
                    continue
                tombstone = root / f".gc-trash-{name}-{os.getpid()}"
                try:
                    os.rename(target, tombstone)
                except OSError:
                    continue
                post_protected, post_incomplete = _collect_symlink_protected_top_names(root)
                if post_incomplete or name in post_protected:
                    try:
                        os.rename(tombstone, target)
                    except OSError:
                        pass
                    if post_incomplete:
                        scan_incomplete = True
                        for rem_name in candidate_names:
                            if rem_name not in deleted and entries_by_name[rem_name]["action"] == "CANDIDATE_DELETE":
                                entries_by_name[rem_name]["action"] = "PROTECTED"
                                entries_by_name[rem_name]["reason"] = "incomplete_reference_scan_fail_closed"
                        break
                    entries_by_name[name]["action"] = "PROTECTED"
                    entries_by_name[name]["reason"] = "symlink_or_target_reverified"
                    continue
                if tombstone.is_dir() and not tombstone.is_symlink():
                    shutil.rmtree(tombstone)
                elif tombstone.exists():
                    tombstone.unlink()
                entries_by_name[name]["action"] = "DELETED"
                entries_by_name[name]["deleted"] = True
                deleted.append(name)
            if deleted:
                pin_clean_path = root / _PINNED_PREDECESSORS_FILE
                if pin_clean_path.is_file() and not pin_clean_path.is_symlink():
                    try:
                        p_doc = json.loads(pin_clean_path.read_text(encoding="utf-8"))
                        if isinstance(p_doc, Mapping) and isinstance(p_doc.get("edges"), Mapping):
                            new_edges = {
                                ck: pv
                                for ck, pv in p_doc["edges"].items()
                                if isinstance(ck, str) and isinstance(pv, str) and (root / ck).is_dir() and (root / pv).is_dir()
                            }
                            if new_edges != p_doc.get("edges"):
                                updated_pin = dict(p_doc)
                                updated_pin["edges"] = new_edges
                                pin_clean_path.write_text(json.dumps(updated_pin, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    except (OSError, ValueError):
                        pass

    ordered_entries = [entries_by_name[k] for k in sorted(entries_by_name)]
    summary = {
        "total": len(ordered_entries),
        "protected": sum(1 for e in ordered_entries if e["action"] == "PROTECTED"),
        "keep_recent": sum(1 for e in ordered_entries if e["action"] == "KEEP_RECENT"),
        "candidate_delete": sum(1 for e in ordered_entries if e["action"] in ("CANDIDATE_DELETE", "DELETED")),
        "skipped_foreign": sum(1 for e in ordered_entries if e["action"].startswith("SKIPPED_FOREIGN")),
        "deleted": len(deleted),
    }
    return {
        "runtime_dir": str(root),
        "applied": bool(apply),
        "scan_incomplete": scan_incomplete,
        "keep_generations": int(keep_generations),
        "keep_backups": int(keep_backups),
        "deleted": deleted,
        "summary": summary,
        "entries": ordered_entries,
    }
