"""Fixtures and Win32 fakes for the unattended-RDP test suite.

Everything here is platform independent: the Win32 façade
(:mod:`windows._win32`) is monkeypatched, so these tests run identically on
Linux, macOS and Windows.
"""
from __future__ import annotations

import itertools
from typing import Any, Optional

import pytest

from models.config import (
    CredentialsConfig,
    ExecutorConfig,
    LoggingConfig,
    RdpConfig,
    RunnerConfig,
    ServiceConfig,
    SessionsConfig,
    StateConfig,
)
from models.credentials import WindowsUser
from models.session import SessionInfo, WtsConnectState

MACHINE_NAME = "TESTSRV"


# ---------------------------------------------------------------------------
# Fake clock
# ---------------------------------------------------------------------------
class FakeClock:
    """Deterministic monotonic clock; ``sleep`` just advances it."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.now += max(0.0, float(seconds))

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


# ---------------------------------------------------------------------------
# Session helpers
# ---------------------------------------------------------------------------
def make_session(
    session_id: int,
    *,
    state: WtsConnectState = WtsConnectState.ACTIVE,
    username: str = "",
    domain: str = MACHINE_NAME,
    station: Optional[str] = None,
) -> SessionInfo:
    """Build a :class:`SessionInfo` with sensible defaults."""
    if station is None:
        station = "Services" if session_id == 0 else f"RDP-Tcp#{session_id}"
    return SessionInfo(
        session_id=session_id,
        state=state,
        station_name=station,
        username=username,
        domain=domain if username else "",
    )


@pytest.fixture
def robot_user() -> WindowsUser:
    return WindowsUser(username="robot01", domain=MACHINE_NAME)


# ---------------------------------------------------------------------------
# Fake Win32 layer
# ---------------------------------------------------------------------------
class FakeWin32:
    """A scriptable stand-in for :mod:`windows._win32`.

    Records every call so tests can assert on handle hygiene.
    """

    def __init__(self) -> None:
        self.session_tables: list[list[dict[str, Any]]] = []
        self._attribute_tables: list[dict[tuple[int, int], str]] = []
        self._table_index = 0
        self.session_attributes: dict[tuple[int, int], str] = {}
        self.processes: list[dict[str, Any]] = []
        self.user_tokens: dict[int, Any] = {}
        self.closed_handles: list[Any] = []
        self.opened_handles: list[Any] = []
        self.disconnected: list[int] = []
        self.logged_off: list[int] = []
        self.created_processes: list[dict[str, Any]] = []
        self.query_token_failures: set[int] = set()
        self._handle_ids = itertools.count(1)
        self.machine_name = MACHINE_NAME
        self.WINDOWS_AVAILABLE = True

        # Behaviour hooks the tests can override.
        self.on_create_process: Optional[Any] = None
        self.environment: dict[str, str] = {"USERPROFILE": r"C:\Users\robot01"}

    # -- helpers -----------------------------------------------------------
    def _handle(self, kind: str) -> "FakeHandle":
        handle = FakeHandle(kind, next(self._handle_ids), self)
        self.opened_handles.append(handle)
        return handle

    def set_sessions(self, *tables: "list[SessionInfo]") -> None:
        """Queue one or more session tables; the last one repeats forever.

        Attributes are stored *per table*, which is what makes the recycled
        session-id scenario expressible: session 3 may belong to one user in
        the first snapshot and to another in the second.
        """
        self.session_tables = []
        self._attribute_tables = []
        self._table_index = 0
        for table in tables:
            raw = []
            attributes: dict[tuple[int, int], str] = {}
            for session in table:
                raw.append(
                    {
                        "session_id": session.session_id,
                        "station_name": session.station_name,
                        "state": int(session.state),
                    }
                )
                attributes[(session.session_id, 5)] = session.username
                attributes[(session.session_id, 7)] = session.domain
                attributes[(session.session_id, 10)] = session.client_name
            self.session_tables.append(raw)
            self._attribute_tables.append(attributes)
        self.session_attributes = dict(self._attribute_tables[0]) \
            if self._attribute_tables else {}

    # -- façade API --------------------------------------------------------
    def get_machine_name(self) -> str:
        return self.machine_name

    def enumerate_sessions(self) -> "list[dict[str, Any]]":
        """Return the next queued snapshot; the last one repeats forever."""
        if not self.session_tables:
            return []
        index = min(self._table_index, len(self.session_tables) - 1)
        self._table_index += 1
        self.session_attributes = dict(self._attribute_tables[index])
        return list(self.session_tables[index])

    def query_session_string(self, session_id: int, info_class: int) -> str:
        return self.session_attributes.get((int(session_id), int(info_class)), "")

    def enumerate_session_processes(self, session_id: Optional[int] = None):
        if session_id is None:
            return list(self.processes)
        return [p for p in self.processes if p["session_id"] == int(session_id)]

    def query_user_token(self, session_id: int) -> Any:
        from models.errors import WindowsApiError

        if int(session_id) in self.query_token_failures:
            raise WindowsApiError("WTSQueryUserToken", win32_code=1008,
                                  win32_message="No token")
        token = self.user_tokens.get(int(session_id))
        if token is None:
            token = self._handle(f"user-token-{session_id}")
            self.user_tokens[int(session_id)] = token
        return token

    def disconnect_session(self, session_id: int, wait: bool = True) -> None:
        self.disconnected.append(int(session_id))

    def logoff_session(self, session_id: int, wait: bool = True) -> None:
        self.logged_off.append(int(session_id))

    def close_handle(self, handle: Any) -> None:
        if handle is None:
            return
        self.closed_handles.append(handle)
        if isinstance(handle, FakeHandle):
            handle.closed = True

    def duplicate_token_primary(self, token: Any) -> Any:
        return self._handle("primary-token")

    def create_environment_block(self, token: Any, inherit: bool = False):
        return dict(self.environment)

    def load_user_profile(self, token: Any, username: str) -> Any:
        return self._handle("profile")

    def unload_user_profile(self, token: Any, profile_handle: Any) -> None:
        if isinstance(profile_handle, FakeHandle):
            profile_handle.closed = True

    def get_user_profile_directory(self, token: Any) -> Optional[str]:
        return self.environment.get("USERPROFILE")

    def get_token_user_sid(self, token: Any) -> str:
        return "S-1-5-21-1-2-3-1001"

    def create_process_as_user(self, token, application_name, command_line,
                               environment, working_directory, creation_flags,
                               desktop, show_window):
        record = {
            "application_name": application_name,
            "command_line": command_line,
            "environment": dict(environment or {}),
            "working_directory": working_directory,
            "creation_flags": creation_flags,
            "desktop": desktop,
            "show_window": show_window,
        }
        self.created_processes.append(record)
        if self.on_create_process is not None:
            self.on_create_process(record)
        return self._handle("process"), self._handle("thread"), 4242, 1

    def get_exit_code_process(self, handle: Any) -> int:
        return 259  # STILL_ACTIVE

    def wait_for_single_object(self, handle: Any, timeout_ms: int) -> int:
        return 0x00000102  # WAIT_TIMEOUT

    def terminate_process(self, handle: Any, exit_code: int = 1) -> None:
        if isinstance(handle, FakeHandle):
            handle.terminated = True

    def format_message(self, code: Optional[int]) -> str:
        return f"<message for {code}>" if code is not None else ""

    def require_windows(self, operation: str) -> None:
        return None

    def lookup_account_sid_string(self, domain, username) -> str:
        return "S-1-5-21-1-2-3-1001"

    # -- assertions --------------------------------------------------------
    @property
    def leaked_handles(self) -> "list[FakeHandle]":
        return [h for h in self.opened_handles if not h.closed]


class FakeHandle:
    """A fake kernel handle that remembers whether it was closed."""

    def __init__(self, kind: str, identifier: int, owner: FakeWin32) -> None:
        self.kind = kind
        self.id = identifier
        self.owner = owner
        self.closed = False
        self.terminated = False

    def Close(self) -> None:  # noqa: N802 - mirrors the pywin32 API
        self.closed = True

    def __repr__(self) -> str:
        return f"<FakeHandle {self.kind}#{self.id} closed={self.closed}>"


@pytest.fixture
def fake_win32(monkeypatch) -> FakeWin32:
    """Patch :mod:`windows._win32` in every module that imported it."""
    fake = FakeWin32()
    import windows._win32 as real

    for name in dir(fake):
        if name.startswith("_"):
            continue
        attribute = getattr(fake, name)
        if callable(attribute) or name in ("WINDOWS_AVAILABLE",):
            if hasattr(real, name):
                monkeypatch.setattr(real, name, attribute, raising=False)
    return fake


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
@pytest.fixture
def runner_config(tmp_path) -> RunnerConfig:
    """A fully valid configuration pointing at temporary directories."""
    executable = tmp_path / "wfreerdp.exe"
    executable.write_bytes(b"MZ fake")
    return RunnerConfig(
        rdp=RdpConfig(
            executable=str(executable),
            target="localhost",
            connect_timeout_seconds=5,
            executor_start_timeout_seconds=5,
            reconnect_attempts=0,
            auto_reconnect=False,
        ),
        sessions=SessionsConfig(
            session_appear_timeout_seconds=5,
            session_ready_timeout_seconds=5,
            poll_interval_seconds=0.01,
            session_teardown_timeout_seconds=1,
        ),
        executor=ExecutorConfig(
            python_executable=str(tmp_path / "python.exe"),
            script=str(tmp_path / "executor.py"),
            heartbeat_seconds=0.05,
            heartbeat_timeout_seconds=1.0,
            default_job_timeout_seconds=10.0,
        ),
        logging=LoggingConfig(directory=str(tmp_path / "logs"), console=False,
                              event_log=False),
        credentials=CredentialsConfig(dpapi_directory=str(tmp_path / "cred")),
        state=StateConfig(
            directory=str(tmp_path / "state"),
            lock_directory=str(tmp_path / "locks"),
            stale_lock_seconds=0.0,
        ),
        service=ServiceConfig(max_concurrent_executions=4),
    )
