"""Crash-recovery persistence for executions.

Only **non-sensitive** fields are written: execution id, status, masked user,
session id, pids, timestamps.  Never the command line (it may carry
arguments), never the arguments themselves, never credentials.

The store is a directory of small JSON files, one per execution, written
atomically with ``os.replace``.  A directory instead of a single file means a
crash mid-write can lose at most one record, and no locking is needed between
readers and writers.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from typing import Any, Iterable, Optional

from models.execution import ExecutionState, ExecutionStatus

__all__ = ["ExecutionStateStore"]

logger = logging.getLogger("robot_runner.rdp.state")

_SAFE = str.maketrans({"\\": "_", "/": "_", ":": "_", "*": "_", "?": "_",
                       '"': "_", "<": "_", ">": "_", "|": "_", " ": "_"})

#: Statuses that mean "this execution was interrupted by a service restart".
_NON_TERMINAL = frozenset(
    status for status in ExecutionStatus if not status.is_terminal
)


class ExecutionStateStore:
    """Persists :class:`~models.execution.ExecutionState` records."""

    def __init__(self, directory: str, *, retention_seconds: float = 7 * 24 * 3600) -> None:
        self._directory = directory
        self._retention = float(retention_seconds)
        try:
            os.makedirs(self._directory, exist_ok=True)
        except OSError as exc:  # pragma: no cover - permissions
            logger.warning("could not create the state directory: %s", exc)

    @property
    def directory(self) -> str:
        return self._directory

    def _path(self, execution_id: str) -> str:
        return os.path.join(self._directory, f"{str(execution_id).translate(_SAFE)}.json")

    # -- write -------------------------------------------------------------
    def save(self, state: ExecutionState) -> None:
        """Persist one record atomically. Never raises."""
        payload = state.to_public_dict()
        payload["user_key"] = state.user_key
        payload["freerdp_owned"] = state.freerdp_owned
        payload["schema"] = 1
        path = self._path(state.execution_id)
        try:
            directory = os.path.dirname(path)
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=directory, delete=False, suffix=".tmp"
            ) as handle:
                json.dump(payload, handle, default=str)
                temporary = handle.name
            os.replace(temporary, path)
        except OSError as exc:
            logger.warning(
                "could not persist the execution state",
                extra={"event": "state.save_failed",
                       "execution_id": state.execution_id,
                       "detail": {"error": str(exc)}},
            )

    # -- read --------------------------------------------------------------
    def load(self, execution_id: str) -> Optional[ExecutionState]:
        path = self._path(execution_id)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return ExecutionState.from_public_dict(json.load(handle))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError) as exc:
            logger.warning(
                "could not read the execution state file",
                extra={"event": "state.load_failed",
                       "detail": {"path": path, "error": str(exc)}},
            )
            return None

    def load_all(self) -> "list[ExecutionState]":
        states: list[ExecutionState] = []
        if not os.path.isdir(self._directory):
            return states
        for entry in sorted(os.listdir(self._directory)):
            if not entry.endswith(".json"):
                continue
            try:
                with open(os.path.join(self._directory, entry), "r",
                          encoding="utf-8") as handle:
                    states.append(ExecutionState.from_public_dict(json.load(handle)))
            except Exception:  # noqa: BLE001 - one bad file must not break recovery
                continue
        return states

    # -- delete / maintenance ---------------------------------------------
    def delete(self, execution_id: str) -> bool:
        try:
            os.remove(self._path(execution_id))
            return True
        except FileNotFoundError:
            return False
        except OSError:
            return False

    def purge_expired(self, *, now: Optional[float] = None) -> int:
        """Delete terminal records older than the retention window."""
        now = time.time() if now is None else now
        removed = 0
        for state in self.load_all():
            if not state.status.is_terminal:
                continue
            finished = state.finished_at or state.updated_at
            if finished and (now - float(finished)) > self._retention:
                if self.delete(state.execution_id):
                    removed += 1
        return removed

    # -- recovery ----------------------------------------------------------
    def mark_interrupted(self, *, message: str = "") -> "list[ExecutionState]":
        """Flag executions that were still running when the service died.

        We deliberately do **not** try to re-adopt the orphaned FreeRDP or
        executor processes: Robot Runner only terminates what it created *and*
        still tracks.  Orphans are reported so an operator can decide.
        """
        interrupted: list[ExecutionState] = []
        message = message or (
            "the service restarted while this execution was in progress"
        )
        for state in self.load_all():
            if state.status.is_terminal:
                continue
            state.touch(ExecutionStatus.FAILED, message)
            state.error_code = "service_restarted"
            self.save(state)
            interrupted.append(state)
            logger.warning(
                "execution interrupted by a service restart",
                extra={
                    "event": "execution.interrupted",
                    "execution_id": state.execution_id,
                    "session_id": state.session_id,
                    "user": state.masked_user,
                    "freerdp_pid": state.freerdp_pid,
                    "executor_pid": state.executor_pid,
                    "detail": {
                        "note": (
                            "any FreeRDP or executor process left behind is NOT "
                            "terminated automatically; review it manually"
                        )
                    },
                },
            )
        return interrupted

    def iter_active(self) -> "Iterable[ExecutionState]":
        """Yield the records that are not in a terminal state."""
        for state in self.load_all():
            if state.status in _NON_TERMINAL:
                yield state

    def to_public_list(self) -> "list[dict[str, Any]]":
        return [state.to_public_dict() for state in self.load_all()]
