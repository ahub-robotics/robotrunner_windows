"""Service control and managed launchd schedules; all mutations are explicit."""
from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import sys
from typing import Literal

from pydantic import Field, model_validator

from ..catalog import register
from ..common import ToolError, atomic_output, page
from ..schemas import SystemArgs
from .platform_support import available_command, executable, native, powershell, register_variants


class ServiceListArgs(SystemArgs):
    scope: Literal["user", "system"] = "user"


class ServiceArgs(ServiceListArgs):
    name: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.@-]*$")


class ServiceLogArgs(ServiceArgs):
    lines: int = Field(default=100, ge=1, le=1000)
    minutes: int = Field(default=60, ge=1, le=10080)


def _service_backend(executor):
    name = "sc.exe" if os.name == "nt" else "launchctl" if sys.platform == "darwin" else "systemctl"
    return None if executable(executor, name) else f"Service backend unavailable: {name}"


def _service_logs_backend(executor):
    engine = "pwsh" if executable(executor, "pwsh") else "powershell"
    name = engine if os.name == "nt" else "log" if sys.platform == "darwin" else "journalctl"
    return None if executable(executor, name) else f"Service log backend unavailable: {name}"


def _services(executor, operation, scope="user", **kwargs):
    name = kwargs.get("name")
    if os.name == "nt":
        if operation == "read_service_logs":
            return powershell(executor, "@(Get-WinEvent -FilterHashtable @{LogName='System'; StartTime=(Get-Date).AddMinutes(-[int]$data.minutes)} -MaxEvents 5000 | Where-Object { $_.Message -and $_.Message.Contains([string]$data.name) } | Select-Object -First $data.lines TimeCreated,Id,LevelDisplayName,ProviderName,Message) | ConvertTo-Json -Depth 4", kwargs)
        action = {"list_services": "query", "service_status": "query", "start_service": "start", "stop_service": "stop", "restart_service": "stop"}[operation]
        argv = ["sc.exe", action, name] if name else ["sc.exe", "query", "state=", "all"]
        result = native(executor, argv)
        if operation == "restart_service":
            # Wait for the native service controller rather than racing STOP_PENDING.
            return powershell(executor, "$s=Get-Service -Name $data.name; $s.WaitForStatus('Stopped',[TimeSpan]::FromSeconds(30)); Start-Service -Name $data.name; Get-Service -Name $data.name | Select-Object Name,Status | ConvertTo-Json", {"name": name})
        return result
    if sys.platform == "darwin":
        domain = "system" if scope == "system" else f"gui/{os.getuid()}"
        target = f"{domain}/{name}" if name else domain
        if operation == "read_service_logs":
            predicate = "process == " + json.dumps(name)
            result = native(executor, ["log", "show", "--style", "ndjson", "--last", f"{kwargs['minutes']}m", "--predicate", predicate])
            lines = result["stdout"].splitlines()
            return {**result, "stdout": "\n".join(lines[-kwargs["lines"]:]),
                    "truncated": result["truncated"] or len(lines) > kwargs["lines"], "filter": "process name", "service_label": name,
                    "note": "Launchd labels can differ from process names; an empty result is not proof no events occurred"}
        argv = {"list_services": ["launchctl", "print", domain],
                "service_status": ["launchctl", "print", target],
                "start_service": ["launchctl", "kickstart", target],
                "stop_service": ["launchctl", "kill", "SIGTERM", target],
                "restart_service": ["launchctl", "kickstart", "-k", target]}[operation]
        result = native(executor, argv)
        if operation == "stop_service":
            result["note"] = "SIGTERM requested; KeepAlive launchd jobs may automatically restart"
        return result
    if operation == "read_service_logs":
        return native(executor, ["journalctl", *(["--user"] if scope == "user" else []), "--unit", name,
                                 "--since", f"{kwargs['minutes']} minutes ago", "--lines", str(kwargs["lines"]), "--no-pager", "--output=json"])
    actions = {"list_services": ["list-units", "--type=service", "--all"],
               "service_status": ["show", name], "start_service": ["start", name],
               "stop_service": ["stop", name], "restart_service": ["restart", name]}
    return native(executor, ["systemctl", *(["--user"] if scope == "user" else []), "--no-pager", *actions[operation]])


register_variants(register, "Services", [
    ("list_services", ServiceListArgs, False, "List services in the selected native user or system domain."),
    ("service_status", ServiceArgs, False, "Read actual service-controller state for one native service."),
    ("start_service", ServiceArgs, True, "Request native service start using current privileges."),
    ("stop_service", ServiceArgs, True, "Request native service stop; macOS sends SIGTERM and KeepAlive may restart it."),
    ("restart_service", ServiceArgs, True, "Restart an existing native service through its service controller."),
    ("read_service_logs", ServiceLogArgs, False, "Read bounded recent service logs; macOS filters by process name, which may differ from launchd label."),
], _services, available={name: _service_logs_backend if name == "read_service_logs" else _service_backend
                        for name in ("list_services", "service_status", "start_service", "stop_service", "restart_service", "read_service_logs")})


class JobListArgs(SystemArgs):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=1000)


class JobNameArgs(SystemArgs):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}$", description="Managed job name; native label is com.rpa.agent.<name>")


class ScheduleArgs(JobNameArgs):
    command: list[str] = Field(min_length=1, max_length=100, description="Executable and literal arguments; no shell")
    working_directory: str | None = None
    every_seconds: int | None = Field(default=None, ge=1, le=31536000)
    calendar: dict[str, int] | None = Field(default=None, description="launchd calendar keys: Month, Day, Weekday, Hour, Minute")
    run_at_load: bool = False

    @model_validator(mode="after")
    def validate_schedule(self):
        if (self.every_seconds is None) == (self.calendar is None):
            raise ValueError("Choose exactly one of every_seconds or calendar")
        bounds = {"Month": (1, 12), "Day": (1, 31), "Weekday": (0, 7), "Hour": (0, 23), "Minute": (0, 59)}
        if self.calendar is not None:
            if not self.calendar:
                raise ValueError("Calendar cannot be empty")
            for key, value in self.calendar.items():
                if key not in bounds or type(value) is not int or not bounds[key][0] <= value <= bounds[key][1]:
                    raise ValueError(f"Invalid launchd calendar field: {key}")
        if any("\0" in arg for arg in self.command):
            raise ValueError("Command arguments cannot contain NUL")
        return self


def _jobs_dir(executor):
    return Path.home() / "Library" / "LaunchAgents"


def _job_record(executor, name):
    path = _jobs_dir(executor) / f"com.rpa.agent.{name}.plist"
    if path.is_symlink():
        raise ToolError("invalid_state", "Managed launchd definition cannot be a symlink")
    if not path.is_file() or path.stat().st_size > executor.limits.max_read_bytes:
        raise ToolError("job_not_found", "Managed job is missing or exceeds the read limit")
    record = plistlib.loads(path.read_bytes())
    if record.get("Label") != f"com.rpa.agent.{name}":
        raise ToolError("invalid_state", "Job label does not match its managed file")
    return path, record


def _launchd_state(executor, target):
    result = native(executor, ["launchctl", "print", target], check=False)
    if result["exit_code"] == 0:
        return {"loaded": True, **result}
    if result["exit_code"] in {3, 113} and any(text in result.get("stderr", "").casefold() for text in ("could not find service", "no such process", "could not find specified service")):
        return {"loaded": False, **result}
    raise ToolError("schedule_inspection_failed", "Cannot determine whether launchd loaded the job", details=result)


def _scheduled_jobs(executor, operation, **kwargs):
    directory = _jobs_dir(executor)
    if operation == "list_scheduled_jobs":
        items = []
        for path in sorted(directory.glob("com.rpa.agent.*.plist")):
            if len(items) >= executor.limits.max_entries:
                raise ToolError("limit_exceeded", "Managed schedules exceed the enumeration limit")
            name = path.name[len("com.rpa.agent."):-len(".plist")]
            _, record = _job_record(executor, name)
            items.append({"name": name, "path": str(path), "definition": record})
        return page(items, **kwargs)
    name = kwargs["name"]
    label = f"com.rpa.agent.{name}"
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{label}"
    new_record = None
    if operation in {"create_scheduled_job", "update_scheduled_job"}:
        # Validate a replacement before touching the existing loaded schedule.
        command = list(kwargs["command"])
        command[0] = executable(executor, command[0]) or str(executor.resolve_path(command[0]))
        if not Path(command[0]).is_file() or not os.access(command[0], os.X_OK):
            raise ToolError("executable_missing", "Scheduled executable must exist and be executable")
        working = executor.resolve_path(kwargs.get("working_directory") or str(executor.working_dir))
        if not working.is_dir():
            raise NotADirectoryError(working)
        new_record = {"Label": label, "ProgramArguments": command, "WorkingDirectory": str(working),
                      "RunAtLoad": kwargs["run_at_load"]}
        if kwargs["every_seconds"] is not None:
            new_record["StartInterval"] = kwargs["every_seconds"]
        else:
            new_record["StartCalendarInterval"] = kwargs["calendar"]
    if operation in {"get_scheduled_job", "delete_scheduled_job", "run_scheduled_job", "update_scheduled_job"}:
        path, record = _job_record(executor, name)
        if operation == "get_scheduled_job":
            return {"name": name, "path": str(path), "definition": record,
                    "native_state": _launchd_state(executor, target)}
        if operation == "run_scheduled_job":
            return {"name": name, **native(executor, ["launchctl", "kickstart", target])}
        # A failure to unload remains visible; never overwrite a running job silently.
        if _launchd_state(executor, target)["loaded"]:
            native(executor, ["launchctl", "bootout", target])
        if operation == "delete_scheduled_job":
            path.unlink()
            return {"name": name, "deleted": not path.exists()}
    else:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{label}.plist"
        if os.path.lexists(path):
            raise FileExistsError(path)
    record = new_record
    with atomic_output(path, overwrite=operation == "update_scheduled_job") as temporary:
        temporary.write_bytes(plistlib.dumps(record))
    try:
        result = native(executor, ["launchctl", "bootstrap", domain, str(path)])
    except ToolError as exc:
        raise ToolError("schedule_load_failed", "Definition was saved but launchd did not load it",
                        details={"path": str(path), "name": name, "native_error": exc.details}) from exc
    return {"name": name, "path": str(path), "definition": record, "native_state": result}


register_variants(register, "Scheduled jobs", [
    ("list_scheduled_jobs", JobListArgs, False, "List agent-managed macOS LaunchAgents; excludes schedules created by other applications."),
    ("get_scheduled_job", JobNameArgs, False, "Read one managed launchd schedule and its actual loaded state."),
    ("create_scheduled_job", ScheduleArgs, True, "Create and load a persistent macOS user LaunchAgent with interval or calendar schedule."),
    ("update_scheduled_job", ScheduleArgs, True, "Unload and replace one managed macOS schedule; reports partial state if reload fails."),
    ("delete_scheduled_job", JobNameArgs, True, "Unload and remove one explicitly named agent-managed macOS schedule."),
    ("run_scheduled_job", JobNameArgs, True, "Request an immediate run of an existing managed macOS schedule."),
], _scheduled_jobs, available=available_command("launchctl", systems={"darwin"}))
