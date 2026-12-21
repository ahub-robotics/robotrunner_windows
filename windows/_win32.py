"""Thin, mockable façade over the Win32 APIs used by Robot Runner.

Every higher-level module (``session_manager``, ``process_launcher``,
``privileges`` ...) calls **only** the functions defined here.  That gives two
properties:

* the unit tests can run on any OS by monkeypatching this module;
* all ``GetLastError`` handling, handle ownership and ``FormatMessage``
  decoration live in exactly one place.

``pywin32`` is used wherever it covers the API properly.  :mod:`ctypes` is used
only for calls pywin32 does not expose (``ProcessIdToSessionId``,
``WTSGetActiveConsoleSessionId``, ``ImpersonateNamedPipeClient``, ...).
"""
from __future__ import annotations

import ctypes
import os
import sys
from contextlib import contextmanager
from typing import Any, Iterator, Mapping, Optional

from models.errors import PlatformNotSupportedError, WindowsApiError

from . import win32_defs as defs

IS_WINDOWS = sys.platform == "win32"

# ---------------------------------------------------------------------------
# Optional pywin32 import
# ---------------------------------------------------------------------------
PYWIN32_AVAILABLE = False
_IMPORT_ERROR: Optional[str] = None

if IS_WINDOWS:  # pragma: no cover - exercised only on Windows
    try:
        # pywintypes must be loaded before the other pywin32 extensions: on
        # some installs (seen on the production VM, pywin32 312 / CPython
        # 3.12) importing win32api first fails with "DLL load failed ... the
        # specified procedure could not be found". The service survived only
        # because something else imported pywintypes first; the executor did
        # not, and died before connecting to its pipe.
        import pywintypes  # type: ignore  # noqa: F401
        import win32api  # type: ignore
        import win32event  # type: ignore
        import win32process  # type: ignore
        import win32profile  # type: ignore
        import win32security  # type: ignore
        import win32ts  # type: ignore

        PYWIN32_AVAILABLE = True
    except ImportError as exc:  # pragma: no cover - depends on install
        _IMPORT_ERROR = str(exc)

WINDOWS_AVAILABLE = IS_WINDOWS and PYWIN32_AVAILABLE


# ---------------------------------------------------------------------------
# Guards and error helpers
# ---------------------------------------------------------------------------
def require_windows(operation: str) -> None:
    """Raise :class:`PlatformNotSupportedError` when the API is unavailable."""
    if not IS_WINDOWS:
        raise PlatformNotSupportedError(
            f"{operation} requires Windows",
            details={"platform": sys.platform},
        )
    if not PYWIN32_AVAILABLE:
        raise PlatformNotSupportedError(
            f"{operation} requires pywin32",
            details={"import_error": _IMPORT_ERROR or "pywin32 not installed"},
        )


def get_last_error() -> int:
    """Return ``GetLastError`` for the *immediately preceding* ctypes call."""
    if not IS_WINDOWS:
        return 0
    return ctypes.get_last_error()


def format_message(code: Optional[int]) -> str:
    """Return the system message for a Win32 error code.

    Falls back to the symbolic constant name (or an empty string) when
    ``FormatMessage`` is unavailable, so this never raises.
    """
    if code is None:
        return ""
    if WINDOWS_AVAILABLE:  # pragma: no cover - Windows only
        try:
            return win32api.FormatMessage(code).strip()
        except Exception:
            pass
    return defs.NOTABLE_ERROR_CODES.get(code, "")


def raise_win32(api: str, *, code: Optional[int] = None, **details: Any) -> "WindowsApiError":
    """Build (and return) a :class:`WindowsApiError` enriched with FormatMessage.

    Returned rather than raised so callers can ``raise raise_win32(...) from exc``
    and keep the original traceback.
    """
    if code is None:
        code = get_last_error()
    return WindowsApiError(
        api,
        win32_code=code,
        win32_message=format_message(code),
        details=details,
    )


def _pywin32_error_code(exc: BaseException) -> Optional[int]:
    """Extract the Win32 code from a ``pywintypes.error``."""
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int):
        return args[0]
    winerror = getattr(exc, "winerror", None)
    return winerror if isinstance(winerror, int) else None


@contextmanager
def translate_errors(api: str, **details: Any) -> Iterator[None]:
    """Convert ``pywintypes.error`` into :class:`WindowsApiError`."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - re-raised as WindowsApiError
        if isinstance(exc, WindowsApiError):
            raise
        code = _pywin32_error_code(exc)
        if code is None and not IS_WINDOWS:
            raise
        raise WindowsApiError(
            api,
            win32_code=code,
            win32_message=format_message(code) or str(exc),
            details=details,
            cause=exc,
        ) from exc


# ---------------------------------------------------------------------------
# Machine / process identity
# ---------------------------------------------------------------------------
def get_machine_name() -> str:
    """Return the NetBIOS computer name."""
    if WINDOWS_AVAILABLE:  # pragma: no cover - Windows only
        try:
            return win32api.GetComputerName()
        except Exception:
            pass
    return os.environ.get("COMPUTERNAME", "") or os.uname().nodename  # type: ignore[attr-defined]


def process_id_to_session_id(pid: int) -> int:
    """Return the RDS session a PID belongs to (``ProcessIdToSessionId``)."""
    require_windows("process_id_to_session_id")
    bindings = defs.load_bindings()
    session_id = ctypes.wintypes.DWORD(0)  # type: ignore[attr-defined]
    ok = bindings.kernel32.ProcessIdToSessionId(int(pid), ctypes.byref(session_id))
    if not ok:
        raise raise_win32("ProcessIdToSessionId", pid=pid)
    return int(session_id.value)


def get_current_session_id() -> int:
    """Return the session id of the calling process (0 for services)."""
    require_windows("get_current_session_id")
    bindings = defs.load_bindings()
    return process_id_to_session_id(int(bindings.kernel32.GetCurrentProcessId()))


def get_active_console_session_id() -> int:
    """Return the session currently attached to the physical console."""
    require_windows("get_active_console_session_id")
    bindings = defs.load_bindings()
    return int(bindings.kernel32.WTSGetActiveConsoleSessionId())


# ---------------------------------------------------------------------------
# WTS session enumeration
# ---------------------------------------------------------------------------
def enumerate_sessions() -> "list[dict[str, Any]]":
    """Return raw ``WTSEnumerateSessions`` results.

    Each item is ``{"session_id": int, "station_name": str, "state": int}``.
    """
    require_windows("enumerate_sessions")
    with translate_errors("WTSEnumerateSessions"):  # pragma: no cover - Windows only
        raw = win32ts.WTSEnumerateSessions(defs.WTS_CURRENT_SERVER_HANDLE, 1, 0)
    sessions: list[dict[str, Any]] = []
    for entry in raw:  # pragma: no cover - Windows only
        sessions.append(
            {
                "session_id": int(entry["SessionId"]),
                "station_name": str(entry.get("WinStationName") or ""),
                "state": int(entry["State"]),
            }
        )
    return sessions


#: Info classes that are safe to query as strings.
_STRING_INFO_CLASSES = {
    defs.WTSUserName: "WTSUserName",
    defs.WTSDomainName: "WTSDomainName",
    defs.WTSWinStationName: "WTSWinStationName",
    defs.WTSClientName: "WTSClientName",
    defs.WTSInitialProgram: "WTSInitialProgram",
}


def query_session_string(session_id: int, info_class: int) -> str:
    """Query a string-valued session attribute.

    Returns ``""`` when the attribute is unavailable (for example the listener
    pseudo-session has no user name) instead of raising -- callers treat a
    missing attribute as "no user logged on".
    """
    require_windows("query_session_string")
    try:  # pragma: no cover - Windows only
        value = win32ts.WTSQuerySessionInformation(
            defs.WTS_CURRENT_SERVER_HANDLE, int(session_id), int(info_class)
        )
    except Exception as exc:  # noqa: BLE001
        code = _pywin32_error_code(exc)
        if code in (
            defs.ERROR_ACCESS_DENIED,
            defs.ERROR_INVALID_PARAMETER,
            defs.ERROR_CTX_WINSTATION_NOT_FOUND,
            defs.ERROR_FILE_NOT_FOUND,
        ):
            return ""
        raise raise_win32(
            "WTSQuerySessionInformation",
            code=code,
            session_id=session_id,
            info_class=_STRING_INFO_CLASSES.get(info_class, info_class),
        ) from exc
    if value is None:  # pragma: no cover - Windows only
        return ""
    if isinstance(value, bytes):  # pragma: no cover - Windows only
        return value.decode("utf-16-le", errors="replace").rstrip("\x00")
    return str(value).rstrip("\x00")  # pragma: no cover - Windows only


def query_session_state(session_id: int) -> int:
    """Query ``WTSConnectState`` for one session."""
    require_windows("query_session_state")
    with translate_errors("WTSQuerySessionInformation",
                          session_id=session_id, info_class="WTSConnectState"):
        value = win32ts.WTSQuerySessionInformation(  # pragma: no cover - Windows only
            defs.WTS_CURRENT_SERVER_HANDLE, int(session_id), defs.WTSConnectState
        )
    return int(value)  # pragma: no cover - Windows only


def enumerate_session_processes(session_id: Optional[int] = None) -> "list[dict[str, Any]]":
    """Return ``[{"session_id", "pid", "name"}]`` for the given session.

    ``session_id=None`` enumerates every session.
    """
    require_windows("enumerate_session_processes")
    with translate_errors("WTSEnumerateProcesses"):  # pragma: no cover - Windows only
        # pywin32 signature: WTSEnumerateProcesses(Server, Version, Reserved).
        # Version must be 1 and Reserved 0; swapping them fails with
        # ERROR_INVALID_PARAMETER (87), which hid every session process and
        # made the shell (explorer.exe) look like it never started.
        raw = win32ts.WTSEnumerateProcesses(defs.WTS_CURRENT_SERVER_HANDLE, 1, 0)
    processes: list[dict[str, Any]] = []
    for entry in raw:  # pragma: no cover - Windows only
        # pywin32 returns tuples: (SessionId, ProcessId, ProcessName, UserSid)
        entry_session, pid, name = int(entry[0]), int(entry[1]), str(entry[2] or "")
        if session_id is not None and entry_session != int(session_id):
            continue
        processes.append({"session_id": entry_session, "pid": pid, "name": name})
    return processes


def disconnect_session(session_id: int, wait: bool = True) -> None:
    """``WTSDisconnectSession`` -- keeps the user logged on."""
    require_windows("disconnect_session")
    with translate_errors("WTSDisconnectSession", session_id=session_id):
        win32ts.WTSDisconnectSession(  # pragma: no cover - Windows only
            defs.WTS_CURRENT_SERVER_HANDLE, int(session_id), bool(wait)
        )


def logoff_session(session_id: int, wait: bool = True) -> None:
    """``WTSLogoffSession`` -- terminates the user session."""
    require_windows("logoff_session")
    with translate_errors("WTSLogoffSession", session_id=session_id):
        win32ts.WTSLogoffSession(  # pragma: no cover - Windows only
            defs.WTS_CURRENT_SERVER_HANDLE, int(session_id), bool(wait)
        )


def query_user_token(session_id: int) -> Any:
    """``WTSQueryUserToken`` -- requires ``SeTcbPrivilege``.

    Returns the primary token of the interactive user in *session_id*.  The
    caller owns the handle and must pass it to :func:`close_handle`.
    """
    require_windows("query_user_token")
    with translate_errors("WTSQueryUserToken", session_id=session_id):
        return win32ts.WTSQueryUserToken(int(session_id))  # pragma: no cover


# ---------------------------------------------------------------------------
# Tokens, SIDs, privileges
# ---------------------------------------------------------------------------
def close_handle(handle: Any) -> None:
    """Close a handle, tolerating ``None`` and already-closed handles."""
    if handle is None:
        return
    if not WINDOWS_AVAILABLE:  # pragma: no cover - mocked in tests
        closer = getattr(handle, "Close", None) or getattr(handle, "close", None)
        if callable(closer):
            closer()
        return
    try:  # pragma: no cover - Windows only
        closer = getattr(handle, "Close", None)
        if callable(closer):
            closer()
        else:
            win32api.CloseHandle(handle)
    except Exception:
        pass


def duplicate_token_primary(token: Any) -> Any:
    """``DuplicateTokenEx`` into a primary token suitable for CreateProcessAsUser."""
    require_windows("duplicate_token_primary")
    with translate_errors("DuplicateTokenEx"):
        return win32security.DuplicateTokenEx(  # pragma: no cover - Windows only
            token,
            defs.SecurityImpersonation,
            defs.TOKEN_ALL_ACCESS,
            defs.TokenPrimary,
            None,
        )


def open_process_token(access: Optional[int] = None) -> Any:
    """Open the current process token."""
    require_windows("open_process_token")
    if access is None:
        access = defs.TOKEN_QUERY | defs.TOKEN_ADJUST_PRIVILEGES
    with translate_errors("OpenProcessToken"):
        return win32security.OpenProcessToken(  # pragma: no cover - Windows only
            win32api.GetCurrentProcess(), access
        )


def get_token_user_sid(token: Any) -> str:
    """Return the SID string of a token's user."""
    require_windows("get_token_user_sid")
    with translate_errors("GetTokenInformation(TokenUser)"):
        sid, _ = win32security.GetTokenInformation(  # pragma: no cover - Windows only
            token, win32security.TokenUser
        )
        return win32security.ConvertSidToStringSid(sid)  # pragma: no cover


def get_token_session_id(token: Any) -> int:
    """Return ``TokenSessionId`` for a token."""
    require_windows("get_token_session_id")
    with translate_errors("GetTokenInformation(TokenSessionId)"):
        return int(  # pragma: no cover - Windows only
            win32security.GetTokenInformation(token, win32security.TokenSessionId)
        )


def get_current_user_sid() -> str:
    """Return the SID string of the account this process runs as."""
    require_windows("get_current_user_sid")
    token = None
    try:
        token = open_process_token(defs.TOKEN_QUERY)
        return get_token_user_sid(token)
    finally:
        close_handle(token)


def lookup_account_sid_string(domain: Optional[str], username: str) -> str:
    """Resolve ``DOMAIN\\user`` to a SID string via ``LookupAccountName``."""
    require_windows("lookup_account_sid_string")
    system = None if not domain or domain in (".", "") else str(domain)
    account = username if system is None else f"{system}\\{username}"
    with translate_errors("LookupAccountName", account=username):
        sid, _, _ = win32security.LookupAccountName(None, account)  # pragma: no cover
        return win32security.ConvertSidToStringSid(sid)  # pragma: no cover


def get_token_privileges(token: Any) -> "dict[str, int]":
    """Return ``{privilege_name: attributes}`` for a token."""
    require_windows("get_token_privileges")
    with translate_errors("GetTokenInformation(TokenPrivileges)"):
        raw = win32security.GetTokenInformation(  # pragma: no cover - Windows only
            token, win32security.TokenPrivileges
        )
    result: dict[str, int] = {}
    for luid, attributes in raw:  # pragma: no cover - Windows only
        try:
            name = win32security.LookupPrivilegeName(None, luid)
        except Exception:
            continue
        result[name] = int(attributes)
    return result


def adjust_token_privilege(token: Any, privilege: str, enable: bool = True) -> bool:
    """Enable/disable one privilege.

    Returns ``True`` when the privilege ended up in the requested state.
    ``AdjustTokenPrivileges`` succeeds even when the privilege is absent, so we
    check ``GetLastError() == ERROR_NOT_ALL_ASSIGNED`` right after the call as
    documented by Microsoft.
    """
    require_windows("adjust_token_privilege")
    with translate_errors("LookupPrivilegeValue", privilege=privilege):
        luid = win32security.LookupPrivilegeValue(None, privilege)  # pragma: no cover
    attributes = defs.SE_PRIVILEGE_ENABLED if enable else 0
    try:  # pragma: no cover - Windows only
        win32security.AdjustTokenPrivileges(token, False, [(luid, attributes)])
    except Exception as exc:  # noqa: BLE001
        raise raise_win32(
            "AdjustTokenPrivileges",
            code=_pywin32_error_code(exc),
            privilege=privilege,
        ) from exc
    # pywin32 surfaces the post-call GetLastError through win32api.
    last_error = win32api.GetLastError()  # pragma: no cover - Windows only
    return last_error != defs.ERROR_NOT_ALL_ASSIGNED  # pragma: no cover


# ---------------------------------------------------------------------------
# Environment block and user profile
# ---------------------------------------------------------------------------
def create_environment_block(token: Any, inherit: bool = False) -> "dict[str, str]":
    """``CreateEnvironmentBlock`` -- pywin32 returns it already parsed."""
    require_windows("create_environment_block")
    with translate_errors("CreateEnvironmentBlock"):
        block = win32profile.CreateEnvironmentBlock(token, bool(inherit))  # pragma: no cover
    return {str(k): str(v) for k, v in dict(block).items()}  # pragma: no cover


def load_user_profile(token: Any, username: str) -> Any:
    """``LoadUserProfile`` -- returns the profile handle to unload later."""
    require_windows("load_user_profile")
    with translate_errors("LoadUserProfile", user=username):
        return win32profile.LoadUserProfile(  # pragma: no cover - Windows only
            token, {"UserName": username, "Flags": defs.PI_NOUI}
        )


def unload_user_profile(token: Any, profile_handle: Any) -> None:
    """``UnloadUserProfile`` -- never raises, unloading is best-effort."""
    if profile_handle is None or not WINDOWS_AVAILABLE:
        return
    try:  # pragma: no cover - Windows only
        win32profile.UnloadUserProfile(token, profile_handle)
    except Exception:
        pass


def get_user_profile_directory(token: Any) -> Optional[str]:
    """Return ``%USERPROFILE%`` for a token, or ``None`` if unavailable."""
    require_windows("get_user_profile_directory")
    try:  # pragma: no cover - Windows only
        return str(win32profile.GetUserProfileDirectory(token))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Process creation and lifetime
# ---------------------------------------------------------------------------
def create_process_as_user(
    token: Any,
    application_name: Optional[str],
    command_line: str,
    environment: Optional[Mapping[str, str]],
    working_directory: Optional[str],
    creation_flags: int,
    desktop: str = defs.INTERACTIVE_DESKTOP,
    show_window: int = defs.SW_HIDE,
) -> "tuple[Any, Any, int, int]":
    """``CreateProcessAsUser`` targeting ``WinSta0\\Default``.

    Returns ``(process_handle, thread_handle, pid, tid)``.  The caller owns
    both handles.
    """
    require_windows("create_process_as_user")
    startup = win32process.STARTUPINFO()  # pragma: no cover - Windows only
    startup.lpDesktop = desktop  # pragma: no cover - Windows only
    startup.dwFlags = defs.STARTF_USESHOWWINDOW  # pragma: no cover
    startup.wShowWindow = int(show_window)  # pragma: no cover
    with translate_errors("CreateProcessAsUser", desktop=desktop):
        handle, thread, pid, tid = win32process.CreateProcessAsUser(  # pragma: no cover
            token,
            application_name,
            command_line,
            None,          # process security attributes
            None,          # thread security attributes
            False,         # bInheritHandles -- never inherit into another session
            int(creation_flags),
            dict(environment) if environment is not None else None,
            working_directory,
            startup,
        )
    return handle, thread, int(pid), int(tid)  # pragma: no cover


def wait_for_single_object(handle: Any, timeout_ms: int) -> int:
    """``WaitForSingleObject`` returning the raw wait result."""
    require_windows("wait_for_single_object")
    with translate_errors("WaitForSingleObject"):
        return int(win32event.WaitForSingleObject(handle, int(timeout_ms)))  # pragma: no cover


def get_exit_code_process(handle: Any) -> int:
    """``GetExitCodeProcess`` -- returns :data:`STILL_ACTIVE` while running."""
    require_windows("get_exit_code_process")
    with translate_errors("GetExitCodeProcess"):
        return int(win32process.GetExitCodeProcess(handle))  # pragma: no cover


def terminate_process(handle: Any, exit_code: int = 1) -> None:
    """``TerminateProcess`` -- best effort, never raises on a dead process."""
    if not WINDOWS_AVAILABLE:  # pragma: no cover - mocked in tests
        return
    try:  # pragma: no cover - Windows only
        win32process.TerminateProcess(handle, int(exit_code))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Named pipe peer identification
# ---------------------------------------------------------------------------
def get_named_pipe_client_pid(pipe_handle: Any) -> int:
    """``GetNamedPipeClientProcessId``."""
    require_windows("get_named_pipe_client_pid")
    import win32pipe  # type: ignore  # pragma: no cover - Windows only

    with translate_errors("GetNamedPipeClientProcessId"):
        return int(win32pipe.GetNamedPipeClientProcessId(pipe_handle))  # pragma: no cover


def get_named_pipe_server_pid(pipe_handle: Any) -> int:
    """``GetNamedPipeServerProcessId`` (not exposed by pywin32)."""
    require_windows("get_named_pipe_server_pid")
    bindings = defs.load_bindings()
    pid = ctypes.wintypes.DWORD(0)  # type: ignore[attr-defined]
    handle = int(pipe_handle)
    if not bindings.kernel32.GetNamedPipeServerProcessId(handle, ctypes.byref(pid)):
        raise raise_win32("GetNamedPipeServerProcessId")
    return int(pid.value)


@contextmanager
def impersonate_named_pipe_client(pipe_handle: Any) -> Iterator[None]:
    """Impersonate the pipe client for the duration of the block."""
    require_windows("impersonate_named_pipe_client")
    with translate_errors("ImpersonateNamedPipeClient"):
        win32security.ImpersonateNamedPipeClient(pipe_handle)  # pragma: no cover
    try:  # pragma: no cover - Windows only
        yield
    finally:  # pragma: no cover - Windows only
        try:
            win32security.RevertToSelf()
        except Exception:
            pass


def get_thread_token_user_sid() -> str:
    """Return the SID of the currently impersonated principal."""
    require_windows("get_thread_token_user_sid")
    token = None
    try:  # pragma: no cover - Windows only
        token = win32security.OpenThreadToken(
            win32api.GetCurrentThread(), defs.TOKEN_QUERY, True
        )
        return get_token_user_sid(token)
    finally:
        close_handle(token)


def get_handle_owner_sid(handle: Any) -> Optional[str]:
    """Return the owner SID of a kernel object, or ``None`` if unavailable."""
    require_windows("get_handle_owner_sid")
    try:  # pragma: no cover - Windows only
        descriptor = win32security.GetSecurityInfo(
            handle, defs.SE_KERNEL_OBJECT, defs.OWNER_SECURITY_INFORMATION
        )
        owner = descriptor.GetSecurityDescriptorOwner()
        if owner is None:
            return None
        return win32security.ConvertSidToStringSid(owner)
    except Exception:
        return None


__all__ = [
    "IS_WINDOWS",
    "PYWIN32_AVAILABLE",
    "WINDOWS_AVAILABLE",
    "adjust_token_privilege",
    "close_handle",
    "create_environment_block",
    "create_process_as_user",
    "disconnect_session",
    "duplicate_token_primary",
    "enumerate_session_processes",
    "enumerate_sessions",
    "format_message",
    "get_active_console_session_id",
    "get_current_session_id",
    "get_current_user_sid",
    "get_exit_code_process",
    "get_handle_owner_sid",
    "get_last_error",
    "get_machine_name",
    "get_named_pipe_client_pid",
    "get_named_pipe_server_pid",
    "get_thread_token_user_sid",
    "get_token_privileges",
    "get_token_session_id",
    "get_token_user_sid",
    "get_user_profile_directory",
    "impersonate_named_pipe_client",
    "load_user_profile",
    "lookup_account_sid_string",
    "logoff_session",
    "open_process_token",
    "process_id_to_session_id",
    "query_session_state",
    "query_session_string",
    "query_user_token",
    "raise_win32",
    "require_windows",
    "terminate_process",
    "translate_errors",
    "unload_user_profile",
    "wait_for_single_object",
]
