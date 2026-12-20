"""Ruta RDP de run_robot_task: prepara el venv y nunca deja la ejecución colgada."""
import subprocess
from unittest.mock import MagicMock, patch

import pytest

tasks = pytest.importorskip("executors.tasks")


def _server():
    server = MagicMock()
    server.build_setup_commands.return_value = ["python -m venv v", "v\\pip install -r r.txt"]
    server.build_run_argv.return_value = ["v\\python.exe", "main.py", "{}"]
    return server


def _run(server, dispatch=None, setup_returncode=0):
    state = MagicMock()
    completed = subprocess.CompletedProcess("cmd", setup_returncode, stdout="", stderr="pip error")
    dispatch = dispatch or MagicMock(return_value={"status": "completed", "exit_code": 0})
    with patch.object(tasks, "Server", return_value=server), \
            patch.object(tasks, "get_config_data", return_value={}), \
            patch("shared.state.state.get_state_manager", return_value=state), \
            patch("executors.rdp_dispatch.rdp_dispatch_enabled", return_value=True), \
            patch("executors.rdp_dispatch.dispatch_to_rdp_session", dispatch), \
            patch("executors.rdp_dispatch.resolve_windows_user", return_value="PC\\robot"), \
            patch.object(tasks.subprocess, "run", return_value=completed) as run, \
            patch.object(tasks, "_task_log"):
        result = tasks.run_robot_task.run({"execution_id": "EX1", "execution": "EX1"})
    return result, run, dispatch


def test_setup_runs_before_dispatch_and_status_is_reported():
    server = _server()
    result, run, dispatch = _run(server)
    assert result["status"] == "completed"
    assert run.call_args.args[0] == "python -m venv v && v\\pip install -r r.txt"
    dispatch.assert_called_once()
    server.set_status.assert_called_with("ok")
    server.change_status.assert_called_with("free", notify_remote=True)


def test_setup_failure_marks_execution_failed_without_dispatch():
    server = _server()
    result, _, dispatch = _run(server, setup_returncode=1)
    assert result["status"] == "failed" and result["exit_code"] == 1
    dispatch.assert_not_called()
    server.set_status.assert_called_with("fail")
    assert any("syex" in call.args for call in server.send_log.call_args_list)


def test_dispatch_exception_is_reported_not_raised():
    server = _server()
    boom = MagicMock(side_effect=RuntimeError("pipe unreachable"))
    result, _, _ = _run(server, dispatch=boom)
    assert result["status"] == "failed"
    server.set_status.assert_called_with("fail")
    messages = " ".join(str(c.args[0]) for c in server.send_log.call_args_list)
    assert "pipe unreachable" in messages


def test_setup_uses_robot_runner_python(monkeypatch):
    runner = pytest.importorskip("executors.runner")
    monkeypatch.setattr(runner.platform, "system", lambda: "Windows")
    monkeypatch.setenv("ROBOT_RUNNER_PYTHON", r"C:\Program Files\Python312\python.exe")
    fake = MagicMock(robot_folder=r"C:\RobotRunner\Robots\R1")
    commands = runner.Runner.build_setup_commands(fake)
    assert commands[0] == r'"C:\Program Files\Python312\python.exe" -m venv C:\RobotRunner\Robots\R1\venv'
    monkeypatch.delenv("ROBOT_RUNNER_PYTHON")
    assert runner.Runner.build_setup_commands(fake)[0].startswith("python -m venv")
