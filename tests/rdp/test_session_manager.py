"""Session enumeration, new-session detection and lifecycle."""
from __future__ import annotations

import pytest

from models.credentials import WindowsUser
from models.errors import SessionDisconnectedError, SessionLookupError, SessionNotCreatedError
from models.session import WtsConnectState
from windows.session_manager import SessionManager

from .conftest import MACHINE_NAME, make_session

pytestmark = pytest.mark.unit


@pytest.fixture
def manager(fake_win32, fake_clock) -> SessionManager:
    return SessionManager(
        machine_name=MACHINE_NAME, clock=fake_clock, sleep=fake_clock.sleep
    )


# ---------------------------------------------------------------------------
# Enumeration
# ---------------------------------------------------------------------------
def test_list_sessions_maps_every_attribute(fake_win32, manager):
    fake_win32.set_sessions(
        [
            make_session(0, state=WtsConnectState.DISCONNECTED, station="Services"),
            make_session(2, state=WtsConnectState.ACTIVE, username="robot01"),
        ]
    )

    sessions = manager.list_sessions()

    assert [s.session_id for s in sessions] == [0, 2]
    robot = sessions[1]
    assert robot.state is WtsConnectState.ACTIVE
    assert robot.username == "robot01"
    assert robot.domain == MACHINE_NAME
    assert robot.station_name == "RDP-Tcp#2"
    assert robot.qualified_user == rf"{MACHINE_NAME}\robot01"


def test_list_sessions_hides_listeners_by_default(fake_win32, manager):
    fake_win32.set_sessions(
        [
            make_session(1, state=WtsConnectState.ACTIVE, username="robot01"),
            make_session(65536, state=WtsConnectState.LISTEN, station="RDP-Tcp"),
        ]
    )

    assert [s.session_id for s in manager.list_sessions()] == [1]
    assert len(manager.list_sessions(include_listeners=True)) == 2


def test_states_are_distinguished(fake_win32, manager):
    fake_win32.set_sessions(
        [
            make_session(1, state=WtsConnectState.ACTIVE, username="a"),
            make_session(2, state=WtsConnectState.CONNECTED, username="b"),
            make_session(3, state=WtsConnectState.DISCONNECTED, username="c"),
            make_session(4, state=WtsConnectState.DOWN, username="d"),
        ]
    )
    by_id = {s.session_id: s for s in manager.list_sessions()}

    assert by_id[1].is_active and by_id[1].state.is_usable
    assert by_id[2].is_connected and not by_id[2].state.is_usable
    assert by_id[3].is_disconnected and by_id[3].state.is_usable
    assert not by_id[4].state.is_usable


def test_enumeration_failure_becomes_session_lookup_error(monkeypatch, manager):
    from models.errors import WindowsApiError
    import windows._win32 as w32

    def boom():
        raise WindowsApiError("WTSEnumerateSessions", win32_code=5)

    monkeypatch.setattr(w32, "enumerate_sessions", boom)

    with pytest.raises(SessionLookupError) as info:
        manager.list_sessions()
    assert info.value.win32_code == 5


def test_missing_attributes_degrade_to_empty_string(fake_win32, manager):
    """A session with no logged-on user must not blow up enumeration."""
    fake_win32.set_sessions([make_session(3, state=WtsConnectState.CONNECTED)])

    session = manager.list_sessions()[0]
    assert session.username == ""
    assert session.has_user is False
    assert session.masked_user == "<none>"


# ---------------------------------------------------------------------------
# User lookup
# ---------------------------------------------------------------------------
def test_find_user_sessions_prefers_active(fake_win32, manager, robot_user):
    fake_win32.set_sessions(
        [
            make_session(4, state=WtsConnectState.DISCONNECTED, username="robot01"),
            make_session(2, state=WtsConnectState.ACTIVE, username="robot01"),
            make_session(3, state=WtsConnectState.ACTIVE, username="other"),
        ]
    )

    found = manager.find_user_sessions(robot_user)

    assert [s.session_id for s in found] == [2, 4]
    assert manager.find_reusable_session(robot_user).session_id == 2


def test_local_dot_domain_matches_the_machine_name(fake_win32, manager):
    fake_win32.set_sessions(
        [make_session(2, state=WtsConnectState.ACTIVE, username="robot01")]
    )
    local_user = WindowsUser(username="robot01", domain=".")

    assert manager.find_reusable_session(local_user) is not None


def test_no_reusable_session_for_unknown_user(fake_win32, manager):
    fake_win32.set_sessions(
        [make_session(2, state=WtsConnectState.ACTIVE, username="someone_else")]
    )
    assert manager.find_reusable_session(WindowsUser("robot01", MACHINE_NAME)) is None


# ---------------------------------------------------------------------------
# New-session detection
# ---------------------------------------------------------------------------
def test_detects_a_brand_new_session_id(fake_win32, manager, robot_user):
    before = [make_session(1, state=WtsConnectState.ACTIVE, username="admin")]
    after = before + [make_session(5, state=WtsConnectState.ACTIVE,
                                   username="robot01")]
    fake_win32.set_sessions(before, after)

    snapshot = manager.snapshot()
    found = manager.detect_new_session(robot_user, snapshot)

    assert found is not None
    assert found.session_id == 5


def test_detects_a_recycled_session_id(fake_win32, manager, robot_user):
    """Windows reuses session ids; the same id with a new user counts as new."""
    before = [make_session(3, state=WtsConnectState.ACTIVE, username="previous_user")]
    after = [make_session(3, state=WtsConnectState.ACTIVE, username="robot01")]
    fake_win32.set_sessions(before, after)

    snapshot = manager.snapshot()
    found = manager.detect_new_session(robot_user, snapshot)

    assert found is not None
    assert found.session_id == 3


def test_unchanged_session_is_not_reported_as_new(fake_win32, manager, robot_user):
    table = [make_session(3, state=WtsConnectState.ACTIVE, username="robot01")]
    fake_win32.set_sessions(table, table)

    snapshot = manager.snapshot()
    assert manager.detect_new_session(robot_user, snapshot) is None


def test_session_zero_is_never_a_candidate(fake_win32, manager, robot_user):
    before: list = []
    after = [make_session(0, state=WtsConnectState.ACTIVE, username="robot01",
                          station="Services")]
    fake_win32.set_sessions(before, after)

    snapshot = manager.snapshot()
    assert manager.detect_new_session(robot_user, snapshot) is None


def test_wait_for_new_session_times_out_with_diagnostics(
    fake_win32, manager, robot_user, fake_clock
):
    table = [make_session(1, state=WtsConnectState.ACTIVE, username="admin")]
    fake_win32.set_sessions(table)
    snapshot = manager.snapshot()

    with pytest.raises(SessionNotCreatedError) as info:
        manager.wait_for_new_session(
            robot_user, snapshot, timeout=3.0, poll_interval=1.0
        )

    details = info.value.details
    assert details["timeout_seconds"] == 3.0
    assert details["attempts"] >= 1
    assert "known_sessions" in details
    # The masked user must appear, the raw one must not.
    assert "robot01" not in str(details["user"])


def test_wait_for_new_session_propagates_the_poll_guard(
    fake_win32, manager, robot_user
):
    """A dying FreeRDP must abort the wait immediately, not after the timeout."""
    fake_win32.set_sessions([make_session(1, state=WtsConnectState.ACTIVE,
                                          username="admin")])
    snapshot = manager.snapshot()

    class FreeRdpDied(RuntimeError):
        pass

    def guard():
        raise FreeRdpDied("freerdp exited")

    with pytest.raises(FreeRdpDied):
        manager.wait_for_new_session(
            robot_user, snapshot, timeout=60.0, poll_interval=1.0, on_poll=guard
        )


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------
def test_wait_until_active_returns_when_active(fake_win32, manager):
    fake_win32.set_sessions(
        [make_session(2, state=WtsConnectState.ACTIVE, username="robot01")]
    )
    assert manager.wait_until_active(2, timeout=5).is_active


def test_wait_until_active_raises_when_the_session_vanishes(fake_win32, manager):
    fake_win32.set_sessions([])
    with pytest.raises(SessionDisconnectedError):
        manager.wait_until_active(7, timeout=1)


def test_wait_for_session_ready_requires_token_and_shell(fake_win32, manager):
    fake_win32.set_sessions(
        [make_session(2, state=WtsConnectState.ACTIVE, username="robot01")]
    )
    fake_win32.processes = [{"session_id": 2, "pid": 10, "name": "explorer.exe"}]

    session = manager.wait_for_session_ready(2, timeout=5, require_shell=True)
    assert session.session_id == 2


def test_wait_for_session_ready_times_out_without_a_shell(fake_win32, manager):
    fake_win32.set_sessions(
        [make_session(2, state=WtsConnectState.ACTIVE, username="robot01")]
    )
    fake_win32.processes = []  # no explorer.exe

    with pytest.raises(SessionNotCreatedError) as info:
        manager.wait_for_session_ready(2, timeout=2, require_shell=True)

    assert info.value.details["shell_running"] is False
    assert info.value.details["user_token_available"] is True


def test_wait_for_session_ready_times_out_without_a_token(fake_win32, manager):
    fake_win32.set_sessions(
        [make_session(2, state=WtsConnectState.ACTIVE, username="robot01")]
    )
    fake_win32.query_token_failures.add(2)
    fake_win32.processes = [{"session_id": 2, "pid": 10, "name": "explorer.exe"}]

    with pytest.raises(SessionNotCreatedError) as info:
        manager.wait_for_session_ready(2, timeout=2, require_shell=True)

    assert info.value.details["user_token_available"] is False


def test_user_token_probe_closes_the_handle(fake_win32, manager):
    """Probing readiness must not leak the token handle."""
    fake_win32.set_sessions(
        [make_session(2, state=WtsConnectState.ACTIVE, username="robot01")]
    )

    assert manager.user_token_available(2) is True
    assert fake_win32.leaked_handles == []


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------
def test_disconnect_and_logoff_use_the_wts_apis(fake_win32, manager):
    fake_win32.set_sessions([])

    manager.disconnect(4)
    manager.logoff(5)

    assert fake_win32.disconnected == [4]
    assert fake_win32.logged_off == [5]


def test_logoff_waits_for_the_session_to_go_away(fake_win32, manager):
    fake_win32.set_sessions([])
    assert manager.logoff(9, timeout=1) is True


def test_session_zero_guard(manager):
    from models.errors import SessionLookupError

    with pytest.raises(SessionLookupError, match="session 0"):
        manager.assert_not_session_zero(0)
    manager.assert_not_session_zero(3)  # must not raise


# ---------------------------------------------------------------------------
# attach_to_console
# ---------------------------------------------------------------------------
class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def _console_manager(fake_clock, runner):
    return SessionManager(machine_name=MACHINE_NAME, clock=fake_clock,
                          sleep=fake_clock.sleep, command_runner=runner)


def test_attach_to_console_runs_tscon_and_waits_for_the_console(fake_win32, fake_clock):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        fake_win32.set_sessions([make_session(
            3, state=WtsConnectState.ACTIVE, username="robot01", station="Console")])
        return _Result(0)

    fake_win32.set_sessions([make_session(3, state=WtsConnectState.ACTIVE,
                                          username="robot01")])
    session = _console_manager(fake_clock, runner).attach_to_console(3, timeout=5)

    assert calls[0][0].lower().endswith("tscon.exe")
    assert calls[0][1:] == ["3", "/dest:console"]
    assert session.is_console and session.is_active


def test_attach_to_console_reports_a_tscon_error(fake_win32, fake_clock):
    fake_win32.set_sessions([make_session(3, state=WtsConnectState.ACTIVE,
                                          username="robot01")])
    manager = _console_manager(fake_clock, lambda argv, **kw: _Result(1, "", "Access denied"))

    with pytest.raises(SessionLookupError) as info:
        manager.attach_to_console(3, timeout=5)
    assert "Access denied" in str(info.value.details)


def test_attach_to_console_times_out_if_not_on_the_console(fake_win32, fake_clock):
    fake_win32.set_sessions([make_session(3, state=WtsConnectState.ACTIVE,
                                          username="robot01")])
    manager = _console_manager(fake_clock, lambda argv, **kw: _Result(0))

    with pytest.raises(SessionLookupError):
        manager.attach_to_console(3, timeout=2, poll_interval=0.5)


def test_attach_to_console_refuses_session_zero(fake_win32, fake_clock):
    manager = _console_manager(fake_clock, lambda argv, **kw: _Result(0))
    with pytest.raises(SessionLookupError):
        manager.attach_to_console(0, timeout=1)
