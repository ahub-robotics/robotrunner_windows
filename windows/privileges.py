"""Privilege and identity checks required to launch processes into sessions.

Launching a process into another user's RDP session needs three privileges:

``SeTcbPrivilege``
    Required by ``WTSQueryUserToken``.  Only ``LocalSystem`` holds it by
    default -- there is no supported way to grant it safely to a normal
    service account without effectively making it SYSTEM.
``SeAssignPrimaryTokenPrivilege``
    Required by ``CreateProcessAsUser`` to attach a different primary token.
    Its absence is the usual cause of Win32 error ``1314``.
``SeIncreaseQuotaPrivilege``
    Required to charge the new process's quota to the target user.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Sequence

from models.errors import (
    MissingWindowsPrivilegeError,
    NotRunningAsLocalSystemError,
    WindowsApiError,
)

from . import _win32 as w32
from . import win32_defs as defs

__all__ = [
    "PrivilegeReport",
    "REQUIRED_LAUNCH_PRIVILEGES",
    "is_local_system",
    "check_privileges",
    "ensure_launch_privileges",
]

REQUIRED_LAUNCH_PRIVILEGES: "tuple[str, ...]" = defs.REQUIRED_LAUNCH_PRIVILEGES


@dataclass
class PrivilegeReport:
    """Outcome of inspecting (and optionally enabling) the service token."""

    running_as_local_system: bool
    current_sid: Optional[str] = None
    #: ``{privilege: present_in_token}``
    present: "dict[str, bool]" = field(default_factory=dict)
    #: ``{privilege: enabled_after_adjust}``
    enabled: "dict[str, bool]" = field(default_factory=dict)
    errors: "list[str]" = field(default_factory=list)

    @property
    def missing(self) -> "list[str]":
        return sorted(name for name, ok in self.present.items() if not ok)

    @property
    def not_enabled(self) -> "list[str]":
        return sorted(name for name, ok in self.enabled.items() if not ok)

    @property
    def ok(self) -> bool:
        return (
            self.running_as_local_system
            and not self.missing
            and not self.not_enabled
            and not self.errors
        )

    def to_public_dict(self) -> "dict[str, object]":
        return {
            "running_as_local_system": self.running_as_local_system,
            "current_sid": self.current_sid,
            "present": dict(self.present),
            "enabled": dict(self.enabled),
            "missing": self.missing,
            "not_enabled": self.not_enabled,
            "errors": list(self.errors),
            "ok": self.ok,
        }


def is_local_system() -> bool:
    """Return ``True`` when this process runs as ``NT AUTHORITY\\SYSTEM``."""
    try:
        return w32.get_current_user_sid() == defs.LOCAL_SYSTEM_SID
    except Exception:
        return False


def check_privileges(
    privileges: Sequence[str] = REQUIRED_LAUNCH_PRIVILEGES,
    *,
    enable: bool = True,
) -> PrivilegeReport:
    """Inspect -- and by default enable -- the privileges we need.

    Never raises: the caller decides whether a partial result is fatal.
    """
    report = PrivilegeReport(running_as_local_system=False)

    try:
        report.current_sid = w32.get_current_user_sid()
        report.running_as_local_system = report.current_sid == defs.LOCAL_SYSTEM_SID
    except Exception as exc:  # noqa: BLE001
        report.errors.append(f"could not read process token: {exc}")
        return report

    token = None
    try:
        token = w32.open_process_token(
            defs.TOKEN_QUERY | defs.TOKEN_ADJUST_PRIVILEGES
        )
        try:
            held = w32.get_token_privileges(token)
        except WindowsApiError as exc:
            report.errors.append(str(exc))
            held = {}

        for name in privileges:
            report.present[name] = name in held
            if not report.present[name]:
                report.enabled[name] = False
                continue
            if not enable:
                report.enabled[name] = bool(
                    held.get(name, 0) & defs.SE_PRIVILEGE_ENABLED
                )
                continue
            try:
                report.enabled[name] = bool(
                    w32.adjust_token_privilege(token, name, True)
                )
            except WindowsApiError as exc:
                report.enabled[name] = False
                report.errors.append(str(exc))
    except Exception as exc:  # noqa: BLE001
        report.errors.append(str(exc))
    finally:
        w32.close_handle(token)

    return report


def ensure_launch_privileges(
    privileges: Sequence[str] = REQUIRED_LAUNCH_PRIVILEGES,
    *,
    require_local_system: bool = True,
) -> PrivilegeReport:
    """Enable the launch privileges or raise a precise, actionable error."""
    report = check_privileges(privileges, enable=True)

    if require_local_system and not report.running_as_local_system:
        raise NotRunningAsLocalSystemError(
            "the Robot Runner RDP service must run as LocalSystem to launch "
            "processes inside another user's session "
            "(WTSQueryUserToken requires SeTcbPrivilege)",
            details={
                "current_sid": report.current_sid,
                "expected_sid": defs.LOCAL_SYSTEM_SID,
                "hint": "sc.exe config <service> obj= LocalSystem",
            },
        )

    if report.missing:
        raise MissingWindowsPrivilegeError(
            "the process token does not hold the privileges required to launch "
            "a process into an RDP session",
            win32_code=defs.ERROR_PRIVILEGE_NOT_HELD,
            win32_message=w32.format_message(defs.ERROR_PRIVILEGE_NOT_HELD),
            details={
                "missing": report.missing,
                "current_sid": report.current_sid,
            },
        )

    if report.not_enabled:
        raise MissingWindowsPrivilegeError(
            "the required privileges are present but could not be enabled",
            win32_code=defs.ERROR_NOT_ALL_ASSIGNED,
            win32_message=w32.format_message(defs.ERROR_NOT_ALL_ASSIGNED),
            details={
                "not_enabled": report.not_enabled,
                "errors": report.errors,
            },
        )

    return report
