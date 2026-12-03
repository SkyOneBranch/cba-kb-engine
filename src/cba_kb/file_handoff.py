"""Validate the Engine's local immutable snapshot boundary."""
from __future__ import annotations

from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import unicodedata


DIGEST = re.compile(r"[a-f0-9]{64}")
CONTRACT_VERSION_02X = re.compile(r"0\.2\.\d+")
ORIGINAL_SUFFIXES = frozenset({"txt", "json", "pdf", "html", "md", "xml", "csv", "bin"})


def _safe_relative(value: str) -> bool:
    return (
        bool(value) and "\\" not in value and "\x00" not in value
        and ":" not in value and all(part not in ("", ".", "..") for part in value.split("/"))
    )


def pin_snapshot(root: Path) -> Path:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("INVALID_SNAPSHOT_DIRECTORY")
    current = root / "current"
    if not current.is_symlink():
        if current.exists():
            raise ValueError("INVALID_SNAPSHOT_CURRENT")
        return root
    target = os.readlink(current)
    if not _safe_relative(target):
        raise ValueError("INVALID_SNAPSHOT_CURRENT")
    parts = target.split("/")
    if len(parts) > 1 and (
        len(parts) != 2 or parts[0] != "snapshots" or (root / "snapshots").is_symlink()
    ):
        raise ValueError("INVALID_SNAPSHOT_CURRENT")
    batch = root / target
    if batch == current or batch.is_symlink() or not batch.is_dir():
        raise ValueError("INVALID_SNAPSHOT_CURRENT")
    if not (batch / "manifest.json").is_file():
        raise ValueError("SNAPSHOT_MANIFEST_REQUIRED")
    return batch


def snapshot_paths(root: Path, *, exclude=()):
    for dirpath, dirs, files in os.walk(root, onerror=_raise_walk_error):
        directory = Path(dirpath)
        for name in sorted(dirs + files):
            path = directory / name
            if path in exclude:
                if name in dirs:
                    dirs.remove(name)
                continue
            if path.is_symlink():
                raise ValueError("SNAPSHOT_SYMLINK")
            if name in files and path.is_file():
                yield path.relative_to(root).as_posix()


def _raise_walk_error(exc):
    raise exc


def read_member(root: Path, relative: str) -> bytes:
    if not _safe_relative(relative):
        raise ValueError("INVALID_SNAPSHOT_PATH")
    parts = relative.split("/")
    with ExitStack() as opened:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        opened.callback(os.close, directory)
        for part in parts[:-1]:
            directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            opened.callback(os.close, directory)
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("INVALID_SNAPSHOT_MEMBER")
            return handle.read()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("DUPLICATE_SNAPSHOT_MANIFEST_KEY")
        result[key] = value
    return result


def verified_snapshot(root: Path, paths: list[str]) -> tuple[str | None, dict[str, bytes]]:
    if "manifest.json" not in paths:
        return None, {}
    blob = read_member(root, "manifest.json")
    document = json.loads(blob, object_pairs_hook=_unique_object)
    if not isinstance(document, dict):
        raise ValueError("INVALID_SNAPSHOT_MANIFEST")
    if "contract_version" in document:
        cv = document["contract_version"]
        if (
            not isinstance(cv, str)
            or not CONTRACT_VERSION_02X.fullmatch(cv)
            or document.get("batch_id") != root.name
            or "schema_version" in document or "files" in document
        ):
            raise ValueError("INVALID_COLLECTOR_SNAPSHOT_MANIFEST")
        files = document.get("files_sha256")
    elif document.get("schema_version") == "1" and "files_sha256" not in document:
        files = document.get("files")
    else:
        raise ValueError("UNSUPPORTED_SNAPSHOT_MANIFEST")
    if not isinstance(files, dict):
        raise ValueError("INVALID_SNAPSHOT_MANIFEST_FILES")
    names = set()
    for name, digest in files.items():
        normalized = unicodedata.normalize("NFC", name).casefold()
        if (
            not _safe_relative(name) or normalized == "manifest.json" or normalized in names
            or not isinstance(digest, str) or not DIGEST.fullmatch(digest)
        ):
            raise ValueError("INVALID_SNAPSHOT_MANIFEST_MEMBER")
        names.add(normalized)
    listed, present = set(files), set(paths)
    if listed - present or present - listed - {"manifest.json", ".identity-links.lock"}:
        raise ValueError("SNAPSHOT_MANIFEST_FILE_SET_MISMATCH")
    verified = {}
    for name, digest in files.items():
        content = read_member(root, name)
        if sha256(content).hexdigest() != digest:
            raise ValueError("SNAPSHOT_MANIFEST_DIGEST_MISMATCH")
        verified[name] = content
    return sha256(blob).hexdigest(), verified


def legacy_collector_digest(blob: bytes | None) -> str | None:
    if blob is None:
        return None
    document = json.loads(blob, object_pairs_hook=_unique_object)
    if not isinstance(document, dict) or not {"schema", "shared_core", "shards"} <= document.keys():
        raise ValueError("INVALID_COLLECTOR_SHARD_MANIFEST")
    core = {key: document[key] for key in ("schema", "shared_core", "shards")}
    digest = sha256(json.dumps(core, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if document.get("manifest_sha256") != digest:
        raise ValueError("INVALID_COLLECTOR_MANIFEST_DIGEST")
    return digest


def original_digest(relative: str) -> str | None:
    parent, _, name = relative.rpartition("/")
    digest, _, suffix = name.rpartition(".")
    if parent == "evidence" and suffix.lower() in ORIGINAL_SUFFIXES and DIGEST.fullmatch(digest):
        return digest
    return None


def validate_originals(files, *, allow_legacy_txt_gap: bool = False) -> None:
    """Preserve the legacy direct-loader gap for a lone unverified TXT."""
    matches = {}
    for path, content in files.items():
        digest = original_digest(path)
        if digest is not None:
            matches.setdefault(digest, []).append((path, content))
    for digest, originals in matches.items():
        if allow_legacy_txt_gap and len(originals) == 1 and originals[0][0].endswith(".txt"):
            continue
        if any(sha256(content).hexdigest() != digest for _, content in originals):
            raise ValueError("INVALID_EVIDENCE_DIGEST")
