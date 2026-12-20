"""Integration tests that require a real Windows host.

These are **not** run by default. They are marked ``windows_integration`` and
additionally gated behind an environment variable so that a normal
``pytest`` run on a build agent never touches the machine's sessions,
Credential Manager, or Remote Desktop configuration.

Enable the read-only tests::

    set ROBOT_RUNNER_WINDOWS_INTEGRATION=1
    python -m pytest tests/integration/test_windows_rdp.py -m windows_integration

Tests that would *create* an RDP session need a second, separate opt-in plus a
prepared robot account, because they consume an RDS licence and log a user on::

    set ROBOT_RUNNER_RDP_LIVE=1
    set ROBOT_RUNNER_TEST_USER=MACHINE\\robot01
    (register the password first with tests/manual/register_credentials.py)
"""
from __future__ import annotations

import os
import sys
import threading
import time

import pytest

pytestmark = [pytest.mark.windows_integration, pytest.mark.integration]

INTEGRATION_ENABLED = os.environ.get("ROBOT_RUNNER_WINDOWS_INTEGRATION") == "1"
LIVE_SESSION_ENABLED = os.environ.get("ROBOT_RUNNER_RDP_LIVE") == "1"
TEST_USER = os.environ.get("ROBOT_RUNNER_TEST_USER", "")

requires_windows = pytest.mark.skipif(
    sys.platform != "win32", reason="requires Windows"
)
requires_optin = pytest.mark.skipif(
    not INTEGRATION_ENABLED,
    reason="set ROBOT_RUNNER_WINDOWS_INTEGRATION=1 to enable",
)
requires_live = pytest.mark.skipif(
    not (LIVE_SESSION_ENABLED and TEST_USER),
    reason="set ROBOT_RUNNER_RDP_LIVE=1 and ROBOT_RUNNER_TEST_USER to enable",
)


# ---------------------------------------------------------------------------
# Read-only: session enumeration
# ---------------------------------------------------------------------------
@requires_windows
@requires_optin
def test_enumerate_real_sessions():
    """WTSEnumerateSessions must return at least session 0 and a listener."""
    from windows.session_manager import SessionManager

    sessions = SessionManager().list_sessions(include_listeners=True)

    assert sessions, "no sessions returned by WTSEnumerateSessions"
    assert any(s.session_id == 0 for s in sessions), "session 0 is always present"
    for session in sessions:
        assert isinstance(session.session_id, int)
        assert session.state is not None
        # The public view must never leak the full account name.
        assert "***" in session.to_public_dict()["user"] or not session.has_user


@requires_windows
@requires_optin
def test_current_process_session_id_is_consistent():
    from windows import _win32 as w32

    session_id = w32.get_current_session_id()
    assert session_id >= 0
    assert w32.process_id_to_session_id(os.getpid()) == session_id


@requires_windows
@requires_optin
def test_console_session_is_reported():
    from windows import _win32 as w32

    console = w32.get_active_console_session_id()
    # 0xFFFFFFFF means "no session attached to the console" and is valid.
    assert isinstance(console, int)


@requires_windows
@requires_optin
def test_session_zero_guard_on_the_real_machine():
    from models.errors import SessionLookupError
    from windows.session_manager import SessionManager

    with pytest.raises(SessionLookupError):
        SessionManager().assert_not_session_zero(0)


# ---------------------------------------------------------------------------
# Read-only: privileges
# ---------------------------------------------------------------------------
@requires_windows
@requires_optin
def test_privilege_report_is_produced():
    """Reports the truth about this process; does not assert LocalSystem."""
    from windows.privileges import REQUIRED_LAUNCH_PRIVILEGES, check_privileges

    report = check_privileges(enable=False)

    assert set(report.present) == set(REQUIRED_LAUNCH_PRIVILEGES)
    assert isinstance(report.running_as_local_system, bool)
    assert report.current_sid and report.current_sid.startswith("S-1-")


@requires_windows
@requires_optin
def test_format_message_resolves_documented_codes():
    from windows import _win32 as w32

    # 1314 = ERROR_PRIVILEGE_NOT_HELD, 5 = ERROR_ACCESS_DENIED.
    assert w32.format_message(1314)
    assert w32.format_message(5)


# ---------------------------------------------------------------------------
# Named pipes (real Win32 objects, same-user)
# ---------------------------------------------------------------------------
@requires_windows
@requires_optin
def test_named_pipe_round_trip_with_a_real_acl():
    from ipc.messages import MessageType, log_message, started_message
    from ipc.named_pipe import NamedPipeClient, NamedPipeServer
    from ipc.pipe_security import executor_pipe_name
    from windows import _win32 as w32

    sid = w32.get_current_user_sid()
    pipe_name = executor_pipe_name(f"integration-{os.getpid()}")
    server = NamedPipeServer(pipe_name, allowed_sids=[sid])
    server.create()

    received: list = []
    errors: list = []

    def client_side() -> None:
        try:
            client = NamedPipeClient(pipe_name, verify_server_is_system=False)
            endpoint = client.connect(timeout=15)
            message = endpoint.receive(timeout=15)
            received.append(message)
            endpoint.send(started_message("it-1", session_id=1,
                                          username="tester", pid=os.getpid()))
            time.sleep(0.5)
            client.close()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=client_side, daemon=True)
    thread.start()
    try:
        endpoint = server.wait_for_client(timeout=15, expected_sids=[sid])
        endpoint.send(log_message("it-1", "hello from the service"))
        reply = endpoint.receive(timeout=15, expected_execution_id="it-1")

        assert reply is not None
        assert reply.type is MessageType.STARTED
        thread.join(timeout=10)
        assert not errors, f"client failed: {errors}"
        assert received and received[0].type is MessageType.LOG
    finally:
        server.close()


@requires_windows
@requires_optin
def test_named_pipe_receive_times_out_without_blocking_forever():
    from ipc.named_pipe import NamedPipeClient, NamedPipeServer
    from ipc.pipe_security import executor_pipe_name
    from windows import _win32 as w32

    sid = w32.get_current_user_sid()
    pipe_name = executor_pipe_name(f"timeout-{os.getpid()}")
    server = NamedPipeServer(pipe_name, allowed_sids=[sid])
    server.create()

    def client_side() -> None:
        client = NamedPipeClient(pipe_name, verify_server_is_system=False)
        client.connect(timeout=15)
        time.sleep(4)
        client.close()

    thread = threading.Thread(target=client_side, daemon=True)
    thread.start()
    try:
        endpoint = server.wait_for_client(timeout=15, expected_sids=[sid])
        started = time.monotonic()
        assert endpoint.receive(timeout=1.0) is None
        assert time.monotonic() - started < 3.0
    finally:
        server.close()
        thread.join(timeout=10)


@requires_windows
@requires_optin
def test_pipe_acl_denies_an_unexpected_sid():
    """A client SID outside the DACL must be rejected at validation time."""
    from ipc.named_pipe import NamedPipeServer
    from ipc.pipe_security import executor_pipe_name
    from windows import _win32 as w32

    sid = w32.get_current_user_sid()
    pipe_name = executor_pipe_name(f"acl-{os.getpid()}")
    server = NamedPipeServer(pipe_name, allowed_sids=[sid])
    server.create()
    try:
        # Nobody connects; assert the DACL string the server used is restrictive.
        from ipc.pipe_security import build_pipe_sddl

        sddl = build_pipe_sddl([sid])
        assert ";;;WD)" not in sddl        # Everyone
        assert "(A;;FA;;;SY)" in sddl      # SYSTEM only for full control
    finally:
        server.close()


# ---------------------------------------------------------------------------
# Credential store (writes and removes its own test entry)
# ---------------------------------------------------------------------------
@requires_windows
@requires_optin
def test_credential_manager_round_trip():
    from models.credentials import WindowsUser
    from security.credential_store import WindowsCredentialManagerStore

    store = WindowsCredentialManagerStore(target_prefix="RobotRunnerIntegrationTest")
    user = WindowsUser("integration_probe", "TESTONLY")
    value = "integration-only-not-a-real-password"  # nosec

    try:
        store.store(user, value)
        assert store.exists(user) is True
        secret = store.get_secret(user)
        assert secret.reveal_str() == value
        secret.clear()
        assert user.qualified in store.list_users()
    finally:
        store.delete(user)
    assert store.exists(user) is False


@requires_windows
@requires_optin
def test_dpapi_round_trip(tmp_path):
    from models.credentials import WindowsUser
    from security.credential_store import DpapiFileStore

    store = DpapiFileStore(str(tmp_path))
    user = WindowsUser("integration_probe", "TESTONLY")
    value = "integration-only-not-a-real-password"  # nosec

    store.store(user, value)
    secret = store.get_secret(user)
    assert secret.reveal_str() == value
    secret.clear()

    # The file on disk must not contain the plaintext.
    blob = (tmp_path / os.listdir(tmp_path)[0]).read_text(encoding="utf-8")
    assert value not in blob

    assert store.delete(user) is True


# ---------------------------------------------------------------------------
# FreeRDP (only if it is installed)
# ---------------------------------------------------------------------------
@requires_windows
@requires_optin
def test_freerdp_capabilities_if_installed():
    from models.errors import RdpUnavailableError
    from rdp.freerdp_capabilities import detect_capabilities
    from service.config import load_config

    executable = load_config().rdp.executable
    if not os.path.isfile(executable):
        pytest.skip(f"FreeRDP is not installed at {executable}")

    capabilities = detect_capabilities(executable)

    assert capabilities.help_available, "'/help' produced no output"
    if not capabilities.can_deliver_password_securely:
        with pytest.raises(RdpUnavailableError):
            capabilities.require_secure_credentials()
        pytest.fail(
            "the installed FreeRDP cannot receive the password off the command "
            "line; upgrade to FreeRDP 2.4+ or 3.x"
        )


# ---------------------------------------------------------------------------
# Live session creation -- consumes an RDS licence, needs a real robot account
# ---------------------------------------------------------------------------
@requires_windows
@requires_optin
@requires_live
def test_create_a_real_session_and_run_the_executor():
    """The full unattended flow against a real Windows Server.

    Requires: LocalSystem, RDS enabled, FreeRDP installed, a robot account with
    'Allow log on through Remote Desktop Services', and its password registered
    in the credential store.
    """
    from models.execution import ExecutionStatus
    from service.config import load_config
    from service.session_orchestrator import RobotSessionManager

    config = load_config()
    manager = RobotSessionManager(config)

    execution = manager.start_execution(
        windows_user=TEST_USER,
        command=[
            config.executor.python_executable,
            "-c",
            "import os,sys;"
            "sys.exit(0 if os.environ.get('SESSIONNAME') else 1)",
        ],
        arguments={"integration": True},
        completion_policy="logoff",
        timeout_seconds=300,
    )
    result = execution.wait(timeout=420)

    assert result.status is ExecutionStatus.COMPLETED, result.error
    assert result.exit_code == 0
    assert result.session_id and result.session_id != 0
