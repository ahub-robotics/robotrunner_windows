"""Native machine integration with explicit per-platform availability.

Permission changes, OS services and power actions use the current account's
existing rights. Unsupported systems or missing programs report unavailable.
Trash is the agent's durable recoverable trash, not the desktop recycle bin.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import Field, model_validator
from typing import Literal

from ..catalog import register
from ..common import ToolError, atomic_output, page, path_info, sync_directory
from ..schemas import SystemArgs, PathArgs
from .platform_support import (available_command, available_platform, executable,
                               native, powershell, register_variants)


class EmptyArgs(SystemArgs):
    pass


class PageArgs(SystemArgs):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=1000)


class AccessArgs(PathArgs):
    mode: Literal["read", "write", "execute", "exists"] = "read"


class PermissionArgs(PathArgs):
    mode: str = Field(pattern=r"^[0-7]{3,4}$", description="POSIX octal permissions, e.g. 640")


class OwnerArgs(PathArgs):
    owner: str | None = None
    group: str | None = None

    @model_validator(mode="after")
    def has_owner(self):
        if self.owner is None and self.group is None:
            raise ValueError("owner or group is required")
        return self


class ACLArgs(PathArgs):
    entry: str = Field(min_length=1, description="Native ACL entry; Linux setfacl, macOS chmod +a, Windows icacls /grant")
    remove: bool = False


class XAttrArgs(PathArgs):
    name: str = Field(min_length=1)
    value_base64: str | None = Field(default=None, description="Null removes the named attribute")


def _platform_availability(operation):
    def check(executor):
        windows = os.name == "nt"
        mac = sys.platform == "darwin"
        ps = "pwsh" if executable(executor, "pwsh") else "powershell"
        if operation in {"get_extended_attributes", "set_extended_attribute"}:
            return None if hasattr(os, "listxattr") else "Python OS extended-attribute backend unavailable"
        if operation == "set_permissions" and windows:
            return "Use Windows set_acl instead of POSIX permission bits"
        if operation in {"mount_share", "unmount_share"} and windows:
            return "Share mounting backend currently supports POSIX only"
        commands = {
            "get_owner": ps if windows else None,
            "set_owner": "icacls" if windows else None,
            "get_acl": "icacls" if windows else "ls" if mac else "getfacl",
            "set_acl": "icacls" if windows else "chmod" if mac else "setfacl",
            "list_disks": ps if windows else "diskutil" if mac else "lsblk",
            "list_mounts": ps if windows else "mount" if mac else "findmnt",
            "mount_share": "mount", "unmount_share": "umount",
            "list_applications": ps if windows else None,
            "application_status": ps if windows else "ps",
            "open_application": "open" if mac else None,
            "close_application": "taskkill" if windows else None,
            "open_file": None if windows else "open" if mac else "xdg-open",
            "open_url": None if windows else "open" if mac else "xdg-open",
            "get_file_association": "duti" if mac else "xdg-mime",
            "set_file_association": "duti" if mac else "xdg-mime",
        }
        if operation in {"get_file_association", "set_file_association"} and windows:
            return "File association backend supports macOS/duti and Linux/xdg-mime"
        if operation.startswith("clipboard_"):
            if windows:
                command = ps
            elif mac:
                command = "osascript" if operation == "clipboard_formats" else "pbpaste" if operation == "clipboard_read" else "pbcopy"
            else:
                command = "wl-paste" if operation in {"clipboard_read", "clipboard_formats"} else "wl-copy"
                if not executor.environment.get("WAYLAND_DISPLAY") or not executable(executor, command):
                    command = "xclip"
        else:
            command = commands.get(operation)
        return None if command is None or executable(executor, command) else f"Required executable unavailable: {command}"
    return check


def _permissions(executor, operation, path, **kwargs):
    target = executor.resolve_path(path)
    if operation == "check_access":
        mode = {"read": os.R_OK, "write": os.W_OK, "execute": os.X_OK, "exists": os.F_OK}[kwargs["mode"]]
        return {"path": str(target), "mode": kwargs["mode"], "allowed": os.access(target, mode),
                "advisory": "A successful access check does not guarantee a later operation will succeed"}
    if operation == "get_permissions":
        info = target.lstat()
        return {"path": str(target), "mode": oct(stat.S_IMODE(info.st_mode)),
                "symbolic": stat.filemode(info.st_mode), "uid": info.st_uid, "gid": info.st_gid}
    if operation == "set_permissions":
        if os.name == "nt":
            raise ToolError("unsupported_platform", "Use set_acl for Windows permission changes")
        if target.is_symlink():
            raise ToolError("symlink_not_supported", "Resolve the intended target explicitly before changing permissions")
        target.chmod(int(kwargs["mode"], 8))
        return _permissions(executor, "get_permissions", str(target))
    if operation == "get_owner":
        if os.name == "nt":
            return powershell(executor, "Get-Acl -LiteralPath $data.path | Select-Object Owner,Group | ConvertTo-Json", {"path": str(target)})
        import pwd
        import grp
        info = target.lstat()
        try:
            owner = pwd.getpwuid(info.st_uid).pw_name
        except KeyError:
            owner = str(info.st_uid)
        try:
            group = grp.getgrgid(info.st_gid).gr_name
        except KeyError:
            group = str(info.st_gid)
        return {"path": str(target), "owner": owner, "group": group, "uid": info.st_uid, "gid": info.st_gid}
    if operation == "set_owner":
        if os.name == "nt":
            if kwargs.get("group"):
                raise ToolError("unsupported_option", "Windows backend accepts owner only")
            native(executor, ["icacls", str(target), "/setowner", kwargs["owner"]])
        else:
            import pwd
            import grp
            owner, group = kwargs.get("owner"), kwargs.get("group")
            uid = -1 if owner is None else int(owner) if owner.isdecimal() else pwd.getpwnam(owner).pw_uid
            gid = -1 if group is None else int(group) if group.isdecimal() else grp.getgrnam(group).gr_gid
            os.chown(target, uid, gid, follow_symlinks=False)
        return _permissions(executor, "get_owner", str(target))
    if operation in {"get_acl", "set_acl"}:
        if operation == "get_acl":
            argv = (["icacls", str(target)] if os.name == "nt" else
                    ["ls", "-lde", "--", str(target)] if sys.platform == "darwin" else
                    ["getfacl", "--absolute-names", "--", str(target)])
        else:
            entry, remove = kwargs["entry"], kwargs["remove"]
            argv = (["icacls", str(target), "/remove" if remove else "/grant", entry] if os.name == "nt" else
                    ["chmod", "-a" if remove else "+a", entry, str(target)] if sys.platform == "darwin" else
                    ["setfacl", "-x" if remove else "-m", entry, "--", str(target)])
        return {"path": str(target), **native(executor, argv)}
    if not hasattr(os, "listxattr"):
        raise ToolError("backend_unavailable", "Extended attributes are not supported by this Python platform")
    if operation == "get_extended_attributes":
        values = {}
        for name in os.listxattr(target, follow_symlinks=False):
            value = os.getxattr(target, name, follow_symlinks=False)
            if sum(len(item) for item in values.values()) + len(value) > executor.limits.max_read_bytes:
                raise ToolError("limit_exceeded", "Extended attributes exceed the read limit")
            values[name] = base64.b64encode(value).decode("ascii")
        return {"path": str(target), "attributes_base64": values}
    value = kwargs["value_base64"]
    if value is None:
        os.removexattr(target, kwargs["name"], follow_symlinks=False)
    else:
        decoded = base64.b64decode(value, validate=True)
        if len(decoded) > executor.limits.max_write_bytes:
            raise ToolError("limit_exceeded", "Attribute exceeds write limit")
        os.setxattr(target, kwargs["name"], decoded, follow_symlinks=False)
    return {"path": str(target), "name": kwargs["name"], "removed": value is None}


register_variants(register, "Permissions and ownership", [
    ("check_access", AccessArgs, False, "Check current-user access to a path; the result is advisory."),
    ("get_permissions", PathArgs, False, "Read POSIX permission bits and numeric ownership."),
    ("set_permissions", PermissionArgs, True, "Set octal POSIX permissions on one explicit non-symlink path."),
    ("get_owner", PathArgs, False, "Read the actual owner and group of a path."),
    ("set_owner", OwnerArgs, True, "Change owner/group using existing account privileges; does not elevate."),
    ("get_acl", PathArgs, False, "Read native access-control entries using icacls, ls or getfacl."),
    ("set_acl", ACLArgs, True, "Add or remove one native ACL entry on an explicit path."),
    ("get_extended_attributes", PathArgs, False, "Read extended attributes as base64, with bounded total data."),
    ("set_extended_attribute", XAttrArgs, True, "Write or remove one extended attribute; binary content uses base64."),
], _permissions, available={name: _platform_availability(name) for name in (
    "check_access", "get_permissions", "set_permissions", "get_owner", "set_owner", "get_acl", "set_acl",
    "get_extended_attributes", "set_extended_attribute")})


class TrashItemArgs(SystemArgs):
    item_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class RestoreArgs(TrashItemArgs):
    destination: str | None = Field(default=None, description="Defaults to the recorded original path; never overwrites")


def _trash_root(executor, *, create=False):
    root = executor.state_dir / "trash"
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink():
        raise ToolError("invalid_state", "Agent trash directory cannot be a symlink")
    return root


def _entry_identity(path):
    """Resolve ancestor aliases while retaining a final symlink as the payload."""
    path = Path(path)
    return path.parent.resolve() / path.name


def _same_entry(first, second):
    first, second = Path(first), Path(second)
    if _entry_identity(first) == _entry_identity(second):
        return True
    if first.is_symlink() or second.is_symlink():
        return False
    try:
        return first.samefile(second)
    except FileNotFoundError:
        return False


def _trash_move(executor, source, destination, *, private_destination=False):
    """Share the domain's verified-copy primitives before deleting a source."""
    from .filesystem import _move_file, copy_directory, compare_directories
    if not source.is_dir() or source.is_symlink():
        return _move_file(source, destination)
    if private_destination:
        # This destination is inside a freshly created UUID trash item.
        try:
            os.rename(source, destination)
            return {"method": "rename"}
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
    copy_directory(executor, str(source), str(destination), verify=True)
    comparison = compare_directories(executor, str(source), str(destination), compare_content=True)
    if not comparison["equal"]:
        raise ToolError("source_changed", "Copied directory no longer matches its source; source retained", details=comparison)
    shutil.rmtree(source)
    return {"method": "copy_verify_delete"}


def _trash(executor, operation, **kwargs):
    root = _trash_root(executor, create=operation == "trash_file")
    if operation == "list_trash":
        records = []
        if not root.exists():
            return page(records, **kwargs)
        for item in sorted(root.iterdir()):
            if len(records) >= executor.limits.max_entries:
                break
            if item.is_symlink() or not re.fullmatch(r"[0-9a-f]{32}", item.name):
                continue
            manifest = item / "manifest.json"
            if manifest.exists() and manifest.stat().st_size <= executor.limits.max_read_bytes:
                try:
                    record = json.loads(manifest.read_text("utf-8"))
                    record["recoverable"] = os.path.lexists(item / "content")
                    records.append(record)
                except (ValueError, OSError):
                    records.append({"item_id": item.name, "state": "manifest_unreadable"})
        return page(records, **kwargs)
    if operation == "trash_file":
        source = executor.resolve_path(kwargs["path"])
        if not os.path.lexists(source):
            raise FileNotFoundError(source)
        source_identity, root_identity = _entry_identity(source), root.resolve()
        state_identity = executor.state_dir.resolve()
        if (_same_entry(source, Path(source.anchor)) or _same_entry(source, state_identity)
                or any(_same_entry(source, parent) for parent in root_identity.parents)
                or _same_entry(source, root_identity) or root_identity in source_identity.parents):
            raise ToolError("invalid_path", "Cannot trash filesystem roots or the agent state/trash directory")
        item_id = uuid4().hex
        item = root / item_id
        item.mkdir(mode=0o700)
        record = {"item_id": item_id, "original_path": str(source),
                  "deleted_at": datetime.now(timezone.utc).isoformat(), "kind": "symlink" if source.is_symlink() else "directory" if source.is_dir() else "file"}
        with atomic_output(item / "manifest.json") as temporary:
            temporary.write_text(json.dumps(record, ensure_ascii=False), "utf-8")
        try:
            _trash_move(executor, source, item / "content", private_destination=True)
            sync_directory(item)
        except Exception as exc:
            raise ToolError("trash_failed", "Move to agent trash failed; inspect source and item before retrying",
                            details={"item_id": item_id, "original_path": str(source), "cause": str(exc)}) from exc
        return {**record, "recoverable": True, "backend": "agent_trash"}
    item = root / kwargs["item_id"]
    if item.is_symlink() or not item.is_dir():
        raise FileNotFoundError(item)
    manifest = item / "manifest.json"
    if manifest.is_symlink() or manifest.stat().st_size > executor.limits.max_read_bytes:
        raise ToolError("invalid_state", "Invalid trash manifest")
    record = json.loads(manifest.read_text("utf-8"))
    if operation == "purge_trash_item":
        shutil.rmtree(item)
        return {"item_id": kwargs["item_id"], "purged": not item.exists()}
    destination = executor.resolve_path(kwargs.get("destination") or record["original_path"])
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    if not destination.parent.is_dir():
        raise FileNotFoundError(destination.parent)
    destination_identity, root_identity = _entry_identity(destination), root.resolve()
    if destination_identity == root_identity or root_identity in destination_identity.parents:
        raise ToolError("invalid_path", "Restore destination must be outside the agent trash")
    content = item / "content"
    # Publish without an overwrite race. Keep the recoverable source until the
    # copy has completed; a failed directory copy is explicitly partial.
    try:
        _trash_move(executor, content, destination)
    except Exception as exc:
        raise ToolError("restore_failed", "Restore did not complete; inspect destination and retained trash item before retrying",
                        details={"destination": str(destination), "item_id": kwargs["item_id"], "cause": str(exc)}) from exc
    shutil.rmtree(item)
    return {"item_id": kwargs["item_id"], "path": str(destination), "restored": os.path.lexists(destination)}


register_variants(register, "Recoverable trash", [
    ("trash_file", PathArgs, True, "Move a file or directory to the agent's durable trash and return its recovery ID."),
    ("list_trash", PageArgs, False, "List the agent trash, including original paths and recovery availability; not the OS recycle bin."),
    ("restore_from_trash", RestoreArgs, True, "Restore one agent-trash item to its original or explicit path without overwriting."),
    ("purge_trash_item", TrashItemArgs, True, "Permanently delete one explicitly identified item from agent trash."),
], _trash)


class ShareArgs(SystemArgs):
    source: str = Field(min_length=1, description="Device or share, e.g. //server/share; credentials must not be embedded")
    mount_point: str
    filesystem: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+$")
    options: list[str] = Field(default_factory=list, description="Native mount options; never passwords")


def _volumes(executor, operation, **kwargs):
    if operation == "disk_usage":
        target = executor.resolve_path(kwargs["path"])
        usage = shutil.disk_usage(target)
        return {"path": str(target), "total": usage.total, "used": usage.used, "free": usage.free}
    if operation == "list_disks":
        if sys.platform == "darwin":
            import plistlib
            return plistlib.loads(native(executor, ["diskutil", "list", "-plist"], binary=True))
        if os.name == "nt":
            return powershell(executor, "Get-CimInstance Win32_DiskDrive | Select-Object DeviceID,Model,Size,Status | ConvertTo-Json -Depth 4")
        result = native(executor, ["lsblk", "--json", "--bytes", "--output", "NAME,PATH,SIZE,TYPE,FSTYPE,MOUNTPOINT"])
        return json.loads(result["stdout"])
    if operation == "list_mounts":
        if os.name == "nt":
            return powershell(executor, "Get-CimInstance Win32_LogicalDisk | Select-Object DeviceID,VolumeName,FileSystem,Size,FreeSpace,ProviderName | ConvertTo-Json -Depth 4")
        if sys.platform == "darwin":
            return native(executor, ["mount"])
        result = native(executor, ["findmnt", "--json", "--output", "TARGET,SOURCE,FSTYPE,OPTIONS"])
        return json.loads(result["stdout"])
    if operation == "share_status":
        target = executor.resolve_path(kwargs["path"])
        return {"path": str(target), "exists": target.exists(), "is_mount": os.path.ismount(target),
                "accessible": os.access(target, os.R_OK), "usage": _volumes(executor, "disk_usage", path=str(target)) if target.exists() else None}
    if os.name == "nt":
        raise ToolError("unsupported_platform", "Share mounting backend is POSIX; configure Windows shares externally")
    target = executor.resolve_path(kwargs.get("mount_point") or kwargs.get("path"))
    if operation == "unmount_share":
        result = native(executor, ["umount", str(target)])
        return {"mount_point": str(target), "mounted": os.path.ismount(target), **result}
    source = kwargs["source"]
    if source.startswith("-") or "\0" in source or re.search(r"(?i)(password|passwd|credentials)=|[^/]+:[^/]+@", source):
        raise ToolError("invalid_source", "Mount source cannot be an option or contain embedded credentials")
    options = kwargs["options"]
    if any(re.search(r"(?i)(password|passwd|pass|credentials)=", option) or "\0" in option for option in options):
        raise ToolError("invalid_options", "Use preconfigured OS credential storage rather than mount password options")
    argv = ["mount"]
    if kwargs.get("filesystem"):
        argv += ["-t", kwargs["filesystem"]]
    if options:
        argv += ["-o", ",".join(options)]
    argv += [source, str(target)]
    result = native(executor, argv)
    return {"mount_point": str(target), "mounted": os.path.ismount(target), **result}


register_variants(register, "Disks and shares", [
    ("list_disks", EmptyArgs, False, "List native disk devices using diskutil, lsblk or Windows CIM."),
    ("disk_usage", PathArgs, False, "Read total, used and free bytes for the filesystem containing a path."),
    ("list_mounts", EmptyArgs, False, "List mounted filesystems and network volumes observed by the OS."),
    ("mount_share", ShareArgs, True, "Mount a POSIX share/device using existing privileges and OS-configured credentials."),
    ("unmount_share", PathArgs, True, "Unmount one explicit POSIX mount point; never forces busy unmounts."),
    ("share_status", PathArgs, False, "Check existence, mount state, read access and disk capacity for a mount path."),
], _volumes, available={name: _platform_availability(name) for name in (
    "list_disks", "disk_usage", "list_mounts", "mount_share", "unmount_share", "share_status")})


class ApplicationArgs(SystemArgs):
    application: str = Field(min_length=1, description="Application name or executable path")


class OpenApplicationArgs(ApplicationArgs):
    arguments: list[str] = Field(default_factory=list)


class CloseApplicationArgs(SystemArgs):
    pid: int = Field(ge=2)
    force: bool = False


class URLArgs(SystemArgs):
    url: str


class AssociationArgs(SystemArgs):
    file_type: str = Field(min_length=1, description="Linux MIME type or macOS file extension/UTI")


class SetAssociationArgs(AssociationArgs):
    application: str = Field(min_length=1, description="Linux .desktop ID or macOS application bundle ID")


def _applications(executor, operation, **kwargs):
    if operation == "list_applications":
        if sys.platform == "darwin":
            roots = [Path("/Applications"), Path("/System/Applications"), Path.home() / "Applications"]
            apps = []
            for root in roots:
                for app in [*root.glob("*.app"), *root.glob("*/*.app")]:
                    apps.append({"name": app.stem, "path": str(app)})
                    if len(apps) >= executor.limits.max_entries:
                        return page(apps, **kwargs)
            return page(sorted(apps, key=lambda item: item["name"]), **kwargs)
        if os.name == "nt":
            return powershell(executor, "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Depth 3")
        paths = [Path("/usr/share/applications"), Path.home() / ".local/share/applications"]
        apps = [{"name": p.stem, "path": str(p)} for root in paths for p in root.glob("*.desktop")]
        return page(apps[:executor.limits.max_entries], **kwargs)
    if operation == "application_status":
        if os.name == "nt":
            return powershell(executor, "@(Get-Process | Where-Object { $_.ProcessName -eq $data.name } | Select-Object Id,ProcessName,Responding) | ConvertTo-Json -Depth 3", {"name": Path(kwargs["application"]).stem})
        result = native(executor, ["ps", "-axo", "pid=,comm="])
        name = kwargs["application"].casefold()
        matches = []
        for line in result["stdout"].splitlines():
            fields = line.strip().split(None, 1)
            if len(fields) == 2 and (fields[1].casefold() == name or Path(fields[1]).name.casefold() == name):
                matches.append({"pid": int(fields[0]), "command": fields[1]})
        return {"running": bool(matches), "processes": matches, "truncated": result["truncated"]}
    if operation == "close_application":
        pid = kwargs["pid"]
        if pid == os.getpid():
            raise ToolError("invalid_pid", "Cannot terminate the agent executor itself")
        if os.name == "nt":
            result = native(executor, ["taskkill", "/PID", str(pid), *(["/F"] if kwargs["force"] else [])])
        else:
            os.kill(pid, signal.SIGKILL if kwargs["force"] else signal.SIGTERM)
            result = {"signal_sent": True}
        return {"pid": pid, **result, "termination_verified": False}
    if operation == "open_application":
        application = kwargs["application"]
        if sys.platform == "darwin":
            return native(executor, ["open", "-a", application, "--args", *kwargs["arguments"]])
        command = executable(executor, application) or str(executor.resolve_path(application))
        process = subprocess.Popen([command, *kwargs["arguments"]], cwd=executor.working_dir, env=executor.environment,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"pid": process.pid, "launched": True, "ui_verified": False}
    if operation in {"open_file", "open_url"}:
        if operation == "open_file":
            target = executor.resolve_path(kwargs["path"])
            if not target.exists():
                raise FileNotFoundError(target)
            value = str(target)
        else:
            value = kwargs["url"]
            parsed = urlsplit(value)
            if parsed.scheme not in {"http", "https", "mailto"} or "\0" in value:
                raise ToolError("invalid_url", "Allowed URL schemes are http, https and mailto")
        if os.name == "nt":
            os.startfile(value)
            return {"opened": value, "ui_verified": False}
        return {"opened": value, **native(executor, ["open" if sys.platform == "darwin" else "xdg-open", value])}
    file_type = kwargs["file_type"]
    if file_type.startswith("-"):
        raise ToolError("invalid_type", "File type cannot start with a dash")
    if sys.platform == "darwin":
        argv = ["duti", "-x", file_type.lstrip(".")] if operation == "get_file_association" else ["duti", "-s", kwargs["application"], file_type, "all"]
    elif sys.platform.startswith("linux"):
        argv = ["xdg-mime", "query", "default", file_type] if operation == "get_file_association" else ["xdg-mime", "default", kwargs["application"], file_type]
    else:
        raise ToolError("unsupported_platform", "File associations are supported through duti on macOS or xdg-mime on Linux")
    return native(executor, argv)


register_variants(register, "Applications", [
    ("list_applications", PageArgs, False, "List applications registered in native desktop application locations."),
    ("application_status", ApplicationArgs, False, "Find running processes by exact application/process name."),
    ("open_application", OpenApplicationArgs, True, "Launch a named application with literal arguments; does not certify its UI is ready."),
    ("open_file", PathArgs, True, "Open an existing file using its default desktop application."),
    ("open_url", URLArgs, True, "Open an HTTP, HTTPS or mailto URL with its registered desktop application."),
    ("close_application", CloseApplicationArgs, True, "Request termination of one explicit PID; optional force sends a hard termination."),
    ("get_file_association", AssociationArgs, False, "Read file association using macOS duti or Linux xdg-mime."),
    ("set_file_association", SetAssociationArgs, True, "Set file association using macOS duti or Linux xdg-mime."),
], _applications, available={name: _platform_availability(name) for name in (
    "list_applications", "application_status", "open_application", "open_file", "open_url", "close_application",
    "get_file_association", "set_file_association")})


class ClipboardWriteArgs(SystemArgs):
    text: str


def _clipboard(executor, operation, **kwargs):
    if operation == "clipboard_formats":
        if os.name == "nt":
            return powershell(executor, "Add-Type -AssemblyName System.Windows.Forms; $obj=[System.Windows.Forms.Clipboard]::GetDataObject(); $formats=@(); if($obj){$formats=@($obj.GetFormats())}; ConvertTo-Json -InputObject $formats")
        if sys.platform == "darwin":
            result = native(executor, ["osascript", "-e", "clipboard info"])
            return {"native_formats": result["stdout"].strip(), "text_operations_supported": True}
        argv = ["wl-paste", "--list-types"] if executor.environment.get("WAYLAND_DISPLAY") and executable(executor, "wl-paste") else ["xclip", "-selection", "clipboard", "-out", "-target", "TARGETS"]
        result = native(executor, argv)
        return {"formats": result["stdout"].splitlines(), "truncated": result["truncated"]}
    writing = operation != "clipboard_read"
    value = kwargs.get("text", "")
    if len(value.encode("utf-8")) > executor.limits.max_write_bytes:
        raise ToolError("limit_exceeded", "Clipboard text exceeds write limit")
    if os.name == "nt":
        return powershell(executor, "Set-Clipboard -Value $data.text" if writing else "$v=Get-Clipboard -Raw; @{text=[string]$v} | ConvertTo-Json", {"text": value})
    if sys.platform == "darwin":
        argv = ["pbcopy" if writing else "pbpaste"]
    elif executor.environment.get("WAYLAND_DISPLAY") and executable(executor, "wl-copy" if writing else "wl-paste"):
        argv = ["wl-copy"] if writing else ["wl-paste", "--no-newline"]
    else:
        argv = ["xclip", "-selection", "clipboard", "-in" if writing else "-out"]
    result = native(executor, argv, stdin=value if writing else None)
    return {"written": True, "characters": len(value)} if writing else {"text": result["stdout"], "truncated": result["truncated"]}


register_variants(register, "Clipboard", [
    ("clipboard_read", EmptyArgs, False, "Read text from the current desktop clipboard; requires an accessible GUI session."),
    ("clipboard_write", ClipboardWriteArgs, True, "Write literal UTF-8 text to the current desktop clipboard."),
    ("clipboard_clear", EmptyArgs, True, "Clear the current text clipboard by writing an empty value."),
    ("clipboard_formats", EmptyArgs, False, "Inspect native formats currently present in the desktop clipboard; read/write tools handle text."),
], _clipboard, available={name: _platform_availability(name) for name in (
    "clipboard_read", "clipboard_write", "clipboard_clear", "clipboard_formats")})

# Platform-specific resource families are separated to keep this module reviewable.
from . import platform_services as _services  # noqa: E402,F401
from . import platform_operations as _operations  # noqa: E402,F401
