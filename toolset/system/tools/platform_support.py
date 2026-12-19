"""Native backend helpers. No shell interpolation, implicit elevation or eager dependencies."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from ..common import ToolError


def executable(executor, name):
    return shutil.which(name, path=executor.environment.get("PATH", os.defpath))


def require_command(executor, name):
    result = executable(executor, name)
    if not result:
        raise ToolError("backend_unavailable", f"Required executable is unavailable: {name}")
    return result


def available_command(name, *, systems=None):
    def check(executor):
        if systems is not None and sys.platform not in systems:
            return f"Supported platforms: {', '.join(systems)}"
        return None if executable(executor, name) else f"Executable unavailable: {name}"
    return check


def available_platform(*systems):
    return lambda executor: None if sys.platform in systems else f"Supported platforms: {', '.join(systems)}"


def native(executor, argv, *, stdin=None, timeout=None, check=True, binary=False):
    """Capture into temporary files so a noisy command cannot exhaust RAM.

    Returned stdout/stderr are bounded. Native exit status is always inspected.
    A timeout terminates the direct process; callers should use native commands
    that do not spawn long-lived children for operations requiring cancellation.
    """
    argv = [str(value) for value in argv]
    if not argv or any("\0" in value for value in argv):
        raise ToolError("invalid_command", "Arguments must be nonempty and cannot contain NUL")
    argv[0] = require_command(executor, argv[0])
    duration = min(timeout or executor.limits.max_timeout, executor.limits.max_timeout)
    payload = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        try:
            result = subprocess.run(
                argv, input=payload, stdout=output, stderr=errors,
                cwd=executor.working_dir, env=executor.environment,
                timeout=duration, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolError("timeout", "Native command timed out; inspect its state before retrying",
                            retryable=True, details={"executable": Path(argv[0]).name}) from exc
        output.seek(0)
        errors.seek(0)
        stdout = output.read(executor.limits.max_output_bytes + 1)
        stderr = errors.read(executor.limits.max_output_bytes + 1)
    truncated = len(stdout) > executor.limits.max_output_bytes or len(stderr) > executor.limits.max_output_bytes
    stdout = stdout[:executor.limits.max_output_bytes]
    stderr = stderr[:executor.limits.max_output_bytes]
    details = {"exit_code": result.returncode,
               "stdout": stdout.decode("utf-8", errors="replace"),
               "stderr": stderr.decode("utf-8", errors="replace"), "truncated": truncated}
    if check and result.returncode:
        raise ToolError("command_failed", f"{Path(argv[0]).name} exited with {result.returncode}", details=details)
    if binary:
        return stdout
    return details


def powershell(executor, script, payload=None):
    """Only trusted constant scripts belong here; variable values travel as JSON stdin."""
    engine = "pwsh" if executable(executor, "pwsh") else "powershell"
    prefix = "$ErrorActionPreference='Stop'; $data=([Console]::In.ReadToEnd() | ConvertFrom-Json); "
    result = native(executor, [engine, "-NoProfile", "-NonInteractive", "-Command", prefix + script],
                    stdin=json.dumps(payload or {}, ensure_ascii=False))
    if result.get("truncated"):
        return result
    value = result["stdout"].strip().lstrip("\ufeff")
    if not value:
        return {"completed": True}
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return result


def register_variants(register, group, variants, handler, *, available=None):
    """Register distinct named tools with focused schemas, sharing backend code."""
    for name, schema, mutates, description in variants:
        def operation(executor, _operation=name, **kwargs):
            return handler(executor, _operation, **kwargs)
        operation.__name__ = name
        operation.__doc__ = description
        probe = available.get(name) if isinstance(available, dict) else available
        register(group, "system_" + name, schema, mutates=mutates, available=probe)(operation)
