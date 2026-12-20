"""Win32 constants, structures and function prototypes.

Only the pieces that ``pywin32`` does not expose (or exposes awkwardly) are
declared with :mod:`ctypes`.  Everything declared here has explicit
``argtypes``/``restype`` so that 32/64-bit pointer sizes are handled correctly
by ctypes instead of silently truncating handles.

Importing this module on a non-Windows platform is safe: the ctypes bindings
are created lazily by :func:`load_bindings`.
"""
from __future__ import annotations

import ctypes
import sys
from ctypes import POINTER, Structure, c_void_p, c_wchar_p
from typing import Optional

try:  # pragma: no cover - platform dependent
    from ctypes import wintypes  # type: ignore[attr-defined]
except (ImportError, ValueError):  # pragma: no cover - non-Windows
    wintypes = None  # type: ignore[assignment,misc]

IS_WINDOWS = sys.platform == "win32"

# ---------------------------------------------------------------------------
# Error codes
# ---------------------------------------------------------------------------
ERROR_SUCCESS = 0
ERROR_FILE_NOT_FOUND = 2
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_HANDLE = 6
ERROR_NOT_ENOUGH_MEMORY = 8
ERROR_BAD_LENGTH = 24
ERROR_SHARING_VIOLATION = 32
ERROR_INVALID_PARAMETER = 87
ERROR_BROKEN_PIPE = 109
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_INVALID_NAME = 123
ERROR_BAD_PATHNAME = 161
ERROR_ALREADY_EXISTS = 183
ERROR_PIPE_BUSY = 231
ERROR_NO_DATA = 232
ERROR_PIPE_NOT_CONNECTED = 233
ERROR_MORE_DATA = 234
ERROR_PIPE_CONNECTED = 535
ERROR_PIPE_LISTENING = 536
ERROR_OPERATION_ABORTED = 995
ERROR_IO_INCOMPLETE = 996
ERROR_IO_PENDING = 997
ERROR_NOT_ALL_ASSIGNED = 1300
#: "A required privilege is not held by the client" -- the classic
#: ``CreateProcessAsUser`` failure when ``SeAssignPrimaryTokenPrivilege`` or
#: ``SeIncreaseQuotaPrivilege`` is missing.
ERROR_PRIVILEGE_NOT_HELD = 1314
ERROR_LOGON_FAILURE = 1326
ERROR_NO_TOKEN = 1008
ERROR_NONE_MAPPED = 1332
ERROR_NO_SUCH_LOGON_SESSION = 1312
ERROR_CTX_WINSTATION_NOT_FOUND = 7022
ERROR_CTX_SESSION_IN_USE = 7052

#: Codes explicitly called out in the troubleshooting guide.
NOTABLE_ERROR_CODES = {
    ERROR_ACCESS_DENIED: "ERROR_ACCESS_DENIED",
    ERROR_NO_TOKEN: "ERROR_NO_TOKEN",
    ERROR_NOT_ALL_ASSIGNED: "ERROR_NOT_ALL_ASSIGNED",
    ERROR_PRIVILEGE_NOT_HELD: "ERROR_PRIVILEGE_NOT_HELD",
    ERROR_LOGON_FAILURE: "ERROR_LOGON_FAILURE",
    ERROR_NO_SUCH_LOGON_SESSION: "ERROR_NO_SUCH_LOGON_SESSION",
}

# ---------------------------------------------------------------------------
# WTS / Terminal Services
# ---------------------------------------------------------------------------
WTS_CURRENT_SERVER_HANDLE = 0
WTS_CURRENT_SESSION = 0xFFFFFFFF
WTS_ANY_SESSION = 0xFFFFFFFE

# WTS_INFO_CLASS
WTSInitialProgram = 0
WTSApplicationName = 1
WTSWorkingDirectory = 2
WTSOEMId = 3
WTSSessionId = 4
WTSUserName = 5
WTSWinStationName = 6
WTSDomainName = 7
WTSConnectState = 8
WTSClientBuildNumber = 9
WTSClientName = 10
WTSClientDirectory = 11
WTSClientProductId = 12
WTSClientHardwareId = 13
WTSClientAddress = 14
WTSClientDisplay = 15
WTSClientProtocolType = 16
WTSIdleTime = 17
WTSLogonTime = 18
WTSIncomingBytes = 19
WTSOutgoingBytes = 20
WTSIncomingFrames = 21
WTSOutgoingFrames = 22
WTSClientInfo = 23
WTSSessionInfo = 24

# WTS_CONNECTSTATE_CLASS (mirrored by models.session.WtsConnectState)
WTSActive = 0
WTSConnected = 1
WTSConnectQuery = 2
WTSShadow = 3
WTSDisconnected = 4
WTSIdle = 5
WTSListen = 6
WTSReset = 7
WTSDown = 8
WTSInit = 9

# Client protocol types returned by WTSClientProtocolType
WTS_PROTOCOL_TYPE_CONSOLE = 0
WTS_PROTOCOL_TYPE_ICA = 1
WTS_PROTOCOL_TYPE_RDP = 2

# ---------------------------------------------------------------------------
# Tokens / privileges
# ---------------------------------------------------------------------------
TOKEN_ASSIGN_PRIMARY = 0x0001
TOKEN_DUPLICATE = 0x0002
TOKEN_IMPERSONATE = 0x0004
TOKEN_QUERY = 0x0008
TOKEN_QUERY_SOURCE = 0x0010
TOKEN_ADJUST_PRIVILEGES = 0x0020
TOKEN_ADJUST_GROUPS = 0x0040
TOKEN_ADJUST_DEFAULT = 0x0080
TOKEN_ADJUST_SESSIONID = 0x0100
STANDARD_RIGHTS_REQUIRED = 0x000F0000
TOKEN_ALL_ACCESS = (
    STANDARD_RIGHTS_REQUIRED
    | TOKEN_ASSIGN_PRIMARY
    | TOKEN_DUPLICATE
    | TOKEN_IMPERSONATE
    | TOKEN_QUERY
    | TOKEN_QUERY_SOURCE
    | TOKEN_ADJUST_PRIVILEGES
    | TOKEN_ADJUST_GROUPS
    | TOKEN_ADJUST_DEFAULT
    | TOKEN_ADJUST_SESSIONID
)

# SECURITY_IMPERSONATION_LEVEL
SecurityAnonymous = 0
SecurityIdentification = 1
SecurityImpersonation = 2
SecurityDelegation = 3

# TOKEN_TYPE
TokenPrimary = 1
TokenImpersonation = 2

SE_PRIVILEGE_ENABLED = 0x00000002
SE_PRIVILEGE_ENABLED_BY_DEFAULT = 0x00000001
SE_PRIVILEGE_REMOVED = 0x00000004

SE_TCB_NAME = "SeTcbPrivilege"
SE_ASSIGNPRIMARYTOKEN_NAME = "SeAssignPrimaryTokenPrivilege"
SE_INCREASE_QUOTA_NAME = "SeIncreaseQuotaPrivilege"
SE_RESTORE_NAME = "SeRestorePrivilege"
SE_BACKUP_NAME = "SeBackupPrivilege"

#: Privileges required to launch a process into another user's session.
REQUIRED_LAUNCH_PRIVILEGES = (
    SE_TCB_NAME,
    SE_ASSIGNPRIMARYTOKEN_NAME,
    SE_INCREASE_QUOTA_NAME,
)

#: Well-known SID of ``NT AUTHORITY\SYSTEM``.
LOCAL_SYSTEM_SID = "S-1-5-18"

# ---------------------------------------------------------------------------
# Process creation
# ---------------------------------------------------------------------------
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_NEW_CONSOLE = 0x00000010
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
DETACHED_PROCESS = 0x00000008
NORMAL_PRIORITY_CLASS = 0x00000020

STARTF_USESHOWWINDOW = 0x00000001
STARTF_USESTDHANDLES = 0x00000100
SW_HIDE = 0
SW_SHOW = 5
SW_SHOWNORMAL = 1

#: The interactive desktop every RDP session owns.  Launching with any other
#: value produces windows nobody can see and breaks PyAutoGUI / pywinauto.
INTERACTIVE_DESKTOP = r"WinSta0\Default"

# LoadUserProfile flags
PI_NOUI = 0x00000001
PI_APPLYPOLICY = 0x00000002

# WaitForSingleObject
WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF
INFINITE = 0xFFFFFFFF

STILL_ACTIVE = 259

# ---------------------------------------------------------------------------
# Named pipes
# ---------------------------------------------------------------------------
PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_ACCESS_INBOUND = 0x00000001
PIPE_ACCESS_OUTBOUND = 0x00000002
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_BYTE = 0x00000000
PIPE_TYPE_MESSAGE = 0x00000004
PIPE_READMODE_BYTE = 0x00000000
PIPE_READMODE_MESSAGE = 0x00000002
PIPE_WAIT = 0x00000000
PIPE_NOWAIT = 0x00000001
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
PIPE_UNLIMITED_INSTANCES = 255

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
FILE_READ_DATA = 0x0001
FILE_WRITE_DATA = 0x0002
#: On a named pipe ``FILE_APPEND_DATA`` is ``FILE_CREATE_PIPE_INSTANCE``:
#: granting it would let the robot account create a rogue instance of the pipe
#: and intercept the next job payload.  It is deliberately never granted.
FILE_CREATE_PIPE_INSTANCE = 0x0004
FILE_READ_EA = 0x0008
FILE_WRITE_EA = 0x0010
FILE_READ_ATTRIBUTES = 0x0080
FILE_WRITE_ATTRIBUTES = 0x0100
READ_CONTROL = 0x00020000
WRITE_DAC = 0x00040000
WRITE_OWNER = 0x00080000
SYNCHRONIZE = 0x00100000
FILE_ALL_ACCESS = 0x001F01FF

#: Exact rights a pipe client needs, and exactly what the DACL grants:
#: read/write data, read/write attributes, READ_CONTROL (needed to verify the
#: pipe owner) and SYNCHRONIZE.  ``CreateFile`` must request precisely this
#: mask -- asking for ``GENERIC_READ | GENERIC_WRITE`` would implicitly request
#: FILE_APPEND_DATA/EA rights and fail with ERROR_ACCESS_DENIED.
PIPE_CLIENT_ACCESS = (
    READ_CONTROL
    | SYNCHRONIZE
    | FILE_READ_DATA
    | FILE_WRITE_DATA
    | FILE_READ_ATTRIBUTES
    | FILE_WRITE_ATTRIBUTES
)  # 0x00120183

SECURITY_SQOS_PRESENT = 0x00100000
SECURITY_ANONYMOUS = 0x00000000
SECURITY_IDENTIFICATION = 0x00010000

# Security information / object types (GetSecurityInfo)
OWNER_SECURITY_INFORMATION = 0x00000001
GROUP_SECURITY_INFORMATION = 0x00000002
DACL_SECURITY_INFORMATION = 0x00000004
SE_KERNEL_OBJECT = 6

NMPWAIT_USE_DEFAULT_WAIT = 0x00000000
NMPWAIT_WAIT_FOREVER = 0xFFFFFFFF

# ---------------------------------------------------------------------------
# Structures
# ---------------------------------------------------------------------------
if wintypes is not None:  # pragma: no branch - trivially true on Windows

    class WTS_SESSION_INFOW(Structure):
        """``WTS_SESSION_INFOW`` from ``wtsapi32.h``."""

        _fields_ = [
            ("SessionId", wintypes.DWORD),
            ("pWinStationName", c_wchar_p),
            ("State", ctypes.c_int),
        ]

    class WTS_PROCESS_INFOW(Structure):
        """``WTS_PROCESS_INFOW`` from ``wtsapi32.h``."""

        _fields_ = [
            ("SessionId", wintypes.DWORD),
            ("ProcessId", wintypes.DWORD),
            ("pProcessName", c_wchar_p),
            ("pUserSid", c_void_p),
        ]

    class PROFILEINFOW(Structure):
        """``PROFILEINFOW`` from ``userenv.h``."""

        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("lpUserName", c_wchar_p),
            ("lpProfilePath", c_wchar_p),
            ("lpDefaultPath", c_wchar_p),
            ("lpServerName", c_wchar_p),
            ("lpPolicyPath", c_wchar_p),
            ("hProfile", wintypes.HANDLE),
        ]

    class LUID(Structure):
        _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", ctypes.c_long)]

    class LUID_AND_ATTRIBUTES(Structure):
        _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]

    class TOKEN_PRIVILEGES(Structure):
        _fields_ = [
            ("PrivilegeCount", wintypes.DWORD),
            ("Privileges", LUID_AND_ATTRIBUTES * 1),
        ]

else:  # pragma: no cover - non-Windows placeholders keep imports working
    WTS_SESSION_INFOW = None  # type: ignore[assignment,misc]
    WTS_PROCESS_INFOW = None  # type: ignore[assignment,misc]
    PROFILEINFOW = None  # type: ignore[assignment,misc]
    LUID = None  # type: ignore[assignment,misc]
    LUID_AND_ATTRIBUTES = None  # type: ignore[assignment,misc]
    TOKEN_PRIVILEGES = None  # type: ignore[assignment,misc]


class Bindings:
    """Lazily-created ctypes bindings for the DLLs we need."""

    __slots__ = ("kernel32", "advapi32", "wtsapi32", "userenv")

    def __init__(self) -> None:
        if not IS_WINDOWS or wintypes is None:  # pragma: no cover - non-Windows
            raise OSError("Win32 bindings are only available on Windows")

        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self.wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        self.userenv = ctypes.WinDLL("userenv", use_last_error=True)

        k32, a32, wts, uenv = self.kernel32, self.advapi32, self.wtsapi32, self.userenv

        # -- kernel32 ------------------------------------------------------
        k32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, POINTER(wintypes.DWORD)]
        k32.ProcessIdToSessionId.restype = wintypes.BOOL

        k32.WTSGetActiveConsoleSessionId.argtypes = []
        k32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD

        k32.GetCurrentProcessId.argtypes = []
        k32.GetCurrentProcessId.restype = wintypes.DWORD

        k32.GetNamedPipeServerProcessId.argtypes = [
            wintypes.HANDLE, POINTER(wintypes.DWORD)
        ]
        k32.GetNamedPipeServerProcessId.restype = wintypes.BOOL

        k32.GetNamedPipeClientProcessId.argtypes = [
            wintypes.HANDLE, POINTER(wintypes.DWORD)
        ]
        k32.GetNamedPipeClientProcessId.restype = wintypes.BOOL

        # -- advapi32 ------------------------------------------------------
        a32.ImpersonateNamedPipeClient.argtypes = [wintypes.HANDLE]
        a32.ImpersonateNamedPipeClient.restype = wintypes.BOOL

        a32.RevertToSelf.argtypes = []
        a32.RevertToSelf.restype = wintypes.BOOL

        # -- wtsapi32 ------------------------------------------------------
        wts.WTSEnumerateSessionsW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            POINTER(POINTER(WTS_SESSION_INFOW)),
            POINTER(wintypes.DWORD),
        ]
        wts.WTSEnumerateSessionsW.restype = wintypes.BOOL

        wts.WTSQuerySessionInformationW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_int,
            POINTER(c_wchar_p),
            POINTER(wintypes.DWORD),
        ]
        wts.WTSQuerySessionInformationW.restype = wintypes.BOOL

        wts.WTSEnumerateProcessesW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            POINTER(POINTER(WTS_PROCESS_INFOW)),
            POINTER(wintypes.DWORD),
        ]
        wts.WTSEnumerateProcessesW.restype = wintypes.BOOL

        wts.WTSFreeMemory.argtypes = [c_void_p]
        wts.WTSFreeMemory.restype = None

        wts.WTSQueryUserToken.argtypes = [wintypes.ULONG, POINTER(wintypes.HANDLE)]
        wts.WTSQueryUserToken.restype = wintypes.BOOL

        wts.WTSDisconnectSession.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
        ]
        wts.WTSDisconnectSession.restype = wintypes.BOOL

        wts.WTSLogoffSession.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL]
        wts.WTSLogoffSession.restype = wintypes.BOOL

        # -- userenv -------------------------------------------------------
        uenv.CreateEnvironmentBlock.argtypes = [
            POINTER(c_void_p), wintypes.HANDLE, wintypes.BOOL
        ]
        uenv.CreateEnvironmentBlock.restype = wintypes.BOOL

        uenv.DestroyEnvironmentBlock.argtypes = [c_void_p]
        uenv.DestroyEnvironmentBlock.restype = wintypes.BOOL

        uenv.LoadUserProfileW.argtypes = [wintypes.HANDLE, POINTER(PROFILEINFOW)]
        uenv.LoadUserProfileW.restype = wintypes.BOOL

        uenv.UnloadUserProfile.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        uenv.UnloadUserProfile.restype = wintypes.BOOL


_BINDINGS: Optional[Bindings] = None


def load_bindings() -> Bindings:
    """Return the process-wide ctypes bindings, creating them on first use."""
    global _BINDINGS
    if _BINDINGS is None:
        _BINDINGS = Bindings()
    return _BINDINGS
