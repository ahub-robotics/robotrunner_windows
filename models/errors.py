"""Exception hierarchy for the Robot Runner RDP session subsystem.

Every exception carries structured, *redacted* diagnostic details.  Passwords,
tokens and other secrets are stripped by :func:`security.redaction.redact_value`
before they are ever stored on the exception instance, so an accidental
``logger.exception(...)`` cannot leak them.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from security.redaction import redact_value

__all__ = [
    "RobotRunnerError",
    "ConfigurationError",
    "RdpError",
    "RdpUnavailableError",
    "RdpAuthenticationError",
    "RdpCertificateError",
    "RdpLicensingError",
    "RdpConnectionTimeoutError",
    "SessionError",
    "SessionNotCreatedError",
    "SessionAlreadyInUseError",
    "SessionDisconnectedError",
    "SessionLookupError",
    "ExecutorError",
    "ExecutorStartError",
    "ExecutorHeartbeatTimeoutError",
    "ExecutionTimeoutError",
    "ExecutionCancelledError",
    "WindowsApiError",
    "MissingWindowsPrivilegeError",
    "NotRunningAsLocalSystemError",
    "CredentialStoreError",
    "CredentialNotFoundError",
    "IpcError",
    "IpcProtocolError",
    "IpcTimeoutError",
    "IpcPeerValidationError",
    "PlatformNotSupportedError",
]


class RobotRunnerError(Exception):
    """Base class for every error raised by this subsystem.

    Parameters
    ----------
    message:
        Human readable description.  Must not contain secrets.
    win32_code:
        Numeric Win32 / ``GetLastError`` code when applicable.
    win32_message:
        Text obtained from ``FormatMessage`` for ``win32_code``.
    details:
        Arbitrary structured diagnostics; redacted on assignment.
    cause:
        Optional originating exception (kept for ``__cause__`` style chaining).
    """

    #: Stable machine readable identifier, useful for the REST layer.
    code: str = "robot_runner_error"

    def __init__(
        self,
        message: str,
        *,
        win32_code: Optional[int] = None,
        win32_message: Optional[str] = None,
        details: Optional[Mapping[str, Any]] = None,
        cause: Optional[BaseException] = None,
    ) -> None:
        self.message = str(message)
        self.win32_code = win32_code
        self.win32_message = win32_message
        self.details: dict[str, Any] = dict(redact_value(dict(details or {})))
        self.cause = cause
        super().__init__(self._render())

    def _render(self) -> str:
        parts = [self.message]
        if self.win32_code is not None:
            win32 = f"win32_code={self.win32_code}"
            if self.win32_message:
                win32 += f" ({self.win32_message.strip()})"
            parts.append(win32)
        if self.details:
            rendered = ", ".join(f"{key}={value!r}" for key, value in sorted(self.details.items()))
            parts.append(f"[{rendered}]")
        return " | ".join(parts)

    def to_dict(self) -> "dict[str, Any]":
        """Return a JSON-serialisable, secret-free representation."""
        payload: dict[str, Any] = {
            "code": self.code,
            "type": type(self).__name__,
            "message": self.message,
        }
        if self.win32_code is not None:
            payload["win32_code"] = self.win32_code
        if self.win32_message:
            payload["win32_message"] = self.win32_message
        if self.details:
            payload["details"] = self.details
        return payload

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"{type(self).__name__}({self._render()!r})"


class ConfigurationError(RobotRunnerError):
    """Invalid or missing configuration."""

    code = "configuration_error"


class PlatformNotSupportedError(RobotRunnerError):
    """The requested operation is only available on Windows."""

    code = "platform_not_supported"


# ---------------------------------------------------------------------------
# RDP / FreeRDP
# ---------------------------------------------------------------------------
class RdpError(RobotRunnerError):
    """Base class for RDP client failures."""

    code = "rdp_error"


class RdpUnavailableError(RdpError):
    """FreeRDP is missing, unusable, or the RDP endpoint is not reachable.

    Also raised when the installed FreeRDP build offers no way of passing the
    password without exposing it on the command line.
    """

    code = "rdp_unavailable"


class RdpAuthenticationError(RdpError):
    """The Windows credentials were rejected by the RDP host."""

    code = "rdp_authentication_failed"


class RdpCertificateError(RdpError):
    """The RDP host certificate could not be validated."""

    code = "rdp_certificate_error"


class RdpLicensingError(RdpError):
    """Remote Desktop Services licensing refused the connection."""

    code = "rdp_licensing_error"


class RdpConnectionTimeoutError(RdpError):
    """FreeRDP did not reach a usable state within the configured timeout."""

    code = "rdp_connection_timeout"


# ---------------------------------------------------------------------------
# Windows sessions
# ---------------------------------------------------------------------------
class SessionError(RobotRunnerError):
    """Base class for Windows session failures."""

    code = "session_error"


class SessionNotCreatedError(SessionError):
    """No new session appeared for the robot user after connecting."""

    code = "session_not_created"


class SessionAlreadyInUseError(SessionError):
    """The session already runs a UI job, or another execution holds the lock."""

    code = "session_already_in_use"


class SessionDisconnectedError(SessionError):
    """The session went away (disconnected / logged off) during the job."""

    code = "session_disconnected"


class SessionLookupError(SessionError):
    """A session could not be enumerated or queried."""

    code = "session_lookup_error"


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------
class ExecutorError(RobotRunnerError):
    """Base class for executor failures."""

    code = "executor_error"


class ExecutorStartError(ExecutorError):
    """The executor process could not be created inside the target session."""

    code = "executor_start_error"


class ExecutorHeartbeatTimeoutError(ExecutorError):
    """No heartbeat was received within ``heartbeat_timeout_seconds``."""

    code = "executor_heartbeat_timeout"


class ExecutionTimeoutError(ExecutorError):
    """The job exceeded its configured wall-clock timeout."""

    code = "execution_timeout"


class ExecutionCancelledError(ExecutorError):
    """The execution was cancelled by an operator or by the service."""

    code = "execution_cancelled"


# ---------------------------------------------------------------------------
# Win32 / privileges
# ---------------------------------------------------------------------------
class WindowsApiError(RobotRunnerError):
    """A Win32 API call failed."""

    code = "windows_api_error"

    def __init__(
        self,
        api: str,
        *,
        win32_code: Optional[int] = None,
        win32_message: Optional[str] = None,
        details: Optional[Mapping[str, Any]] = None,
        cause: Optional[BaseException] = None,
    ) -> None:
        self.api = api
        merged = {"api": api}
        merged.update(dict(details or {}))
        super().__init__(
            f"Win32 call {api} failed",
            win32_code=win32_code,
            win32_message=win32_message,
            details=merged,
            cause=cause,
        )


class MissingWindowsPrivilegeError(RobotRunnerError):
    """The service token lacks a privilege required to launch in a session."""

    code = "missing_windows_privilege"


class NotRunningAsLocalSystemError(MissingWindowsPrivilegeError):
    """The process is not running as ``NT AUTHORITY\\SYSTEM``."""

    code = "not_running_as_local_system"


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------
class CredentialStoreError(RobotRunnerError):
    """The credential store could not be read or written."""

    code = "credential_store_error"


class CredentialNotFoundError(CredentialStoreError):
    """No credential is registered for the requested robot user."""

    code = "credential_not_found"


# ---------------------------------------------------------------------------
# IPC
# ---------------------------------------------------------------------------
class IpcError(RobotRunnerError):
    """Base class for named-pipe IPC failures."""

    code = "ipc_error"


class IpcProtocolError(IpcError):
    """A malformed or unexpected message was received."""

    code = "ipc_protocol_error"


class IpcTimeoutError(IpcError):
    """A pipe operation exceeded its timeout."""

    code = "ipc_timeout"


class IpcPeerValidationError(IpcError):
    """The peer connected to the pipe is not the expected principal."""

    code = "ipc_peer_validation_failed"
