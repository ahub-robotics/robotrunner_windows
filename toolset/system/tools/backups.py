"""Owned temporary resources, explicit retention cleanup and verifiable backups."""
from __future__ import annotations

import fnmatch
import os
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pydantic import Field

from ..catalog import register
from ..common import ToolError, atomic_output, bounded_walk, hash_path, page
from ..schemas import PathArgs, SystemArgs
from .archives import create_archive, extract_archive, test_archive
from .content import _read, _write
from .structured import _dump_json, _load_json


class TempArgs(SystemArgs):
    directory: str | None = Field(default=None, description="Optional existing parent directory; otherwise the OS temp directory")
    prefix: str = "rpa-"
    suffix: str = ""
    cleanup_on_close: bool = False


class CleanupTempArgs(SystemArgs):
    paths: list[str] | None = Field(default=None, description="Only paths created by this executor; omit to clean all its tracked temporary paths")
    dry_run: bool = True


class RetentionArgs(PathArgs):
    older_than_seconds: float = Field(ge=0)
    glob: str = "*"
    recursive: bool = False
    dry_run: bool = True


class BackupArgs(PathArgs):
    destination: str | None = Field(default=None, description="New .zip path; defaults to a unique path in executor state_dir/backups")


class RestoreArgs(PathArgs):
    destination: str = Field(description="Final restored file/directory path, not its parent")
    overwrite: bool = False
    expected_hash: str | None = None


class ListBackupsArgs(SystemArgs):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1)
    include_missing: bool = True


class VerifyBackupArgs(PathArgs):
    full_test: bool = Field(default=True, description="Also read and validate every archive member after verifying the checksum")


def _temp_names(prefix, suffix):
    if any(char in prefix + suffix for char in ("/", "\\", "\x00")):
        raise ValueError("Temporary prefix and suffix cannot contain path separators or NUL")


def _track(executor, path, directory, cleanup_on_close):
    metadata = path.lstat()
    entry = {"path": str(path), "directory": directory, "device": metadata.st_dev, "inode": metadata.st_ino}
    with executor.lock:
        owned = executor.state.setdefault("temporary_paths", {})
        owned[str(path)] = entry
    if cleanup_on_close:
        executor.register_cleanup(lambda: _remove_owned(executor, str(path)))
    return {"path": str(path), "is_directory": directory, "cleanup_on_close": cleanup_on_close}


def _remove_owned(executor, key):
    with executor.lock:
        owned = executor.state.setdefault("temporary_paths", {})
        entry = owned.get(key)
        if entry is None:
            return False
        target = Path(key)
        if not os.path.lexists(target):
            del owned[key]
            return False
        info = target.lstat()
        if target.is_symlink() or (info.st_dev, info.st_ino) != (entry["device"], entry["inode"]):
            raise ToolError("Conflict", "Tracked temporary path was replaced; refusing to delete another resource", details={"path": key})
        if entry["directory"]:
            # shutil.rmtree does not follow symlink children.
            shutil.rmtree(target)
        else:
            target.unlink()
        del owned[key]
        return True


@register("Backups", "system_create_temp_file", TempArgs, mutates=True)
def create_temp_file(executor, directory=None, prefix="rpa-", suffix="", cleanup_on_close=False):
    """Create a unique empty temporary file and track ownership in this executor."""
    _temp_names(prefix, suffix)
    parent = executor.resolve_path(directory) if directory is not None else None
    descriptor, path = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=parent)
    os.close(descriptor)
    return _track(executor, Path(path), False, cleanup_on_close)


@register("Backups", "system_create_temp_directory", TempArgs, mutates=True)
def create_temp_directory(executor, directory=None, prefix="rpa-", suffix="", cleanup_on_close=False):
    """Create a unique temporary directory and optionally remove its contents when this executor closes."""
    _temp_names(prefix, suffix)
    parent = executor.resolve_path(directory) if directory is not None else None
    path = Path(tempfile.mkdtemp(prefix=prefix, suffix=suffix, dir=parent))
    return _track(executor, path, True, cleanup_on_close)


@register("Backups", "system_cleanup_temp", CleanupTempArgs, mutates=True)
def cleanup_temp(executor, paths=None, dry_run=True):
    """Preview or remove only temporary resources created by this executor; replaced resources are never deleted."""
    with executor.lock:
        owned = executor.state.setdefault("temporary_paths", {})
        selected = list(owned) if paths is None else [str(executor.resolve_path(path)) for path in paths]
        if len(selected) > executor.limits.max_entries:
            raise ToolError("EntryLimitExceeded", "Too many temporary paths")
        if len(selected) != len(set(selected)):
            raise ValueError("Duplicate temporary paths")
        for key in selected:
            if key not in owned:
                raise ToolError("NotOwned", f"Not a temporary resource owned by this executor: {key}")
        records = [dict(owned[key]) for key in selected]
    if dry_run:
        return {"dry_run": True, "candidates": records}
    removed, errors = [], []
    for key in selected:
        try:
            if _remove_owned(executor, key):
                removed.append(key)
        except OSError as error:
            errors.append({"path": key, "error": str(error)})
        except ToolError as error:
            errors.append({"path": key, "error": str(error)})
    if errors:
        raise ToolError("PartialCleanup", "Temporary cleanup did not finish; inspect the reported resources before retrying",
                        details={"dry_run": False, "removed": removed, "errors": errors, "complete": False})
    return {"dry_run": False, "removed": removed, "errors": [], "complete": True}


@register("Backups", "system_cleanup_by_retention", RetentionArgs, mutates=True)
def cleanup_by_retention(executor, path, older_than_seconds, glob="*", recursive=False, dry_run=True):
    """Preview or delete regular files older than a cutoff; never remove directories, links or executor state files."""
    root = executor.resolve_path(path)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Retention cleanup requires a real directory")
    cutoff = time.time() - older_than_seconds
    candidates = []
    iterator = bounded_walk(root, max_entries=executor.limits.max_entries) if recursive else root.iterdir()
    visited = 0
    for target in iterator:
        visited += 1
        if visited > executor.limits.max_entries:
            raise ToolError("EntryLimitExceeded", "Retention traversal exceeds max_entries")
        if target == executor.state_dir or target.is_relative_to(executor.state_dir):
            continue
        if target.is_symlink() or not target.is_file() or not fnmatch.fnmatch(target.name, glob):
            continue
        info = target.stat()
        if info.st_mtime < cutoff:
            candidates.append({"path": str(target), "bytes": info.st_size, "mtime_ns": info.st_mtime_ns, "device": info.st_dev, "inode": info.st_ino})
    if dry_run:
        return {"dry_run": True, "cutoff_epoch": cutoff, "candidates": candidates, "candidate_bytes": sum(item["bytes"] for item in candidates)}
    deleted, errors = [], []
    for item in candidates:
        target = Path(item["path"])
        try:
            current = target.lstat()
            if target.is_symlink() or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (item["device"], item["inode"], item["bytes"], item["mtime_ns"]):
                raise ToolError("Conflict", "Retention candidate changed since inspection")
            target.unlink()
            deleted.append(str(target))
        except (OSError, ToolError) as error:
            errors.append({"path": str(target), "error": str(error)})
    if errors:
        raise ToolError("PartialCleanup", "Retention cleanup did not finish; some files may already have been deleted",
                        details={"dry_run": False, "deleted": deleted, "errors": errors, "complete": False})
    return {"dry_run": False, "deleted": deleted, "errors": [], "complete": True}


@register("Backups", "system_backup_path", BackupArgs, mutates=True)
def backup_path(executor, path, destination=None):
    """Back up a file/directory as ZIP with a checksum sidecar; links are rejected and metadata preservation is not guaranteed."""
    source = executor.resolve_path(path)
    if source.is_symlink() or not (source.is_file() or source.is_dir()):
        raise ValueError("Backup source must be a regular file or directory")
    if destination is None:
        folder = executor.state_dir / "backups"
        if source.is_dir() and folder.is_relative_to(source):
            folder = Path(tempfile.gettempdir()) / "rpa-system-backups"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{uuid4().hex}.zip"
    else:
        target = executor.resolve_path(destination)
    if target.suffix.lower() != ".zip":
        raise ValueError("Backup destination must have a .zip suffix")
    sidecar = target.with_suffix(target.suffix + ".json")
    if os.path.lexists(sidecar):
        raise FileExistsError(sidecar)
    archive = create_archive(executor, [str(source)], str(target), "zip")
    backup_id = uuid4().hex
    metadata = {"version": 1, "backup_id": backup_id, "archive": target.name, "sha256": archive["sha256"], "source": str(source), "source_name": source.name,
                "is_directory": source.is_dir(), "created_at": datetime.now(timezone.utc).isoformat(), "metadata_preserved": False}
    try:
        _write(executor, sidecar, _dump_json(metadata))
        registry = executor.state_dir / "backups" / "records"
        registry.mkdir(parents=True, exist_ok=True)
        _write(executor, registry / f"{backup_id}.json", _dump_json({**metadata, "archive_path": str(target), "manifest_path": str(sidecar), "bytes": archive["bytes"]}))
    except Exception as error:
        raise ToolError("PartialBackup", "Backup archive was created but its sidecar or registry could not be published", details={"archive": str(target), "manifest": str(sidecar), "error": str(error)}) from error
    return {"backup_id": backup_id, "archive": str(target), "manifest": str(sidecar), "sha256": archive["sha256"], "bytes": archive["bytes"], "metadata_preserved": False}


def _backup_metadata(executor, path):
    sidecar, raw = _read(executor, path)
    metadata = _load_json(raw.decode("utf-8-sig"))
    if not isinstance(metadata, dict) or metadata.get("version") != 1:
        raise ValueError("Unsupported backup manifest")
    for key in ("archive", "source_name"):
        value = metadata.get(key)
        if not isinstance(value, str) or not value or Path(value).name != value or any(char in value for char in "/\\:\x00") or value in {".", ".."}:
            raise ValueError("Invalid backup manifest filename")
    if type(metadata.get("is_directory")) is not bool:
        raise ValueError("Backup manifest requires a boolean is_directory")
    return sidecar, metadata, sidecar.parent / metadata["archive"]


@register("Backups", "system_list_backups", ListBackupsArgs)
def list_backups(executor, offset=0, limit=100, include_missing=True):
    """List persistent backup records created by this executor state directory, including custom archive destinations."""
    if limit > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "limit exceeds max_entries")
    registry = executor.state_dir / "backups" / "records"
    records, errors = [], []
    if registry.exists():
        for index, entry in enumerate(registry.glob("*.json")):
            if index >= executor.limits.max_entries:
                raise ToolError("EntryLimitExceeded", "Backup registry exceeds max_entries")
            try:
                _, raw = _read(executor, entry)
                item = _load_json(raw.decode("utf-8"))
                if not isinstance(item, dict) or item.get("version") != 1:
                    raise ValueError("Invalid backup record")
                archive = executor.resolve_path(item["archive_path"])
                manifest = executor.resolve_path(item["manifest_path"])
                item["archive_exists"] = archive.is_file() and not archive.is_symlink()
                item["manifest_exists"] = manifest.is_file() and not manifest.is_symlink()
                if include_missing or item["archive_exists"] and item["manifest_exists"]:
                    records.append(item)
            except (OSError, ValueError, KeyError, ToolError) as error:
                errors.append({"record": str(entry), "error": str(error)})
    records.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return {**page(records, offset, limit), "errors": errors, "complete": not errors}


@register("Backups", "system_verify_backup", VerifyBackupArgs)
def verify_backup(executor, path, full_test=True):
    """Verify a backup sidecar, archive checksum and optionally every compressed member without restoring files."""
    sidecar, metadata, archive = _backup_metadata(executor, path)
    checks = {"archive_is_regular_file": archive.is_file() and not archive.is_symlink()}
    actual = None
    if checks["archive_is_regular_file"]:
        if archive.stat().st_size > executor.limits.max_archive_bytes:
            raise ToolError("ArchiveLimitExceeded", "Backup archive exceeds max_archive_bytes")
        actual = hash_path(archive)
        checks["sha256"] = actual == metadata.get("sha256")
        if checks["sha256"] and full_test:
            verified = test_archive(executor, str(archive))
            checks["archive_members"] = verified["valid"]
            checks["archive_root"] = verified["roots"] == [{"name": metadata["source_name"], "is_directory": metadata["is_directory"]}]
    return {"manifest": str(sidecar), "archive": str(archive), "backup_id": metadata.get("backup_id"), "valid": all(checks.values()), "checks": checks, "actual_sha256": actual, "full_test": full_test}


@register("Backups", "system_restore_backup", RestoreArgs, mutates=True)
def restore_backup(executor, path, destination, overwrite=False, expected_hash=None):
    """Verify a backup sidecar and archive, then restore to an explicit path; existing directories are never merged/replaced."""
    sidecar, metadata, source = _backup_metadata(executor, path)
    if source.is_symlink() or not source.is_file():
        raise ValueError("Backup archive must be a regular file")
    if source.stat().st_size > executor.limits.max_archive_bytes:
        raise ToolError("ArchiveLimitExceeded", "Backup archive exceeds max_archive_bytes")
    if hash_path(source) != metadata.get("sha256"):
        raise ToolError("IntegrityMismatch", "Backup archive no longer matches its manifest checksum")
    target = executor.resolve_path(destination)
    if target.is_symlink():
        raise ToolError("SymlinkDestination", "Cannot restore over a symbolic link")
    directory = metadata.get("is_directory")
    if type(directory) is not bool:
        raise ValueError("Backup manifest requires a boolean is_directory")
    if directory and os.path.lexists(target) or not overwrite and os.path.lexists(target):
        raise FileExistsError(target)
    if directory and expected_hash is not None:
        raise ValueError("expected_hash applies only to replacing a file")
    if not target.parent.is_dir():
        raise FileNotFoundError(target.parent)
    workspace = Path(tempfile.mkdtemp(prefix=".system-restore-", dir=target.parent))
    claimed = False
    try:
        extracted = workspace / "contents"
        extract_archive(executor, str(source), str(extracted))
        children = list(extracted.iterdir())
        restored = extracted / metadata["source_name"]
        if len(children) != 1 or not restored.exists() or restored.is_dir() != directory:
            raise ToolError("InvalidBackup", "Archive root does not match the backup manifest")
        if directory:
            target.mkdir()
            claimed = True
            for child in restored.iterdir():
                shutil.move(str(child), str(target / child.name))
        else:
            with atomic_output(target, overwrite=overwrite, expected_hash=expected_hash) as temporary:
                shutil.copyfile(restored, temporary)
    except Exception as error:
        if claimed:
            raise ToolError("PartialRestore", str(error), details={"destination": str(target), "partial": True}) from error
        raise
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
    return {"path": str(target), "source_backup": str(source), "is_directory": directory, "complete": True, "metadata_preserved": False}
