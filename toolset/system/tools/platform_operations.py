"""Printing, Windows registry, session/power and bounded OS diagnostics."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform as platform_module
import re
import subprocess
import sys
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, model_validator

from ..catalog import register
from ..common import ToolError, atomic_output
from ..schemas import SystemArgs, PathArgs
from .platform_support import available_command, available_platform, executable, native, powershell, register_variants


class EmptyArgs(SystemArgs):
    pass


class PrinterArgs(SystemArgs):
    printer: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")


class PrintArgs(PathArgs):
    printer: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
    copies: int = Field(default=1, ge=1, le=1000)
    title: str | None = Field(default=None, max_length=256)


class PrintJobsArgs(SystemArgs):
    printer: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
    completed: bool = False


class PrintJobArgs(SystemArgs):
    job_id: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*-[0-9]+$")


def _printing(executor, operation, **kwargs):
    if operation == "list_printers":
        return native(executor, ["lpstat", "-p", "-d"])
    if operation == "printer_status":
        return native(executor, ["lpstat", "-p", kwargs["printer"], "-l"])
    if operation == "print_file":
        path = executor.resolve_path(kwargs["path"])
        if not path.is_file():
            raise FileNotFoundError(path)
        argv = ["lp", "-n", str(kwargs["copies"])]
        if kwargs["printer"]:
            argv += ["-d", kwargs["printer"]]
        if kwargs["title"]:
            argv += ["-t", kwargs["title"]]
        result = native(executor, [*argv, "--", str(path)])
        matched = re.search(r"\b([A-Za-z0-9_.-]+-[0-9]+)\b", result["stdout"])
        return {"path": str(path), "submitted": True, "job_id": matched.group(1) if matched else None,
                "printed_verified": False, **result}
    if operation == "cancel_print_job":
        return {"job_id": kwargs["job_id"], **native(executor, ["cancel", kwargs["job_id"]])}
    result = native(executor, ["lpstat", "-W", "all" if kwargs.get("completed") or operation == "print_job_status" else "not-completed", "-o", *([kwargs["printer"]] if kwargs.get("printer") else [])])
    if operation == "print_job_status":
        matches = [line for line in result["stdout"].splitlines() if line.split() and line.split()[0] == kwargs["job_id"]]
        return {"job_id": kwargs["job_id"], "found": bool(matches), "records": matches,
                "truncated": result["truncated"], "note": "Absent jobs may have expired from CUPS history"}
    return result


register_variants(register, "Printing", [
    ("list_printers", EmptyArgs, False, "List printers and default destination using CUPS lpstat."),
    ("printer_status", PrinterArgs, False, "Read the native status of one CUPS printer."),
    ("print_file", PrintArgs, True, "Submit an existing printable file to CUPS; submission does not certify physical printing."),
    ("list_print_jobs", PrintJobsArgs, False, "List pending or retained CUPS print jobs, optionally for one printer."),
    ("print_job_status", PrintJobArgs, False, "Inspect an exact CUPS job ID in retained job history."),
    ("cancel_print_job", PrintJobArgs, True, "Cancel one explicitly identified CUPS print job."),
], _printing, available={
    "list_printers": available_command("lpstat"), "printer_status": available_command("lpstat"),
    "print_file": available_command("lp"), "list_print_jobs": available_command("lpstat"),
    "print_job_status": available_command("lpstat"), "cancel_print_job": available_command("cancel"),
})


class RegistryArgs(SystemArgs):
    hive: Literal["HKCU", "HKLM", "HKCR", "HKU", "HKCC"] = "HKCU"
    key: str = Field(default="", description="Subkey path relative to the selected hive")
    view: Literal["native", "32", "64"] = "native"


class RegistryValueArgs(RegistryArgs):
    value_name: str = Field(default="", description="Empty string refers to the default value")


class RegistryWriteArgs(RegistryValueArgs):
    value_type: Literal["REG_SZ", "REG_EXPAND_SZ", "REG_DWORD", "REG_QWORD", "REG_MULTI_SZ", "REG_BINARY"] = "REG_SZ"
    value: Any = Field(description="String, integer, list[str] or base64 for REG_BINARY")


class RegistryDeleteArgs(RegistryArgs):
    value_name: str | None = Field(default=None, description="Null deletes an empty key; string deletes a named value")


class RegistryExportArgs(RegistryArgs):
    destination: str
    overwrite: bool = False


class RegistryImportArgs(PathArgs):
    view: Literal["native", "32", "64"] = "native"


def _registry(executor, operation, **kwargs):
    import winreg
    import base64
    if operation == "registry_import":
        path = executor.resolve_path(kwargs["path"])
        if not path.is_file() or path.suffix.lower() != ".reg":
            raise ToolError("invalid_file", "Registry import requires an existing .reg file")
        return native(executor, ["reg.exe", "import", str(path), *([] if kwargs["view"] == "native" else [f"/reg:{kwargs['view']}"])])
    roots = {"HKCU": winreg.HKEY_CURRENT_USER, "HKLM": winreg.HKEY_LOCAL_MACHINE,
             "HKCR": winreg.HKEY_CLASSES_ROOT, "HKU": winreg.HKEY_USERS, "HKCC": winreg.HKEY_CURRENT_CONFIG}
    root, key = roots[kwargs["hive"]], kwargs["key"]
    if "\0" in key or key.startswith("\\"):
        raise ToolError("invalid_key", "Registry key must be a relative path without NUL")
    view = {"native": 0, "32": winreg.KEY_WOW64_32KEY, "64": winreg.KEY_WOW64_64KEY}[kwargs["view"]]
    if operation == "registry_export":
        destination = executor.resolve_path(kwargs["destination"])
        with atomic_output(destination, overwrite=kwargs["overwrite"]) as temporary:
            native(executor, ["reg.exe", "export", kwargs["hive"] + ("\\" + key if key else ""), str(temporary), "/y",
                              *([] if kwargs["view"] == "native" else [f"/reg:{kwargs['view']}"])])
        return {"path": str(destination), "exported": destination.is_file()}
    if operation == "registry_delete":
        if kwargs["value_name"] is None:
            if not key:
                raise ToolError("invalid_key", "Cannot delete a registry hive")
            winreg.DeleteKeyEx(root, key, access=view)
        else:
            with winreg.OpenKey(root, key, 0, winreg.KEY_SET_VALUE | view) as handle:
                winreg.DeleteValue(handle, kwargs["value_name"])
        return {"hive": kwargs["hive"], "key": key, "deleted": True}
    if operation == "registry_write":
        value, kind = kwargs["value"], kwargs["value_type"]
        valid = (isinstance(value, str) if kind in {"REG_SZ", "REG_EXPAND_SZ", "REG_BINARY"} else
                 type(value) is int and 0 <= value < (2 ** (32 if kind == "REG_DWORD" else 64)) if kind in {"REG_DWORD", "REG_QWORD"} else
                 isinstance(value, list) and all(isinstance(item, str) for item in value))
        if not valid:
            raise ToolError("invalid_value", "Registry data does not match the requested value type")
        if kind == "REG_BINARY":
            value = base64.b64decode(value, validate=True)
        if len(json.dumps(kwargs["value"]).encode()) > executor.limits.max_write_bytes:
            raise ToolError("limit_exceeded", "Registry data exceeds write limit")
        with winreg.CreateKeyEx(root, key, 0, winreg.KEY_SET_VALUE | view) as handle:
            winreg.SetValueEx(handle, kwargs["value_name"], 0, getattr(winreg, kind), value)
        return {"hive": kwargs["hive"], "key": key, "value_name": kwargs["value_name"], "written": True}
    def encode(value, kind):
        return {"value": base64.b64encode(value).decode() if isinstance(value, bytes) else value,
                "value_type": kind, "encoding": "base64" if isinstance(value, bytes) else None}
    with winreg.OpenKey(root, key, 0, winreg.KEY_READ | view) as handle:
        if operation == "registry_read":
            value, kind = winreg.QueryValueEx(handle, kwargs["value_name"])
            return {"value_name": kwargs["value_name"], **encode(value, kind)}
        subkeys_count, values_count, modified = winreg.QueryInfoKey(handle)
        if subkeys_count + values_count > executor.limits.max_entries:
            raise ToolError("limit_exceeded", "Registry key exceeds enumeration limit")
        values = []
        for index in range(values_count):
            name, value, kind = winreg.EnumValue(handle, index)
            values.append({"name": name, **encode(value, kind)})
        return {"subkeys": [winreg.EnumKey(handle, index) for index in range(subkeys_count)], "values": values,
                "modified_windows_ticks": modified}


register_variants(register, "Windows registry", [
    ("registry_list", RegistryArgs, False, "Enumerate immediate subkeys and values in one Windows registry key."),
    ("registry_read", RegistryValueArgs, False, "Read one typed registry value; binary data is returned as base64."),
    ("registry_write", RegistryWriteArgs, True, "Create or replace one typed Windows registry value."),
    ("registry_delete", RegistryDeleteArgs, True, "Delete one registry value or an empty subkey; never recursively deletes a hive."),
    ("registry_export", RegistryExportArgs, True, "Export one registry subtree atomically to a .reg file."),
    ("registry_import", RegistryImportArgs, True, "Import an explicit .reg file using reg.exe; may modify multiple keys and may partially succeed."),
], _registry, available=available_platform("win32"))


class PreventSleepArgs(SystemArgs):
    seconds: int = Field(default=3600, ge=1, le=86400)


class InhibitorArgs(SystemArgs):
    inhibitor_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class ShutdownArgs(SystemArgs):
    minutes: int = Field(default=10, ge=0, le=1440)


def _session_info(executor):
    return {"platform": sys.platform, "system": platform_module.system(), "release": platform_module.release(),
            "machine": platform_module.machine(), "hostname": platform_module.node(), "pid": os.getpid(),
            "uid": os.getuid() if hasattr(os, "getuid") else None,
            "session_id": executor.environment.get("XDG_SESSION_ID") or executor.environment.get("SESSIONNAME"),
            "desktop": executor.environment.get("XDG_CURRENT_DESKTOP"),
            "display": executor.environment.get("DISPLAY"), "wayland_display": executor.environment.get("WAYLAND_DISPLAY")}


def _power(executor, operation, **kwargs):
    if operation == "session_info":
        return _session_info(executor)
    if operation == "power_status":
        if sys.platform == "darwin":
            return native(executor, ["pmset", "-g", "batt"])
        if os.name == "nt":
            return powershell(executor, "@(Get-CimInstance Win32_Battery | Select-Object Name,BatteryStatus,EstimatedChargeRemaining,EstimatedRunTime) | ConvertTo-Json -Depth 3")
        records = []
        for source in Path("/sys/class/power_supply").glob("*"):
            record = {"name": source.name}
            for field in ("type", "status", "capacity", "online", "energy_now", "energy_full"):
                path = source / field
                if path.exists():
                    record[field] = path.read_text().strip()
            records.append(record)
        return {"power_supplies": records, "battery_detected": any(item.get("type") == "Battery" for item in records)}
    if operation == "prevent_sleep":
        seconds = kwargs["seconds"]
        if sys.platform == "darwin":
            argv = ["caffeinate", "-i", "-t", str(seconds)]
        elif sys.platform.startswith("linux"):
            argv = ["systemd-inhibit", "--what=sleep", "--mode=block", "--why=RPA operation", "sleep", str(seconds)]
        else:
            raise ToolError("unsupported_platform", "Sleep inhibition is implemented for macOS and Linux")
        command = executable(executor, argv[0])
        if not command:
            raise ToolError("backend_unavailable", f"Required executable unavailable: {argv[0]}")
        process = subprocess.Popen([command, *argv[1:]], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   cwd=executor.working_dir, env=executor.environment)
        # The process handle is retained so release never targets an unrelated reused PID.
        token = uuid4().hex
        def cleanup():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        with executor.lock:
            executor.state.setdefault("sleep_inhibitors", {})[token] = (process, cleanup)
        executor.register_cleanup(cleanup)
        if process.poll() is not None:
            raise ToolError("inhibitor_failed", "Sleep inhibitor exited before activation", details={"exit_code": process.returncode})
        return {"inhibitor_id": token, "pid": process.pid, "seconds": seconds, "started": True,
                "note": "Native inhibitor process started; later OS-policy failures require checking that process"}
    if operation == "allow_sleep":
        with executor.lock:
            owned = executor.state.get("sleep_inhibitors", {}).get(kwargs["inhibitor_id"])
        if owned is None:
            raise ToolError("unknown_inhibitor", "Only an inhibitor owned by this executor can be released")
        owned[1]()
        with executor.lock:
            executor.state["sleep_inhibitors"].pop(kwargs["inhibitor_id"], None)
        return {"inhibitor_id": kwargs["inhibitor_id"], "released": True}
    if operation == "lock_session":
        if os.name == "nt":
            import ctypes
            if not ctypes.windll.user32.LockWorkStation():
                raise ToolError("lock_failed", "LockWorkStation rejected the request")
            return {"lock_requested": True}
        if sys.platform == "darwin":
            return native(executor, ["osascript", "-e", 'tell application "System Events" to keystroke "q" using {control down, command down}'])
        return native(executor, ["loginctl", "lock-session", *([executor.environment["XDG_SESSION_ID"]] if executor.environment.get("XDG_SESSION_ID") else [])])
    if operation in {"cancel_restart", "cancel_shutdown"}:
        argv = ["shutdown", "/a"] if os.name == "nt" else ["killall", "shutdown"] if sys.platform == "darwin" else ["shutdown", "-c"]
    else:
        restart = operation == "schedule_restart"
        argv = (["shutdown", "/r" if restart else "/s", "/t", str(kwargs["minutes"] * 60)] if os.name == "nt" else
                ["shutdown", "-r" if restart else "-h", "now" if kwargs["minutes"] == 0 else f"+{kwargs['minutes']}"])
    return {"request": operation, **native(executor, argv)}


def _sleep_available(executor):
    if sys.platform not in {"darwin", "linux"}:
        return "Sleep inhibition is supported on macOS and Linux"
    return available_command("caffeinate" if sys.platform == "darwin" else "systemd-inhibit")(executor)


def _power_available(operation):
    def check(executor):
        if operation == "prevent_sleep":
            return _sleep_available(executor)
        if operation == "allow_sleep":
            return None if sys.platform in {"darwin", "linux"} else "Sleep inhibition is supported on macOS and Linux"
        if operation == "session_info":
            return None
        if operation == "power_status":
            if sys.platform == "darwin":
                command = "pmset"
            elif os.name == "nt":
                command = "pwsh" if executable(executor, "pwsh") else "powershell"
            else:
                return None
        elif operation == "lock_session":
            if os.name == "nt":
                return None
            command = "osascript" if sys.platform == "darwin" else "loginctl"
        else:
            command = "killall" if sys.platform == "darwin" and operation in {"cancel_restart", "cancel_shutdown"} else "shutdown"
        return available_command(command)(executor)
    return check


register_variants(register, "Session and power", [
    ("session_info", EmptyArgs, False, "Read operating-system, account and desktop-session identifiers without exposing the full environment."),
    ("power_status", EmptyArgs, False, "Read observed battery/power-supply state from the native system."),
    ("prevent_sleep", PreventSleepArgs, True, "Start an owned, time-limited native sleep inhibitor on macOS or Linux."),
    ("allow_sleep", InhibitorArgs, True, "Release one sleep inhibitor created by this executor."),
    ("lock_session", EmptyArgs, True, "Request the operating system to lock the interactive desktop session."),
    ("schedule_restart", ShutdownArgs, True, "Schedule a machine restart after explicit minutes using current privileges; zero means immediate."),
    ("cancel_restart", EmptyArgs, True, "Cancel the OS pending shutdown/restart; native cancellation applies to the system-wide pending request."),
    ("schedule_shutdown", ShutdownArgs, True, "Schedule machine shutdown after explicit minutes using current privileges; zero means immediate."),
    ("cancel_shutdown", EmptyArgs, True, "Cancel the OS pending shutdown/restart; native cancellation applies to the system-wide pending request."),
], _power, available={name: _power_available(name) for name in (
    "session_info", "power_status", "prevent_sleep", "allow_sleep", "lock_session", "schedule_restart",
    "cancel_restart", "schedule_shutdown", "cancel_shutdown")})


class EventArgs(SystemArgs):
    minutes: int = Field(default=60, ge=1, le=10080)
    limit: int = Field(default=100, ge=1, le=1000)
    log_name: str = Field(default="System", pattern=r"^[A-Za-z0-9_./-]+$")


class FindEventsArgs(EventArgs):
    query: str = Field(min_length=1, max_length=512, description="Literal case-insensitive message substring")


class FileHandlesArgs(SystemArgs):
    path: str | None = None
    pid: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def target(self):
        if self.path is None and self.pid is None:
            raise ValueError("Provide path or pid to bound the inspection")
        return self


def _events_available(executor):
    engine = "pwsh" if executable(executor, "pwsh") else "powershell"
    return available_command("log" if sys.platform == "darwin" else engine if os.name == "nt" else "journalctl")(executor)


def _diagnostics(executor, operation, **kwargs):
    if operation == "inspect_file_handles":
        argv = ["lsof", "-n", "-P"]
        if kwargs["pid"] is not None:
            argv += ["-p", str(kwargs["pid"])]
        if kwargs["path"] is not None:
            if kwargs["pid"] is not None:
                argv += ["-a"]
            argv += ["--", str(executor.resolve_path(kwargs["path"]))]
        result = native(executor, argv, check=False)
        if result["exit_code"] not in {0, 1} or result["exit_code"] == 1 and result["stderr"]:
            raise ToolError("command_failed", "lsof inspection failed", details=result)
        return {**result, "found": result["exit_code"] == 0}
    if operation == "collect_diagnostics":
        from .platform import _volumes
        result = {"collected_at": datetime.now(timezone.utc).isoformat(), "session": _session_info(executor),
                  "working_directory": str(executor.working_dir), "disk": _volumes(executor, "disk_usage", path=str(executor.working_dir)),
                  "capabilities": executor.capabilities()}
        try:
            result["power"] = _power(executor, "power_status")
        except Exception as exc:
            result["power_error"] = str(exc)
        return result
    query = kwargs.get("query")
    if os.name == "nt":
        return powershell(executor, "$events=Get-WinEvent -FilterHashtable @{LogName=$data.log_name;StartTime=(Get-Date).AddMinutes(-[int]$data.minutes)} -MaxEvents 5000; if ($data.query) { $events=$events | Where-Object { $_.Message -and $_.Message.IndexOf([string]$data.query,[StringComparison]::OrdinalIgnoreCase) -ge 0 } }; @($events | Select-Object -First $data.limit TimeCreated,Id,LevelDisplayName,ProviderName,Message) | ConvertTo-Json -Depth 4", kwargs)
    if sys.platform == "darwin":
        argv = ["log", "show", "--style", "ndjson", "--last", f"{kwargs['minutes']}m"]
        if query:
            argv += ["--predicate", "eventMessage CONTAINS[c] " + json.dumps(query)]
    else:
        argv = ["journalctl", "--since", f"{kwargs['minutes']} minutes ago", "--lines", str(kwargs["limit"]), "--no-pager", "--output=json"]
    result = native(executor, argv)
    records = []
    for line in result["stdout"].splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        message = str(record.get("eventMessage", record.get("MESSAGE", "")))
        if query is None or query.casefold() in message.casefold():
            records.append(record)
    return {"events": records[-kwargs["limit"]:], "truncated": result["truncated"] or len(records) > kwargs["limit"],
            "search_scope": "bounded native log window; absence does not prove no matching older event exists"}


register_variants(register, "System diagnostics", [
    ("read_system_events", EventArgs, False, "Read a bounded recent window of native system events."),
    ("find_system_events", FindEventsArgs, False, "Find a literal message substring within a bounded recent system-event window."),
    ("inspect_file_handles", FileHandlesArgs, False, "Inspect open file handles for an explicit file and/or PID using lsof."),
    ("collect_diagnostics", EmptyArgs, False, "Collect session, disk, power and tool-availability diagnostics without reading environment secrets."),
], _diagnostics, available={"read_system_events": _events_available, "find_system_events": _events_available,
                           "inspect_file_handles": available_command("lsof")})
