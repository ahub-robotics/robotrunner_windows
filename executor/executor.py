"""Robot Runner in-session executor.

This process runs **inside** the robot user's interactive RDP session, which is
what makes Selenium, PyAutoGUI and pywinauto work: they need a real
``WinSta0\\Default`` desktop, which session 0 does not have.

Lifecycle
---------
1. Refuse to run in session 0.
2. Connect to the service's named pipe (path given by ``--pipe``).
3. Send ``started`` with session id, user and pid.
4. Receive ``start`` with the command, arguments and paths.
5. Spawn the robot, relay its output as ``log`` messages, send ``heartbeat``.
6. On ``cancel``: terminate the robot **and its whole process tree**.
7. Send ``completed`` or ``failed`` and exit.

Run it standalone for diagnostics::

    python executor\\executor.py --self-test
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from typing import Any, Optional, Sequence

# Allow running as a plain script from anywhere in the repo.
if __package__ in (None, ""):  # pragma: no cover - script bootstrap
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from models.execution import SerializedException  # noqa: E402
from security.redaction import redact_text, redact_value  # noqa: E402

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_SESSION_ZERO = 3
EXIT_IPC_FAILED = 4
EXIT_INTERNAL = 5

#: How long to wait for the ``start`` message before giving up.
START_MESSAGE_TIMEOUT = 60.0


# ---------------------------------------------------------------------------
# Session identity
# ---------------------------------------------------------------------------
def current_session_id() -> int:
    """Return this process's RDS session id (raises outside Windows)."""
    from windows import _win32 as w32

    return w32.get_current_session_id()


def current_username() -> str:
    """Return ``DOMAIN\\user`` for the account running the executor."""
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    if domain and user:
        return f"{domain}\\{user}"
    try:  # pragma: no cover - Windows only
        import pywintypes  # type: ignore  # noqa: F401  (load before win32api)
        import win32api  # type: ignore

        return str(win32api.GetUserNameEx(2))  # NameSamCompatible
    except Exception:  # noqa: BLE001
        return user or "<unknown>"


class SessionZeroError(RuntimeError):
    """Raised when the executor finds itself in the non-interactive session 0."""


def assert_interactive_session() -> int:
    """Verify we are in an interactive session and return its id."""
    session_id = current_session_id()
    if session_id == 0:
        raise SessionZeroError(
            "the executor is running in session 0, which has no interactive "
            "desktop since Windows Vista; UI automation cannot work here. "
            "The service must launch the executor into an RDP session with "
            "CreateProcessAsUser and lpDesktop='WinSta0\\\\Default'."
        )
    return session_id


# ---------------------------------------------------------------------------
# Robot process supervision
# ---------------------------------------------------------------------------
class RobotProcess:
    """Wraps the robot subprocess and its descendants."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        working_directory: Optional[str] = None,
        environment: Optional[dict] = None,
        max_output_chars: int = 1_000_000,
    ) -> None:
        self.command = [str(part) for part in command]
        self.working_directory = working_directory
        self.environment = environment
        self.max_output_chars = int(max_output_chars)
        self.process: Optional[subprocess.Popen] = None
        self.started_at = 0.0
        self._stdout: list[str] = []
        self._stderr: list[str] = []
        self._stdout_chars = 0
        self._stderr_chars = 0
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._cancelled = False

    # -- lifecycle ---------------------------------------------------------
    def start(self, on_line: Optional[Any] = None) -> int:
        """Start the robot and begin relaying its output. Returns the pid."""
        self.started_at = time.time()
        self.process = subprocess.Popen(  # noqa: S603 - argv list, no shell
            self.command,
            cwd=self.working_directory or None,
            env=self.environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=1,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        for stream_name in ("stdout", "stderr"):
            stream = getattr(self.process, stream_name)
            thread = threading.Thread(
                target=self._pump,
                args=(stream, stream_name, on_line),
                name=f"robot-{stream_name}",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)
        return self.process.pid

    def _pump(self, stream: Any, name: str, on_line: Optional[Any]) -> None:
        try:
            for raw in iter(stream.readline, ""):
                if not raw:
                    break
                line = raw.rstrip("\r\n")
                self._append(name, line)
                if on_line is not None:
                    try:
                        on_line(line, name)
                    except Exception:  # noqa: BLE001 - never kill the pump
                        pass
        except Exception:  # noqa: BLE001 - stream closed with the process
            pass
        finally:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass

    def _append(self, name: str, line: str) -> None:
        with self._lock:
            if name == "stdout":
                if self._stdout_chars < self.max_output_chars:
                    self._stdout.append(line)
                    self._stdout_chars += len(line) + 1
            else:
                if self._stderr_chars < self.max_output_chars:
                    self._stderr.append(line)
                    self._stderr_chars += len(line) + 1

    # -- status ------------------------------------------------------------
    @property
    def pid(self) -> Optional[int]:
        return self.process.pid if self.process is not None else None

    def poll(self) -> Optional[int]:
        return self.process.poll() if self.process is not None else None

    def is_running(self) -> bool:
        return self.poll() is None and self.process is not None

    @property
    def duration_seconds(self) -> float:
        return max(0.0, time.time() - self.started_at) if self.started_at else 0.0

    def collected_output(self) -> "tuple[str, str]":
        with self._lock:
            return "\n".join(self._stdout), "\n".join(self._stderr)

    def wait(self, timeout: Optional[float] = None) -> Optional[int]:
        if self.process is None:
            return None
        try:
            return self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    # -- cancellation ------------------------------------------------------
    def cancel(self, *, grace_seconds: float = 20.0) -> None:
        """Terminate the robot and every process it spawned.

        Browsers and drivers (chromedriver, chrome, geckodriver ...) detach
        themselves, so we walk the tree explicitly instead of trusting the
        parent to clean up.
        """
        if self.process is None:
            return
        self._cancelled = True
        children = self._descendants()

        for child in children:
            _safe(child.terminate)
        _safe(self.process.terminate)

        if self.wait(timeout=grace_seconds) is None:
            for child in self._descendants():
                _safe(child.kill)
            _safe(self.process.kill)
            self.wait(timeout=5)

        # Reap anything that survived the parent's death.
        for child in children:
            try:
                if child.is_running():
                    child.kill()
            except Exception:  # noqa: BLE001
                pass

        for thread in self._threads:
            thread.join(timeout=2.0)

    def _descendants(self) -> list:
        if self.process is None:
            return []
        try:
            import psutil  # type: ignore
        except ImportError:
            return []
        try:
            return psutil.Process(self.process.pid).children(recursive=True)
        except Exception:  # noqa: BLE001 - already gone
            return []

    @property
    def cancelled(self) -> bool:
        return self._cancelled


def _safe(callable_object: Any) -> None:
    try:
        callable_object()
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------
class Executor:
    """Drives one execution and speaks the named-pipe protocol."""

    def __init__(self, pipe_name: str, execution_id: str, *,
                 verify_server: bool = True) -> None:
        self.pipe_name = pipe_name
        self.execution_id = execution_id
        self.verify_server = verify_server
        self.session_id = -1
        self.username = ""
        self._endpoint: Any = None
        self._client: Any = None
        self._robot: Optional[RobotProcess] = None
        self._cancel_requested = threading.Event()
        self._send_lock = threading.Lock()
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._heartbeat_sequence = 0

    # -- plumbing ----------------------------------------------------------
    def _send(self, message: Any) -> None:
        if self._endpoint is None:
            return
        with self._send_lock:
            try:
                self._endpoint.send(message, timeout=15.0)
            except Exception as exc:  # noqa: BLE001 - IPC must not kill the robot
                self._log_local(f"failed to send {message.type.value}: {exc}")

    @staticmethod
    def _log_local(text: str) -> None:
        """Local diagnostics; the pipe is the primary channel."""
        sys.stderr.write(f"[executor] {redact_text(str(text))}\n")
        sys.stderr.flush()

    def connect(self, *, timeout: float = 30.0) -> None:
        from ipc.named_pipe import NamedPipeClient

        self._client = NamedPipeClient(
            self.pipe_name, verify_server_is_system=self.verify_server
        )
        self._endpoint = self._client.connect(timeout=timeout)

    def close(self) -> None:
        self._heartbeat_stop.set()
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=3.0)
        if self._client is not None:
            self._client.close()
            self._client = None
        self._endpoint = None

    # -- heartbeats --------------------------------------------------------
    def _start_heartbeat(self, interval: float) -> None:
        from ipc.messages import heartbeat_message

        def beat() -> None:
            while not self._heartbeat_stop.wait(interval):
                self._heartbeat_sequence += 1
                self._send(
                    heartbeat_message(
                        self.execution_id,
                        sequence=self._heartbeat_sequence,
                        robot_pid=self._robot.pid if self._robot else None,
                    )
                )

        self._heartbeat_thread = threading.Thread(
            target=beat, name="executor-heartbeat", daemon=True
        )
        self._heartbeat_thread.start()

    # -- inbound messages --------------------------------------------------
    def _watch_for_cancel(self, grace_seconds: float) -> None:
        from ipc.messages import MessageType, SERVICE_MESSAGES

        def watch() -> None:
            while not self._heartbeat_stop.is_set():
                try:
                    message = self._endpoint.receive(
                        timeout=1.0,
                        expected_execution_id=self.execution_id,
                        allowed_types=SERVICE_MESSAGES,
                    )
                except Exception:  # noqa: BLE001 - pipe closed
                    return
                if message is None:
                    continue
                if message.type is MessageType.CANCEL:
                    reason = str(message.payload.get("reason", ""))
                    self._log_local(f"cancel requested: {reason}")
                    self._cancel_requested.set()
                    if self._robot is not None:
                        self._robot.cancel(
                            grace_seconds=float(
                                message.payload.get("grace_seconds", grace_seconds)
                            )
                        )
                    return

        threading.Thread(target=watch, name="executor-control", daemon=True).start()

    # -- main flow ---------------------------------------------------------
    def run(self) -> int:
        from ipc.messages import (
            MessageType,
            SERVICE_MESSAGES,
            completed_message,
            failed_message,
            log_message,
            started_message,
        )

        try:
            self.session_id = assert_interactive_session()
        except SessionZeroError as exc:
            self._log_local(str(exc))
            return EXIT_SESSION_ZERO

        self.username = current_username()
        self._log_local(
            f"starting in session {self.session_id} as {self.username} "
            f"(pid {os.getpid()})"
        )

        try:
            self.connect()
        except Exception as exc:  # noqa: BLE001
            self._log_local(f"could not connect to the service pipe: {exc}")
            return EXIT_IPC_FAILED

        try:
            self._send(
                started_message(
                    self.execution_id,
                    session_id=self.session_id,
                    username=self.username,
                    pid=os.getpid(),
                )
            )

            start = self._endpoint.receive(
                timeout=START_MESSAGE_TIMEOUT,
                expected_execution_id=self.execution_id,
                allowed_types=SERVICE_MESSAGES,
            )
            if start is None or start.type is not MessageType.START:
                self._send(
                    failed_message(
                        self.execution_id,
                        error="no 'start' message was received from the service",
                    )
                )
                return EXIT_IPC_FAILED

            payload = start.payload
            command = [str(part) for part in payload.get("command", [])]
            if not command:
                self._send(
                    failed_message(self.execution_id,
                                   error="the start message contained no command")
                )
                return EXIT_USAGE

            arguments = dict(payload.get("arguments") or {})
            working_directory = payload.get("working_directory") or None
            heartbeat_seconds = float(payload.get("heartbeat_seconds", 5.0))
            timeout_seconds = payload.get("timeout_seconds")
            max_output_chars = int(payload.get("max_output_chars", 1_000_000))

            self._log_local(
                f"job received: {json.dumps(redact_value(arguments), default=str)[:500]}"
            )

            environment = dict(os.environ)
            environment["ROBOT_RUNNER_EXECUTION_ID"] = self.execution_id
            environment["ROBOT_RUNNER_SESSION_ID"] = str(self.session_id)
            if arguments:
                # Arguments travel in an env var as JSON. They are validated as
                # secret-free by the service before being sent.
                environment["ROBOT_RUNNER_ARGUMENTS"] = json.dumps(
                    arguments, default=str
                )

            self._robot = RobotProcess(
                command,
                working_directory=working_directory,
                environment=environment,
                max_output_chars=max_output_chars,
            )

            def relay(line: str, stream: str) -> None:
                self._send(log_message(self.execution_id, line, stream=stream))

            robot_pid = self._robot.start(on_line=relay)
            self._log_local(f"robot started with pid {robot_pid}")

            self._start_heartbeat(heartbeat_seconds)
            self._watch_for_cancel(grace_seconds=20.0)

            deadline = (
                time.time() + float(timeout_seconds) if timeout_seconds else None
            )
            while True:
                exit_code = self._robot.wait(timeout=0.5)
                if exit_code is not None:
                    break
                if deadline is not None and time.time() > deadline:
                    self._log_local("job timeout reached; cancelling the robot")
                    self._robot.cancel()
                    stdout, stderr = self._robot.collected_output()
                    self._send(
                        failed_message(
                            self.execution_id,
                            error="the robot exceeded its timeout and was cancelled",
                            exit_code=self._robot.poll(),
                            duration_seconds=self._robot.duration_seconds,
                            stdout=stdout,
                            stderr=stderr,
                        )
                    )
                    return EXIT_OK

            self._heartbeat_stop.set()
            stdout, stderr = self._robot.collected_output()
            duration = self._robot.duration_seconds

            if self._cancel_requested.is_set():
                self._send(
                    failed_message(
                        self.execution_id,
                        error="the execution was cancelled",
                        exit_code=exit_code,
                        duration_seconds=duration,
                        stdout=stdout,
                        stderr=stderr,
                    )
                )
                return EXIT_OK

            if exit_code == 0:
                self._send(
                    completed_message(
                        self.execution_id,
                        exit_code=exit_code,
                        duration_seconds=duration,
                        stdout=stdout,
                        stderr=stderr,
                    )
                )
            else:
                self._send(
                    failed_message(
                        self.execution_id,
                        error=f"the robot exited with code {exit_code}",
                        exit_code=exit_code,
                        duration_seconds=duration,
                        stdout=stdout,
                        stderr=stderr,
                    )
                )
            return EXIT_OK

        except Exception as exc:  # noqa: BLE001 - report, never crash silently
            self._log_local(f"internal error: {exc}")
            try:
                from ipc.messages import failed_message as _failed

                self._send(
                    _failed(
                        self.execution_id,
                        error="the executor failed with an internal error",
                        exception=SerializedException.from_exception(exc).to_dict(),
                        duration_seconds=(
                            self._robot.duration_seconds if self._robot else 0.0
                        ),
                    )
                )
            except Exception:  # noqa: BLE001
                pass
            return EXIT_INTERNAL
        finally:
            self._heartbeat_stop.set()
            if self._robot is not None and self._robot.is_running():
                self._robot.cancel(grace_seconds=5.0)
            # Give the pipe a moment to flush the terminal message.
            time.sleep(0.2)
            self.close()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="executor.py",
        description="Robot Runner in-session executor (runs inside an RDP session)",
    )
    parser.add_argument("--pipe", help=r"Full pipe path, e.g. \\.\pipe\RobotRunner-exec-1")
    parser.add_argument("--execution-id", help="Execution identifier")
    parser.add_argument(
        "--allow-untrusted-server",
        action="store_true",
        help="Skip the check that the pipe is owned by LocalSystem (testing only)",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Print session diagnostics and exit without contacting the service",
    )
    return parser


def self_test() -> int:
    """Print what the executor can see about its own session."""
    report: dict[str, Any] = {
        "pid": os.getpid(),
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "username": current_username(),
        "cwd": os.getcwd(),
    }
    try:
        report["session_id"] = current_session_id()
        report["interactive"] = report["session_id"] != 0
    except Exception as exc:  # noqa: BLE001
        report["session_id"] = None
        report["error"] = str(exc)
    for variable in ("SESSIONNAME", "USERPROFILE", "APPDATA", "TEMP"):
        report[variable] = os.environ.get(variable, "")
    print(json.dumps(report, indent=2, default=str))
    return EXIT_OK if report.get("interactive") else EXIT_SESSION_ZERO


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    if args.self_test:
        return self_test()

    if not args.pipe or not args.execution_id:
        sys.stderr.write("--pipe and --execution-id are required\n")
        return EXIT_USAGE

    executor = Executor(
        args.pipe,
        args.execution_id,
        verify_server=not args.allow_untrusted_server,
    )
    return executor.run()


if __name__ == "__main__":  # pragma: no cover - process entry point
    sys.exit(main())
