"""Launch a process inside a specific RDP session as the session's user.

Sequence (all handles released in ``finally`` blocks):

1. ``WTSQueryUserToken(session_id)``      -- needs ``SeTcbPrivilege``
2. ``DuplicateTokenEx(..., TokenPrimary)`` -- impersonation token -> primary
3. ``LoadUserProfile``                     -- optional, registry hive
4. ``CreateEnvironmentBlock``              -- the user's real environment
5. ``CreateProcessAsUser`` with ``lpDesktop = WinSta0\\Default``

No PsExec, no scheduled tasks, no external helpers.
"""
from __future__ import annotations

import logging
import os
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from models.errors import ExecutorStartError, WindowsApiError
from security.redaction import redact_command

from . import _win32 as w32
from . import win32_defs as defs
from .privileges import ensure_launch_privileges

__all__ = ["LaunchedProcess", "ProcessLauncher"]

logger = logging.getLogger("robot_runner.rdp.launcher")


def quote_command(command: Sequence[str]) -> str:
    """Build a Windows command line from an argv list.

    ``subprocess.list2cmdline`` implements exactly the quoting rules that
    ``CommandLineToArgvW`` (and therefore the CRT of the child process) expects,
    which is what ``CreateProcessAsUser`` needs.
    """
    return subprocess.list2cmdline([str(part) for part in command])


@dataclass
class LaunchedProcess:
    """A live process created inside another session.

    Owns the process/thread handles and the loaded profile; call
    :meth:`close` (or use it as a context manager) to release everything.
    """

    pid: int
    session_id: int
    command: "tuple[str, ...]"
    process_handle: Any = field(default=None, repr=False)
    thread_handle: Any = field(default=None, repr=False)
    #: Kept alive only while a profile was loaded for this launch.
    _profile_token: Any = field(default=None, repr=False)
    _profile_handle: Any = field(default=None, repr=False)
    started_at: float = field(default_factory=time.time)
    _closed: bool = field(default=False, repr=False)

    def __enter__(self) -> "LaunchedProcess":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- status ------------------------------------------------------------
    def exit_code(self) -> Optional[int]:
        """Return the exit code, or ``None`` while the process is running."""
        if self.process_handle is None:
            return None
        try:
            code = w32.get_exit_code_process(self.process_handle)
        except WindowsApiError:
            return None
        return None if code == defs.STILL_ACTIVE else int(code)

    def is_running(self) -> bool:
        return self.exit_code() is None and self.process_handle is not None

    def wait(self, timeout: Optional[float] = None) -> Optional[int]:
        """Wait for the process. Returns the exit code, or ``None`` on timeout."""
        if self.process_handle is None:
            return None
        timeout_ms = defs.INFINITE if timeout is None else max(0, int(timeout * 1000))
        try:
            result = w32.wait_for_single_object(self.process_handle, timeout_ms)
        except WindowsApiError:
            return None
        if result == defs.WAIT_TIMEOUT:
            return None
        return self.exit_code()

    def terminate(self, exit_code: int = 1) -> None:
        """Terminate the process (best effort)."""
        if self.process_handle is None:
            return
        logger.info(
            "terminating in-session process",
            extra={
                "event": "executor.terminate",
                "session_id": self.session_id,
                "executor_pid": self.pid,
            },
        )
        w32.terminate_process(self.process_handle, exit_code)

    # -- cleanup -----------------------------------------------------------
    def close(self) -> None:
        """Release handles and unload the profile. Idempotent."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._profile_handle is not None:
                w32.unload_user_profile(self._profile_token, self._profile_handle)
        finally:
            self._profile_handle = None
            for attribute in ("thread_handle", "process_handle", "_profile_token"):
                handle = getattr(self, attribute, None)
                if handle is not None:
                    w32.close_handle(handle)
                    setattr(self, attribute, None)

    def __del__(self) -> None:  # pragma: no cover - GC timing dependent
        try:
            self.close()
        except Exception:
            pass


class ProcessLauncher:
    """Creates processes inside RDP sessions using only native Win32 APIs."""

    def __init__(
        self,
        *,
        require_local_system: bool = True,
        verify_privileges: bool = True,
    ) -> None:
        self._require_local_system = require_local_system
        self._verify_privileges = verify_privileges
        self._privileges_checked = False

    # -- privileges --------------------------------------------------------
    def ensure_ready(self, *, force: bool = False) -> None:
        """Verify identity and privileges once per process (or on demand)."""
        if self._privileges_checked and not force:
            return
        if self._verify_privileges:
            ensure_launch_privileges(require_local_system=self._require_local_system)
        self._privileges_checked = True

    # -- launching ---------------------------------------------------------
    def launch(
        self,
        session_id: int,
        command: Sequence[str],
        *,
        working_directory: Optional[str] = None,
        environment_overrides: Optional[Mapping[str, str]] = None,
        load_profile: bool = True,
        username: Optional[str] = None,
        creation_flags: Optional[int] = None,
        show_window: int = defs.SW_HIDE,
        desktop: str = defs.INTERACTIVE_DESKTOP,
    ) -> LaunchedProcess:
        """Start *command* inside *session_id* as that session's user.

        Parameters
        ----------
        session_id:
            Target RDS session.  Must not be 0.
        command:
            argv list; ``command[0]`` is used as ``lpApplicationName`` when it
            exists on disk, which avoids ``PATH``-hijacking surprises.
        load_profile:
            Call ``LoadUserProfile`` first.  Required whenever the robot needs
            ``HKCU``, ``%APPDATA%`` or a Chrome/Edge user-data directory.
        """
        command = tuple(str(part) for part in command)
        if not command:
            raise ExecutorStartError("command must not be empty",
                                     details={"session_id": session_id})
        if int(session_id) == 0:
            raise ExecutorStartError(
                "refusing to launch UI automation in session 0",
                details={"session_id": session_id},
            )

        self.ensure_ready()

        if creation_flags is None:
            creation_flags = (
                defs.CREATE_UNICODE_ENVIRONMENT
                | defs.CREATE_NEW_CONSOLE
                | defs.NORMAL_PRIORITY_CLASS
            )

        user_token: Any = None
        primary_token: Any = None
        profile_handle: Any = None
        process_handle: Any = None
        thread_handle: Any = None
        launched: Optional[LaunchedProcess] = None

        try:
            # 1. Token of the interactive user in the target session.
            try:
                user_token = w32.query_user_token(int(session_id))
            except WindowsApiError as exc:
                raise self._start_error(
                    "could not obtain the user token for the session "
                    "(WTSQueryUserToken); the service must run as LocalSystem "
                    "with SeTcbPrivilege and the session must be logged on",
                    session_id, command, exc,
                ) from exc

            # 2. Impersonation token -> primary token.
            try:
                primary_token = w32.duplicate_token_primary(user_token)
            except WindowsApiError as exc:
                raise self._start_error(
                    "could not duplicate the user token into a primary token",
                    session_id, command, exc,
                ) from exc

            # 3. Optional profile load (needed for HKCU / %APPDATA%).
            if load_profile:
                profile_user = username or self._token_username(primary_token)
                try:
                    profile_handle = w32.load_user_profile(primary_token, profile_user)
                except WindowsApiError as exc:
                    # A profile that is already loaded by the interactive logon
                    # makes LoadUserProfile fail harmlessly; keep going.
                    logger.warning(
                        "LoadUserProfile failed; continuing with the session's "
                        "existing profile",
                        extra={
                            "event": "executor.profile_load_failed",
                            "session_id": session_id,
                            "win32_code": exc.win32_code,
                            "win32_message": exc.win32_message,
                        },
                    )
                    profile_handle = None

            # 4. The user's environment block.
            try:
                environment = w32.create_environment_block(primary_token, False)
            except WindowsApiError as exc:
                raise self._start_error(
                    "could not build the user environment block",
                    session_id, command, exc,
                ) from exc

            if environment_overrides:
                environment.update({str(k): str(v) for k, v in environment_overrides.items()})
            # SESSIONNAME is what most tooling uses to detect an RDP session.
            environment.setdefault("SESSIONNAME", f"RDP-Tcp#{session_id}")

            cwd = self._resolve_working_directory(
                working_directory, primary_token, environment
            )

            application_name = command[0] if os.path.isfile(command[0]) else None
            command_line = quote_command(command)

            # 5. Create the process on the interactive desktop.
            try:
                process_handle, thread_handle, pid, _tid = w32.create_process_as_user(
                    primary_token,
                    application_name,
                    command_line,
                    environment,
                    cwd,
                    creation_flags,
                    desktop,
                    show_window,
                )
            except WindowsApiError as exc:
                raise self._start_error(
                    "CreateProcessAsUser failed", session_id, command, exc,
                    hint=self._creation_hint(exc.win32_code),
                ) from exc

            launched = LaunchedProcess(
                pid=int(pid),
                session_id=int(session_id),
                command=command,
                process_handle=process_handle,
                thread_handle=thread_handle,
                _profile_token=primary_token if profile_handle is not None else None,
                _profile_handle=profile_handle,
            )
            # Ownership transferred to LaunchedProcess.
            process_handle = thread_handle = None
            if profile_handle is not None:
                primary_token = None
                profile_handle = None

            logger.info(
                "process launched in session",
                extra={
                    "event": "executor.launched",
                    "session_id": session_id,
                    "executor_pid": launched.pid,
                    "desktop": desktop,
                    "command": redact_command(command),
                    "working_directory": cwd,
                },
            )
            return launched
        finally:
            # Everything we still own is released here; handles transferred to
            # LaunchedProcess were set to None above.
            # The profile must be unloaded *before* its token is closed.
            if profile_handle is not None:
                w32.unload_user_profile(primary_token, profile_handle)
                profile_handle = None
            for handle in (thread_handle, process_handle, primary_token, user_token):
                if handle is not None:
                    w32.close_handle(handle)

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _token_username(token: Any) -> str:
        """Best-effort user name for ``LoadUserProfile``."""
        try:
            sid = w32.get_token_user_sid(token)
        except WindowsApiError:
            return ""
        return sid  # LoadUserProfile accepts the SID string as UserName.

    @staticmethod
    def _resolve_working_directory(
        requested: Optional[str],
        token: Any,
        environment: Mapping[str, str],
    ) -> Optional[str]:
        """Pick a directory the target user can actually read.

        Falls back to the user's profile: launching with the service's own
        ``C:\\Windows\\System32`` cwd breaks relative paths and confuses
        Chrome's user-data-dir handling.
        """
        if requested:
            return requested
        profile = environment.get("USERPROFILE")
        if profile:
            return profile
        try:
            return w32.get_user_profile_directory(token)
        except WindowsApiError:
            return None

    @staticmethod
    def _creation_hint(code: Optional[int]) -> str:
        if code == defs.ERROR_PRIVILEGE_NOT_HELD:
            return (
                "error 1314: the service token lacks SeAssignPrimaryTokenPrivilege "
                "or SeIncreaseQuotaPrivilege; run the service as LocalSystem"
            )
        if code == defs.ERROR_ACCESS_DENIED:
            return (
                "error 5: access denied -- check the station/desktop DACL and "
                "that the target session is not locked down by policy"
            )
        if code == defs.ERROR_NO_TOKEN:
            return (
                "error 1008: no token is available -- the session exists but no "
                "interactive user is logged on yet"
            )
        if code == defs.ERROR_FILE_NOT_FOUND:
            return "the executable path does not exist for the target user"
        return ""

    @staticmethod
    def _start_error(
        message: str,
        session_id: int,
        command: Sequence[str],
        exc: WindowsApiError,
        *,
        hint: str = "",
    ) -> ExecutorStartError:
        details: dict[str, Any] = {
            "session_id": session_id,
            "command": redact_command(command),
        }
        details.update(exc.details or {})
        if hint:
            details["hint"] = hint
        return ExecutorStartError(
            message,
            win32_code=exc.win32_code,
            win32_message=exc.win32_message,
            details=details,
            cause=exc,
        )
