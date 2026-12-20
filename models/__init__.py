"""Typed models shared by the Robot Runner unattended RDP subsystem.

Importing this package is side-effect free and works on every platform, which
lets the unit tests exercise the models without pywin32.
"""
from .config import (  # noqa: F401
    DEFAULT_PROGRAM_DATA_ROOT,
    CertificateMode,
    CompletionPolicy,
    CredentialBackend,
    CredentialsConfig,
    ExecutorConfig,
    ExistingSessionPolicy,
    LoggingConfig,
    RdpConfig,
    RunnerConfig,
    ServiceConfig,
    SessionsConfig,
    StateConfig,
    default_config,
)
from .credentials import RobotCredential, WindowsUser, mask_account  # noqa: F401
from .errors import (  # noqa: F401
    ConfigurationError,
    CredentialNotFoundError,
    CredentialStoreError,
    ExecutionCancelledError,
    ExecutionTimeoutError,
    ExecutorError,
    ExecutorHeartbeatTimeoutError,
    ExecutorStartError,
    IpcError,
    IpcPeerValidationError,
    IpcProtocolError,
    IpcTimeoutError,
    MissingWindowsPrivilegeError,
    NotRunningAsLocalSystemError,
    PlatformNotSupportedError,
    RdpAuthenticationError,
    RdpCertificateError,
    RdpConnectionTimeoutError,
    RdpError,
    RdpLicensingError,
    RdpUnavailableError,
    RobotRunnerError,
    SessionAlreadyInUseError,
    SessionDisconnectedError,
    SessionError,
    SessionLookupError,
    SessionNotCreatedError,
    WindowsApiError,
)
from .execution import (  # noqa: F401
    TERMINAL_STATUSES,
    ExecutionRequest,
    ExecutionResult,
    ExecutionState,
    ExecutionStatus,
    SerializedException,
)
from .session import (  # noqa: F401
    CONSOLE_STATION_NAMES,
    SESSION_ID_NONE,
    SessionInfo,
    WtsConnectState,
)

__all__ = [name for name in dir() if not name.startswith("_")]
