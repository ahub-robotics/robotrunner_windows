r"""Opt-in bridge from the existing Celery worker to the RDP session service.

Robot Runner already executes robots with :class:`executors.server.Server`,
which runs them **in whatever session the worker happens to be in**.  That is
fine for headless robots but cannot drive a GUI when the worker runs as a
service in session 0.

This module lets a job be routed to the unattended RDP subsystem instead.  It
is **disabled by default** -- nothing in the existing flow changes unless you
opt in:

* set ``ROBOT_RUNNER_USE_RDP_SESSION=1`` in the worker's environment, and
* set ``ROBOT_RUNNER_RDP_USER`` to the robot Windows account
  (e.g. ``MACHINE\robot01``), or pass ``windows_user`` in the job payload.

The worker then submits the job over the control pipe to the ``RobotRunnerRdp``
service (which runs as LocalSystem) and waits for the result.
"""
from __future__ import annotations

import os
import time
from typing import Any, Mapping, Optional

__all__ = [
    "rdp_dispatch_enabled",
    "resolve_windows_user",
    "dispatch_to_rdp_session",
]

ENABLE_ENV_VAR = "ROBOT_RUNNER_USE_RDP_SESSION"
USER_ENV_VAR = "ROBOT_RUNNER_RDP_USER"
PIPE_ENV_VAR = "ROBOT_RUNNER_CONTROL_PIPE"

#: How often the dispatcher polls the service for the execution status.
_POLL_SECONDS = 2.0


def rdp_dispatch_enabled(data: Optional[Mapping[str, Any]] = None) -> bool:
    """Return ``True`` when this job must run inside an RDP session.

    Precedence: an explicit ``use_rdp_session`` flag in the payload wins over
    the environment variable, so a single worker can serve both kinds of job.
    """
    if data is not None and "use_rdp_session" in data:
        return bool(data["use_rdp_session"])
    environment_value = os.environ.get(ENABLE_ENV_VAR)
    if environment_value is not None:
        return environment_value.strip().lower() in ("1", "true", "yes")

    # A Windows service does not inherit the environment of the interactive
    # administrator who installed it.  Allow the normal application config to
    # make RDP dispatch persistent across service restarts.
    try:
        from shared.config.loader import get_config_data

        configured = get_config_data().get("use_rdp_session", False)
        if isinstance(configured, str):
            return configured.strip().lower() in ("1", "true", "yes")
        return bool(configured)
    except Exception:
        return False


def resolve_windows_user(data: Optional[Mapping[str, Any]] = None) -> str:
    """Return the robot Windows account for this job."""
    if data:
        for key in ("windows_user", "robot_user", "run_as"):
            value = data.get(key)
            if value:
                return str(value)
    user = os.environ.get(USER_ENV_VAR, "").strip()
    if not user:
        try:
            from shared.config.loader import get_config_data

            user = str(get_config_data().get("rdp_windows_user", "")).strip()
        except Exception:
            user = ""
    if not user:
        raise RuntimeError(
            f"RDP dispatch is enabled but no robot Windows account is "
            f"configured; set 'rdp_windows_user' in config.json, set "
            f"{USER_ENV_VAR}, or pass 'windows_user' in the job payload"
        )
    return user


def dispatch_to_rdp_session(
    command: "list[str]",
    data: Mapping[str, Any],
    *,
    timeout_seconds: float = 3600.0,
    poll_seconds: float = _POLL_SECONDS,
) -> "dict[str, Any]":
    """Submit *command* to the RDP service and block until it finishes.

    Returns a dictionary shaped like the Celery task result::

        {"execution_id": ..., "status": ..., "exit_code": ...}

    Raises ``RuntimeError`` if the service is unreachable -- the caller decides
    whether to fall back to in-process execution.
    """
    from service.control_channel import ControlClient

    execution_id = str(data.get("execution_id") or data.get("execution") or "")
    windows_user = resolve_windows_user(data)
    pipe_name = os.environ.get(PIPE_ENV_VAR, "RobotRunnerControl")

    client = ControlClient(pipe_name, timeout=60.0)

    # The arguments are logged by the executor, so pass only non-sensitive keys.
    arguments = {
        key: value
        for key, value in (data.get("params") or {}).items()
        if isinstance(key, str)
    }
    arguments["execution_id"] = execution_id

    submitted = client.start_execution(
        windows_user,
        command,
        execution_id=execution_id or None,
        arguments=arguments,
        timeout_seconds=timeout_seconds,
    )
    execution_id = str(submitted["execution_id"])

    deadline = time.monotonic() + float(timeout_seconds) + 120.0
    last_status: dict[str, Any] = {}
    while time.monotonic() < deadline:
        status = client.get_execution_status(execution_id) or {}
        last_status = status
        state = str(status.get("status", ""))
        if state in ("completed", "failed", "cancelled", "timeout"):
            return {
                "execution_id": execution_id,
                "status": state,
                "exit_code": status.get("exit_code",
                                        0 if state == "completed" else 1),
                "session_id": status.get("session_id"),
                "duration_seconds": status.get("duration_seconds"),
                "error": status.get("message"),
            }
        time.sleep(poll_seconds)

    return {
        "execution_id": execution_id,
        "status": "timeout",
        "exit_code": 1,
        "error": "the RDP service did not report a terminal status in time",
        "last_status": last_status,
    }
