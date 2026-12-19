"""Bounded waits, polling watches, cooperative leases and file claims."""
from __future__ import annotations

import hashlib
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field

from ..catalog import register
from ..common import ToolError, atomic_output, bounded_walk, hash_path, path_info
from ..schemas import PathArgs, SystemArgs
from .filesystem import _move_file


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_output(path, overwrite=path.exists()) as temporary:
        temporary.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf-8")


def _id_path(executor, category, identifier):
    if not identifier or any(c not in "0123456789abcdef" for c in identifier):
        raise ValueError("Invalid handle identifier")
    return executor.state_dir / category / f"{identifier}.json"


def _wait(executor, timeout, interval, predicate):
    if timeout > executor.limits.max_timeout:
        raise ValueError("timeout exceeds configured max_timeout")
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result is not None:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ToolError("WaitTimeout", "Condition was not observed within the deadline", retryable=True)
        time.sleep(min(interval, remaining))


class WaitArgs(PathArgs):
    timeout: float = Field(default=30, ge=0)
    interval: float = Field(default=0.2, ge=0.02, le=60)


class WaitPathArgs(WaitArgs):
    condition: Literal["exists", "absent", "file", "directory"] = "exists"


@register("Waits", "system_wait_for_path", WaitPathArgs)
def wait_for_path(executor, path, timeout=30, interval=0.2, condition="exists"):
    """Wait with a deadline for path creation, disappearance, a file or a directory."""
    target = executor.resolve_path(path)
    def check():
        success = {"exists": os.path.lexists(target), "absent": not os.path.lexists(target),
                   "file": target.is_file(), "directory": target.is_dir()}[condition]
        return path_info(target) if success else None
    return _wait(executor, timeout, interval, check)


class StableArgs(WaitArgs):
    stable_seconds: float = Field(default=1.0, gt=0)
    marker_path: str | None = None
    expected_sha256: str | None = None


@register("Waits", "system_wait_for_file_stable", StableArgs)
def wait_for_file_stable(executor, path, timeout=30, interval=0.2, stable_seconds=1.0, marker_path=None, expected_sha256=None):
    """Observe stable file identity/size/mtime, optionally requiring a producer marker and SHA-256. Stability alone does not prove completion."""
    target = executor.resolve_path(path)
    marker = executor.resolve_path(marker_path) if marker_path else None
    previous = None
    since = time.monotonic()
    def check():
        nonlocal previous, since
        if not target.is_file() or marker is not None and not marker.exists():
            previous = None
            since = time.monotonic()
            return None
        st = target.stat()
        signature = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        if signature != previous:
            previous, since = signature, time.monotonic()
            return None
        if time.monotonic() - since < stable_seconds:
            return None
        if expected_sha256 is not None and hash_path(target) != expected_sha256:
            return None
        return {**path_info(target), "stable_seconds": stable_seconds,
                "producer_marker_observed": marker is not None, "checksum_verified": expected_sha256 is not None,
                "completion_proven_by_stability": False}
    return _wait(executor, timeout, interval, check)


class AccessArgs(WaitArgs):
    mode: Literal["read", "write"] = "read"


@register("Waits", "system_wait_for_file_access", AccessArgs)
def wait_for_file_access(executor, path, timeout=30, interval=0.2, mode="read"):
    """Wait until opening an existing file succeeds without truncation; this does not reserve it or prove another app released every lock."""
    target = executor.resolve_path(path)
    def check():
        try:
            fd = os.open(target, os.O_RDONLY if mode == "read" else os.O_WRONLY)
            os.close(fd)
            return {"path": str(target), "accessible": True, "mode": mode, "reserved": False}
        except (PermissionError, FileNotFoundError):
            return None
    return _wait(executor, timeout, interval, check)


class ContentWaitArgs(WaitArgs):
    text: str = Field(min_length=1)
    encoding: str = "utf-8"


@register("Waits", "system_wait_for_content", ContentWaitArgs)
def wait_for_content(executor, path, text, timeout=30, interval=0.2, encoding="utf-8"):
    """Wait for literal text in a bounded file; oversized files require a narrower producer output."""
    target = executor.resolve_path(path)
    def check():
        if not target.is_file():
            return None
        with target.open("rb") as reader:
            data = reader.read(executor.limits.max_read_bytes + 1)
        if len(data) > executor.limits.max_read_bytes:
            raise ToolError("ReadLimit", "File exceeds max_read_bytes")
        decoded = data.decode(encoding)
        index = decoded.find(text)
        return {"path": str(target), "found": True, "character_offset": index} if index >= 0 else None
    return _wait(executor, timeout, interval, check)


def _snapshot(executor, root, recursive):
    excluded = executor.state_dir if executor.state_dir != root else None
    entries = (bounded_walk(root, max_entries=executor.limits.max_entries, exclude_paths=[excluded] if excluded else [])
               if recursive else root.iterdir())
    snapshot = {}
    for target in entries:
        if excluded is not None and target == excluded:
            continue
        if len(snapshot) >= executor.limits.max_entries:
            raise ToolError("EntryLimit", "Watch scope exceeds max_entries")
        st = target.lstat()
        snapshot[str(target)] = [st.st_size, st.st_mtime_ns, st.st_ino, st.st_mode]
    return snapshot


class WatchStartArgs(PathArgs):
    recursive: bool = True


@register("Watches", "system_watch_start", WatchStartArgs, mutates=True)
def watch_start(executor, path, recursive=True):
    """Start a durable polling watch. Events are observed differences between polls, not a complete OS event stream."""
    root = executor.resolve_path(path)
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    identifier = uuid4().hex
    record = {"watch_id": identifier, "path": str(root), "recursive": recursive, "active": True,
              "snapshot": _snapshot(executor, root, recursive), "events": [], "sequence": 0}
    _save(_id_path(executor, "watches", identifier), record)
    return {"watch_id": identifier, "cursor": 0, "method": "polling_snapshot", "intermediate_events_may_be_missed": True}


class WatchEventsArgs(SystemArgs):
    watch_id: str
    cursor: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=10000)


@register("Watches", "system_watch_events", WatchEventsArgs, mutates=True)
def watch_events(executor, watch_id, cursor=0, limit=100):
    """Poll current state and read changes after a cursor. Reports cursor expiry instead of silently losing retained events."""
    location = _id_path(executor, "watches", watch_id)
    with executor.lock:
        record = json.loads(location.read_text(encoding="utf-8"))
        if record["active"]:
            current = _snapshot(executor, Path(record["path"]), record["recursive"])
            old = record["snapshot"]
            for path in sorted(old.keys() | current.keys()):
                event = "created" if path not in old else "deleted" if path not in current else "modified" if old[path] != current[path] else None
                if event:
                    record["sequence"] += 1
                    record["events"].append({"cursor": record["sequence"], "event": event, "path": path, "observed_at": time.time()})
            record["events"] = record["events"][-executor.limits.max_entries:]
            record["snapshot"] = current
            _save(location, record)
        events = record["events"]
        if events and cursor < events[0]["cursor"] - 1:
            raise ToolError("CursorExpired", "Older watch events have expired; rescan the directory",
                            details={"oldest_cursor": events[0]["cursor"], "latest_cursor": record["sequence"]})
        if cursor > record["sequence"]:
            raise ValueError("Cursor is ahead of this watch")
        selected = [event for event in events if event["cursor"] > cursor][:limit]
    return {"watch_id": watch_id, "events": selected, "cursor": selected[-1]["cursor"] if selected else cursor,
            "latest_cursor": record["sequence"], "active": record["active"], "method": "polling_snapshot"}


class WatchArgs(SystemArgs):
    watch_id: str


@register("Watches", "system_watch_stop", WatchArgs, mutates=True)
def watch_stop(executor, watch_id):
    """Stop a watch while retaining already observed events for cursor reads."""
    location = _id_path(executor, "watches", watch_id)
    with executor.lock:
        record = json.loads(location.read_text(encoding="utf-8"))
        record["active"] = False
        _save(location, record)
    return {"watch_id": watch_id, "active": False}


@contextmanager
def _guard(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            if not stream.read(1):
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _lease_path(executor, resource):
    identifier = hashlib.sha256(str(executor.resolve_path(resource, follow_symlinks=True)).encode()).hexdigest()
    return executor.state_dir / "locks" / f"{identifier}.json"


class LockArgs(SystemArgs):
    resource: str


class AcquireArgs(LockArgs):
    owner: str = Field(min_length=1)
    lease_seconds: float = Field(default=300, gt=0, le=86400)


@register("Coordination", "system_lock_acquire", AcquireArgs, mutates=True)
def lock_acquire(executor, resource, owner, lease_seconds=300):
    """Acquire a cooperative lease shared by executors with the same state_dir. Does not lock out unrelated applications."""
    location = _lease_path(executor, resource)
    with _guard(location.with_suffix(".guard")):
        existing = json.loads(location.read_text(encoding="utf-8")) if location.exists() else None
        if existing and existing["expires_at"] > time.time():
            raise ToolError("ResourceBusy", "Another active lease owns this resource", retryable=True,
                            details={"owner": existing["owner"], "expires_at": existing["expires_at"]})
        record = {"resource": str(executor.resolve_path(resource, follow_symlinks=True)), "owner": owner,
                  "token": uuid4().hex, "expires_at": time.time() + lease_seconds, "pid": os.getpid()}
        _save(location, record)
    return {**record, "scope": "cooperative_same_state_dir"}


@register("Coordination", "system_lock_status", LockArgs)
def lock_status(executor, resource):
    """Inspect lease ownership and expiration without renewing it."""
    location = _lease_path(executor, resource)
    if not location.exists():
        return {"resource": resource, "locked": False}
    record = json.loads(location.read_text(encoding="utf-8"))
    return {k: v for k, v in {**record, "locked": record["expires_at"] > time.time()}.items() if k != "token"}


class ReleaseArgs(LockArgs):
    token: str


class RenewArgs(ReleaseArgs):
    lease_seconds: float = Field(default=300, gt=0, le=86400)


@register("Coordination", "system_lock_renew", RenewArgs, mutates=True)
def lock_renew(executor, resource, token, lease_seconds=300):
    """Renew only the caller's unexpired lease; an expired lease must be acquired again."""
    location = _lease_path(executor, resource)
    with _guard(location.with_suffix(".guard")):
        record = json.loads(location.read_text(encoding="utf-8"))
        if record["token"] != token or record["expires_at"] <= time.time():
            raise ToolError("LeaseLost", "Lease token is wrong or expired")
        record["expires_at"] = time.time() + lease_seconds
        _save(location, record)
    return record


@register("Coordination", "system_lock_release", ReleaseArgs, mutates=True)
def lock_release(executor, resource, token):
    """Release only a matching lease token; never clear a newer owner's lease."""
    location = _lease_path(executor, resource)
    with _guard(location.with_suffix(".guard")):
        record = json.loads(location.read_text(encoding="utf-8"))
        if record["token"] != token:
            raise ToolError("LeaseLost", "Lease belongs to a different token")
        location.unlink()
    return {"resource": resource, "released": True}


class ClaimArgs(PathArgs):
    processing_directory: str


@register("Coordination", "system_claim_file", ClaimArgs, mutates=True)
def claim_file(executor, path, processing_directory):
    """Claim a regular file by an atomic same-filesystem rename into a unique work name, with a durable claim record."""
    source, folder = executor.resolve_path(path), executor.resolve_path(processing_directory)
    if not source.is_file() or source.is_symlink() or not folder.is_dir():
        raise ValueError("Claim requires a regular source and an existing processing directory")
    if source.stat().st_dev != folder.stat().st_dev:
        raise ValueError("Atomic file claims require source and processing directory on the same filesystem")
    identifier = uuid4().hex
    target = folder / f"{identifier}-{source.name}"
    record = {"claim_id": identifier, "source": str(source), "path": str(target), "state": "prepared"}
    location = _id_path(executor, "claims", identifier)
    _save(location, record)
    # Rename removes the source name atomically: a second claimant cannot link the same input first.
    os.rename(source, target)
    record.update(state="claimed", sha256=hash_path(target))
    _save(location, record)
    return record


class ClaimReleaseArgs(SystemArgs):
    claim_id: str


@register("Coordination", "system_release_file", ClaimReleaseArgs, mutates=True)
def release_file(executor, claim_id):
    """Return a claimed file to its original absent path; retain changes made while claimed."""
    location = _id_path(executor, "claims", claim_id)
    record = json.loads(location.read_text(encoding="utf-8"))
    if record["state"] != "claimed":
        raise ValueError("Claim is not active")
    result = _move_file(Path(record["path"]), Path(record["source"]))
    record["state"] = "released"
    _save(location, record)
    return {**record, "result": result}


class QuarantineArgs(PathArgs):
    destination_directory: str
    reason: str = Field(min_length=1)


@register("Coordination", "system_quarantine_file", QuarantineArgs, mutates=True)
def quarantine_file(executor, path, destination_directory, reason):
    """Move a problematic input to a uniquely named quarantine file and persist its reason."""
    source, folder = executor.resolve_path(path), executor.resolve_path(destination_directory)
    identifier = uuid4().hex
    target = folder / f"{identifier}-{source.name}"
    result = _move_file(source, target)
    record = {"id": identifier, "source": str(source), "path": str(target), "reason": reason, "created_at": time.time()}
    _save(_id_path(executor, "quarantine", identifier), record)
    return {**record, "result": result}
