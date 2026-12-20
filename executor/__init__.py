"""In-session executor package.

The module is deliberately importable without pywin32 so that the unit tests
can exercise :class:`executor.executor.RobotProcess` and the session guard on
any platform.  Note the singular name: this package is the *unattended RDP*
executor and is distinct from the pre-existing :mod:`executors` package, which
holds the Celery task and the console-facing runner.
"""
from .executor import (  # noqa: F401
    EXIT_INTERNAL,
    EXIT_IPC_FAILED,
    EXIT_OK,
    EXIT_SESSION_ZERO,
    EXIT_USAGE,
    Executor,
    RobotProcess,
    SessionZeroError,
    assert_interactive_session,
    current_session_id,
    current_username,
    main,
)

__all__ = [
    "EXIT_INTERNAL",
    "EXIT_IPC_FAILED",
    "EXIT_OK",
    "EXIT_SESSION_ZERO",
    "EXIT_USAGE",
    "Executor",
    "RobotProcess",
    "SessionZeroError",
    "assert_interactive_session",
    "current_session_id",
    "current_username",
    "main",
]
