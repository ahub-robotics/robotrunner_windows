"""Typed configuration models for the unattended RDP session subsystem.

The configuration is normally loaded from YAML (see
``config/rdp_session.example.yaml``) through :func:`service.config.load_config`,
but every dataclass here can also be built directly, which is what the unit
tests do.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from typing import Any, Mapping, Optional, Sequence, Type, TypeVar

from .errors import ConfigurationError

__all__ = [
    "CertificateMode",
    "ExistingSessionPolicy",
    "CompletionPolicy",
    "CredentialBackend",
    "RdpConfig",
    "SessionsConfig",
    "ExecutorConfig",
    "LoggingConfig",
    "CredentialsConfig",
    "StateConfig",
    "ServiceConfig",
    "RunnerConfig",
    "DEFAULT_PROGRAM_DATA_ROOT",
]

T = TypeVar("T")

DEFAULT_PROGRAM_DATA_ROOT = os.path.join(
    os.environ.get("ProgramData", r"C:\ProgramData"), "RobotRunner"
)


class CertificateMode(str, Enum):
    """How FreeRDP must treat the RDP host certificate."""

    #: Production default: the certificate must validate (or be pre-trusted).
    VERIFY = "verify"
    #: Trust-on-first-use against a runner-managed known-hosts file.
    TOFU = "tofu"
    #: Development only -- passes ``/cert:ignore``. Never use in production.
    IGNORE_DEVELOPMENT = "ignore_development"


class ExistingSessionPolicy(str, Enum):
    """What to do when the robot user already has a usable session."""

    REUSE = "reuse"
    FAIL = "fail"
    RECREATE = "recreate"


class CompletionPolicy(str, Enum):
    """What to do with the session once the job finishes."""

    KEEP = "keep"
    DISCONNECT = "disconnect"
    LOGOFF = "logoff"


class CredentialBackend(str, Enum):
    """Where robot passwords are stored."""

    CREDENTIAL_MANAGER = "credential_manager"
    DPAPI = "dpapi"


def _coerce_enum(enum_cls: Type[Enum], value: Any, field_name: str) -> Any:
    if isinstance(value, enum_cls):
        return value
    try:
        return enum_cls(str(value).strip().lower())
    except ValueError as exc:
        allowed = ", ".join(member.value for member in enum_cls)
        raise ConfigurationError(
            f"invalid value for '{field_name}'",
            details={"value": str(value), "allowed": allowed},
        ) from exc


def _require_positive(value: Any, field_name: str, *, allow_zero: bool = False) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"'{field_name}' must be numeric",
                                 details={"value": str(value)}) from exc
    if number < 0 or (number == 0 and not allow_zero):
        raise ConfigurationError(f"'{field_name}' must be positive",
                                 details={"value": number})
    return number


@dataclass(frozen=True)
class RdpConfig:
    """FreeRDP client configuration."""

    executable: str = r"C:\Program Files\FreeRDP\wfreerdp.exe"
    target: str = "localhost"
    port: int = 3389
    width: int = 1920
    height: int = 1080
    color_depth: int = 32
    connect_timeout_seconds: float = 60.0
    executor_start_timeout_seconds: float = 30.0
    certificate_mode: CertificateMode = CertificateMode.VERIFY
    auto_reconnect: bool = True
    #: How many times FreeRDP may be restarted if it dies mid-job.
    reconnect_attempts: int = 2
    reconnect_backoff_seconds: float = 5.0
    #: Seconds to wait for the FreeRDP process to exit on terminate().
    terminate_grace_seconds: float = 10.0
    #: Extra raw FreeRDP switches appended verbatim (never credentials).
    extra_args: "tuple[str, ...]" = ()
    #: Path to the FreeRDP known-hosts file used in ``tofu`` mode.
    known_hosts_file: Optional[str] = None
    #: Maximum number of FreeRDP output lines retained for diagnostics.
    output_buffer_lines: int = 400

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "certificate_mode",
            _coerce_enum(CertificateMode, self.certificate_mode, "rdp.certificate_mode"),
        )
        object.__setattr__(self, "extra_args", tuple(str(a) for a in self.extra_args))
        if not self.executable or not str(self.executable).strip():
            raise ConfigurationError("rdp.executable must be set")
        if not self.target or not str(self.target).strip():
            raise ConfigurationError("rdp.target must be set")
        if not (1 <= int(self.port) <= 65535):
            raise ConfigurationError("rdp.port out of range", details={"port": self.port})
        for name in ("width", "height"):
            value = int(getattr(self, name))
            if not (200 <= value <= 8192):
                raise ConfigurationError(
                    f"rdp.{name} out of range (200-8192)", details={name: value}
                )
        if int(self.color_depth) not in (8, 15, 16, 24, 32):
            raise ConfigurationError(
                "rdp.color_depth must be one of 8/15/16/24/32",
                details={"color_depth": self.color_depth},
            )
        _require_positive(self.connect_timeout_seconds, "rdp.connect_timeout_seconds")
        _require_positive(self.executor_start_timeout_seconds,
                          "rdp.executor_start_timeout_seconds")
        if int(self.reconnect_attempts) < 0:
            raise ConfigurationError("rdp.reconnect_attempts must be >= 0")
        for arg in self.extra_args:
            lowered = arg.lower()
            if lowered.startswith(("/p:", "/gp:", "/pin:")):
                raise ConfigurationError(
                    "rdp.extra_args must never contain a password switch",
                    details={"argument": arg.split(":", 1)[0] + ":<redacted>"},
                )

    @property
    def allows_certificate_bypass(self) -> bool:
        return self.certificate_mode is CertificateMode.IGNORE_DEVELOPMENT

    @property
    def endpoint(self) -> str:
        return f"{self.target}:{self.port}"


@dataclass(frozen=True)
class SessionsConfig:
    """Session lifecycle policies."""

    existing_session_policy: ExistingSessionPolicy = ExistingSessionPolicy.REUSE
    completion_policy: CompletionPolicy = CompletionPolicy.LOGOFF
    one_ui_job_per_session: bool = True
    #: Time allowed for a brand new session to appear after FreeRDP connects.
    session_appear_timeout_seconds: float = 90.0
    #: Additional time allowed for the shell / profile to become usable.
    session_ready_timeout_seconds: float = 90.0
    #: Poll interval while waiting for sessions.
    poll_interval_seconds: float = 1.0
    #: Require the shell process to be running before launching the executor.
    require_shell: bool = True
    shell_process_name: str = "explorer.exe"
    #: Seconds to wait for logoff/disconnect to take effect.
    session_teardown_timeout_seconds: float = 45.0
    #: Never touch sessions Robot Runner did not create or adopt.
    manage_only_owned_sessions: bool = True
    #: Before opening the robot session, log off EVERY interactive user
    #: session on the machine (any account, active or disconnected) and wait
    #: until they are gone. Session 0, listeners, sessions without a user and
    #: sessions held by another in-flight execution are never touched. Off by
    #: default: enabling it kicks out anyone logged on, losing unsaved work.
    close_all_user_sessions: bool = False
    #: Once the robot session is ready, move it to the physical console with
    #: ``tscon <id> /dest:console`` so it can be watched (AnyDesk/VNC/the VM
    #: screen). FreeRDP then disconnects and the session is supervised by id.
    #: The desktop takes the console's (virtual monitor's) resolution, not
    #: ``rdp.width``/``rdp.height``. Only one such robot can run at a time.
    attach_to_console: bool = False
    #: With ``attach_to_console``: seconds to pause once the session is on the
    #: console before starting the robot, and again after the robot finishes
    #: and before the completion policy, so a remote viewer (RustDesk/AnyDesk)
    #: has time to re-attach to the new console session. Integer, 0-300.
    console_settle_seconds: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "existing_session_policy",
            _coerce_enum(ExistingSessionPolicy, self.existing_session_policy,
                         "sessions.existing_session_policy"),
        )
        object.__setattr__(
            self, "completion_policy",
            _coerce_enum(CompletionPolicy, self.completion_policy,
                         "sessions.completion_policy"),
        )
        _require_positive(self.session_appear_timeout_seconds,
                          "sessions.session_appear_timeout_seconds")
        _require_positive(self.session_ready_timeout_seconds,
                          "sessions.session_ready_timeout_seconds")
        _require_positive(self.poll_interval_seconds, "sessions.poll_interval_seconds")
        if not isinstance(self.attach_to_console, bool):
            raise ConfigurationError(
                "sessions.attach_to_console must be true or false",
                details={"got": repr(self.attach_to_console)},
            )
        if (isinstance(self.console_settle_seconds, bool)
                or not isinstance(self.console_settle_seconds, int)
                or not 0 <= self.console_settle_seconds <= 300):
            raise ConfigurationError(
                "sessions.console_settle_seconds must be an integer between 0 and 300",
                details={"got": repr(self.console_settle_seconds)},
            )
        if not isinstance(self.close_all_user_sessions, bool):
            # A quoted "false" in YAML would otherwise be truthy and log
            # everybody off; insist on a real boolean.
            raise ConfigurationError(
                "sessions.close_all_user_sessions must be true or false",
                details={"got": repr(self.close_all_user_sessions)},
            )


@dataclass(frozen=True)
class ExecutorConfig:
    """How the in-session executor is started and supervised."""

    python_executable: str = r"C:\RobotRunner\.venv\Scripts\python.exe"
    script: str = r"C:\RobotRunner\executor\executor.py"
    heartbeat_seconds: float = 5.0
    heartbeat_timeout_seconds: float = 20.0
    #: Default wall-clock limit for a job when the request does not set one.
    default_job_timeout_seconds: float = 3600.0
    #: Working directory for the executor; ``None`` = the user profile.
    working_directory: Optional[str] = None
    #: Load the user profile explicitly with ``LoadUserProfile``.
    load_user_profile: bool = True
    #: Maximum stdout/stderr characters relayed back through the pipe.
    max_output_chars: int = 1_000_000
    #: Grace period given to the executor to shut down after ``cancel``.
    cancel_grace_seconds: float = 20.0

    def __post_init__(self) -> None:
        if not self.python_executable.strip():
            raise ConfigurationError("executor.python_executable must be set")
        if not self.script.strip():
            raise ConfigurationError("executor.script must be set")
        _require_positive(self.heartbeat_seconds, "executor.heartbeat_seconds")
        _require_positive(self.heartbeat_timeout_seconds, "executor.heartbeat_timeout_seconds")
        if float(self.heartbeat_timeout_seconds) <= float(self.heartbeat_seconds):
            raise ConfigurationError(
                "executor.heartbeat_timeout_seconds must exceed heartbeat_seconds",
                details={
                    "heartbeat_seconds": self.heartbeat_seconds,
                    "heartbeat_timeout_seconds": self.heartbeat_timeout_seconds,
                },
            )
        _require_positive(self.default_job_timeout_seconds,
                          "executor.default_job_timeout_seconds")


@dataclass(frozen=True)
class LoggingConfig:
    """Structured logging configuration."""

    level: str = "INFO"
    directory: str = os.path.join(DEFAULT_PROGRAM_DATA_ROOT, "logs")
    redact_secrets: bool = True
    json_format: bool = True
    max_bytes: int = 20 * 1024 * 1024
    backup_count: int = 10
    #: Also emit to stderr (useful when running the service in console mode).
    console: bool = True
    #: Write important events to the Windows Application event log.
    event_log: bool = True

    def __post_init__(self) -> None:
        level = str(self.level).upper()
        if level not in {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}:
            raise ConfigurationError("logging.level is not a valid level",
                                     details={"level": self.level})
        object.__setattr__(self, "level", level)
        if not self.redact_secrets:
            # Refuse to silently run without redaction: it is a security control.
            raise ConfigurationError(
                "logging.redact_secrets cannot be disabled; secret redaction is mandatory"
            )


@dataclass(frozen=True)
class CredentialsConfig:
    """Where robot account passwords live."""

    backend: CredentialBackend = CredentialBackend.CREDENTIAL_MANAGER
    #: Credential Manager target prefix: ``<prefix>/<DOMAIN>\\<user>``.
    target_prefix: str = "RobotRunner"
    #: Directory for the DPAPI file backend.
    dpapi_directory: str = os.path.join(DEFAULT_PROGRAM_DATA_ROOT, "credentials")

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "backend",
            _coerce_enum(CredentialBackend, self.backend, "credentials.backend"),
        )
        if not self.target_prefix.strip():
            raise ConfigurationError("credentials.target_prefix must be set")


@dataclass(frozen=True)
class StateConfig:
    """Non-sensitive state persisted for crash recovery."""

    directory: str = os.path.join(DEFAULT_PROGRAM_DATA_ROOT, "state")
    #: Directory holding the per-user lock files.
    lock_directory: str = os.path.join(DEFAULT_PROGRAM_DATA_ROOT, "locks")
    #: A lock whose owner process is gone is reclaimed after this many seconds.
    stale_lock_seconds: float = 60.0
    #: Keep terminal execution records for this long.
    retention_seconds: float = 7 * 24 * 3600.0


@dataclass(frozen=True)
class ServiceConfig:
    """Windows service and control-channel settings."""

    name: str = "RobotRunnerRdp"
    display_name: str = "Robot Runner - Unattended RDP Sessions"
    description: str = (
        "Creates and supervises local Remote Desktop sessions so Robot Runner "
        "can execute attended-style UI automation unattended."
    )
    #: Named pipe used by the existing controller to submit orders.
    control_pipe_name: str = "RobotRunnerControl"
    #: Additional principals (SDDL SIDs) allowed on the control pipe.
    control_allowed_sids: "tuple[str, ...]" = ("BA",)  # Builtin Administrators
    #: Maximum concurrent executions across all robot users.
    max_concurrent_executions: int = 8
    #: Seconds allowed for a graceful stop.
    shutdown_timeout_seconds: float = 60.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "control_allowed_sids",
                           tuple(str(s) for s in self.control_allowed_sids))
        if int(self.max_concurrent_executions) < 1:
            raise ConfigurationError("service.max_concurrent_executions must be >= 1")
        if "\\" in self.control_pipe_name or "/" in self.control_pipe_name:
            raise ConfigurationError(
                "service.control_pipe_name must be a bare name (no path separators)"
            )


@dataclass(frozen=True)
class RunnerConfig:
    """Root configuration object."""

    rdp: RdpConfig = field(default_factory=RdpConfig)
    sessions: SessionsConfig = field(default_factory=SessionsConfig)
    executor: ExecutorConfig = field(default_factory=ExecutorConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    credentials: CredentialsConfig = field(default_factory=CredentialsConfig)
    state: StateConfig = field(default_factory=StateConfig)
    service: ServiceConfig = field(default_factory=ServiceConfig)
    #: Path the config was loaded from, for diagnostics.
    source_path: Optional[str] = None

    @classmethod
    def from_mapping(cls, data: Optional[Mapping[str, Any]],
                     *, source_path: Optional[str] = None) -> "RunnerConfig":
        """Build a configuration from a nested mapping (parsed YAML/JSON)."""
        data = dict(data or {})
        unknown = set(data) - {f.name for f in fields(cls)}
        if unknown:
            raise ConfigurationError(
                "unknown top-level configuration section(s)",
                details={"sections": sorted(unknown)},
            )
        return cls(
            rdp=_build(RdpConfig, data.get("rdp"), "rdp"),
            sessions=_build(SessionsConfig, data.get("sessions"), "sessions"),
            executor=_build(ExecutorConfig, data.get("executor"), "executor"),
            logging=_build(LoggingConfig, data.get("logging"), "logging"),
            credentials=_build(CredentialsConfig, data.get("credentials"), "credentials"),
            state=_build(StateConfig, data.get("state"), "state"),
            service=_build(ServiceConfig, data.get("service"), "service"),
            source_path=source_path,
        )

    def to_public_dict(self) -> "dict[str, Any]":
        """Serialise the configuration (it contains no secrets by design)."""
        return {
            section.name: _dataclass_to_dict(getattr(self, section.name))
            for section in fields(self)
            if is_dataclass(getattr(self, section.name))
        } | {"source_path": self.source_path}


def _build(cls: Type[T], values: Any, section: str) -> T:
    if values is None:
        return cls()  # type: ignore[call-arg]
    if not isinstance(values, Mapping):
        raise ConfigurationError(f"configuration section '{section}' must be a mapping",
                                 details={"got": type(values).__name__})
    known = {f.name for f in fields(cls)}  # type: ignore[arg-type]
    unknown = set(values) - known
    if unknown:
        raise ConfigurationError(
            f"unknown key(s) in configuration section '{section}'",
            details={"keys": sorted(unknown), "allowed": sorted(known)},
        )
    return cls(**dict(values))  # type: ignore[call-arg]


def _dataclass_to_dict(instance: Any) -> "dict[str, Any]":
    result: dict[str, Any] = {}
    for f in fields(instance):
        value = getattr(instance, f.name)
        if isinstance(value, Enum):
            value = value.value
        elif isinstance(value, tuple):
            value = list(value)
        result[f.name] = value
    return result


def default_config() -> RunnerConfig:
    """A configuration built entirely from defaults (used by diagnostics)."""
    return RunnerConfig()


def sequence_of_str(value: Any, field_name: str) -> "tuple[str, ...]":
    """Helper used by the YAML loader for list-typed options."""
    if value is None:
        return ()
    if isinstance(value, str):
        raise ConfigurationError(f"'{field_name}' must be a list, not a string")
    if not isinstance(value, Sequence):
        raise ConfigurationError(f"'{field_name}' must be a list")
    return tuple(str(item) for item in value)
