"""Bounded subprocess jobs and identity-checked OS process inspection."""
from __future__ import annotations

import importlib.util
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from pydantic import Field

from ..catalog import register
from ..common import ToolError, page
from ..schemas import SystemArgs


class CommandArgs(SystemArgs):
    argv: list[str] = Field(min_length=1, description="Executable and arguments; never interpreted by a shell")
    cwd: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    secret_env: dict[str, str] = Field(default_factory=dict, description="Environment name to credential reference")
    timeout: float = Field(default=60, gt=0)
    stdin: str | None = None


class ScriptArgs(SystemArgs):
    path: str
    interpreter: list[str] = Field(default_factory=lambda: [sys.executable], min_length=1)
    arguments: list[str] = Field(default_factory=list)
    cwd: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    secret_env: dict[str, str] = Field(default_factory=dict)
    timeout: float = Field(default=60, gt=0)


class JobArgs(SystemArgs):
    job_id: str


class JobReadArgs(JobArgs):
    stream: str = Field(default="stdout", pattern="^(stdout|stderr)$")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=65536, ge=1)


class JobInputArgs(JobArgs):
    text: str = ""
    close: bool = False


class JobWaitArgs(JobArgs):
    timeout: float = Field(default=30, gt=0)


class PageArgs(SystemArgs):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=10000)


class ProcessArgs(SystemArgs):
    pid: int = Field(gt=0)
    expected_create_time: float | None = None


class ProcessFindArgs(PageArgs):
    query: str = Field(min_length=1, description="Case-insensitive substring of process name or command line")


class ProcessWaitArgs(ProcessArgs):
    timeout: float = Field(default=30, gt=0)


class ProcessTerminateArgs(ProcessArgs):
    expected_create_time: float
    recursive: bool = False
    force: bool = False
    timeout: float = Field(default=5, gt=0)


class ProcessTreeTerminateArgs(ProcessArgs):
    expected_create_time: float
    force: bool = False
    timeout: float = Field(default=5, gt=0)


@dataclass
class _Job:
    process: subprocess.Popen
    job_id: str
    started_at: float
    timeout: float
    maximum: int
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)
    totals: dict = field(default_factory=lambda: {"stdout": 0, "stderr": 0})
    lock: threading.RLock = field(default_factory=threading.RLock)
    done: threading.Event = field(default_factory=threading.Event)
    readers: list = field(default_factory=list)
    timed_out: bool = False
    cancelled: bool = False
    ended_at: float | None = None


def _limit_timeout(executor, timeout):
    if timeout > executor.limits.max_timeout:
        raise ToolError("LIMIT_EXCEEDED", f"timeout exceeds max_timeout={executor.limits.max_timeout}")


def _kill(job, *, cancelled=False, timed_out=False):
    with job.lock:
        if job.process.poll() is not None and job.done.is_set():
            return
        job.cancelled = cancelled
        job.timed_out = timed_out
        try:
            if os.name == "posix":
                os.killpg(job.process.pid, signal.SIGKILL)
            else:
                job.process.kill()
        except ProcessLookupError:
            pass


def _drain(job, stream):
    pipe = getattr(job.process, stream)
    try:
        while True:
            chunk = os.read(pipe.fileno(), 65536)
            if not chunk:
                break
            with job.lock:
                target = getattr(job, stream)
                job.totals[stream] += len(chunk)
                target.extend(chunk[:max(0, job.maximum - len(target))])
    except (OSError, ValueError):
        pass
    finally:
        pipe.close()


def _monitor(job):
    try:
        job.process.wait(timeout=job.timeout)
    except subprocess.TimeoutExpired:
        _kill(job, timed_out=True)
        job.process.wait()
    finally:
        # A child may retain inherited pipe handles after its parent exits.
        # Readers are daemon threads and joins are bounded.
        for thread in job.readers:
            thread.join(timeout=0.5)
        if any(thread.is_alive() for thread in job.readers) and os.name == "posix":
            # Descendants in the owned process group must not outlive a
            # completed command while holding its capture pipes open.
            try:
                os.killpg(job.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            for thread in job.readers:
                thread.join(timeout=0.5)
        job.ended_at = time.time()
        job.done.set()


def _jobs(executor):
    with executor.lock:
        return executor.state.setdefault("process_jobs", {})


def _job(executor, job_id):
    with executor.lock:
        result = _jobs(executor).get(job_id)
    if result is None:
        raise ToolError("JOB_NOT_FOUND", f"Unknown job: {job_id}")
    return result


def _summary(job, include_output=False):
    with job.lock:
        code = job.process.poll()
        status = ("timeout" if job.timed_out else "cancelled" if job.cancelled else
                  "running" if code is None else "completed" if code == 0 else "failed")
        result = {"job_id": job.job_id, "pid": job.process.pid, "status": status,
                  "exit_code": code, "started_at": job.started_at, "ended_at": job.ended_at,
                  "stdout_bytes": job.totals["stdout"], "stderr_bytes": job.totals["stderr"],
                  "stdout_truncated": job.totals["stdout"] > len(job.stdout),
                  "stderr_truncated": job.totals["stderr"] > len(job.stderr)}
        if include_output:
            result.update(stdout=bytes(job.stdout).decode("utf-8", "replace"),
                          stderr=bytes(job.stderr).decode("utf-8", "replace"))
        return result


def _result(job):
    result = _summary(job, include_output=True)
    if job.timed_out:
        raise ToolError("COMMAND_TIMEOUT", "Command exceeded its deadline; effects may already have occurred",
                        details=result)
    if job.cancelled:
        raise ToolError("COMMAND_CANCELLED", "Command was cancelled; effects may already have occurred", details=result)
    if result["exit_code"] != 0:
        raise ToolError("COMMAND_FAILED", f"Command exited with code {result['exit_code']}", details=result)
    return result


def _start(executor, argv, cwd=None, env=None, secret_env=None, timeout=60, stdin=None):
    _limit_timeout(executor, timeout)
    if any("\x00" in item for item in argv):
        raise ToolError("INVALID_ARGUMENT", "Command arguments must not contain NUL")
    environment = dict(executor.environment)
    environment.update(env or {})
    for key, reference in (secret_env or {}).items():
        environment[key] = executor.credential(reference)
    directory = executor.resolve_path(cwd) if cwd else executor.working_dir
    executable = argv[0]
    if os.path.sep in executable or (os.path.altsep and os.path.altsep in executable):
        executable = str(Path(directory, executable).resolve())
    else:
        search_path = environment.get("PATH", os.defpath)
        search_path = os.pathsep.join(str(Path(directory, part or ".").resolve())
                                     for part in search_path.split(os.pathsep))
        executable = shutil.which(executable, path=search_path)
        if executable is None:
            raise ToolError("EXECUTABLE_NOT_FOUND", f"Executable is unavailable: {argv[0]}")
    if stdin is not None and len(stdin.encode()) > executor.limits.max_write_bytes:
        raise ToolError("LIMIT_EXCEEDED", "stdin exceeds max_write_bytes")
    with executor.lock:
        jobs = _jobs(executor)
        if len(jobs) >= 64:
            finished = next((key for key, value in jobs.items() if value.done.is_set()), None)
            if finished is None:
                raise ToolError("LIMIT_EXCEEDED", "Maximum of 64 active jobs reached")
            old = jobs.pop(finished)
            if old.process.stdin and not old.process.stdin.closed:
                old.process.stdin.close()
        process = subprocess.Popen([executable, *argv[1:]], cwd=str(directory), env=environment,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   shell=False, start_new_session=(os.name == "posix"))
        job = _Job(process, "job_" + uuid4().hex[:16], time.time(), timeout, executor.limits.max_output_bytes)
        jobs[job.job_id] = job
    for stream in ("stdout", "stderr"):
        reader = threading.Thread(target=_drain, args=(job, stream), daemon=True)
        job.readers.append(reader)
        reader.start()
    threading.Thread(target=_monitor, args=(job,), daemon=True).start()
    with executor.lock:
        if not executor.state.get("process_cleanup_registered"):
            def cleanup():
                active = list(_jobs(executor).values())
                for owned in active:
                    _kill(owned, cancelled=True)
                for owned in active:
                    owned.done.wait(timeout=2)
                    if owned.process.stdin and not owned.process.stdin.closed:
                        owned.process.stdin.close()
            executor.register_cleanup(cleanup)
            executor.state["process_cleanup_registered"] = True
    if stdin is not None:
        # Writing a large stdin must not block the calling tool before its wait.
        def feed():
            try:
                process.stdin.write(stdin.encode())
                process.stdin.close()
            except (OSError, ValueError):
                pass
        threading.Thread(target=feed, daemon=True).start()
    return job


@register("Commands", "system_start_job", CommandArgs, mutates=True)
def start_job(executor, argv, cwd=None, env=None, secret_env=None, timeout=60, stdin=None):
    """Start a bounded background command without shell interpretation; deadline also applies while idle."""
    return _summary(_start(executor, argv, cwd, env, secret_env, timeout, stdin))


@register("Commands", "system_run_command", CommandArgs, mutates=True)
def run_command(executor, argv, cwd=None, env=None, secret_env=None, timeout=60, stdin=None):
    """Run argv without a shell, wait for completion, and return bounded stdout/stderr; nonzero exit is an error."""
    job = _start(executor, argv, cwd, env, secret_env, timeout, "" if stdin is None else stdin)
    job.done.wait(timeout=timeout + 3)
    if not job.done.is_set():
        _kill(job, timed_out=True)
        raise ToolError("COMMAND_TIMEOUT", "Command did not finish; effects may already have occurred", details=_summary(job))
    return _result(job)


@register("Commands", "system_run_script", ScriptArgs, mutates=True)
def run_script(executor, path, interpreter=None, arguments=None, cwd=None, env=None, secret_env=None, timeout=60):
    """Execute an existing script with an explicit interpreter argv; default interpreter is this Python runtime."""
    target = executor.resolve_path(path)
    if not target.is_file():
        raise ToolError("NOT_FOUND", f"Script does not exist: {target}")
    return run_command(executor, [*(interpreter or [sys.executable]), str(target), *(arguments or [])],
                       cwd, env, secret_env, timeout)


@register("Jobs", "system_job_status", JobArgs)
def job_status(executor, job_id):
    """Observe background job status, exit code and captured-byte counts; jobs are session-local."""
    return _summary(_job(executor, job_id))


@register("Jobs", "system_read_job_output", JobReadArgs)
def read_job_output(executor, job_id, stream="stdout", offset=0, limit=65536):
    """Read a byte-offset page from bounded retained stdout or stderr; report truncation explicitly."""
    job = _job(executor, job_id)
    with job.lock:
        value = bytes(getattr(job, stream))
        end = min(len(value), offset + min(limit, executor.limits.max_output_bytes))
        return {"job_id": job_id, "stream": stream, "text": value[offset:end].decode("utf-8", "replace"),
                "offset": offset, "next_offset": end, "retained_bytes": len(value),
                "total_bytes": job.totals[stream], "truncated": job.totals[stream] > len(value),
                "complete": job.done.is_set()}


@register("Jobs", "system_write_job_input", JobInputArgs, mutates=True)
def write_job_input(executor, job_id, text="", close=False):
    """Write up to 4096 bytes to a live job stdin and optionally send EOF; larger input belongs in start_job.stdin."""
    job = _job(executor, job_id)
    data = text.encode()
    if len(data) > min(4096, executor.limits.max_write_bytes):
        raise ToolError("LIMIT_EXCEEDED", "Interactive stdin chunks are limited to 4096 bytes")
    if job.process.poll() is not None or job.process.stdin.closed:
        raise ToolError("STDIN_CLOSED", "Job stdin is closed")
    # Deadline monitor kills a blocked child; no executor lock is held here.
    try:
        job.process.stdin.write(data)
        job.process.stdin.flush()
        if close:
            job.process.stdin.close()
    except (BrokenPipeError, ValueError) as exc:
        raise ToolError("STDIN_CLOSED", "Job closed its stdin") from exc
    return {"job_id": job_id, "bytes": len(data), "closed": close}


@register("Jobs", "system_wait_job", JobWaitArgs)
def wait_job(executor, job_id, timeout=30):
    """Wait up to timeout for a job; a wait timeout leaves it running until its own deadline or cancellation."""
    _limit_timeout(executor, timeout)
    job = _job(executor, job_id)
    if not job.done.wait(timeout):
        return {**_summary(job), "wait_timed_out": True}
    return _result(job)


@register("Jobs", "system_cancel_job", JobArgs, mutates=True)
def cancel_job(executor, job_id):
    """Cancel a job; on POSIX terminate its process group. Cancellation does not undo completed effects."""
    job = _job(executor, job_id)
    _kill(job, cancelled=True)
    job.done.wait(timeout=3)
    return _summary(job)


@register("Jobs", "system_list_jobs", PageArgs)
def list_jobs(executor, offset=0, limit=100):
    """List retained jobs for this executor; at most 64 jobs are retained, evicting oldest completed jobs."""
    with executor.lock:
        values = [_summary(job) for job in _jobs(executor).values()]
    return page(values, offset, min(limit, executor.limits.max_entries))


def _psutil_available(executor):
    return None if importlib.util.find_spec("psutil") else "Optional dependency psutil is not installed"


def _psutil():
    import psutil
    return psutil


def _process(pid, expected_create_time=None):
    psutil = _psutil()
    try:
        process = psutil.Process(pid)
        if expected_create_time is not None and abs(process.create_time() - expected_create_time) > 0.001:
            raise ToolError("PROCESS_CHANGED", "PID belongs to a different process instance")
        return process
    except psutil.NoSuchProcess as exc:
        raise ToolError("PROCESS_NOT_FOUND", f"Process {pid} does not exist") from exc


def _process_info(process):
    return process.as_dict(attrs=["pid", "ppid", "name", "exe", "cmdline", "username", "status", "create_time", "cwd"], ad_value=None)


@register("Processes", "system_list_processes", PageArgs, available=_psutil_available)
def list_processes(executor, offset=0, limit=100):
    """List OS processes with identity timestamps, paginated; requires psutil and respects OS visibility."""
    psutil = _psutil()
    values = []
    for process in psutil.process_iter():
        try:
            values.append(_process_info(process))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if len(values) >= executor.limits.max_entries:
            break
    return {**page(values, offset, min(limit, executor.limits.max_entries)),
            "truncated": len(values) >= executor.limits.max_entries}


@register("Processes", "system_find_process", ProcessFindArgs, available=_psutil_available)
@register("Processes", "system_find_processes", ProcessFindArgs, available=_psutil_available)
def find_processes(executor, query, offset=0, limit=100):
    """Find processes by a case-insensitive literal name or command substring; requires psutil."""
    psutil = _psutil()
    values = []
    for process in psutil.process_iter():
        try:
            info = _process_info(process)
            if query.casefold() in (str(info.get("name") or "") + " " + " ".join(info.get("cmdline") or [])).casefold():
                values.append(info)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if len(values) >= executor.limits.max_entries:
            break
    return {**page(values, offset, min(limit, executor.limits.max_entries)),
            "truncated": len(values) >= executor.limits.max_entries}


@register("Processes", "system_process_info", ProcessArgs, available=_psutil_available)
def process_info(executor, pid, expected_create_time=None):
    """Inspect a process and optionally verify its creation timestamp to detect PID reuse."""
    return _process_info(_process(pid, expected_create_time))


@register("Processes", "system_process_tree", ProcessArgs, available=_psutil_available)
def process_tree(executor, pid, expected_create_time=None):
    """Inspect a root process and its current descendants, with per-process identity timestamps."""
    process = _process(pid, expected_create_time)
    children = process.children(recursive=True)
    values = []
    for child in children[:executor.limits.max_entries]:
        try:
            values.append(_process_info(child))
        except (_psutil().NoSuchProcess, _psutil().AccessDenied):
            continue
    return {"root": _process_info(process), "children": values,
            "truncated": len(children) > executor.limits.max_entries}


@register("Processes", "system_wait_process", ProcessWaitArgs, available=_psutil_available)
def wait_process(executor, pid, expected_create_time=None, timeout=30):
    """Wait for an identified OS process to exit without terminating it."""
    _limit_timeout(executor, timeout)
    process = _process(pid, expected_create_time)
    try:
        return {"pid": pid, "exited": True, "exit_code": process.wait(timeout)}
    except _psutil().TimeoutExpired:
        return {"pid": pid, "exited": False, "wait_timed_out": True}


@register("Processes", "system_terminate_process", ProcessTerminateArgs, mutates=True, available=_psutil_available)
def terminate_process(executor, pid, expected_create_time, recursive=False, force=False, timeout=5):
    """Terminate a process identified by PID and creation time; force uses kill. Does not undo effects."""
    _limit_timeout(executor, timeout)
    if pid in {1, os.getpid(), os.getppid()}:
        raise ToolError("PROTECTED_PROCESS", "Cannot terminate the agent, its parent, or PID 1")
    psutil = _psutil()
    process = _process(pid, expected_create_time)
    targets = process.children(recursive=True) + [process] if recursive else [process]
    sent = []
    for target in targets:
        try:
            target.kill() if force else target.terminate()
            sent.append(target)
        except psutil.NoSuchProcess:
            continue
    gone, alive = psutil.wait_procs(sent, timeout=timeout)
    result = {"terminated": [p.pid for p in gone], "still_running": [p.pid for p in alive], "forced": force}
    if alive:
        raise ToolError("PROCESS_STILL_RUNNING", "Some processes did not exit before the deadline", details=result)
    return result


@register("Processes", "system_terminate_process_tree", ProcessTreeTerminateArgs, mutates=True, available=_psutil_available)
def terminate_process_tree(executor, pid, expected_create_time, force=False, timeout=5):
    """Terminate an identified root and its current descendants through psutil on Windows/POSIX; report survivors."""
    return terminate_process(executor, pid, expected_create_time, recursive=True, force=force, timeout=timeout)
