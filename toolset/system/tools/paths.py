"""Path calculation, identity and discovery with bounded traversal."""
from __future__ import annotations

import fnmatch
import mimetypes
import os
import re
import stat
import sys
import unicodedata
from pathlib import Path, PureWindowsPath
from typing import Literal

from pydantic import Field

from ..catalog import register
from ..common import ToolError, bounded_walk, page, path_info
from ..schemas import PathArgs, SystemArgs


class ResolveArgs(PathArgs):
    follow_symlinks: bool = False


@register("Paths", "system_resolve_path", ResolveArgs)
def resolve_path(executor, path, follow_symlinks=False):
    """Resolve a local path and inspect it, its parent and the actual runtime base. No environment/shell expansion."""
    target = executor.resolve_path(path, follow_symlinks=follow_symlinks)
    return {**path_info(target), "parent": str(target.parent), "parent_is_dir": target.parent.is_dir(),
            "base_dir": str(executor.base_dir), "working_dir": str(executor.working_dir), "home_dir": str(Path.home())}


@register("Paths", "system_normalize_path", PathArgs)
def normalize_path(executor, path):
    """Normalize a host path lexically without following symbolic links."""
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = executor.working_dir / target
    return {"path": os.path.abspath(target)}


class JoinArgs(SystemArgs):
    parts: list[str] = Field(min_length=1)


@register("Paths", "system_join_path", JoinArgs)
def join_path(executor, parts):
    """Join path components; absolute subsequent components reset the preceding prefix."""
    return {"path": str(executor.resolve_path(Path(*parts)))}


@register("Paths", "system_split_path", PathArgs)
def split_path(executor, path):
    """Return path anchor, parent, filename, stem, suffixes and components."""
    target = executor.resolve_path(path)
    return {"path": str(target), "anchor": target.anchor, "parent": str(target.parent),
            "name": target.name, "stem": target.stem, "suffix": target.suffix, "suffixes": target.suffixes,
            "parts": target.parts}


class RelativeArgs(PathArgs):
    base: str


@register("Paths", "system_relative_path", RelativeArgs)
def relative_path(executor, path, base):
    """Calculate a relative path, including parent components when needed."""
    return {"path": os.path.relpath(executor.resolve_path(path), executor.resolve_path(base))}


class ValidateArgs(PathArgs):
    portable: bool = False


def _name_problems(name, portable):
    errors = []
    if "\x00" in name:
        errors.append("NUL character")
    if portable or os.name == "nt":
        if re.search(r'[<>:"|?*\x00-\x1f]', name) or name.endswith((" ", ".")):
            errors.append("Windows-incompatible characters or trailing dot/space")
        if PureWindowsPath(name).is_reserved():
            errors.append("Windows-reserved filename")
    return errors


@register("Paths", "system_validate_path", ValidateArgs)
def validate_path(executor, path, portable=False):
    """Check path component syntax; filesystem permissions/length support are determined by actual operations."""
    target = executor.resolve_path(path)
    errors = [{"component": part, "problems": _name_problems(part, portable)}
              for part in target.parts[1:] if _name_problems(part, portable)]
    return {"path": str(target), "valid_syntax": not errors, "errors": errors,
            "exists": target.exists(), "parent_exists": target.parent.is_dir()}


class FilenameArgs(SystemArgs):
    name: str = Field(min_length=1)
    replacement: str = "_"


@register("Paths", "system_sanitize_filename", FilenameArgs)
def sanitize_filename(executor, name, replacement="_"):
    """Produce a portable filename, replacing reserved characters and normalizing Unicode to NFC."""
    if not replacement or re.search(r'[<>:"/\\|?*\x00-\x1f]', replacement):
        raise ValueError("Replacement must contain only filename-safe characters")
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', lambda _: replacement, unicodedata.normalize("NFC", name)).rstrip(" .")
    if not cleaned or PureWindowsPath(cleaned).is_reserved():
        cleaned = replacement + cleaned
    return {"name": cleaned, "changed": cleaned != name}


def unique_path_value(target):
    if not os.path.lexists(target):
        return target
    for index in range(1, 10001):
        candidate = target.with_name(f"{target.stem} ({index}){target.suffix}")
        if not os.path.lexists(candidate):
            return candidate
    raise ToolError("NameExhausted", "Unable to find a unique destination name")


@register("Paths", "system_unique_path", PathArgs)
def unique_path(executor, path):
    """Suggest a currently unused filename; the later create operation must still enforce collision policy."""
    return {"path": str(unique_path_value(executor.resolve_path(path))), "reserved": False}


class KnownFolderArgs(SystemArgs):
    folder: Literal["home", "desktop", "documents", "downloads", "pictures", "music", "videos", "temp"]


@register("Paths", "system_known_folder", KnownFolderArgs)
def known_folder(executor, folder):
    """Resolve a runtime user's known folder and report whether it exists; never create guessed directories."""
    import tempfile
    names = {"desktop": "Desktop", "documents": "Documents", "downloads": "Downloads",
             "pictures": "Pictures", "music": "Music", "videos": "Movies" if sys.platform == "darwin" else "Videos"}
    if folder == "temp":
        target, source = Path(tempfile.gettempdir()), "tempfile"
    elif folder == "home":
        target, source = Path.home(), "runtime_home"
    elif os.name == "nt":
        import winreg
        keys = {"desktop": "Desktop", "documents": "Personal", "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
                "pictures": "My Pictures", "music": "My Music", "videos": "My Video"}
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            value, _ = winreg.QueryValueEx(key, keys[folder])
        target, source = Path(os.path.expandvars(value)), "windows_user_shell_folders"
    else:
        target, source = Path.home() / names[folder], "conventional_path"
        xdg = Path(executor.environment.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "user-dirs.dirs"
        if xdg.is_file():
            key = f"XDG_{folder.upper()}_DIR"
            for line in xdg.read_text(encoding="utf-8").splitlines():
                match = re.fullmatch(rf'{key}="([^"]*)"', line.strip())
                if match:
                    target = Path(match[1].replace("$HOME", str(Path.home())))
                    source = "xdg_user_dirs"
                    break
    return {**path_info(target), "source": source}


class ComparePathArgs(SystemArgs):
    first: str
    second: str


@register("Paths", "system_compare_paths", ComparePathArgs)
def compare_paths(executor, first, second):
    """Compare lexical paths, resolved paths and filesystem identity when both exist."""
    a, b = executor.resolve_path(first), executor.resolve_path(second)
    return {"first": str(a), "second": str(b), "lexically_equal": a == b,
            "resolved_equal": a.resolve() == b.resolve(),
            "same_file": os.path.samefile(a, b) if a.exists() and b.exists() else None}


@register("Discovery", "system_path_exists", PathArgs)
def path_exists(executor, path):
    """Check target existence and distinguish a broken symlink from an absent path."""
    target = executor.resolve_path(path)
    return {"path": str(target), "exists": target.exists(), "lexists": os.path.lexists(target), "is_symlink": target.is_symlink()}


@register("Discovery", "system_path_info", PathArgs)
def inspect_path(executor, path):
    """Inspect file type, size, timestamps, inode and symlink target."""
    return path_info(executor.resolve_path(path))


class ListArgs(PathArgs):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=10000)
    include_hidden: bool = True


def _entries(executor, path, recursive, max_depth, follow_symlinks, include_hidden):
    root = executor.resolve_path(path)
    if recursive:
        candidates = bounded_walk(root, max_entries=executor.limits.max_entries, max_depth=max_depth,
                                  follow_symlinks=follow_symlinks)
    else:
        candidates = root.iterdir()
    found = []
    for target in candidates:
        if len(found) >= executor.limits.max_entries:
            raise ToolError("EntryLimit", "Directory exceeds configured entry limit; narrow the search")
        if include_hidden or not any(part.startswith(".") for part in target.relative_to(root).parts):
            found.append(target)
    return sorted(found, key=lambda target: str(target))


@register("Discovery", "system_list_directory", ListArgs)
def list_directory(executor, path, offset=0, limit=100, include_hidden=True):
    """List immediate children in stable lexical order, paginated with next_offset."""
    entries = _entries(executor, path, False, 1, False, include_hidden)
    result = page(entries, offset, limit)
    result["items"] = [path_info(p) for p in result["items"]]
    return result


class WalkArgs(ListArgs):
    max_depth: int = Field(default=100, ge=1, le=1000)
    follow_symlinks: bool = False


@register("Discovery", "system_walk_directory", WalkArgs)
def walk_directory(executor, path, offset=0, limit=100, include_hidden=True, max_depth=100, follow_symlinks=False):
    """Inspect a bounded directory tree without following symlinks by default. Depth is an explicit selection boundary."""
    entries = _entries(executor, path, True, max_depth, follow_symlinks, include_hidden)
    result = page(entries, offset, limit)
    result["items"] = [path_info(p) for p in result["items"]]
    result["max_depth"] = max_depth
    return result


@register("Discovery", "system_directory_size", PathArgs)
def directory_size(executor, path):
    """Count regular-file bytes in a bounded tree, excluding symlink targets and duplicate hardlinks."""
    total = 0
    files = 0
    seen = set()
    for target in bounded_walk(executor.resolve_path(path), max_entries=executor.limits.max_entries):
        st = target.lstat()
        if stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) not in seen:
            seen.add((st.st_dev, st.st_ino))
            total += st.st_size
            files += 1
    return {"path": str(executor.resolve_path(path)), "bytes": total, "files": files}


class FindArgs(WalkArgs):
    pattern: str = "*"
    kind: Literal["any", "file", "directory", "symlink"] = "file"
    min_bytes: int | None = Field(default=None, ge=0)
    max_bytes: int | None = Field(default=None, ge=0)
    modified_after: float | None = None
    modified_before: float | None = None


def _find(executor, path, pattern, kind, min_bytes, max_bytes, modified_after, modified_before,
          include_hidden, max_depth, follow_symlinks):
    entries = _entries(executor, path, True, max_depth, follow_symlinks, include_hidden)
    found = []
    for target in entries:
        if not fnmatch.fnmatchcase(target.name, pattern):
            continue
        if kind == "file" and not target.is_file() or kind == "directory" and not target.is_dir() or kind == "symlink" and not target.is_symlink():
            continue
        st = target.lstat()
        if min_bytes is not None and st.st_size < min_bytes or max_bytes is not None and st.st_size > max_bytes:
            continue
        if modified_after is not None and st.st_mtime < modified_after or modified_before is not None and st.st_mtime > modified_before:
            continue
        found.append(path_info(target))
    return found


@register("Discovery", "system_find_files", FindArgs)
def find_files(executor, path, offset=0, limit=100, include_hidden=True, max_depth=100, follow_symlinks=False,
               pattern="*", kind="file", min_bytes=None, max_bytes=None, modified_after=None, modified_before=None):
    """Find entries by glob filename, type, size and modification timestamps; paginate using next_offset."""
    return page(_find(executor, path, pattern, kind, min_bytes, max_bytes, modified_after, modified_before,
                      include_hidden, max_depth, follow_symlinks), offset, limit)


@register("Discovery", "system_find_latest_file", FindArgs)
def find_latest_file(executor, path, offset=0, limit=100, include_hidden=True, max_depth=100, follow_symlinks=False,
                     pattern="*", kind="file", min_bytes=None, max_bytes=None, modified_after=None, modified_before=None):
    """Return the most recently modified matching entry, or null if no entry matches."""
    found = _find(executor, path, pattern, kind, min_bytes, max_bytes, modified_after, modified_before,
                  include_hidden, max_depth, follow_symlinks)
    return {"item": max(found, key=lambda value: (value["mtime_ns"], value["path"])) if found else None}


@register("Discovery", "system_detect_file_type", PathArgs)
def detect_file_type(executor, path):
    """Inspect common file signatures and extension MIME hints; a hint is not format validation."""
    target = executor.resolve_path(path)
    with target.open("rb") as stream:
        header = stream.read(32)
    magic = None
    for prefix, kind in [(b"%PDF-", "pdf"), (b"PK\x03\x04", "zip_container"), (b"\x89PNG\r\n\x1a\n", "png"),
                         (b"\xff\xd8\xff", "jpeg"), (b"\x1f\x8b", "gzip"), (b"SQLite format 3\x00", "sqlite")]:
        if header.startswith(prefix):
            magic = kind
            break
    mime, encoding = mimetypes.guess_type(target.name)
    return {"path": str(target), "signature_type": magic, "mime_hint": mime, "compression_hint": encoding,
            "validated": False}
