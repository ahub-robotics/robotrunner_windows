"""File primitives with explicit publication and failure semantics."""
from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


class ToolError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False, details=None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.details = details or {}


def hash_path(path: Path, algorithm: str = "sha256") -> str:
    digest = hashlib.new(algorithm)
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def path_info(path: Path) -> dict:
    path = Path(path)
    result = {"path": str(path), "exists": path.exists(), "is_symlink": path.is_symlink()}
    try:
        st = path.lstat()
    except FileNotFoundError:
        return {**result, "lexists": False, "is_file": False, "is_dir": False}
    return {**result, "lexists": True, "is_file": path.is_file(), "is_dir": path.is_dir(),
            "size": st.st_size, "mode": oct(stat.S_IMODE(st.st_mode)),
            "mtime_ns": st.st_mtime_ns, "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
            "device": st.st_dev, "inode": st.st_ino,
            "link_target": os.readlink(path) if path.is_symlink() else None}


def page(items, offset: int = 0, limit: int = 100) -> dict:
    if offset < 0 or limit < 1:
        raise ValueError("offset must be nonnegative and limit positive")
    selected = items[offset:offset + limit]
    return {"items": selected, "total": len(items), "offset": offset,
            "next_offset": offset + len(selected) if offset + len(selected) < len(items) else None}


def check_expected(path: Path, expected_hash: str | None) -> None:
    if expected_hash is not None and (not path.is_file() or hash_path(path) != expected_hash):
        raise ToolError("Conflict", "File no longer matches expected SHA-256", details={"path": str(path)})


def _on_windows() -> bool:
    return os.name == "nt"


def fsync_file(path: Path) -> None:
    """Vuelca a disco un archivo ya cerrado. Windows solo admite fsync (_commit) con acceso de
    escritura: abrirlo en "rb" da EBADF, así que allí se abre en "r+b" (sin modificarlo)."""
    with open(path, "r+b" if _on_windows() else "rb") as stream:
        os.fsync(stream.fileno())


def sync_directory(path: Path) -> None:
    if _on_windows():
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def atomic_output(path: Path, *, overwrite: bool = False, expected_hash: str | None = None):
    """Publish a completed sibling temporary; no-overwrite uses atomic link.

    expected_hash is an optimistic check, not a lock against unrelated writers.
    An unsupported hard-link filesystem fails explicitly rather than overwriting.
    """
    path = Path(path)
    if path.is_symlink():
        raise ToolError("SymlinkDestination", "Write through a final symlink requires resolving its target explicitly")
    # An existing empty regular file is a reserved placeholder (e.g. created
    # earlier to reserve the path): it holds no content to protect, so filling
    # it is not an overwrite. Any file with content stays protected.
    placeholder = False
    if os.path.lexists(path) and not overwrite:
        if path.is_file() and path.stat().st_size == 0:
            placeholder = True
        else:
            raise FileExistsError(str(path))
    check_expected(path, expected_hash)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name[:80]}-", suffix=".tmp", dir=path.parent)
    os.close(fd)
    temporary = Path(temporary)
    try:
        yield temporary
        fsync_file(temporary)
        check_expected(path, expected_hash)
        if path.is_symlink():
            raise ToolError("Conflict", "Destination became a symbolic link during the operation")
        if overwrite:
            os.replace(temporary, path)
        elif placeholder:
            if not path.is_file() or path.is_symlink() or path.stat().st_size != 0:
                raise FileExistsError(str(path))  # someone wrote content meanwhile
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def bounded_walk(root: Path, *, max_entries: int, max_depth: int = 100,
                 follow_symlinks: bool = False, exclude_paths=()):
    """Yield paths without silently truncating trees; detect directory cycles."""
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    seen = set()
    excluded = {str(Path(path).absolute()) for path in exclude_paths}
    count = 0
    def fail(error):
        raise error
    for current, dirs, files in os.walk(root, followlinks=follow_symlinks, onerror=fail):
        current = Path(current)
        dirs[:] = [name for name in dirs if str(current / name) not in excluded]
        st = current.stat()
        identity = (st.st_dev, st.st_ino)
        if identity in seen:
            dirs[:] = []
            continue
        seen.add(identity)
        dirs.sort()
        files.sort()
        depth = len(current.relative_to(root).parts)
        if depth >= max_depth:
            dirs[:] = []
        for name in [*dirs, *files]:
            count += 1
            if count > max_entries:
                raise ToolError("EntryLimit", f"Traversal exceeds {max_entries} entries; narrow the directory or increase limits")
            yield current / name
