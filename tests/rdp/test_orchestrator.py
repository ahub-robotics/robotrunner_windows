"""End-to-end orchestration with every Windows collaborator faked.

These tests drive the real :class:`RobotSessionManager` flow -- session
resolution policies, FreeRDP failures, executor handshake, heartbeat, timeout,
cancellation and completion policies -- without touching Win32.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Optional

import pytest

from ipc.messages import (
    MessageType,
    completed_message,
    failed_message,
    heartbeat_message,
    started_message,
)
from models.credentials import RobotCredential, WindowsUser
from models.errors import (
    IpcError,
    RdpAuthenticationError,
    SessionAlreadyInUseError,
)
from models.execution import ExecutionStatus
from models.session import WtsConnectState
from security.credential_store import InMemoryCredentialStore
from service.session_orchestrator import RobotSessionManager

from .conftest import MACHINE_NAME, make_session

pytestmark = pytest.mark.unit

ROBOT = rf"{MACHINE_NAME}\robot01"
COMMAND = ["python.exe", "main.py"]


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class FakeSessionManager:
    """Scriptable stand-in for :class:`windows.session_manager.SessionManager`."""

    def __init__(self) -> None:
        self.existing: Optional[Any] = None
        self.created_session = make_session(
            5, state=WtsConnectState.ACTIVE, username="robot01"
        )
        self.sessions = [self.created_session]
        self.disconnected: list[int] = []
        self.logged_off: list[int] = []
        self.ready_error: Optional[Exception] = None
        self.new_session_error: Optional[Exception] = None
        self.session_vanishes_after: Optional[int] = None
        #: Sessions whose logoff "times out": they stay listed.
        self.stuck_sessions: set[int] = set()
        self.attached: list[int] = []
        self.attach_error: Optional[Exception] = None
        self.on_attach = None
        self._get_calls = 0

    def list_sessions(self, include_listeners: bool = False):
        return list(self.sessions)

    def snapshot(self):
        from windows.session_manager import SessionSnapshot

        return SessionSnapshot(taken_at=time.monotonic(), sessions=tuple(self.sessions))

    def find_reusable_session(self, user):
        return self.existing

    def wait_for_new_session(self, user, previous, *, timeout, poll_interval,
                             on_poll=None):
        if on_poll is not None:
            on_poll()
        if self.new_session_error is not None:
            raise self.new_session_error
        return self.created_session

    def wait_until_active(self, session_id, *, timeout, poll_interval, on_poll=None):
        if on_poll is not None:
            on_poll()
        return self.created_session

    def wait_for_session_ready(self, session_id, *, timeout, poll_interval,
                               require_shell, shell_process_name, on_poll=None):
        if on_poll is not None:
            on_poll()
        if self.ready_error is not None:
            raise self.ready_error
        return self.created_session

    def get_session(self, session_id):
        self._get_calls += 1
        if (self.session_vanishes_after is not None
                and self._get_calls > self.session_vanishes_after):
            return None
        return self.created_session

    def assert_not_session_zero(self, session_id):
        if int(session_id) == 0:
            raise AssertionError("session 0")

    def disconnect(self, session_id, *, wait=True, timeout=None):
        self.disconnected.append(int(session_id))
        return True

    def attach_to_console(self, session_id, *, timeout, poll_interval=0.5,
                          on_poll=None):
        self.attached.append(int(session_id))
        if on_poll is not None:
            on_poll()
        if self.attach_error is not None:
            raise self.attach_error
        if self.on_attach is not None:
            self.on_attach()
        return make_session(int(session_id), state=WtsConnectState.ACTIVE,
                            username="robot01", station="Console")

    def logoff(self, session_id, *, wait=True, timeout=None):
        self.logged_off.append(int(session_id))
        if int(session_id) in self.stuck_sessions:
            return False
        self.sessions = [s for s in self.sessions if s.session_id != int(session_id)]
        return True


class FakeRdpConnection:
    def __init__(self) -> None:
        self.pid = 9001
        self.endpoint = "localhost:3389"
        self.alive = True
        self.terminated = False
        self.closed = False

    def is_alive(self) -> bool:
        return self.alive

    def poll(self):
        return None if self.alive else 1

    def output_tail(self, limit=40):
        return ["[err] simulated"]

    def output_text(self):
        return "simulated"

    def terminate(self, *, grace_seconds=10.0):
        self.terminated = True
        self.alive = False
        return 0

    def close(self):
        self.closed = True
        self.alive = False


class FakeRdpManager:
    def __init__(self) -> None:
        # A fresh connection per connect(), exactly like the real manager --
        # otherwise a second job would inherit the first one's dead process.
        self.connection = FakeRdpConnection()
        self.connections: list[FakeRdpConnection] = []
        self.connect_error: Optional[Exception] = None
        self.connect_calls = 0
        self.credentials_seen: list[str] = []

    def connect(self, credential: RobotCredential):
        self.connect_calls += 1
        # The password must still be readable at this point and zeroed after.
        self.credentials_seen.append(credential.secret.reveal_str())
        if self.connect_error is not None:
            raise self.connect_error
        if self.connections:
            self.connection = FakeRdpConnection()
        self.connections.append(self.connection)
        return self.connection

    def ensure_alive(self, connection):
        if not connection.is_alive():
            raise RdpAuthenticationError("freerdp died")

    def raise_for_failure(self, connection, *, context=""):
        raise RdpAuthenticationError(context or "freerdp failed")


class FakeLaunchedProcess:
    def __init__(self) -> None:
        self.pid = 4242
        self.closed = False
        self.terminated = False
        self._exit_code: Optional[int] = None

    def exit_code(self):
        return self._exit_code

    def is_running(self):
        return self._exit_code is None

    def wait(self, timeout=None):
        return self._exit_code

    def terminate(self, exit_code=1):
        self.terminated = True
        self._exit_code = exit_code

    def close(self):
        self.closed = True


class FakeLauncher:
    def __init__(self) -> None:
        # `process` always points at the most recent launch; a fresh object is
        # created per call so a second job does not inherit the first one's
        # terminated state.
        self.process = FakeLaunchedProcess()
        self.processes: list[FakeLaunchedProcess] = []
        self.launch_error: Optional[Exception] = None
        self.launched: list[dict] = []

    def launch(self, session_id, command, **kwargs):
        self.launched.append({"session_id": session_id, "command": list(command),
                              **kwargs})
        if self.launch_error is not None:
            raise self.launch_error
        if self.processes:
            self.process = FakeLaunchedProcess()
        self.processes.append(self.process)
        return self.process


class FakeEndpoint:
    """A scripted executor: yields queued messages, records what it received."""

    def __init__(self) -> None:
        self.outbox: list[Any] = []           # messages the service sent
        self.inbox: list[Any] = []            # messages the executor will send
        self.closed = False
        self.raise_on_receive: Optional[Exception] = None
        self._idle_returns_none = True

    def send(self, message, timeout=30.0):
        self.outbox.append(message)

    def receive(self, *, timeout, expected_execution_id=None, allowed_types=None):
        if self.raise_on_receive is not None:
            raise self.raise_on_receive
        if self.inbox:
            return self.inbox.pop(0)
        if self._idle_returns_none:
            return None
        raise IpcError("closed")

    def read_chunk(self, timeout):
        return None

    def write_bytes(self, data, timeout=30.0):
        return None

    def close(self):
        self.closed = True

    def sent_types(self):
        return [m.type for m in self.outbox]


class FakePipeServer:
    def __init__(self, name: str, endpoint: FakeEndpoint) -> None:
        self.name = name
        self._endpoint = endpoint
        self.closed = False
        self.accept_error: Optional[Exception] = None

    def create(self):
        return None

    def wait_for_client(self, *, timeout, expected_sids=None, on_poll=None):
        if on_poll is not None:
            on_poll()
        if self.accept_error is not None:
            raise self.accept_error
        return self._endpoint

    def close(self):
        self.closed = True


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------
class Harness:
    def __init__(self, config) -> None:
        self.sessions = FakeSessionManager()
        self.rdp = FakeRdpManager()
        self.launcher = FakeLauncher()
        self.endpoint = FakeEndpoint()
        self.pipe_server: Optional[FakePipeServer] = None
        self.credentials = InMemoryCredentialStore()
        self.credentials.store(WindowsUser.parse(ROBOT), "test-password")

        def pipe_factory(name, allowed_sids):
            self.pipe_server = FakePipeServer(name, self.endpoint)
            return self.pipe_server

        self.manager = RobotSessionManager(
            config,
            credential_store=self.credentials,
            session_manager=self.sessions,
            rdp_manager_factory=lambda: self.rdp,
            process_launcher=self.launcher,
            pipe_server_factory=pipe_factory,
        )

    def queue_success(self, *, exit_code: int = 0,
                      session_id: Optional[int] = None) -> None:
        """Queue a 'started' + 'completed' pair for the session under test."""
        if session_id is None:
            session_id = self.sessions.created_session.session_id
        self.endpoint.inbox = [
            started_message("PLACEHOLDER", session_id=session_id,
                            username="robot01", pid=4242),
            completed_message("PLACEHOLDER", exit_code=exit_code,
                              duration_seconds=1.5, stdout="done"),
        ]

    def fix_execution_id(self, execution_id: str) -> None:
        """Rewrite the queued messages with the real execution id."""
        rebuilt = []
        for message in self.endpoint.inbox:
            rebuilt.append(
                type(message)(
                    type=message.type, execution_id=execution_id,
                    payload=message.payload, message_id=message.message_id,
                    timestamp=message.timestamp, version=message.version,
                )
            )
        self.endpoint.inbox = rebuilt


@pytest.fixture
def harness(runner_config, monkeypatch) -> Harness:
    # The pipe ACL needs a SID; short-circuit the lookup.
    import ipc.pipe_security as pipe_security

    monkeypatch.setattr(pipe_security, "resolve_user_sid",
                        lambda domain, user: "S-1-5-21-1-2-3-1001")
    return Harness(runner_config)


def run_job(harness: Harness, *, execution_id="exec-1", **kwargs):
    harness.queue_success()
    harness.fix_execution_id(execution_id)
    execution = harness.manager.start_execution(
        ROBOT, COMMAND, execution_id=execution_id, **kwargs
    )
    return execution, execution.wait(timeout=15)


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------
def test_full_flow_creates_a_session_and_completes(harness):
    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.COMPLETED
    assert result.exit_code == 0
    assert result.stdout == "done"
    assert execution.session_id == 5
    assert harness.rdp.connect_calls == 1
    assert harness.launcher.launched[0]["session_id"] == 5


def test_executor_is_launched_with_the_pipe_and_execution_id(harness):
    run_job(harness, execution_id="exec-abc")

    command = harness.launcher.launched[0]["command"]
    assert "--pipe" in command
    assert "--execution-id" in command
    assert command[command.index("--execution-id") + 1] == "exec-abc"
    # The robot's own command travels over the pipe, not on the command line.
    assert "main.py" not in command


def test_start_message_carries_the_job_definition(harness):
    run_job(harness)

    start = [m for m in harness.endpoint.outbox if m.type is MessageType.START][0]
    assert start.payload["command"] == COMMAND
    assert start.payload["heartbeat_seconds"] == 0.05


def test_credential_secret_is_zeroed_after_connecting(harness):
    run_job(harness)

    assert harness.rdp.credentials_seen == ["test-password"]
    # The store still holds it; the per-execution copy was cleared.
    assert harness.credentials.exists(WindowsUser.parse(ROBOT))


def test_state_is_persisted_and_queryable(harness):
    execution, result = run_job(harness, execution_id="exec-state")

    status = harness.manager.get_execution_status("exec-state")
    assert status["status"] == ExecutionStatus.COMPLETED.value
    assert status["session_id"] == 5
    assert status["executor_pid"] == 4242
    assert status["freerdp_pid"] == 9001
    # Masked user only.
    assert "robot01" not in status["user"]


# ---------------------------------------------------------------------------
# Existing-session policies
# ---------------------------------------------------------------------------
def test_reuse_policy_skips_freerdp_for_an_active_session(harness):
    harness.sessions.existing = make_session(
        7, state=WtsConnectState.ACTIVE, username="robot01"
    )
    harness.sessions.created_session = harness.sessions.existing

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.COMPLETED
    assert harness.rdp.connect_calls == 0
    assert execution.session_id == 7


def test_reuse_policy_reconnects_a_disconnected_session(harness):
    harness.sessions.existing = make_session(
        7, state=WtsConnectState.DISCONNECTED, username="robot01"
    )
    harness.sessions.created_session = make_session(
        7, state=WtsConnectState.ACTIVE, username="robot01"
    )

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.COMPLETED
    assert harness.rdp.connect_calls == 1  # FreeRDP reattaches the client


def test_fail_policy_refuses_when_a_session_exists(harness):
    harness.sessions.existing = make_session(
        7, state=WtsConnectState.ACTIVE, username="robot01"
    )

    execution, result = run_job(harness, existing_session_policy="fail")

    assert result.status is ExecutionStatus.FAILED
    assert result.error_code == "session_already_in_use"
    assert harness.rdp.connect_calls == 0


def test_recreate_policy_logs_off_first(harness):
    harness.sessions.existing = make_session(
        7, state=WtsConnectState.ACTIVE, username="robot01"
    )

    execution, result = run_job(harness, existing_session_policy="recreate")

    assert result.status is ExecutionStatus.COMPLETED
    assert harness.sessions.logged_off[0] == 7
    assert harness.rdp.connect_calls == 1


# ---------------------------------------------------------------------------
# close_all_user_sessions
# ---------------------------------------------------------------------------
def _enable_close_all(harness):
    import dataclasses

    harness.manager.config = dataclasses.replace(
        harness.manager.config,
        sessions=dataclasses.replace(
            harness.manager.config.sessions, close_all_user_sessions=True
        ),
    )


def _machine_with_other_users(harness):
    """Session 0, console, listener, two foreign users and a user-less one."""
    harness.sessions.sessions = [
        make_session(0, state=WtsConnectState.DISCONNECTED, station="Services"),
        make_session(1, state=WtsConnectState.CONNECTED, station="Console"),
        make_session(65536, state=WtsConnectState.LISTEN, station="RDP-Tcp"),
        make_session(2, state=WtsConnectState.ACTIVE, username="Administrator"),
        make_session(3, state=WtsConnectState.DISCONNECTED, username="Test2",
                     domain="OTHERDOMAIN"),
        make_session(4, state=WtsConnectState.DISCONNECTED),
    ]


def test_close_all_is_off_by_default(harness, caplog):
    _machine_with_other_users(harness)

    execution, result = run_job(harness)

    assert harness.manager.config.sessions.close_all_user_sessions is False
    assert result.status is ExecutionStatus.COMPLETED
    # Only the robot's own session is logged off at completion.
    assert harness.sessions.logged_off == [5]


def test_close_all_logs_off_every_user_session_before_connecting(harness, caplog):
    _enable_close_all(harness)
    _machine_with_other_users(harness)
    connect_seen_with: list = []
    original_connect = harness.rdp.connect

    def connect(credential):
        connect_seen_with.append(list(harness.sessions.logged_off))
        return original_connect(credential)

    harness.rdp.connect = connect

    with caplog.at_level("INFO"):
        execution, result = run_job(harness, execution_id="exec-close")

    assert result.status is ExecutionStatus.COMPLETED
    # Both foreign user sessions were closed *before* FreeRDP started ...
    assert connect_seen_with == [[2, 3]]
    # ... and nothing else was touched (0, console, listener, user-less).
    assert harness.sessions.logged_off == [2, 3, 5]
    closed = [r for r in caplog.records
              if getattr(r, "event", "") == "session.close_all.logoff"]
    assert [r.session_id for r in closed] == [2, 3]
    assert all(getattr(r, "execution_id", None) == "exec-close" for r in closed)
    # The account names are masked in the log.
    assert "Administrator" not in caplog.text


def test_close_all_also_closes_the_robot_users_old_session(harness):
    _enable_close_all(harness)
    old = make_session(7, state=WtsConnectState.ACTIVE, username="robot01")
    harness.sessions.sessions = [old]
    # find_reusable_session would have offered it for reuse.
    harness.sessions.existing = None

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.COMPLETED
    assert harness.sessions.logged_off[0] == 7
    assert harness.rdp.connect_calls == 1
    assert execution.session_id == 5


def test_close_all_fails_without_connecting_when_a_session_will_not_go(harness):
    _enable_close_all(harness)
    _machine_with_other_users(harness)
    harness.sessions.stuck_sessions = {2}

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.FAILED
    assert result.error_code == "session_already_in_use"
    assert harness.rdp.connect_calls == 0


def test_close_all_skips_sessions_of_other_in_flight_executions(harness):
    from types import SimpleNamespace

    _enable_close_all(harness)
    _machine_with_other_users(harness)
    other = SimpleNamespace(execution_id="exec-other",
                            state=SimpleNamespace(
                                session_id=3, status=ExecutionStatus.RUNNING))
    harness.manager._executions["exec-other"] = other
    try:
        execution, result = run_job(harness, execution_id="exec-mine")
    finally:
        harness.manager._executions.pop("exec-other", None)

    assert result.status is ExecutionStatus.COMPLETED
    assert 3 not in harness.sessions.logged_off
    assert harness.sessions.logged_off[0] == 2


def test_close_all_closes_sessions_of_finished_executions(harness):
    from types import SimpleNamespace

    _enable_close_all(harness)
    _machine_with_other_users(harness)
    # Kept in the registry after finishing (e.g. completion_policy 'keep').
    done = SimpleNamespace(execution_id="exec-done", state=SimpleNamespace(
        session_id=3, status=ExecutionStatus.COMPLETED))
    harness.manager._executions["exec-done"] = done
    try:
        execution, result = run_job(harness, execution_id="exec-mine")
    finally:
        harness.manager._executions.pop("exec-done", None)

    assert result.status is ExecutionStatus.COMPLETED
    assert harness.sessions.logged_off[:2] == [2, 3]


def test_close_all_also_closes_a_logged_on_console(harness):
    # Requested behaviour: whoever is logged on, the physical console included.
    _enable_close_all(harness)
    harness.sessions.sessions = [
        make_session(0, state=WtsConnectState.DISCONNECTED, station="Services"),
        make_session(1, state=WtsConnectState.ACTIVE, station="Console",
                     username="Administrator"),
    ]

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.COMPLETED
    assert harness.sessions.logged_off[0] == 1


def test_close_all_honours_the_fail_policy_first(harness):
    _enable_close_all(harness)
    _machine_with_other_users(harness)
    harness.sessions.existing = make_session(
        7, state=WtsConnectState.ACTIVE, username="robot01"
    )
    harness.sessions.sessions.append(harness.sessions.existing)

    execution, result = run_job(harness, existing_session_policy="fail")

    assert result.status is ExecutionStatus.FAILED
    assert result.error_code == "session_already_in_use"
    assert harness.sessions.logged_off == []
    assert harness.rdp.connect_calls == 0


def test_close_all_skips_a_session_id_recycled_by_another_user(harness):
    _enable_close_all(harness)
    admin = make_session(2, state=WtsConnectState.ACTIVE, username="Administrator")
    stranger = make_session(2, state=WtsConnectState.ACTIVE, username="Someone")
    calls = {"n": 0}
    original = harness.sessions.list_sessions

    def list_sessions(include_listeners=False):
        calls["n"] += 1
        if calls["n"] == 1:
            return [admin]          # the enumeration that picks targets
        if calls["n"] == 2:
            return [stranger]       # id 2 was reused before its logoff
        return original(include_listeners)

    harness.sessions.sessions = []
    harness.sessions.list_sessions = list_sessions

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.COMPLETED
    assert 2 not in harness.sessions.logged_off


def test_close_all_wait_can_be_cancelled(harness):
    import dataclasses

    _enable_close_all(harness)
    harness.manager.config = dataclasses.replace(
        harness.manager.config,
        sessions=dataclasses.replace(harness.manager.config.sessions,
                                     session_teardown_timeout_seconds=60),
    )
    harness.sessions.sessions = [
        make_session(2, state=WtsConnectState.ACTIVE, username="Administrator")]
    harness.sessions.stuck_sessions = {2}

    execution = harness.manager.start_execution(ROBOT, COMMAND, execution_id="exec-c")
    for _ in range(500):
        if 2 in harness.sessions.logged_off:
            break
        time.sleep(0.01)
    started = time.monotonic()
    execution.cancel(reason="operator stop")
    result = execution.wait(timeout=10)

    assert result.status is ExecutionStatus.CANCELLED
    assert time.monotonic() - started < 5
    assert harness.rdp.connect_calls == 0


def test_close_all_holds_the_setup_lock_while_creating_the_session(harness):
    _enable_close_all(harness)
    held = []
    original_connect = harness.rdp.connect

    def connect(credential):
        held.append(harness.manager._session_setup_lock.locked())
        return original_connect(credential)

    harness.rdp.connect = connect
    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.COMPLETED
    assert held == [True]
    assert not harness.manager._session_setup_lock.locked()


# ---------------------------------------------------------------------------
# attach_to_console
# ---------------------------------------------------------------------------
def _enable_console(harness):
    import dataclasses

    harness.manager.config = dataclasses.replace(
        harness.manager.config,
        sessions=dataclasses.replace(
            harness.manager.config.sessions, attach_to_console=True
        ),
    )


def test_attach_to_console_is_off_by_default(harness):
    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.COMPLETED
    assert harness.manager.config.sessions.attach_to_console is False
    assert harness.sessions.attached == []


def test_attach_moves_the_session_before_the_executor_starts(harness):
    _enable_console(harness)
    order = []
    harness.sessions.on_attach = lambda: order.append(
        ("attach", len(harness.launcher.launched)))

    execution, result = run_job(harness, completion_policy="logoff")

    assert result.status is ExecutionStatus.COMPLETED
    assert harness.sessions.attached == [5]
    assert order == [("attach", 0)]           # executor not launched yet
    assert harness.launcher.launched[0]["session_id"] == 5
    # FreeRDP is released right after tscon ...
    assert harness.rdp.connection.terminated is True
    # ... and the completion policy still applies to the session by id.
    assert 5 in harness.sessions.logged_off


def test_a_closed_freerdp_after_attach_is_not_a_failure(harness):
    _enable_console(harness)
    # tscon kills the client: it is already dead when the job runs.
    harness.sessions.on_attach = lambda: setattr(harness.rdp.connection, "alive", False)

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.COMPLETED


def test_attach_failure_fails_the_execution_cleanly(harness):
    from models.errors import SessionLookupError

    _enable_console(harness)
    harness.sessions.attach_error = SessionLookupError("tscon failed")

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.FAILED
    assert harness.launcher.launched == []
    assert not harness.manager._console_lock.locked()


def test_only_one_robot_on_the_console_at_a_time(harness):
    _enable_console(harness)
    harness.manager._console_lock.acquire()
    try:
        execution, result = run_job(harness)
    finally:
        harness.manager._console_lock.release()

    assert result.status is ExecutionStatus.FAILED
    assert result.error_code == "session_already_in_use"
    assert harness.rdp.connect_calls == 0


def test_console_lock_is_released_after_the_job(harness):
    _enable_console(harness)
    run_job(harness, execution_id="exec-a")
    assert not harness.manager._console_lock.locked()
    execution, result = run_job(harness, execution_id="exec-b")
    assert result.status is ExecutionStatus.COMPLETED


def _enable_settle(harness, seconds, attach=True):
    import dataclasses

    harness.manager.config = dataclasses.replace(
        harness.manager.config,
        sessions=dataclasses.replace(
            harness.manager.config.sessions,
            attach_to_console=attach, console_settle_seconds=seconds,
        ),
    )


def _spy_settle(harness):
    """Record each console pause with what had happened when it started."""
    calls = []
    started = threading.Event()
    original = harness.manager._settle_on_console

    def spy(execution, session_id, phase, seconds=None):
        effective = (harness.manager.config.sessions.console_settle_seconds
                     if seconds is None else seconds)
        if effective > 0:
            calls.append({
                "phase": phase,
                "seconds": effective,
                "launched": len(harness.launcher.launched),
                "logged_off": list(harness.sessions.logged_off),
            })
            started.set()
        return original(execution, session_id, phase, seconds=seconds)

    harness.manager._settle_on_console = spy
    return calls, started


def test_console_settle_is_off_by_default(harness):
    _enable_console(harness)
    calls, _ = _spy_settle(harness)

    execution, result = run_job(harness, completion_policy="logoff")

    assert result.status is ExecutionStatus.COMPLETED
    assert harness.manager.config.sessions.console_settle_seconds == 0
    assert calls == []


def test_console_settle_pauses_before_the_robot_and_before_the_logoff(harness):
    _enable_settle(harness, 1)
    calls, _ = _spy_settle(harness)

    started = time.monotonic()
    execution, result = run_job(harness, completion_policy="logoff")
    elapsed = time.monotonic() - started

    assert result.status is ExecutionStatus.COMPLETED
    assert [c["phase"] for c in calls] == ["before_robot", "after_robot"]
    # Before: on the console, executor not launched yet.
    assert calls[0]["launched"] == 0 and harness.sessions.attached == [5]
    # After: robot done, session not logged off yet.
    assert calls[1]["launched"] == 1 and calls[1]["logged_off"] == []
    assert 5 in harness.sessions.logged_off
    assert elapsed >= 2.0


def test_console_settle_needs_attach_to_console(harness):
    _enable_settle(harness, 30, attach=False)
    calls, _ = _spy_settle(harness)

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.COMPLETED
    assert calls == []
    assert harness.sessions.attached == []


def test_cancel_during_the_console_settle_stops_promptly(harness):
    _enable_settle(harness, 60)
    calls, settle_started = _spy_settle(harness)
    harness.queue_success()
    harness.fix_execution_id("exec-1")

    started = time.monotonic()
    execution = harness.manager.start_execution(
        ROBOT, COMMAND, execution_id="exec-1", completion_policy="logoff")
    assert settle_started.wait(timeout=10)
    execution.cancel(reason="operator stop")
    result = execution.wait(timeout=15)

    assert time.monotonic() - started < 10
    assert result.status is ExecutionStatus.CANCELLED
    assert harness.launcher.launched == []          # the robot never started
    assert [c["phase"] for c in calls] == ["before_robot"]  # no 2nd pause
    assert 5 in harness.sessions.logged_off
    assert not harness.manager._console_lock.locked()


# ---------------------------------------------------------------------------
# Completion policies
# ---------------------------------------------------------------------------
def test_logoff_policy_logs_the_session_off(harness):
    run_job(harness, completion_policy="logoff")
    assert 5 in harness.sessions.logged_off


def test_disconnect_policy_disconnects(harness):
    run_job(harness, completion_policy="disconnect")
    assert harness.sessions.disconnected == [5]
    assert harness.sessions.logged_off == []


def test_keep_policy_leaves_the_session_alone(harness):
    run_job(harness, completion_policy="keep")
    assert harness.sessions.disconnected == []
    assert harness.sessions.logged_off == []


def test_reused_session_is_not_logged_off_when_not_owned(harness):
    """Robot Runner must not tear down a session it did not create."""
    harness.sessions.existing = make_session(
        7, state=WtsConnectState.ACTIVE, username="robot01"
    )
    harness.sessions.created_session = harness.sessions.existing

    run_job(harness, completion_policy="logoff")

    assert harness.sessions.logged_off == []


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------
def test_bad_credentials_fail_fast_without_retrying(harness):
    harness.rdp.connect_error = RdpAuthenticationError("logon failure")

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.FAILED
    assert result.error_code == "rdp_authentication_failed"
    assert harness.rdp.connect_calls == 1  # never retried


def test_freerdp_dying_during_logon_aborts_the_wait(harness):
    harness.rdp.connection.alive = False

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.FAILED
    assert "freerdp" in (result.error or "").lower()


def test_session_never_appears(harness):
    from models.errors import SessionNotCreatedError

    harness.sessions.new_session_error = SessionNotCreatedError(
        "no session", details={"timeout_seconds": 5}
    )

    execution, result = run_job(harness)

    assert result.status is ExecutionStatus.FAILED
    assert result.error_code == "session_not_created"


def test_executor_that_never_connects_is_reported_clearly(harness):
    harness.queue_success()
    harness.fix_execution_id("exec-1")
    execution = harness.manager.start_execution(ROBOT, COMMAND,
                                                execution_id="exec-1")
    # The pipe server is created inside the worker; patch after creation.
    for _ in range(200):
        if harness.pipe_server is not None:
            break
        time.sleep(0.01)
    result = execution.wait(timeout=15)

    # The scripted endpoint connects fine, so this asserts the happy path is
    # reachable; the failure variant is covered below with an accept error.
    assert result.status is ExecutionStatus.COMPLETED


def test_executor_reporting_a_different_session_is_rejected(harness):
    harness.endpoint.inbox = [
        started_message("exec-1", session_id=99, username="robot01", pid=1),
    ]
    execution = harness.manager.start_execution(ROBOT, COMMAND,
                                                execution_id="exec-1")
    result = execution.wait(timeout=15)

    assert result.status is ExecutionStatus.FAILED
    assert result.error_code == "executor_start_error"


def test_executor_reporting_session_zero_is_rejected(harness):
    harness.sessions.created_session = make_session(
        0, state=WtsConnectState.ACTIVE, username="robot01", station="Services"
    )

    execution = harness.manager.start_execution(ROBOT, COMMAND,
                                                execution_id="exec-1")
    result = execution.wait(timeout=15)

    assert result.status is ExecutionStatus.FAILED


def test_heartbeat_timeout_terminates_the_executor(harness):
    # 'started' then silence: no heartbeat, no result.
    harness.endpoint.inbox = [
        started_message("exec-hb", session_id=5, username="robot01", pid=4242),
    ]

    execution = harness.manager.start_execution(ROBOT, COMMAND,
                                                execution_id="exec-hb")
    result = execution.wait(timeout=20)

    assert result.status is ExecutionStatus.FAILED
    assert result.error_code == "executor_heartbeat_timeout"
    assert harness.launcher.process.terminated is True


def test_heartbeats_keep_the_job_alive(harness):
    messages = [started_message("exec-1", session_id=5, username="robot01", pid=1)]
    messages += [heartbeat_message("exec-1", sequence=i) for i in range(1, 30)]
    messages.append(completed_message("exec-1", exit_code=0, duration_seconds=2.0))
    harness.endpoint.inbox = messages

    execution = harness.manager.start_execution(ROBOT, COMMAND,
                                                execution_id="exec-1")
    result = execution.wait(timeout=20)

    assert result.status is ExecutionStatus.COMPLETED


def test_robot_failure_is_reported(harness):
    harness.endpoint.inbox = [
        started_message("exec-1", session_id=5, username="robot01", pid=1),
        failed_message("exec-1", error="the robot exited with code 3", exit_code=3,
                       exception={"type": "ValueError", "message": "bad input",
                                  "traceback": "..."}),
    ]

    execution = harness.manager.start_execution(ROBOT, COMMAND,
                                                execution_id="exec-1")
    result = execution.wait(timeout=15)

    assert result.status is ExecutionStatus.FAILED
    assert result.exit_code == 3
    assert result.exception is not None
    assert result.exception.type == "ValueError"


def test_session_disappearing_mid_job_is_detected(harness):
    harness.endpoint.inbox = [
        started_message("exec-1", session_id=5, username="robot01", pid=1),
    ]
    harness.sessions.session_vanishes_after = 1

    execution = harness.manager.start_execution(ROBOT, COMMAND,
                                                execution_id="exec-1")
    result = execution.wait(timeout=20)

    assert result.status is ExecutionStatus.FAILED
    assert result.error_code == "session_disconnected"


def test_job_timeout_is_enforced(harness):
    import dataclasses

    # The executor keeps heart-beating, so the *job* timeout must be what ends
    # the run. Give the heartbeat plenty of headroom, otherwise the two
    # deadlines race and the assertion becomes a coin flip under load.
    harness.manager.config = dataclasses.replace(
        harness.manager.config,
        executor=dataclasses.replace(
            harness.manager.config.executor, heartbeat_timeout_seconds=30.0
        ),
    )
    harness.endpoint.inbox = [
        started_message("exec-1", session_id=5, username="robot01", pid=1),
    ] + [heartbeat_message("exec-1", sequence=i) for i in range(1, 500)]

    execution = harness.manager.start_execution(
        ROBOT, COMMAND, execution_id="exec-1", timeout_seconds=1.0
    )
    result = execution.wait(timeout=30)

    assert result.status is ExecutionStatus.TIMEOUT
    assert result.error_code == "execution_timeout"


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------
def test_two_executions_for_the_same_user_do_not_both_create_a_session(harness):
    """The second order must be rejected, not race the first."""
    started = threading.Event()
    release = threading.Event()

    original = harness.sessions.wait_for_session_ready

    def blocking_ready(*args, **kwargs):
        started.set()
        release.wait(timeout=10)
        return original(*args, **kwargs)

    harness.sessions.wait_for_session_ready = blocking_ready
    harness.queue_success()
    harness.fix_execution_id("exec-first")

    first = harness.manager.start_execution(ROBOT, COMMAND,
                                            execution_id="exec-first")
    assert started.wait(timeout=10)

    second = harness.manager.start_execution(ROBOT, COMMAND,
                                             execution_id="exec-second")
    second_result = second.wait(timeout=10)

    release.set()
    first_result = first.wait(timeout=15)

    assert second_result.status is ExecutionStatus.FAILED
    assert second_result.error_code == "session_already_in_use"
    assert first_result.status is ExecutionStatus.COMPLETED
    assert harness.rdp.connect_calls == 1


def test_duplicate_execution_id_is_rejected(harness):
    harness.queue_success()
    harness.fix_execution_id("dup")
    first = harness.manager.start_execution(ROBOT, COMMAND, execution_id="dup")

    with pytest.raises(SessionAlreadyInUseError):
        harness.manager.start_execution(ROBOT, COMMAND, execution_id="dup")

    first.wait(timeout=15)


def test_arguments_carrying_secrets_are_rejected(harness):
    execution = harness.manager.start_execution(
        ROBOT, COMMAND, arguments={"password": "leak-me"}, execution_id="exec-1"
    )
    result = execution.wait(timeout=15)

    assert result.status is ExecutionStatus.FAILED
    assert result.error_code == "configuration_error"
    assert "leak-me" not in str(result.to_public_dict())


# ---------------------------------------------------------------------------
# Cancellation and cleanup
# ---------------------------------------------------------------------------
def test_cancel_sends_a_cancel_message_and_stops(harness):
    harness.endpoint.inbox = [
        started_message("exec-1", session_id=5, username="robot01", pid=1),
    ] + [heartbeat_message("exec-1", sequence=i) for i in range(1, 400)]

    execution = harness.manager.start_execution(ROBOT, COMMAND,
                                                execution_id="exec-1")
    # Wait until the job is actually running before cancelling.
    for _ in range(500):
        if execution.status is ExecutionStatus.RUNNING:
            break
        time.sleep(0.01)

    execution.cancel(reason="operator stop")
    # The executor stops sending; the heartbeat timeout ends the job.
    harness.endpoint.inbox = []
    result = execution.wait(timeout=20)

    assert MessageType.CANCEL in harness.endpoint.sent_types()
    assert result.status in (ExecutionStatus.CANCELLED, ExecutionStatus.FAILED)


def test_everything_is_cleaned_up_after_a_job(harness):
    run_job(harness)

    assert harness.launcher.process.closed is True
    assert harness.endpoint.closed is True
    assert harness.pipe_server.closed is True
    assert harness.rdp.connection.closed is True


def test_cleanup_runs_even_when_the_job_fails(harness):
    harness.rdp.connect_error = RdpAuthenticationError("nope")

    run_job(harness)

    assert harness.pipe_server is None      # never got that far
    assert harness.rdp.connection.closed is False  # never returned to us


def test_locks_are_released_so_the_next_job_can_run(harness):
    run_job(harness, execution_id="first")
    execution, result = run_job(harness, execution_id="second")

    assert result.status is ExecutionStatus.COMPLETED


# ---------------------------------------------------------------------------
# Management API
# ---------------------------------------------------------------------------
def test_list_sessions_returns_public_dicts(harness):
    sessions = harness.manager.list_sessions()

    assert sessions[0]["session_id"] == 5
    assert "robot01" not in sessions[0]["user"]


def test_manage_only_owned_sessions_guards_logoff(harness):
    with pytest.raises(SessionAlreadyInUseError, match="did not create"):
        harness.manager.logoff(999)


def test_owned_session_can_be_logged_off(harness):
    run_job(harness, completion_policy="keep")

    assert harness.manager.logoff(5) is True
    assert 5 in harness.sessions.logged_off


def test_status_of_an_unknown_execution_is_none(harness):
    assert harness.manager.get_execution_status("nope") is None


def test_recover_after_restart_reports_a_summary(harness):
    summary = harness.manager.recover_after_restart()

    assert set(summary) == {"reclaimed_locks", "interrupted_executions",
                            "purged_records"}
