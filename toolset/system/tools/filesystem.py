"""Explicit filesystem mutations and directory synchronization."""
from __future__ import annotations

import errno
import os
import shutil
import stat
import time
from pathlib import Path
from typing import Literal

from pydantic import Field

from ..catalog import register
from ..common import ToolError, atomic_output, bounded_walk, check_expected, hash_path, path_info
from ..schemas import Collision, PathArgs, SystemArgs
from .paths import unique_path_value


def _destination(source: Path | None, destination: Path, collision: str):
    if source is not None and (source == destination or source.exists() and destination.exists() and os.path.samefile(source, destination)):
        raise ToolError("SameResource", "Source and destination are the same resource")
    if not os.path.lexists(destination):
        return destination, False
    if collision == "error":
        raise FileExistsError(str(destination))
    if collision == "skip":
        return destination, True
    if collision == "rename":
        return unique_path_value(destination), False
    return destination, False


def _copy_file(source: Path, destination: Path, *, collision="error", preserve_metadata=True,
               verify=True, symlinks="error", expected_hash=None):
    destination, skip = _destination(source, destination, collision)
    if skip:
        return {"source": str(source), "path": str(destination), "status": "skipped"}
    if source.is_symlink():
        if symlinks == "error":
            raise ToolError("SymlinkSource", "Choose symlinks=preserve or follow explicitly")
        if symlinks == "preserve":
            # No implicit unlink+replace of an existing target.
            if os.path.lexists(destination):
                raise FileExistsError("Overwriting a link requires explicit removal first")
            os.symlink(os.readlink(source), destination, target_is_directory=source.is_dir())
            return {"source": str(source), **path_info(destination), "status": "copied_link"}
        source = source.resolve(strict=True)
    if not source.is_file():
        raise FileNotFoundError(f"Source is not a regular file: {source}")
    before = source.stat()
    with atomic_output(destination, overwrite=collision == "overwrite", expected_hash=expected_hash) as temporary:
        with source.open("rb") as reader, temporary.open("wb") as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
        if preserve_metadata:
            shutil.copystat(source, temporary)
        after = source.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ToolError("SourceChanged", "Source changed while copying")
        digest = hash_path(temporary) if verify else None
        if verify and digest != hash_path(source):
            raise ToolError("IntegrityError", "Copied bytes do not match source")
    return {"source": str(source), **path_info(destination), "status": "copied", "sha256": digest,
            "metadata": "copystat-supported fields" if preserve_metadata else "not_preserved"}


class CopyArgs(SystemArgs):
    source: str
    destination: str
    collision: Collision = "error"
    preserve_metadata: bool = True
    verify: bool = True
    symlinks: Literal["error", "preserve", "follow"] = "error"
    expected_hash: str | None = None


@register("Files", "system_copy_file", CopyArgs, mutates=True)
def copy_file(executor, source, destination, collision="error", preserve_metadata=True, verify=True, symlinks="error", expected_hash=None):
    """Copy a file through a sibling temporary, with collision policy, optional metadata and SHA-256 verification."""
    return _copy_file(executor.resolve_path(source), executor.resolve_path(destination), collision=collision,
                      preserve_metadata=preserve_metadata, verify=verify, symlinks=symlinks, expected_hash=expected_hash)


class MoveArgs(SystemArgs):
    source: str
    destination: str
    collision: Collision = "error"
    expected_hash: str | None = None


def _move_file(source, destination, collision="error", expected_hash=None):
    destination, skip = _destination(source, destination, collision)
    if skip:
        return {"source": str(source), "path": str(destination), "status": "skipped"}
    check_expected(source, expected_hash)
    if source.is_dir() and not source.is_symlink():
        raise IsADirectoryError(str(source))
    try:
        if collision == "overwrite":
            if destination.is_symlink():
                raise ToolError("SymlinkDestination", "Remove destination symlink explicitly before replacing it")
            os.replace(source, destination)
        else:
            # Atomic no-clobber name publication on filesystems that support links.
            os.link(source, destination, follow_symlinks=False)
            source.unlink()
        method = "same_filesystem"
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        before = source.lstat()
        copied = _copy_file(source, destination, collision=collision, symlinks="preserve", verify=True)
        after = source.lstat()
        same_identity = (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size) == (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size)
        same_content = (os.readlink(source) == os.readlink(destination) if source.is_symlink()
                        else hash_path(source) == copied.get("sha256"))
        if not same_identity or not same_content:
            raise ToolError("SourceChanged", "Source changed after cross-volume copy; source retained",
                            details={"source": str(source), "destination": str(destination), "destination_copied": True})
        source.unlink()
        method = "copy_verify_delete"
    return {"source": str(source), **path_info(destination), "status": "moved", "method": method}


@register("Files", "system_move_file", MoveArgs, mutates=True)
def move_file(executor, source, destination, collision="error", expected_hash=None):
    """Move a file; cross-volume moves copy, verify and then delete the source. Partial effects are possible on failure."""
    return _move_file(executor.resolve_path(source), executor.resolve_path(destination), collision, expected_hash)


@register("Files", "system_rename_file", MoveArgs, mutates=True)
def rename_file(executor, source, destination, collision="error", expected_hash=None):
    """Rename a file within its parent directory; use move_file for another parent."""
    a, b = executor.resolve_path(source), executor.resolve_path(destination)
    if a.parent.resolve() != b.parent.resolve():
        raise ValueError("rename_file requires the same parent directory")
    return _move_file(a, b, collision, expected_hash)


class ReplaceArgs(SystemArgs):
    source: str
    destination: str
    expected_hash: str | None = None


@register("Files", "system_replace_file", ReplaceArgs, mutates=True)
def replace_file(executor, source, destination, expected_hash=None):
    """Replace destination bytes atomically with a verified copy of source; retain the source file."""
    return _copy_file(executor.resolve_path(source), executor.resolve_path(destination), collision="overwrite",
                      expected_hash=expected_hash)


class CreateArgs(PathArgs):
    text: str = ""
    encoding: str = "utf-8"
    overwrite: bool = False


@register("Files", "system_create_file", CreateArgs, mutates=True)
def create_file(executor, path, text="", encoding="utf-8", overwrite=False):
    """Create a bounded text or empty file; parents must already exist and overwriting is explicit."""
    target = executor.resolve_path(path)
    data = text.encode(encoding)
    if len(data) > executor.limits.max_write_bytes:
        raise ToolError("WriteLimit", "Content exceeds max_write_bytes")
    with atomic_output(target, overwrite=overwrite) as temporary:
        temporary.write_bytes(data)
    return path_info(target)


class TouchArgs(PathArgs):
    create: bool = True


@register("Files", "system_touch_file", TouchArgs, mutates=True)
def touch_file(executor, path, create=True):
    """Update a regular file's timestamps, optionally creating an empty file; reject symlink targets."""
    target = executor.resolve_path(path)
    if target.is_symlink() or target.is_dir():
        raise ValueError("touch_file requires a regular non-symlink file")
    if target.exists():
        os.utime(target, None, follow_symlinks=False)
    elif create:
        target.touch(exist_ok=False)
    else:
        raise FileNotFoundError(str(target))
    return path_info(target)


class DeleteArgs(PathArgs):
    missing_ok: bool = False
    expected_hash: str | None = None


@register("Files", "system_delete_file", DeleteArgs, mutates=True)
def delete_file(executor, path, missing_ok=False, expected_hash=None):
    """Permanently delete a file or the symlink itself; never follow a link to remove its target."""
    target = executor.resolve_path(path)
    check_expected(target, expected_hash)
    existed = os.path.lexists(target)
    target.unlink(missing_ok=missing_ok)
    return {"path": str(target), "deleted": existed, "exists": os.path.lexists(target)}


class SplitArgs(PathArgs):
    destination_directory: str
    part_bytes: int = Field(default=10_485_760, ge=1)
    prefix: str = "part"


@register("Files", "system_split_file", SplitArgs, mutates=True)
def split_file(executor, path, destination_directory, part_bytes=10_485_760, prefix="part"):
    """Split a file into ordered byte parts with hashes, without reading the whole file into memory."""
    source, directory = executor.resolve_path(path), executor.resolve_path(destination_directory)
    if Path(prefix).name != prefix or prefix in {"", ".", ".."}:
        raise ValueError("prefix must be a filename component")
    if not directory.is_dir():
        raise NotADirectoryError(str(directory))
    size = source.stat().st_size
    count = max(1, (size + part_bytes - 1) // part_bytes)
    if count > executor.limits.max_entries:
        raise ToolError("EntryLimit", "Too many split parts")
    targets = [directory / f"{prefix}.{i:06d}" for i in range(count)]
    if any(os.path.lexists(target) for target in targets):
        raise FileExistsError("A split part already exists")
    parts = []
    before = source.stat()
    with source.open("rb") as reader:
        for target in targets:
            with atomic_output(target) as temporary, temporary.open("wb") as writer:
                remaining = part_bytes
                while remaining:
                    block = reader.read(min(remaining, 1024 * 1024))
                    if not block:
                        break
                    writer.write(block)
                    remaining -= len(block)
            parts.append({"path": str(target), "bytes": target.stat().st_size, "sha256": hash_path(target)})
    after = source.stat()
    if before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size:
        raise ToolError("SourceChanged", "File changed during split", details={"parts": parts})
    return {"source": str(source), "parts": parts, "bytes": size}


class JoinFilesArgs(SystemArgs):
    parts: list[str] = Field(min_length=1)
    destination: str
    overwrite: bool = False
    expected_sha256: str | None = None


@register("Files", "system_join_files", JoinFilesArgs, mutates=True)
def join_files(executor, parts, destination, overwrite=False, expected_sha256=None):
    """Concatenate binary parts in supplied order and optionally verify the assembled SHA-256 before publication."""
    if len(parts) > executor.limits.max_entries:
        raise ToolError("EntryLimit", "Too many input parts")
    target = executor.resolve_path(destination)
    sources = [executor.resolve_path(part) for part in parts]
    if any(source.resolve() == target.resolve() for source in sources):
        raise ValueError("Destination cannot be an input part")
    with atomic_output(target, overwrite=overwrite) as temporary:
        with temporary.open("wb") as writer:
            for source in sources:
                with source.open("rb") as reader:
                    shutil.copyfileobj(reader, writer, 1024 * 1024)
        digest = hash_path(temporary)
        if expected_sha256 is not None and digest != expected_sha256:
            raise ToolError("IntegrityError", "Joined file hash does not match expected_sha256")
    return {**path_info(target), "sha256": digest, "parts": len(parts)}


class MakeDirectoryArgs(PathArgs):
    parents: bool = False
    exist_ok: bool = False


@register("Directories", "system_create_directory", MakeDirectoryArgs, mutates=True)
def create_directory(executor, path, parents=False, exist_ok=False):
    """Create a directory; recursive parent creation and acceptance of existing directories are explicit."""
    target = executor.resolve_path(path)
    target.mkdir(parents=parents, exist_ok=exist_ok)
    return path_info(target)


class CopyDirectoryArgs(SystemArgs):
    source: str
    destination: str
    collision: Collision = "error"
    preserve_metadata: bool = True
    verify: bool = True


def _tree(executor, root):
    return list(bounded_walk(root, max_entries=executor.limits.max_entries, max_depth=1000))


def _check_tree_targets(a, b):
    ar, br = a.resolve(), b.resolve()
    if ar == br or ar in br.parents or br in ar.parents:
        raise ValueError("Source and destination directory trees must not contain one another")
    if a.is_symlink() or b.is_symlink():
        raise ValueError("Directory roots must not be symbolic links")


def _protect_managed_state(executor, target):
    resource, state = target.resolve(), executor.state_dir.resolve()
    if resource == state or resource in state.parents or state in resource.parents:
        raise ToolError("ManagedStateConflict", "Operation would move/delete executor state; use a state_dir outside the affected tree",
                        details={"path": str(target), "state_dir": str(executor.state_dir)})


@register("Directories", "system_copy_directory", CopyDirectoryArgs, mutates=True)
def copy_directory(executor, source, destination, collision="error", preserve_metadata=True, verify=True):
    """Copy a bounded tree preserving symlinks. overwrite merges by relative path and retains unrelated destination files."""
    a, b = executor.resolve_path(source), executor.resolve_path(destination)
    _check_tree_targets(a, b)
    entries = _tree(executor, a)
    b, skip = _destination(a, b, collision)
    if skip:
        return {"path": str(b), "status": "skipped"}
    b.mkdir(exist_ok=collision == "overwrite")
    completed = []
    try:
        for entry in entries:
            target = b / entry.relative_to(a)
            if target.parent.is_symlink():
                raise ToolError("SymlinkDestination", "Destination contains a linked directory")
            if entry.is_dir() and not entry.is_symlink():
                if target.is_symlink():
                    raise ToolError("SymlinkDestination", "Destination contains a linked directory")
                target.mkdir(exist_ok=True)
            else:
                _copy_file(entry, target, collision="overwrite" if collision == "overwrite" else "error",
                           preserve_metadata=preserve_metadata, verify=verify, symlinks="preserve")
            completed.append(str(target))
        if preserve_metadata:
            for entry in reversed([a, *entries]):
                if entry.is_dir() and not entry.is_symlink():
                    shutil.copystat(entry, b / entry.relative_to(a))
    except Exception as exc:
        raise ToolError("PartialCopy", str(exc), details={"completed": completed, "destination": str(b)}) from exc
    return {"source": str(a), "path": str(b), "copied_entries": len(completed), "verified_files": verify}


@register("Directories", "system_move_directory", MoveArgs, mutates=True)
def move_directory(executor, source, destination, collision="error", expected_hash=None):
    """Move a directory to an absent destination; cross-volume copies are verified before removing the source."""
    if expected_hash is not None or collision == "overwrite":
        raise ValueError("Directory moves do not support expected_hash or overwrite; use sync_directory for merging")
    a, b = executor.resolve_path(source), executor.resolve_path(destination)
    _protect_managed_state(executor, a)
    _protect_managed_state(executor, b)
    _check_tree_targets(a, b)
    if not a.is_dir():
        raise NotADirectoryError(str(a))
    b, skip = _destination(a, b, collision)
    if skip:
        return {"path": str(b), "status": "skipped"}
    _tree(executor, a)
    try:
        os.rename(a, b)
        method = "rename"
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        copy_directory(executor, str(a), str(b), verify=True)
        # Comparing again catches changes made during the copy before deleting source.
        comparison = compare_directories(executor, str(a), str(b), compare_content=True)
        if not comparison["equal"]:
            raise ToolError("SourceChanged", "Cross-volume copy no longer matches source", details=comparison)
        shutil.rmtree(a)
        method = "copy_verify_delete"
    return {"source": str(a), "path": str(b), "status": "moved", "method": method,
            "concurrency": "External writers must be coordinated by caller"}


@register("Directories", "system_rename_directory", MoveArgs, mutates=True)
def rename_directory(executor, source, destination, collision="error", expected_hash=None):
    """Rename a directory within one parent; existing destinations are not overwritten."""
    a, b = executor.resolve_path(source), executor.resolve_path(destination)
    if a.parent.resolve() != b.parent.resolve():
        raise ValueError("Directory rename requires the same parent")
    return move_directory(executor, source, destination, collision, expected_hash)


class CompareDirectoriesArgs(SystemArgs):
    source: str
    destination: str
    compare_content: bool = True


def _inventory(executor, root, content=True):
    result = {}
    for path in _tree(executor, root):
        if path.is_symlink():
            value = ("link", os.readlink(path))
        elif path.is_dir():
            value = ("directory",)
        elif path.is_file():
            value = ("file", path.stat().st_size, hash_path(path) if content else path.stat().st_mtime_ns)
        else:
            value = ("special", stat.S_IFMT(path.lstat().st_mode))
        result[str(path.relative_to(root))] = value
    return result


@register("Directories", "system_compare_directories", CompareDirectoriesArgs)
def compare_directories(executor, source, destination, compare_content=True):
    """Compare relative entries and file SHA-256 (or size+mtime); symlinks compare their target strings."""
    a = _inventory(executor, executor.resolve_path(source), compare_content)
    b = _inventory(executor, executor.resolve_path(destination), compare_content)
    only_a = sorted(a.keys() - b.keys())
    only_b = sorted(b.keys() - a.keys())
    different = sorted(key for key in a.keys() & b.keys() if a[key] != b[key])
    return {"equal": not (only_a or only_b or different), "only_source": only_a,
            "only_destination": only_b, "different": different, "compared_content": compare_content}


class SyncArgs(CompareDirectoriesArgs):
    delete_extra: bool = False
    dry_run: bool = True


@register("Directories", "system_sync_directory", SyncArgs, mutates=True)
def sync_directory(executor, source, destination, compare_content=True, delete_extra=False, dry_run=True):
    """Preview or apply one-way synchronization. Extra destination entries are deleted only with delete_extra=true."""
    a, b = executor.resolve_path(source), executor.resolve_path(destination)
    _check_tree_targets(a, b)
    if delete_extra and not dry_run:
        _protect_managed_state(executor, b)
    source_items = _inventory(executor, a, compare_content)
    dest_items = _inventory(executor, b, compare_content) if b.exists() else {}
    changed = sorted(key for key in source_items if source_items[key] != dest_items.get(key))
    extras = sorted(dest_items.keys() - source_items.keys(), key=lambda key: (len(Path(key).parts), key), reverse=True)
    plan = {"copy": changed, "delete": extras if delete_extra else [], "dry_run": dry_run}
    if dry_run:
        return plan
    b.mkdir(exist_ok=True)
    completed = []
    try:
        for relative in sorted(changed, key=lambda key: (len(Path(key).parts), key)):
            src, dst = a / relative, b / relative
            # Reject linked ancestors even if a later overwrite would target their contents.
            if any(parent.is_symlink() for parent in [dst.parent, *dst.parents] if parent == b or b in parent.parents):
                raise ToolError("SymlinkDestination", "Synchronization destination has a symlink ancestor")
            if os.path.lexists(dst) and (dst.is_symlink() or source_items[relative][0] != dest_items.get(relative, (None,))[0]):
                if dst.is_dir() and not dst.is_symlink():
                    raise ToolError("TypeConflict", "Replacing a directory requires its explicit removal", details={"path": str(dst)})
                dst.unlink()
            if src.is_dir() and not src.is_symlink():
                dst.mkdir(exist_ok=True)
            else:
                _copy_file(src, dst, collision="overwrite", symlinks="preserve")
            completed.append({"action": "copy", "path": str(dst)})
        if delete_extra:
            for relative in extras:
                target = b / relative
                if target.is_dir() and not target.is_symlink():
                    target.rmdir()
                else:
                    target.unlink()
                completed.append({"action": "delete", "path": str(target)})
    except Exception as exc:
        raise ToolError("PartialSync", str(exc), details={"completed": completed, "plan": plan}) from exc
    return {**plan, "completed": completed}


class RemoveDirectoryArgs(PathArgs):
    recursive: bool = False
    missing_ok: bool = False


def _removable_directory(executor, path):
    target = executor.resolve_path(path)
    if target == Path(target.anchor) or target.is_symlink():
        raise ValueError("Directory removal requires a non-root, non-symlink directory")
    return target


@register("Directories", "system_remove_directory", RemoveDirectoryArgs, mutates=True)
def remove_directory(executor, path, recursive=False, missing_ok=False):
    """Remove an empty directory, or a bounded tree when recursive=true. Symlinks require delete_file."""
    target = _removable_directory(executor, path)
    _protect_managed_state(executor, target)
    if not target.exists() and missing_ok:
        return {"path": str(target), "deleted": False}
    if recursive:
        _tree(executor, target)
        shutil.rmtree(target)
    else:
        target.rmdir()
    return {"path": str(target), "deleted": True}


@register("Directories", "system_empty_directory", RemoveDirectoryArgs, mutates=True)
def empty_directory(executor, path, recursive=False, missing_ok=False):
    """Remove directory contents and keep the root. Nonempty nested directories require recursive=true."""
    target = _removable_directory(executor, path)
    _protect_managed_state(executor, target)
    if not target.exists() and missing_ok:
        return {"path": str(target), "removed": []}
    entries = _tree(executor, target)
    if not recursive and any(p.is_dir() and not p.is_symlink() and any(p.iterdir()) for p in entries):
        raise ValueError("Nonempty subdirectories require recursive=true")
    completed = []
    try:
        for child in sorted(target.iterdir()):
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child) if recursive else child.rmdir()
            else:
                child.unlink()
            completed.append(str(child))
    except Exception as exc:
        raise ToolError("PartialDelete", str(exc), details={"removed": completed}) from exc
    return {"path": str(target), "removed": completed}


@register("Metadata", "system_read_link", PathArgs)
def read_link(executor, path):
    """Read the stored symlink target without requiring the target to exist."""
    target = executor.resolve_path(path)
    return {"path": str(target), "target": os.readlink(target), "target_exists": target.exists()}


class LinkArgs(SystemArgs):
    source: str
    destination: str
    target_is_directory: bool = False


@register("Metadata", "system_create_symlink", LinkArgs, mutates=True)
def create_symlink(executor, source, destination, target_is_directory=False):
    """Create a symbolic link to the resolved source; destination must not exist."""
    a, b = executor.resolve_path(source), executor.resolve_path(destination)
    b.symlink_to(a, target_is_directory=target_is_directory)
    return path_info(b)


@register("Metadata", "system_create_hardlink", LinkArgs, mutates=True)
def create_hardlink(executor, source, destination, target_is_directory=False):
    """Create a same-filesystem hardlink to a regular file; never duplicate or follow a symlink implicitly."""
    a, b = executor.resolve_path(source), executor.resolve_path(destination)
    if target_is_directory or a.is_symlink() or not a.is_file():
        raise ValueError("Hardlinks require a regular non-symlink file")
    os.link(a, b)
    return path_info(b)


@register("Metadata", "system_get_file_attributes", PathArgs)
def get_file_attributes(executor, path):
    """Read stat metadata and native file flags when exposed by Python."""
    target = executor.resolve_path(path)
    st = target.lstat()
    return {**path_info(target), "uid": st.st_uid, "gid": st.st_gid, "links": st.st_nlink,
            "accessed_ns": st.st_atime_ns, "changed_ns": st.st_ctime_ns,
            "flags": getattr(st, "st_flags", None), "windows_attributes": getattr(st, "st_file_attributes", None)}


class AttributesArgs(PathArgs):
    flags: int = Field(ge=0)


@register("Metadata", "system_set_file_attributes", AttributesArgs, mutates=True,
          available=lambda _: None if hasattr(os, "chflags") else "Native chflags is unavailable on this platform; use permissions/Windows adapters")
def set_file_attributes(executor, path, flags):
    """Set native BSD/macOS file flags numerically without following the final symlink."""
    target = executor.resolve_path(path)
    os.chflags(target, flags, follow_symlinks=False)
    return get_file_attributes(executor, path)


class TimesArgs(PathArgs):
    modified: float
    accessed: float | None = None


@register("Metadata", "system_set_file_times", TimesArgs, mutates=True)
def set_file_times(executor, path, modified, accessed=None):
    """Set modification/access epoch timestamps, without following the final symbolic link."""
    target = executor.resolve_path(path)
    atime = target.lstat().st_atime if accessed is None else accessed
    os.utime(target, (atime, modified), follow_symlinks=False)
    return get_file_attributes(executor, path)
