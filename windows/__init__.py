"""Native Windows integration for Robot Runner unattended RDP sessions.

The package is importable on any platform; the Win32 calls themselves raise
:class:`models.errors.PlatformNotSupportedError` when the platform or pywin32
is unavailable.  Submodules are imported lazily so that ``import windows`` does
not pull in pywin32 on a build machine.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

__all__ = [
    "WINDOWS_AVAILABLE",
    "SessionManager",
    "SessionSnapshot",
    "ProcessLauncher",
    "LaunchedProcess",
    "PrivilegeReport",
    "check_privileges",
    "ensure_launch_privileges",
    "is_local_system",
]

if TYPE_CHECKING:  # pragma: no cover
    from .privileges import (  # noqa: F401
        PrivilegeReport,
        check_privileges,
        ensure_launch_privileges,
        is_local_system,
    )
    from .process_launcher import LaunchedProcess, ProcessLauncher  # noqa: F401
    from .session_manager import SessionManager, SessionSnapshot  # noqa: F401


_LAZY = {
    "SessionManager": ("windows.session_manager", "SessionManager"),
    "SessionSnapshot": ("windows.session_manager", "SessionSnapshot"),
    "ProcessLauncher": ("windows.process_launcher", "ProcessLauncher"),
    "LaunchedProcess": ("windows.process_launcher", "LaunchedProcess"),
    "PrivilegeReport": ("windows.privileges", "PrivilegeReport"),
    "check_privileges": ("windows.privileges", "check_privileges"),
    "ensure_launch_privileges": ("windows.privileges", "ensure_launch_privileges"),
    "is_local_system": ("windows.privileges", "is_local_system"),
}


def __getattr__(name: str) -> Any:
    if name == "WINDOWS_AVAILABLE":
        from ._win32 import WINDOWS_AVAILABLE

        return WINDOWS_AVAILABLE
    if name in _LAZY:
        import importlib

        module_name, attribute = _LAZY[name]
        return getattr(importlib.import_module(module_name), attribute)
    raise AttributeError(f"module 'windows' has no attribute {name!r}")
