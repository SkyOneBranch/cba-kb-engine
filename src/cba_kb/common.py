import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
from pathlib import Path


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
