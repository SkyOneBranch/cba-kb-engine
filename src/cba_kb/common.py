import contextlib
import fcntl
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Mapping, Optional


_METRIC_STR_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:cm|kg|厘米|公斤)?\s*$", re.IGNORECASE)
_EMPTY_BIO_SENTINELS = frozenset({"", "—", "-", "N/A", "NA", "NONE", "NULL", "UNKNOWN", "未记录", "待核实"})
_PROTECTED_BIO_STATIC_FIELDS = frozenset(
    {
        "position",
        "height_cm",
        "weight_kg",
        "birth_date",
        "birth_year",
        "birth_place",
        "nationality",
        "english_name",
        "jersey_number",
        "draft_or_youth_origin",
        "canonical_name",
        "alma_mater",
    }
)


def coerce_int_metric(value: Any, *, suffix: str = "") -> Optional[int]:
    """Coerce numeric or unit-suffixed strings (e.g. '192cm', '95.0kg') to a positive int."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        rounded = int(round(value))
        return rounded if rounded > 0 else None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        if suffix and cleaned.casefold().endswith(suffix.casefold()):
            cleaned = cleaned[: -len(suffix)].strip()
        m = _METRIC_STR_RE.fullmatch(cleaned)
        if not m:
            return None
        rounded = int(round(float(m.group(1))))
        return rounded if rounded > 0 else None
    return None


_coerce_int_metric = coerce_int_metric


def is_empty_bio_value(value: Any) -> bool:
    """Return True if a bio attribute is empty, placeholder, or unknown."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().upper() in _EMPTY_BIO_SENTINELS
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) == 0
    return False


def merge_non_empty_bio_fields(base: Mapping[str, Any], incoming: Mapping[str, Any]) -> dict[str, Any]:
    """Merge bio profiles while protecting non-empty static attributes from null/empty overwrites."""
    merged = dict(base)
    for k, v in incoming.items():
        if k in ("height_cm", "weight_kg"):
            suf = "cm" if k == "height_cm" else "kg"
            in_num = coerce_int_metric(v, suffix=suf)
            base_num = coerce_int_metric(merged.get(k), suffix=suf)
            if in_num is not None:
                merged[k] = in_num
            elif base_num is not None:
                merged[k] = base_num
            elif k not in merged:
                merged[k] = v
        elif k in _PROTECTED_BIO_STATIC_FIELDS:
            if not is_empty_bio_value(v):
                merged[k] = v
            elif k not in merged or is_empty_bio_value(merged.get(k)):
                merged.setdefault(k, v)
        elif k == "evidence_refs":
            prev_refs = merged.get("evidence_refs") if isinstance(merged.get("evidence_refs"), list) else []
            new_refs = v if isinstance(v, list) else []
            members = {canonical_json_bytes(x): x for x in [*prev_refs, *new_refs]}
            merged["evidence_refs"] = list(members.values())
        else:
            if v is not None or k not in merged:
                merged[k] = v
    for mk, suf in (("height_cm", "cm"), ("weight_kg", "kg")):
        if mk in merged:
            coerced = coerce_int_metric(merged[mk], suffix=suf)
            if coerced is not None:
                merged[mk] = coerced
    return merged


def digest(data):
    return hashlib.sha256(data).hexdigest()


sha256_hex = digest


def canonical_json_str(value) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )


def canonical_json_bytes(value, *, trailing_newline: bool = False) -> bytes:
    rendered = canonical_json_str(value)
    if trailing_newline:
        rendered += '\n'
    return rendered.encode('utf-8')


def _fsync_parent_dir(parent: Path) -> None:
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
    try:
        dir_fd = os.open(parent, flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _fsync_parent_dir(path.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def save(path, value):
    atomic(path, json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True).encode())


def read(path):
    return json.loads(Path(path).read_text())


def child(root, relative):
    root = Path(root).resolve()
    path = (root / relative).resolve()
    if path == root or not path.is_relative_to(root):
        raise ValueError('Path escapes working directory')
    return path


@contextlib.contextmanager
def lock(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another local run holds the lock') from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def publish_directory(candidate: Path, target: Path) -> None:
    """Publish a sibling directory with one atomic filesystem operation."""
    import ctypes
    import sys

    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise ValueError("INVALID_DIRECTORY_TARGET")
    if not target.exists():
        candidate.rename(target)
    else:
        libc = ctypes.CDLL(None, use_errno=True)
        source, destination = os.fsencode(candidate), os.fsencode(target)
        if sys.platform == "darwin":
            result = libc.renamex_np(source, destination, 2)  # RENAME_SWAP
        elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
            result = libc.renameat2(-100, source, -100, destination, 2)  # AT_FDCWD, RENAME_EXCHANGE
        else:
            raise OSError("ATOMIC_DIRECTORY_EXCHANGE_UNAVAILABLE")
        if result != 0:
            number = ctypes.get_errno()
            raise OSError(number, os.strerror(number), target)
    _fsync_parent_dir(target.parent)
