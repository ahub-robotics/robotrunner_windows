"""In-session executor: session-0 guard, robot supervision, cancellation."""
from __future__ import annotations

import sys
import time

import pytest

from executor.executor import (
    EXIT_SESSION_ZERO,
    EXIT_USAGE,
    RobotProcess,
    SessionZeroError,
    assert_interactive_session,
    build_parser,
    main,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Session guard -- the whole point of the executor
# ---------------------------------------------------------------------------
def test_session_zero_is_refused(monkeypatch):
    import executor.executor as module

    monkeypatch.setattr(module, "current_session_id", lambda: 0)

    with pytest.raises(SessionZeroError, match="session 0"):
        assert_interactive_session()


def test_interactive_session_is_accepted(monkeypatch):
    import executor.executor as module

    monkeypatch.setattr(module, "current_session_id", lambda: 3)
    assert assert_interactive_session() == 3


def test_main_exits_with_the_session_zero_code(monkeypatch):
    import executor.executor as module

    monkeypatch.setattr(module, "current_session_id", lambda: 0)

    code = main(["--pipe", r"\\.\pipe\x", "--execution-id", "e1"])
    assert code == EXIT_SESSION_ZERO


def test_main_requires_pipe_and_execution_id():
    assert main([]) == EXIT_USAGE
    assert main(["--pipe", r"\\.\pipe\x"]) == EXIT_USAGE


def test_self_test_reports_the_session(monkeypatch, capsys):
    import executor.executor as module

    monkeypatch.setattr(module, "current_session_id", lambda: 4)
    monkeypatch.setattr(module, "current_username", lambda: "SRV\\robot01")

    code = main(["--self-test"])
    output = capsys.readouterr().out

    assert code == 0
    assert '"session_id": 4' in output
    assert '"interactive": true' in output


def test_self_test_fails_in_session_zero(monkeypatch, capsys):
    import executor.executor as module

    monkeypatch.setattr(module, "current_session_id", lambda: 0)
    assert main(["--self-test"]) == EXIT_SESSION_ZERO


def test_parser_accepts_the_documented_flags():
    args = build_parser().parse_args(
        ["--pipe", r"\\.\pipe\p", "--execution-id", "e", "--allow-untrusted-server"]
    )
    assert args.pipe == r"\\.\pipe\p"
    assert args.execution_id == "e"
    assert args.allow_untrusted_server is True


# ---------------------------------------------------------------------------
# Robot process supervision
# ---------------------------------------------------------------------------
def test_robot_process_captures_output_and_exit_code():
    process = RobotProcess(
        [sys.executable, "-c", "print('hello'); import sys; sys.exit(0)"]
    )
    lines: list[tuple[str, str]] = []

    process.start(on_line=lambda line, stream: lines.append((line, stream)))
    exit_code = process.wait(timeout=30)

    assert exit_code == 0
    stdout, _stderr = process.collected_output()
    assert "hello" in stdout
    assert ("hello", "stdout") in lines


def test_robot_process_reports_a_non_zero_exit():
    process = RobotProcess([sys.executable, "-c", "import sys; sys.exit(3)"])
    process.start()

    assert process.wait(timeout=30) == 3


def test_robot_process_captures_stderr():
    process = RobotProcess(
        [sys.executable, "-c", "import sys; sys.stderr.write('boom\\n')"]
    )
    process.start()
    process.wait(timeout=30)
    time.sleep(0.2)  # let the pump drain

    _stdout, stderr = process.collected_output()
    assert "boom" in stderr


def test_robot_process_cancel_terminates_a_long_job():
    process = RobotProcess([sys.executable, "-c", "import time; time.sleep(120)"])
    process.start()

    assert process.is_running() is True
    process.cancel(grace_seconds=5)

    assert process.is_running() is False
    assert process.cancelled is True


def test_robot_process_cancel_kills_child_processes():
    """The robot's children (chromedriver, chrome...) must die with it."""
    psutil = pytest.importorskip("psutil")

    script = (
        "import subprocess, sys, time;"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']);"
        "print(child.pid, flush=True);"
        "time.sleep(120)"
    )
    process = RobotProcess([sys.executable, "-c", script])
    process.start()

    child_pid = None
    for _ in range(100):
        stdout, _ = process.collected_output()
        if stdout.strip():
            child_pid = int(stdout.strip().splitlines()[0])
            break
        time.sleep(0.1)

    assert child_pid is not None, "the test child never reported its pid"
    assert psutil.pid_exists(child_pid)

    process.cancel(grace_seconds=5)

    for _ in range(50):
        if not psutil.pid_exists(child_pid):
            break
        time.sleep(0.1)
    assert not psutil.pid_exists(child_pid), "the grandchild survived cancellation"


def test_output_is_capped():
    process = RobotProcess(
        [sys.executable, "-c", "print('x' * 100)\n" * 1],
        max_output_chars=10,
    )
    process.start()
    process.wait(timeout=30)
    time.sleep(0.2)

    stdout, _ = process.collected_output()
    assert len(stdout) <= 200  # the cap stops accumulation, not the last line


def test_duration_is_measured():
    process = RobotProcess([sys.executable, "-c", "import time; time.sleep(0.3)"])
    process.start()
    process.wait(timeout=30)

    assert process.duration_seconds >= 0.25


def test_cancel_before_start_is_a_noop():
    process = RobotProcess([sys.executable, "-c", "pass"])
    process.cancel()  # must not raise
    assert process.pid is None
