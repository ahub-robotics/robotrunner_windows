"""Per-user and per-session locks with crash recovery.

Two orders arriving at the same moment for ``MACHINE\\robot01`` must not both
try to create a session: the second would either race the first or start a
duplicate RDP logon.  We therefore serialise on two keys:

* the **robot user** -- only one execution may be establishing/holding a
  session for a given account;
* the **session id** -- only one UI job at a time inside a given session.

The lock is held both in-process (a :class:`threading.Lock`, cheap and exact)
and on disk (a file under ``%ProgramData%``), so a lock survives long enough to
be *diagnosed* after a crash, and is reclaimed automatically:

* if the recorded owner PID no longer exists, or
* if the machine booted after the lock was written, or
* if the lock is older than ``stale_lock_seconds`` and its owner is gone.

Robot Runner never force-releases a lock whose owner process is still alive.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

from models.errors import SessionAlreadyInUseError

__all__ = ["LockInfo", "LockManager", "boot_id"]

logger = logging.getLogger("robot_runner.rdp.locks")

_SAFE = str.maketrans({"\\": "#", "/": "#", ":": "#", "*": "#", "?": "#",
                       '"': "#", "<": "#", ">": "#", "|": "#", " ": "_"})


def boot_id() -> float:
    """Return a value that changes on every reboot.

    ``psutil.boot_time()`` is exact; when psutil is unavailable we fall back to
    ``0.0``, which simply disables the "stale after reboot" heuristic (the PID
    check still applies).
    """
    try:
        import psutil  # type: ignore

        return float(psutil.boot_time())
    except Exception:  # noqa: BLE001
        return 0.0


def _process_alive(pid: int) -> bool:
    """Return ``True`` when *pid* is a live process."""
    if pid <= 0:
        return False
    try:
        import psutil  # type: ignore

        return psutil.pid_exists(int(pid))
    except ImportError:
        pass
    if os.name == "nt":  # pragma: no cover - Windows only
        try:
            import win32api  # type: ignore
            import win32con  # type: ignore

            handle = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION,
                                          False, int(pid))
            win32api.CloseHandle(handle)
            return True
        except Exception:  # noqa: BLE001
            return False
    try:  # pragma: no cover - POSIX fallback
        os.kill(int(pid), 0)
        return True
    except (OSError, ProcessLookupError):
        return False


@dataclass
class LockInfo:
    """What is recorded on disk for a held lock."""

    key: str
    owner_pid: int
    execution_id: str
    acquired_at: float
    boot_id: float
    hostname: str = ""
    extra: "dict[str, Any]" = field(default_factory=dict)

    def to_dict(self) -> "dict[str, Any]":
        return {
            "key": self.key,
            "owner_pid": self.owner_pid,
            "execution_id": self.execution_id,
            "acquired_at": self.acquired_at,
            "boot_id": self.boot_id,
            "hostname": self.hostname,
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: "dict[str, Any]") -> "LockInfo":
        return cls(
            key=str(data.get("key", "")),
            owner_pid=int(data.get("owner_pid", 0)),
            execution_id=str(data.get("execution_id", "")),
            acquired_at=float(data.get("acquired_at", 0.0)),
            boot_id=float(data.get("boot_id", 0.0)),
            hostname=str(data.get("hostname", "")),
            extra=dict(data.get("extra") or {}),
        )

    def is_stale(self, *, current_boot_id: float, stale_after: float,
                 now: Optional[float] = None) -> bool:
        """Decide whether this lock may be reclaimed.

        Rules, in order:

        1. the machine rebooted since the lock was written -> stale (every
           recorded PID is meaningless after a reboot);
        2. the owner process is still alive -> **not** stale, ever;
        3. the owner is gone but the lock is younger than ``stale_after`` ->
           not yet stale (grace period, avoids racing a process that is only
           just starting up);
        4. otherwise -> stale.
        """
        now = time.time() if now is None else now
        if current_boot_id and self.boot_id and current_boot_id != self.boot_id:
            return True
        if _process_alive(self.owner_pid):
            return False
        if stale_after > 0 and (now - self.acquired_at) < stale_after:
            return False
        return True


class LockManager:
    """Issues re-entrant-safe locks keyed by robot user and by session id."""

    def __init__(
        self,
        lock_directory: str,
        *,
        stale_lock_seconds: float = 60.0,
        hostname: str = "",
    ) -> None:
        self._directory = lock_directory
        self._stale_after = float(stale_lock_seconds)
        self._hostname = hostname or os.environ.get("COMPUTERNAME", "")
        self._boot_id = boot_id()
        self._guard = threading.Lock()
        self._local_locks: dict[str, threading.Lock] = {}
        self._held: dict[str, LockInfo] = {}
        try:
            os.makedirs(self._directory, exist_ok=True)
        except OSError as exc:  # pragma: no cover - permissions
            logger.warning("could not create the lock directory: %s", exc)

    # -- keys --------------------------------------------------------------
    @staticmethod
    def user_key(user_key: str) -> str:
        return f"user::{user_key.lower()}"

    @staticmethod
    def session_key(session_id: int) -> str:
        return f"session::{int(session_id)}"

    def _path(self, key: str) -> str:
        return os.path.join(self._directory, f"{key.translate(_SAFE)}.lock")

    def _local_lock(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._local_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._local_locks[key] = lock
            return lock

    # -- inspection --------------------------------------------------------
    def read(self, key: str) -> Optional[LockInfo]:
        """Return the recorded owner of *key*, or ``None``."""
        path = self._path(key)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return LockInfo.from_dict(json.load(handle))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, json.JSONDecodeError):
            # A corrupt lock file is treated as absent but reported.
            logger.warning(
                "corrupt lock file; treating it as free",
                extra={"event": "lock.corrupt", "detail": {"path": path}},
            )
            return None

    def list_locks(self) -> "list[LockInfo]":
        """Return every lock file currently on disk."""
        result: list[LockInfo] = []
        if not os.path.isdir(self._directory):
            return result
        for entry in sorted(os.listdir(self._directory)):
            if not entry.endswith(".lock"):
                continue
            try:
                with open(os.path.join(self._directory, entry), "r",
                          encoding="utf-8") as handle:
                    result.append(LockInfo.from_dict(json.load(handle)))
            except Exception:  # noqa: BLE001
                continue
        return result

    def recover_stale_locks(self) -> "list[str]":
        """Delete locks whose owner is gone. Called once at service start."""
        removed: list[str] = []
        for info in self.list_locks():
            if info.is_stale(current_boot_id=self._boot_id,
                             stale_after=self._stale_after):
                path = self._path(info.key)
                try:
                    os.remove(path)
                    removed.append(info.key)
                    logger.warning(
                        "reclaimed an abandoned lock",
                        extra={
                            "event": "lock.reclaimed",
                            "execution_id": info.execution_id or None,
                            "detail": {"key": info.key,
                                       "owner_pid": info.owner_pid},
                        },
                    )
                except OSError:
                    continue
        return removed

    # -- acquisition -------------------------------------------------------
    @contextmanager
    def acquire(
        self,
        key: str,
        *,
        execution_id: str,
        timeout: float = 0.0,
        description: str = "",
    ) -> Iterator[LockInfo]:
        """Acquire *key* or raise :class:`SessionAlreadyInUseError`.

        ``timeout=0`` fails immediately when the lock is taken.
        """
        local = self._local_lock(key)
        wait_seconds = max(0.0, float(timeout))
        deadline = time.monotonic() + wait_seconds
        if wait_seconds > 0:
            acquired_locally = local.acquire(timeout=wait_seconds)
        else:
            acquired_locally = local.acquire(blocking=False)
        if not acquired_locally:
            holder = self._held.get(key)
            raise SessionAlreadyInUseError(
                description or "the resource is already in use by another execution",
                details={
                    "lock": key,
                    "held_by_execution": holder.execution_id if holder else None,
                },
            )

        info: Optional[LockInfo] = None
        try:
            info = self._claim_file(key, execution_id, deadline)
            self._held[key] = info
            logger.debug(
                "lock acquired",
                extra={"event": "lock.acquired", "execution_id": execution_id,
                       "detail": {"key": key}},
            )
            yield info
        finally:
            self._held.pop(key, None)
            if info is not None:
                self._release_file(key)
            local.release()
            logger.debug(
                "lock released",
                extra={"event": "lock.released", "execution_id": execution_id,
                       "detail": {"key": key}},
            )

    def _claim_file(self, key: str, execution_id: str, deadline: float) -> LockInfo:
        path = self._path(key)
        info = LockInfo(
            key=key,
            owner_pid=os.getpid(),
            execution_id=execution_id,
            acquired_at=time.time(),
            boot_id=self._boot_id,
            hostname=self._hostname,
        )
        payload = json.dumps(info.to_dict()).encode("utf-8")

        while True:
            try:
                # O_EXCL makes creation atomic across processes.
                descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(descriptor, payload)
                finally:
                    os.close(descriptor)
                return info
            except FileExistsError:
                existing = self.read(key)
                if existing is None or existing.is_stale(
                    current_boot_id=self._boot_id, stale_after=self._stale_after
                ):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                    continue
                if time.monotonic() >= deadline:
                    raise SessionAlreadyInUseError(
                        "another Robot Runner execution already holds this lock",
                        details={
                            "lock": key,
                            "held_by_execution": existing.execution_id,
                            "owner_pid": existing.owner_pid,
                            "acquired_at": existing.acquired_at,
                        },
                    )
                time.sleep(0.2)
            except OSError as exc:
                # Losing the on-disk lock must not break the in-process lock,
                # which is the authoritative one inside a single service.
                logger.warning(
                    "could not write the lock file; continuing with the "
                    "in-process lock only",
                    extra={"event": "lock.file_unavailable",
                           "detail": {"key": key, "error": str(exc)}},
                )
                return info

    def _release_file(self, key: str) -> None:
        path = self._path(key)
        existing = self.read(key)
        if existing is not None and existing.owner_pid != os.getpid():
            # Never delete somebody else's lock.
            return
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as exc:  # pragma: no cover - permissions
            logger.warning("could not remove the lock file: %s", exc)
