"""Runtime discovery and per-executor environment, without global chdir."""
from __future__ import annotations

import getpass
import importlib.util
import locale
import os
import platform
import re
import shutil
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import Field
from typing import Literal

from ..catalog import CATALOG, register
from ..schemas import PathArgs, SystemArgs


class CapabilitiesArgs(SystemArgs):
    group: str | None = None
    available_only: bool = False
    include_schema: bool = False


@register("Capabilities", "system_capabilities", CapabilitiesArgs)
def capabilities(executor, group=None, available_only=False, include_schema=False):
    """Discover available tools and precise missing-backend reasons; optionally inspect argument schemas."""
    records = [r for r in executor.capabilities()
               if (group is None or r["group"] == group) and (not available_only or r["available"])]
    if include_schema:
        specs = {s.name: s for entries in CATALOG.values() for s in entries}
        for record in records:
            record["schema"] = specs[record["name"]].args_schema.model_json_schema()
    return {"tools": records, "count": len(records), "platform": sys.platform,
            "active_groups": sorted(getattr(executor, "active_groups", [])),
            "activation": "Use system_activate_tool_groups to expose another tool group to the model"}


class ActivateArgs(SystemArgs):
    groups: list[str] = Field(min_length=1)
    mode: Literal["replace", "add", "remove"] = "replace"


@register("Capabilities", "system_activate_tool_groups", ActivateArgs)
def activate_tool_groups(executor, groups, mode="replace"):
    """Select groups visible on the next model turn, up to 96 tools. Capabilities stays visible; executor availability is unchanged."""
    unknown = set(groups) - set(CATALOG)
    if unknown:
        raise ValueError(f"Unknown groups: {sorted(unknown)}")
    enabled = set(CATALOG) if executor.groups is None else set(executor.groups)
    if set(groups) - enabled:
        raise ValueError("Some requested groups are disabled in this executor configuration")
    current = executor.active_groups
    selected = (set(groups) if mode == "replace" else current | set(groups) if mode == "add" else current - set(groups)) | {"Capabilities"}
    names = {s.name for group, specs in CATALOG.items() if group in selected for s in specs}
    count = sum(tool.name in names for tool in executor.tools)
    if count > 96:
        raise ValueError(f"Selection exposes {count} tools; select fewer groups (maximum 96)")
    executor.active_groups = selected
    return {"active_groups": sorted(selected), "tool_count": count,
            "tools": [tool.name for tool in executor.tools if tool.name in names]}


@register("Capabilities", "system_system_info", SystemArgs)
def system_info(executor):
    """Inspect OS, architecture, Python runtime and the actual local user."""
    return {"system": platform.system(), "release": platform.release(), "version": platform.version(),
            "architecture": platform.machine(), "hostname": platform.node(), "user": getpass.getuser(),
            "python": sys.version, "python_executable": sys.executable, "cpu_count": os.cpu_count()}


@register("Capabilities", "system_health_check", SystemArgs)
def health_check(executor):
    """Check working directory, available disk bytes and configured limits without modifying the host."""
    usage = shutil.disk_usage(executor.working_dir)
    return {"working_dir": str(executor.working_dir), "exists": executor.working_dir.is_dir(),
            "readable": os.access(executor.working_dir, os.R_OK),
            "writable": os.access(executor.working_dir, os.W_OK), "disk_free_bytes": usage.free,
            "limits": executor.limits.model_dump(), "access_checks_are_advisory": True}


class RequirementsArgs(SystemArgs):
    executables: list[str] = Field(default_factory=list, max_length=100)
    python_modules: list[str] = Field(default_factory=list, max_length=100)
    paths: list[str] = Field(default_factory=list, max_length=100)


@register("Capabilities", "system_check_requirements", RequirementsArgs)
def check_requirements(executor, executables=None, python_modules=None, paths=None):
    """Check named executables, top-level Python modules and required paths without installing anything."""
    modules = {}
    for name in python_modules or []:
        if not re.fullmatch(r"[A-Za-z_]\w*", name):
            raise ValueError("Use top-level Python module names")
        modules[name] = importlib.util.find_spec(name) is not None
    binaries = {name: shutil.which(name, path=executor.environment.get("PATH")) for name in executables or []}
    locations = {str(executor.resolve_path(path)): executor.resolve_path(path).exists() for path in paths or []}
    return {"satisfied": all(modules.values()) and all(binaries.values()) and all(locations.values()),
            "executables": binaries, "python_modules": modules, "paths": locations}


class ExecutableArgs(SystemArgs):
    executable: str = Field(min_length=1)


@register("Capabilities", "system_resolve_executable", ExecutableArgs)
def resolve_executable(executor, executable):
    """Resolve an executable against the executor environment PATH."""
    return {"name": executable, "path": shutil.which(executable, path=executor.environment.get("PATH"))}


@register("Capabilities", "system_resource_usage", SystemArgs)
def resource_usage(executor):
    """Read CPU/load and disk use; include memory metrics if psutil is installed."""
    result = {"cpu_count": os.cpu_count(), "disk": shutil.disk_usage(executor.working_dir)._asdict()}
    if hasattr(os, "getloadavg"):
        result["load_average_1_5_15_min"] = os.getloadavg()
    try:
        import psutil
    except ImportError:
        result["memory_unavailable_reason"] = "Install psutil for system memory metrics"
    else:
        result["memory"] = psutil.virtual_memory()._asdict()
    return result


@register("Context", "system_get_context", SystemArgs)
def get_context(executor):
    """Return base/working/state directories and limits, not secret environment values."""
    return {"base_dir": str(executor.base_dir), "working_dir": str(executor.working_dir),
            "home_dir": os.path.expanduser("~"), "state_dir": str(executor.state_dir),
            "platform": sys.platform, "limits": executor.limits.model_dump()}


@register("Context", "system_get_working_directory", SystemArgs)
def get_working_directory(executor):
    """Read this executor's working directory; independent of process-wide cwd."""
    return {"path": str(executor.working_dir)}


@register("Context", "system_set_working_directory", PathArgs, mutates=True)
def set_working_directory(executor, path):
    """Set the working directory for subsequent tools and child processes; do not call global chdir."""
    target = executor.resolve_path(path, follow_symlinks=True)
    if not target.is_dir():
        raise NotADirectoryError(str(target))
    executor.working_dir = target
    return {"path": str(target)}


_SECRET_NAME = re.compile(r"key|token|secret|password|passwd|credential|cookie|authorization", re.I)


class EnvironmentArgs(SystemArgs):
    names: list[str] | None = None


@register("Context", "system_get_environment", EnvironmentArgs)
def get_environment(executor, names=None):
    """Inspect selected session variables. Credential-like values are masked; use credential references in consumers."""
    selected = executor.environment.keys() if names is None else names
    return {name: ("[REDACTED]" if _SECRET_NAME.search(name) else executor.environment.get(name))
            for name in selected}


class SetEnvironmentArgs(SystemArgs):
    values: dict[str, str]


@register("Context", "system_set_environment", SetEnvironmentArgs, mutates=True)
def set_environment(executor, values):
    """Update only this executor's child-process environment; never persist machine-wide environment changes."""
    for key, value in values.items():
        if not key or "=" in key or "\x00" in key + value:
            raise ValueError("Invalid environment name or value")
    executor.environment.update(values)
    for name, value in values.items():
        if value and _SECRET_NAME.search(name):
            executor._secret_values.add(value)
    return {"updated": list(values), "scope": "executor"}


class RemoveEnvironmentArgs(SystemArgs):
    names: list[str]


@register("Context", "system_remove_environment", RemoveEnvironmentArgs, mutates=True)
def remove_environment(executor, names):
    """Remove named variables from the executor environment only."""
    removed = [name for name in names if name in executor.environment]
    for name in removed:
        del executor.environment[name]
    return {"removed": removed}


@register("Context", "system_get_locale", SystemArgs)
def get_locale(executor):
    """Inspect effective Python locale and text encoding without changing process-global locale."""
    return {"locale": locale.getlocale(), "encoding": locale.getencoding(),
            "filesystem_encoding": sys.getfilesystemencoding(), "numeric": locale.localeconv()}


class ClockArgs(SystemArgs):
    timezone: str | None = Field(None, description="Zona IANA (p. ej. Europe/Madrid) solo si la petición pide "
                                                   "otra; sin ella, la hora local del equipo del robot.")


def _local_timezone_name() -> str | None:
    """Nombre IANA de la zona del equipo (TZ o /etc/localtime), si se puede saber."""
    name = os.environ.get("TZ", "").strip().lstrip(":")
    if name and "/" in name:
        return name
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return None


@register("Context", "system_get_clock", ClockArgs)
def get_clock(executor, timezone=None):
    """Get the current time. Without timezone: the robot machine's local time (use it for dates and file names)."""
    if timezone:
        now = datetime.now(ZoneInfo(timezone))
        label = timezone
    else:
        label = _local_timezone_name()
        now = datetime.now(ZoneInfo(label)) if label else datetime.now().astimezone()
        label = label or now.tzname()
    return {"iso": now.isoformat(), "date": now.date().isoformat(), "timestamp": now.timestamp(),
            "timezone": label}
