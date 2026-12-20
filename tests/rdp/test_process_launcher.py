"""CreateProcessAsUser plumbing: desktop, environment, privileges, handles."""
from __future__ import annotations

import pytest

from models.errors import (
    ExecutorStartError,
    MissingWindowsPrivilegeError,
    NotRunningAsLocalSystemError,
    WindowsApiError,
)
from windows import win32_defs as defs
from windows.process_launcher import ProcessLauncher, quote_command

pytestmark = pytest.mark.unit


@pytest.fixture
def launcher() -> ProcessLauncher:
    # Privilege verification is exercised separately; disable it here so the
    # tests focus on the CreateProcessAsUser call itself.
    return ProcessLauncher(require_local_system=False, verify_privileges=False)


# ---------------------------------------------------------------------------
# Command line quoting
# ---------------------------------------------------------------------------
def test_quote_command_quotes_paths_with_spaces():
    line = quote_command([r"C:\Program Files\Py\python.exe", r"C:\a b\main.py"])
    assert line.startswith('"C:\\Program Files\\Py\\python.exe"')
    assert '"C:\\a b\\main.py"' in line


def test_quote_command_leaves_simple_arguments_alone():
    assert quote_command(["python.exe", "--pipe", "x"]) == "python.exe --pipe x"


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------
def test_refuses_session_zero(launcher):
    with pytest.raises(ExecutorStartError, match="session 0"):
        launcher.launch(0, ["python.exe"])


def test_refuses_an_empty_command(launcher):
    with pytest.raises(ExecutorStartError, match="must not be empty"):
        launcher.launch(2, [])


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------
def test_launch_targets_the_interactive_desktop(fake_win32, launcher):
    launched = launcher.launch(2, ["python.exe", "executor.py"])

    record = fake_win32.created_processes[0]
    assert record["desktop"] == r"WinSta0\Default"
    assert launched.pid == 4242
    assert launched.session_id == 2
    launched.close()


def test_launch_uses_a_unicode_environment_and_a_new_console(fake_win32, launcher):
    launched = launcher.launch(2, ["python.exe"])

    flags = fake_win32.created_processes[0]["creation_flags"]
    assert flags & defs.CREATE_UNICODE_ENVIRONMENT
    assert flags & defs.CREATE_NEW_CONSOLE
    launched.close()


def test_launch_builds_the_user_environment_block(fake_win32, launcher):
    fake_win32.environment = {"USERPROFILE": r"C:\Users\robot01", "APPDATA": "x"}

    launched = launcher.launch(2, ["python.exe"])

    environment = fake_win32.created_processes[0]["environment"]
    assert environment["USERPROFILE"] == r"C:\Users\robot01"
    assert environment["APPDATA"] == "x"
    # SESSIONNAME makes the session look like a normal RDP logon to the robot.
    assert environment["SESSIONNAME"] == "RDP-Tcp#2"
    launched.close()


def test_environment_overrides_are_applied(fake_win32, launcher):
    launched = launcher.launch(
        2, ["python.exe"], environment_overrides={"ROBOT_ENV": "prod"}
    )

    assert fake_win32.created_processes[0]["environment"]["ROBOT_ENV"] == "prod"
    launched.close()


def test_working_directory_defaults_to_the_user_profile(fake_win32, launcher):
    launched = launcher.launch(2, ["python.exe"])

    assert fake_win32.created_processes[0]["working_directory"] == r"C:\Users\robot01"
    launched.close()


def test_explicit_working_directory_wins(fake_win32, launcher):
    launched = launcher.launch(2, ["python.exe"], working_directory=r"C:\Robots\inv")

    assert fake_win32.created_processes[0]["working_directory"] == r"C:\Robots\inv"
    launched.close()


def test_profile_is_loaded_when_requested(fake_win32, launcher):
    launched = launcher.launch(2, ["python.exe"], load_profile=True,
                               username="robot01")

    assert any(h.kind == "profile" for h in fake_win32.opened_handles)
    launched.close()


# ---------------------------------------------------------------------------
# Handle hygiene
# ---------------------------------------------------------------------------
def test_all_handles_are_released_after_close(fake_win32, launcher):
    launched = launcher.launch(2, ["python.exe"], load_profile=True)
    launched.close()

    assert fake_win32.leaked_handles == [], (
        f"leaked: {fake_win32.leaked_handles}"
    )


def test_close_is_idempotent(fake_win32, launcher):
    launched = launcher.launch(2, ["python.exe"])
    launched.close()
    launched.close()  # must not raise

    assert launched.process_handle is None


def test_context_manager_closes_handles(fake_win32, launcher):
    with launcher.launch(2, ["python.exe"]):
        pass
    assert fake_win32.leaked_handles == []


def test_handles_are_released_when_create_process_fails(fake_win32, launcher,
                                                        monkeypatch):
    """The token must not leak when CreateProcessAsUser blows up."""
    import windows._win32 as w32

    def boom(*args, **kwargs):
        raise WindowsApiError("CreateProcessAsUser", win32_code=1314,
                              win32_message="A required privilege is not held")

    monkeypatch.setattr(w32, "create_process_as_user", boom)

    with pytest.raises(ExecutorStartError) as info:
        launcher.launch(2, ["python.exe"])

    assert info.value.win32_code == 1314
    assert "1314" in info.value.details["hint"]
    assert fake_win32.leaked_handles == []


def test_handles_are_released_when_the_token_query_fails(fake_win32, launcher):
    fake_win32.query_token_failures.add(2)

    with pytest.raises(ExecutorStartError, match="WTSQueryUserToken"):
        launcher.launch(2, ["python.exe"])

    assert fake_win32.leaked_handles == []


def test_profile_load_failure_is_not_fatal(fake_win32, launcher, monkeypatch):
    """An already-loaded profile makes LoadUserProfile fail; keep going."""
    import windows._win32 as w32

    def boom(token, username):
        raise WindowsApiError("LoadUserProfile", win32_code=5)

    monkeypatch.setattr(w32, "load_user_profile", boom)

    launched = launcher.launch(2, ["python.exe"], load_profile=True)
    assert launched.pid == 4242
    launched.close()
    assert fake_win32.leaked_handles == []


# ---------------------------------------------------------------------------
# Error hints
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("code", "fragment"),
    [
        (defs.ERROR_PRIVILEGE_NOT_HELD, "1314"),
        (defs.ERROR_ACCESS_DENIED, "error 5"),
        (defs.ERROR_NO_TOKEN, "1008"),
    ],
)
def test_creation_hints_cover_the_documented_error_codes(code, fragment):
    assert fragment in ProcessLauncher._creation_hint(code)


def test_start_error_redacts_the_command():
    error = ProcessLauncher._start_error(
        "boom", 2, ["python.exe", "--password", "s3cret"],
        WindowsApiError("CreateProcessAsUser", win32_code=5),
    )
    assert "s3cret" not in str(error)


# ---------------------------------------------------------------------------
# Privileges
# ---------------------------------------------------------------------------
def test_not_local_system_produces_an_actionable_error(monkeypatch):
    from windows import privileges

    monkeypatch.setattr(
        privileges, "check_privileges",
        lambda *a, **k: privileges.PrivilegeReport(
            running_as_local_system=False, current_sid="S-1-5-21-x-1001",
            present={n: True for n in privileges.REQUIRED_LAUNCH_PRIVILEGES},
            enabled={n: True for n in privileges.REQUIRED_LAUNCH_PRIVILEGES},
        ),
    )

    with pytest.raises(NotRunningAsLocalSystemError) as info:
        privileges.ensure_launch_privileges()

    assert info.value.details["expected_sid"] == "S-1-5-18"
    assert "LocalSystem" in info.value.details["hint"]


def test_missing_privileges_are_reported_with_win32_1314(monkeypatch):
    from windows import privileges

    monkeypatch.setattr(
        privileges, "check_privileges",
        lambda *a, **k: privileges.PrivilegeReport(
            running_as_local_system=True, current_sid="S-1-5-18",
            present={"SeTcbPrivilege": False,
                     "SeAssignPrimaryTokenPrivilege": True,
                     "SeIncreaseQuotaPrivilege": True},
            enabled={"SeTcbPrivilege": False,
                     "SeAssignPrimaryTokenPrivilege": True,
                     "SeIncreaseQuotaPrivilege": True},
        ),
    )

    with pytest.raises(MissingWindowsPrivilegeError) as info:
        privileges.ensure_launch_privileges()

    assert info.value.win32_code == defs.ERROR_PRIVILEGE_NOT_HELD
    assert info.value.details["missing"] == ["SeTcbPrivilege"]


def test_privilege_report_ok_when_everything_is_present():
    from windows.privileges import PrivilegeReport

    report = PrivilegeReport(
        running_as_local_system=True,
        present={"SeTcbPrivilege": True},
        enabled={"SeTcbPrivilege": True},
    )
    assert report.ok is True
    assert report.missing == []
