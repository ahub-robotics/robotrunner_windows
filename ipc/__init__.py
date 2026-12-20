"""Named-pipe IPC between the Robot Runner service and in-session executors.

``framing`` and ``messages`` are pure Python and import on any platform.
``named_pipe`` and ``pipe_security`` touch Win32 and are therefore exposed
lazily.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .framing import (  # noqa: F401
    HEADER_SIZE,
    MAX_FRAME_BYTES,
    FrameDecoder,
    decode_frame,
    encode_frame,
)
from .messages import (  # noqa: F401
    EXECUTOR_MESSAGES,
    PROTOCOL_VERSION,
    SERVICE_MESSAGES,
    TERMINAL_MESSAGES,
    Message,
    MessageType,
    build_message,
    cancel_message,
    completed_message,
    failed_message,
    heartbeat_message,
    log_message,
    parse_message,
    start_message,
    started_message,
)

if TYPE_CHECKING:  # pragma: no cover
    from .named_pipe import NamedPipeClient, NamedPipeServer, PipeEndpoint  # noqa: F401
    from .pipe_security import (  # noqa: F401
        build_pipe_sddl,
        build_pipe_security_attributes,
        control_pipe_name,
        executor_pipe_name,
    )

_LAZY = {
    "NamedPipeServer": ("ipc.named_pipe", "NamedPipeServer"),
    "NamedPipeClient": ("ipc.named_pipe", "NamedPipeClient"),
    "PipeEndpoint": ("ipc.named_pipe", "PipeEndpoint"),
    "build_pipe_sddl": ("ipc.pipe_security", "build_pipe_sddl"),
    "build_pipe_security_attributes": ("ipc.pipe_security",
                                       "build_pipe_security_attributes"),
    "executor_pipe_name": ("ipc.pipe_security", "executor_pipe_name"),
    "control_pipe_name": ("ipc.pipe_security", "control_pipe_name"),
}


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        import importlib

        module_name, attribute = _LAZY[name]
        return getattr(importlib.import_module(module_name), attribute)
    raise AttributeError(f"module 'ipc' has no attribute {name!r}")


__all__ = [
    "FrameDecoder",
    "HEADER_SIZE",
    "MAX_FRAME_BYTES",
    "Message",
    "MessageType",
    "PROTOCOL_VERSION",
    "SERVICE_MESSAGES",
    "EXECUTOR_MESSAGES",
    "TERMINAL_MESSAGES",
    "build_message",
    "cancel_message",
    "completed_message",
    "decode_frame",
    "encode_frame",
    "failed_message",
    "heartbeat_message",
    "log_message",
    "parse_message",
    "start_message",
    "started_message",
    *_LAZY,
]
