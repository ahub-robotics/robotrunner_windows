"""Typed models describing an unattended execution request, state and result."""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional, Sequence

from security.redaction import redact_command, redact_value

from .credentials import WindowsUser
from .errors import ConfigurationError

__all__ = [
    "ExecutionStatus",
    "ExecutionRequest",
    "ExecutionState",
    "ExecutionResult",
    "SerializedException",
    "TERMINAL_STATUSES",
]


class ExecutionStatus(str, Enum):
    """Lifecycle of one unattended execution."""

    PENDING = "pending"
    VALIDATING = "validating"
    ACQUIRING_LOCK = "acquiring_lock"
    RESOLVING_SESSION = "resolving_session"
    CONNECTING_RDP = "connecting_rdp"
    WAITING_FOR_SESSION = "waiting_for_session"
    WAITING_FOR_PROFILE = "waiting_for_profile"
    STARTING_EXECUTOR = "starting_executor"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"

    @property
    def is_terminal(self) -> bool:
        return self in TERMINAL_STATUSES


TERMINAL_STATUSES = frozenset(
    {
        ExecutionStatus.COMPLETED,
        ExecutionStatus.FAILED,
        ExecutionStatus.CANCELLED,
        ExecutionStatus.TIMEOUT,
    }
)


@dataclass(frozen=True)
class SerializedException:
    """A robot-side exception rendered into plain data."""

    type: str
    message: str
    traceback: str = ""

    def to_dict(self) -> "dict[str, Any]":
        return {
            "type": self.type,
            "message": self.message,
            "traceback": self.traceback,
        }

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "Optional[SerializedException]":
        if not data:
            return None
        return cls(
            type=str(data.get("type", "Exception")),
            message=str(data.get("message", "")),
            traceback=str(data.get("traceback", "")),
        )

    @classmethod
    def from_exception(cls, exc: BaseException, *, include_traceback: bool = True) -> "SerializedException":
        import traceback as _tb

        tb = ""
        if include_traceback:
            tb = "".join(_tb.format_exception(type(exc), exc, exc.__traceback__))
        return cls(type=type(exc).__name__, message=str(exc), traceback=tb)


@dataclass
class ExecutionRequest:
    """Everything the service needs to run one job inside an RDP session.

    ``arguments`` is handed to the executor as JSON over the named pipe.  It
    must therefore be JSON-serialisable and **must not** contain secrets: the
    executor writes it to its own log.
    """

    windows_user: WindowsUser
    command: "tuple[str, ...]"
    execution_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    arguments: "dict[str, Any]" = field(default_factory=dict)
    working_directory: Optional[str] = None
    environment: "dict[str, str]" = field(default_factory=dict)
    timeout_seconds: Optional[float] = None
    #: Overrides for the configured session policies (``None`` = use config).
    existing_session_policy: Optional[str] = None
    completion_policy: Optional[str] = None
    #: Marks the job as UI automation; used by the one-job-per-session guard.
    ui_job: bool = True
    #: Free-form, non-sensitive labels propagated to logs.
    labels: "dict[str, str]" = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.windows_user = WindowsUser.parse(self.windows_user)
        self.command = tuple(str(part) for part in self.command)
        self.validate()

    def validate(self) -> None:
        """Raise :class:`ConfigurationError` if the request is unusable."""
        if not self.execution_id or not str(self.execution_id).strip():
            raise ConfigurationError("execution_id must not be empty")
        if not self.command:
            raise ConfigurationError(
                "command must contain at least the executable",
                details={"execution_id": self.execution_id},
            )
        if any(not part.strip() for part in self.command):
            raise ConfigurationError(
                "command contains an empty argument",
                details={"execution_id": self.execution_id},
            )
        if self.timeout_seconds is not None and self.timeout_seconds <= 0:
            raise ConfigurationError(
                "timeout_seconds must be positive",
                details={"execution_id": self.execution_id},
            )
        for key in self.arguments:
            if not isinstance(key, str):
                raise ConfigurationError("argument keys must be strings")
        for key, value in self.environment.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ConfigurationError("environment must map str -> str")

    @property
    def executable(self) -> str:
        return self.command[0]

    def to_public_dict(self) -> "dict[str, Any]":
        """Redacted view, safe for logs and persistence."""
        return {
            "execution_id": self.execution_id,
            "user": self.windows_user.masked,
            "command": redact_command(self.command),
            "arguments": redact_value(self.arguments),
            "working_directory": self.working_directory,
            "timeout_seconds": self.timeout_seconds,
            "ui_job": self.ui_job,
            "labels": dict(self.labels),
        }


@dataclass
class ExecutionState:
    """Mutable, observable state of a running execution.

    Only non-sensitive fields are stored here; this object is what gets
    persisted for crash recovery and returned by
    ``RobotSessionManager.get_execution_status``.
    """

    execution_id: str
    user_key: str
    masked_user: str
    status: ExecutionStatus = ExecutionStatus.PENDING
    session_id: Optional[int] = None
    freerdp_pid: Optional[int] = None
    executor_pid: Optional[int] = None
    pipe_name: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    last_heartbeat_at: Optional[float] = None
    message: str = ""
    error_code: Optional[str] = None
    #: Set when the manager created (rather than reused) the session.
    session_created_by_runner: bool = False
    #: Set when the manager launched (rather than adopted) FreeRDP.
    freerdp_owned: bool = False
    attempts: int = 0

    def touch(self, status: Optional[ExecutionStatus] = None, message: str = "") -> None:
        if status is not None:
            self.status = status
            if status is ExecutionStatus.RUNNING and self.started_at is None:
                self.started_at = time.time()
            if status.is_terminal and self.finished_at is None:
                self.finished_at = time.time()
        if message:
            self.message = message
        self.updated_at = time.time()

    @property
    def duration_seconds(self) -> Optional[float]:
        if self.started_at is None:
            return None
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.started_at)

    def to_public_dict(self) -> "dict[str, Any]":
        return {
            "execution_id": self.execution_id,
            "status": self.status.value,
            "user": self.masked_user,
            "session_id": self.session_id,
            "freerdp_pid": self.freerdp_pid,
            "executor_pid": self.executor_pid,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "last_heartbeat_at": self.last_heartbeat_at,
            "duration_seconds": self.duration_seconds,
            "message": self.message,
            "error_code": self.error_code,
            "session_created_by_runner": self.session_created_by_runner,
            "attempts": self.attempts,
        }

    @classmethod
    def from_public_dict(cls, data: Mapping[str, Any]) -> "ExecutionState":
        state = cls(
            execution_id=str(data["execution_id"]),
            user_key=str(data.get("user_key", "")),
            masked_user=str(data.get("user", data.get("masked_user", ""))),
        )
        raw_status = str(data.get("status", ExecutionStatus.PENDING.value))
        try:
            state.status = ExecutionStatus(raw_status)
        except ValueError:
            state.status = ExecutionStatus.FAILED
        for attribute in (
            "session_id",
            "freerdp_pid",
            "executor_pid",
            "pipe_name",
            "created_at",
            "updated_at",
            "started_at",
            "finished_at",
            "last_heartbeat_at",
            "error_code",
            "attempts",
        ):
            if data.get(attribute) is not None:
                setattr(state, attribute, data[attribute])
        state.message = str(data.get("message", ""))
        state.session_created_by_runner = bool(data.get("session_created_by_runner", False))
        state.freerdp_owned = bool(data.get("freerdp_owned", False))
        return state


@dataclass
class ExecutionResult:
    """Final outcome of an execution."""

    execution_id: str
    status: ExecutionStatus
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    duration_seconds: float = 0.0
    session_id: Optional[int] = None
    error: Optional[str] = None
    error_code: Optional[str] = None
    exception: Optional[SerializedException] = None
    details: "dict[str, Any]" = field(default_factory=dict)

    @property
    def succeeded(self) -> bool:
        return self.status is ExecutionStatus.COMPLETED and (self.exit_code in (0, None))

    def to_public_dict(self) -> "dict[str, Any]":
        return {
            "execution_id": self.execution_id,
            "status": self.status.value,
            "succeeded": self.succeeded,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_seconds": self.duration_seconds,
            "session_id": self.session_id,
            "error": self.error,
            "error_code": self.error_code,
            "exception": self.exception.to_dict() if self.exception else None,
            "details": redact_value(self.details),
        }


def build_command(parts: Sequence[str]) -> "tuple[str, ...]":
    """Normalise a command sequence into an immutable tuple of strings."""
    return tuple(str(part) for part in parts)
