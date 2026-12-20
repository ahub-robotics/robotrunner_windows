"""Message types exchanged between the service (session 0) and the executor.

Direction legend: ``S -> E`` service to executor, ``E -> S`` executor to service.

======================  =========  ==========================================
Type                    Direction  Purpose
======================  =========  ==========================================
``start``               S -> E     job definition (command, arguments, paths)
``started``             E -> S     executor is alive; reports session/user/pid
``heartbeat``           E -> S     liveness ping every ``heartbeat_seconds``
``log``                 E -> S     a line of robot output
``cancel``              S -> E     stop the robot and its children
``completed``           E -> S     final result, exit code 0..n
``failed``              E -> S     terminal failure with serialised exception
``ack``                 both       optional acknowledgement of a message id
======================  =========  ==========================================
"""
from __future__ import annotations

import itertools
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional

from models.errors import IpcProtocolError
from security.redaction import redact_value

__all__ = [
    "PROTOCOL_VERSION",
    "MessageType",
    "Message",
    "build_message",
    "parse_message",
    "next_message_id",
]

#: Bumped whenever the wire format changes incompatibly.
PROTOCOL_VERSION = 1

_counter = itertools.count(1)


def next_message_id() -> int:
    """Monotonic, process-local message id."""
    return next(_counter)


class MessageType(str, Enum):
    START = "start"
    STARTED = "started"
    HEARTBEAT = "heartbeat"
    LOG = "log"
    CANCEL = "cancel"
    COMPLETED = "completed"
    FAILED = "failed"
    ACK = "ack"

    @classmethod
    def parse(cls, value: Any) -> "MessageType":
        try:
            return cls(str(value))
        except ValueError as exc:
            raise IpcProtocolError(
                "unknown message type",
                details={"type": str(value),
                         "known": [member.value for member in cls]},
            ) from exc


#: Messages only the service may send.
SERVICE_MESSAGES = frozenset({MessageType.START, MessageType.CANCEL, MessageType.ACK})
#: Messages only the executor may send.
EXECUTOR_MESSAGES = frozenset(
    {
        MessageType.STARTED,
        MessageType.HEARTBEAT,
        MessageType.LOG,
        MessageType.COMPLETED,
        MessageType.FAILED,
        MessageType.ACK,
    }
)
#: Terminal messages that end the conversation.
TERMINAL_MESSAGES = frozenset({MessageType.COMPLETED, MessageType.FAILED})


@dataclass(frozen=True)
class Message:
    """A validated protocol message."""

    type: MessageType
    execution_id: str
    payload: "dict[str, Any]" = field(default_factory=dict)
    message_id: int = 0
    timestamp: float = 0.0
    version: int = PROTOCOL_VERSION

    def to_wire(self) -> "dict[str, Any]":
        return {
            "v": self.version,
            "id": self.message_id,
            "ts": self.timestamp,
            "type": self.type.value,
            "execution_id": self.execution_id,
            "payload": self.payload,
        }

    def to_public_dict(self) -> "dict[str, Any]":
        """Redacted view for logging."""
        return {
            "type": self.type.value,
            "execution_id": self.execution_id,
            "message_id": self.message_id,
            "payload": redact_value(self.payload),
        }

    @property
    def is_terminal(self) -> bool:
        return self.type in TERMINAL_MESSAGES


def build_message(
    message_type: "MessageType | str",
    execution_id: str,
    payload: Optional[Mapping[str, Any]] = None,
    *,
    message_id: Optional[int] = None,
    timestamp: Optional[float] = None,
) -> Message:
    """Create a well-formed :class:`Message`."""
    if not execution_id or not str(execution_id).strip():
        raise IpcProtocolError("execution_id is required on every message")
    return Message(
        type=MessageType.parse(getattr(message_type, "value", message_type)),
        execution_id=str(execution_id),
        payload=dict(payload or {}),
        message_id=next_message_id() if message_id is None else int(message_id),
        timestamp=time.time() if timestamp is None else float(timestamp),
    )


def parse_message(
    raw: Any,
    *,
    expected_execution_id: Optional[str] = None,
    allowed_types: Optional["frozenset[MessageType] | set[MessageType]"] = None,
) -> Message:
    """Validate a decoded frame and turn it into a :class:`Message`.

    ``allowed_types`` lets each side reject messages the peer must never send,
    which stops a compromised executor from, say, injecting a ``cancel``.
    """
    if not isinstance(raw, Mapping):
        raise IpcProtocolError(
            "message must be a JSON object",
            details={"got": type(raw).__name__},
        )

    version = raw.get("v", PROTOCOL_VERSION)
    try:
        version = int(version)
    except (TypeError, ValueError) as exc:
        raise IpcProtocolError("invalid protocol version",
                               details={"v": str(version)}) from exc
    if version != PROTOCOL_VERSION:
        raise IpcProtocolError(
            "unsupported protocol version",
            details={"received": version, "supported": PROTOCOL_VERSION},
        )

    message_type = MessageType.parse(raw.get("type"))

    execution_id = raw.get("execution_id")
    if not isinstance(execution_id, str) or not execution_id.strip():
        raise IpcProtocolError("message is missing a valid execution_id",
                               details={"type": message_type.value})
    if expected_execution_id is not None and execution_id != expected_execution_id:
        raise IpcProtocolError(
            "message belongs to a different execution",
            details={"type": message_type.value,
                     "expected": expected_execution_id,
                     "received": execution_id},
        )

    if allowed_types is not None and message_type not in allowed_types:
        raise IpcProtocolError(
            "message type is not allowed from this peer",
            details={"type": message_type.value,
                     "allowed": sorted(t.value for t in allowed_types)},
        )

    payload = raw.get("payload", {})
    if payload is None:
        payload = {}
    if not isinstance(payload, Mapping):
        raise IpcProtocolError(
            "payload must be a JSON object",
            details={"type": message_type.value, "got": type(payload).__name__},
        )

    try:
        message_id = int(raw.get("id", 0))
    except (TypeError, ValueError):
        message_id = 0
    try:
        timestamp = float(raw.get("ts", 0.0))
    except (TypeError, ValueError):
        timestamp = 0.0

    return Message(
        type=message_type,
        execution_id=execution_id,
        payload=dict(payload),
        message_id=message_id,
        timestamp=timestamp,
        version=version,
    )


# ---------------------------------------------------------------------------
# Convenience builders
# ---------------------------------------------------------------------------
def start_message(
    execution_id: str,
    *,
    command: "list[str]",
    arguments: Mapping[str, Any],
    working_directory: Optional[str],
    timeout_seconds: Optional[float],
    heartbeat_seconds: float,
    max_output_chars: int,
) -> Message:
    """Build the job definition sent to the executor.

    ``arguments`` must be secret-free: the executor logs it.
    """
    return build_message(
        MessageType.START,
        execution_id,
        {
            "command": list(command),
            "arguments": dict(arguments),
            "working_directory": working_directory,
            "timeout_seconds": timeout_seconds,
            "heartbeat_seconds": heartbeat_seconds,
            "max_output_chars": max_output_chars,
        },
    )


def started_message(
    execution_id: str, *, session_id: int, username: str, pid: int
) -> Message:
    return build_message(
        MessageType.STARTED,
        execution_id,
        {"session_id": session_id, "username": username, "pid": pid},
    )


def heartbeat_message(execution_id: str, *, sequence: int,
                      robot_pid: Optional[int] = None) -> Message:
    return build_message(
        MessageType.HEARTBEAT,
        execution_id,
        {"sequence": sequence, "robot_pid": robot_pid},
    )


def log_message(execution_id: str, line: str, *, stream: str = "stdout",
                level: str = "INFO") -> Message:
    return build_message(
        MessageType.LOG,
        execution_id,
        {"line": line, "stream": stream, "level": level},
    )


def cancel_message(execution_id: str, *, reason: str = "",
                   grace_seconds: float = 20.0) -> Message:
    return build_message(
        MessageType.CANCEL,
        execution_id,
        {"reason": reason, "grace_seconds": grace_seconds},
    )


def completed_message(
    execution_id: str,
    *,
    exit_code: int,
    duration_seconds: float,
    stdout: str = "",
    stderr: str = "",
) -> Message:
    return build_message(
        MessageType.COMPLETED,
        execution_id,
        {
            "exit_code": exit_code,
            "duration_seconds": duration_seconds,
            "stdout": stdout,
            "stderr": stderr,
        },
    )


def failed_message(
    execution_id: str,
    *,
    error: str,
    exception: Optional[Mapping[str, Any]] = None,
    exit_code: Optional[int] = None,
    duration_seconds: float = 0.0,
    stdout: str = "",
    stderr: str = "",
) -> Message:
    return build_message(
        MessageType.FAILED,
        execution_id,
        {
            "error": error,
            "exception": dict(exception) if exception else None,
            "exit_code": exit_code,
            "duration_seconds": duration_seconds,
            "stdout": stdout,
            "stderr": stderr,
        },
    )
