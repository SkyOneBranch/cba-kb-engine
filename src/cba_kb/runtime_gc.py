"""Safe runtime directory GC with 5-layer whitelist and dry-run default (REQ-269 M4).

100% Python stdlib.
Never deletes symlinks or their resolved targets, ``approved``, ``snapshots``,
``v260_shards``, ``briefing_state``, ``engine_current``, ``seed_*``, recent N
refresh generations, recent M backups, or foreign/collector/unknown directories.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any, Dict, List, Optional, Set, Tuple

_CORE_PROTECTED_NAMES = frozenset({
    "approved",
    "snapshots",
    "v260_shards",
    "briefing_state",
    "engine_current",
})
_REFRESH_OUT_RE = re.compile(r"^v[0-9A-Za-z._-]+_refresh_out$")
_BACKUP_DIR_RE = re.compile(r"^(?:v[0-9A-Za-z._-]+_refresh_out|v260_shards)\.bak_.*$")
_LEGACY_COLLECTOR_RE = re.compile(r"^v0\d+(?:[._-].*)?$")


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


def _collect_symlink_protected_top_names(runtime_dir: Path) -> Set[str]:
    protected: Set[str] = set()
    runtime_resolved = runtime_dir.resolve()

    def _mark_path(p: Path) -> None:
        try:
            rel = p.relative_to(runtime_dir)
            if rel.parts:
                protected.add(rel.parts[0])
        except ValueError:
            pass
        try:
            rel_res = p.resolve().relative_to(runtime_resolved)
            if rel_res.parts:
                protected.add(rel_res.parts[0])
        except (OSError, ValueError):
            pass

    for root, dirs, files in os.walk(runtime_dir, topdown=True, followlinks=False):
        root_p = Path(root)
        for name in list(dirs) + list(files):
            candidate = root_p / name
            if candidate.is_symlink():
                _mark_path(candidate)
        # Do not descend too deep into large shard trees; 2 levels covers approved/current, etc.
        try:
            depth = len(root_p.relative_to(runtime_dir).parts)
        except ValueError:
            depth = 0
        if depth >= 2:
            dirs[:] = []
    return protected


def prune_instance_runtime(
    runtime_dir: Path | str,
    *,
    keep_generations: int = 3,
    keep_backups: int = 2,
    apply: bool = False,
    include_legacy_collector_dirs: bool = False,
) -> Dict[str, Any]:
    """Safely prune stale refresh_out and .bak_* directories under runtime_dir."""
    if int(keep_generations) < 1:
        raise ValueError("KEEP_GENERATIONS_MIN_1")
    if int(keep_backups) < 0:
        raise ValueError("KEEP_BACKUPS_MIN_0")

    root = Path(runtime_dir)
    if not root.is_dir() or root.is_symlink():
        raise ValueError("RUNTIME_DIR_NOT_FOUND")

    symlink_protected = _collect_symlink_protected_top_names(root)
    children = sorted(root.iterdir(), key=lambda p: p.name)

    generations: List[Tuple[Tuple[float, float, str], Path]] = []
    backups: List[Tuple[Tuple[float, str], Path]] = []
    entries_by_name: Dict[str, Dict[str, Any]] = {}

    for entry in children:
        name = entry.name
        if (
            entry.is_symlink()
            or name in symlink_protected
            or name in _CORE_PROTECTED_NAMES
            or name.startswith("seed_")
        ):
            reason = "symlink_or_target" if (entry.is_symlink() or name in symlink_protected) else "core_protected"
            entries_by_name[name] = {"name": name, "action": "PROTECTED", "reason": reason}
            continue

        if _REFRESH_OUT_RE.match(name) and entry.is_dir():
            mtime = entry.stat().st_mtime
            rec_ts = _receipt_epoch(entry)
            sort_key = (rec_ts if rec_ts is not None else mtime, mtime, name)
            generations.append((sort_key, entry))
            continue

        if _BACKUP_DIR_RE.match(name) and entry.is_dir():
            mtime = entry.stat().st_mtime
            backups.append(((mtime, name), entry))
            continue

        if include_legacy_collector_dirs and _LEGACY_COLLECTOR_RE.match(name) and entry.is_dir():
            entries_by_name[name] = {
                "name": name,
                "action": "CANDIDATE_DELETE",
                "reason": "legacy_collector_dir_opted_in",
            }
            continue

        entries_by_name[name] = {
            "name": name,
            "action": "SKIPPED_FOREIGN_DOMAIN",
            "reason": "collector_or_unrecognized_entry",
        }

    generations.sort(key=lambda item: item[0], reverse=True)
    for idx, (_, entry) in enumerate(generations):
        if idx < int(keep_generations):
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

    deleted: List[str] = []
    if apply:
        for name, item in sorted(entries_by_name.items()):
            if item["action"] != "CANDIDATE_DELETE":
                continue
            target = root / name
            if target.is_symlink() or not target.exists():
                continue
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
            item["deleted"] = True
            deleted.append(name)

    ordered_entries = [entries_by_name[k] for k in sorted(entries_by_name)]
    summary = {
        "total": len(ordered_entries),
        "protected": sum(1 for e in ordered_entries if e["action"] == "PROTECTED"),
        "keep_recent": sum(1 for e in ordered_entries if e["action"] == "KEEP_RECENT"),
        "candidate_delete": sum(1 for e in ordered_entries if e["action"] == "CANDIDATE_DELETE"),
        "skipped_foreign": sum(1 for e in ordered_entries if e["action"].startswith("SKIPPED_FOREIGN")),
        "deleted": len(deleted),
    }
    return {
        "runtime_dir": str(root),
        "applied": bool(apply),
        "keep_generations": int(keep_generations),
        "keep_backups": int(keep_backups),
        "deleted": deleted,
        "summary": summary,
        "entries": ordered_entries,
    }
