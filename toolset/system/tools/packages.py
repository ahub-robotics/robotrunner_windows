"""Explicit package-manager operations without shell execution or elevation."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from typing import Literal

from pydantic import Field

from ..catalog import register
from ..common import ToolError
from ..schemas import SystemArgs
from .platform_support import executable, native, register_variants


class PackageManagerArgs(SystemArgs):
    manager: Literal["auto", "brew", "pip", "apt", "winget"] = "auto"


class PackageArgs(PackageManagerArgs):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.+@-]*(?:/[A-Za-z0-9][A-Za-z0-9_.+@-]*){0,2}$",
                      description="Exact package name/ID; shell fragments and arbitrary URLs are not accepted")


class PackageVersionArgs(PackageArgs):
    version: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.+!~:-]*$")


def _select_manager(executor, manager):
    if manager == "auto":
        preferred = "brew" if sys.platform == "darwin" else "winget" if os.name == "nt" else "apt"
        binary = "apt-get" if preferred == "apt" else preferred
        manager = preferred if executable(executor, binary) else "pip"
    if manager == "pip":
        if importlib.util.find_spec("pip") is None:
            raise ToolError("backend_unavailable", "pip is not installed for the executor's Python interpreter")
    elif not executable(executor, "apt-get" if manager == "apt" else manager):
        raise ToolError("backend_unavailable", f"Package manager unavailable: {manager}")
    return manager


def _package_backend(executor):
    if any(executable(executor, name) for name in ("brew", "apt-get", "winget")) or importlib.util.find_spec("pip") is not None:
        return None
    return "No supported package manager found (brew, pip, apt or winget)"


def _packages(executor, operation, manager="auto", **kwargs):
    manager = _select_manager(executor, manager)
    name, version = kwargs.get("name"), kwargs.get("version")
    if name is not None and manager != "brew" and ("/" in name or "@" in name):
        raise ToolError("invalid_package", "This manager requires a package name/ID, not a path, URL or revision expression")
    if manager == "pip":
        command = [sys.executable, "-m", "pip", "--disable-pip-version-check", "--no-input"]
        package = name + ("==" + version if version else "") if name else None
        args = {"list_installed_packages": ["list", "--format=json"],
                "package_info": ["show", name], "install_package": ["install", package],
                "update_package": ["install", "--upgrade", package], "remove_package": ["uninstall", "-y", name]}[operation]
    elif manager == "brew":
        if version:
            raise ToolError("unsupported_option", "For Homebrew select an available versioned formula in name; arbitrary version pins are not supported")
        command = ["brew"]
        args = {"list_installed_packages": ["list", "--versions"], "package_info": ["info", "--json=v2", name],
                "install_package": ["install", name], "update_package": ["upgrade", name],
                "remove_package": ["uninstall", name]}[operation]
    elif manager == "apt":
        if operation in {"install_package", "update_package", "remove_package"}:
            # APT interprets trailing +/- as action overrides and may treat a
            # missing dotted name as a regular expression even after '--'.
            if name.endswith(("+", "-")):
                raise ToolError("ambiguous_package_name", "APT names ending in + or - are not accepted by mutation tools; select an unambiguous versioned package name")
            inspection = native(executor, ["apt-cache", "show", "--no-all-versions", "--", name])
            exact_names = set(re.findall(r"^Package:\s*(\S+)\s*$", inspection["stdout"], flags=re.MULTILINE))
            if inspection.get("truncated") or exact_names != {name}:
                raise ToolError("package_not_exact", "APT must resolve one exact real package before mutation; patterns and virtual-provider selection are not accepted")
        package = name + ("=" + version if version else "") if name else None
        if operation == "list_installed_packages":
            command, args = ["dpkg-query"], ["-W", "-f=${Package}\t${Version}\n"]
        elif operation == "package_info":
            command, args = ["apt-cache"], ["policy", name]
        else:
            command = ["apt-get"]
            args = {"install_package": ["install", "--no-remove", "-y", "--", package],
                    "update_package": ["install", "--only-upgrade", "--no-remove", "-y", "--", package],
                    "remove_package": ["remove", "-y", "--", name]}[operation]
    else:
        command = ["winget"]
        action = {"list_installed_packages": "list", "package_info": "show", "install_package": "install",
                  "update_package": "upgrade", "remove_package": "uninstall"}[operation]
        args = [action, "--disable-interactivity"]
        if name:
            args += ["--id", name, "--exact"]
        if version:
            args += ["--version", version]
        if operation in {"install_package", "update_package", "remove_package"}:
            args += ["--silent"]
    result = native(executor, [*command, *args])
    if (manager == "pip" and operation == "list_installed_packages" or manager == "brew" and operation == "package_info") and not result["truncated"]:
        try:
            data = json.loads(result["stdout"])
        except json.JSONDecodeError:
            data = result
    else:
        data = result
    return {"manager": manager, "python": sys.executable if manager == "pip" else None,
            "operation": operation, "result": data,
            "note": "Uses existing privileges; does not elevate or automatically accept additional license agreements"}


register_variants(register, "Package managers", [
    ("list_installed_packages", PackageManagerArgs, False, "List packages with Homebrew, pip, apt/dpkg or winget; pip targets the executor interpreter."),
    ("package_info", PackageArgs, False, "Inspect an exact package using the selected native package manager."),
    ("install_package", PackageVersionArgs, True, "Install one named package with bounded execution; no implicit privilege elevation or shell."),
    ("update_package", PackageVersionArgs, True, "Update one named package, optionally to a supported explicit version; never performs a global update."),
    ("remove_package", PackageArgs, True, "Remove one explicitly named package through its package manager without implicit elevation."),
], _packages, available=_package_backend)
