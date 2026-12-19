"""Bounded file content operations; all mutations publish a complete file."""
from __future__ import annotations

import base64
import codecs
import json
import fnmatch
import hashlib
import os
import stat
from pathlib import Path
from typing import Literal

from pydantic import Field

from ..catalog import register
from ..common import ToolError, atomic_output, hash_path
from ..schemas import PathArgs, SystemArgs


class ReadTextArgs(PathArgs):
    encoding: str = "utf-8-sig"
    max_bytes: int | None = Field(default=None, ge=1)


class ReadBytesArgs(PathArgs):
    offset: int = Field(default=0, ge=0)
    length: int | None = Field(default=None, ge=1)


class LinesArgs(PathArgs):
    offset: int = Field(default=0, ge=0, description="Zero-based line offset")
    limit: int = Field(default=100, ge=1)
    encoding: str = "utf-8-sig"


class TailArgs(PathArgs):
    lines: int = Field(default=50, ge=1)
    encoding: str = "utf-8"


class WriteTextArgs(PathArgs):
    text: str
    encoding: str = "utf-8"
    overwrite: bool = False
    expected_hash: str | None = None


class WriteBytesArgs(PathArgs):
    data_base64: str
    overwrite: bool = False
    expected_hash: str | None = None


class AppendArgs(PathArgs):
    text: str
    encoding: str = "utf-8"
    create: bool = True
    expected_hash: str | None = None


class FindArgs(PathArgs):
    text: str = Field(min_length=1, description="Literal text to find; not a regular expression")
    glob: str = "*"
    recursive: bool = True
    case_sensitive: bool = True
    encoding: str = "utf-8-sig"
    max_matches: int = Field(default=100, ge=1)


class ReplaceArgs(PathArgs):
    old: str = Field(min_length=1)
    new: str
    count: int | None = Field(default=None, ge=1)
    expected_count: int | None = Field(default=None, ge=0)
    encoding: str = "utf-8"
    expected_hash: str | None = None


class Replacement(SystemArgs):
    old: str = Field(min_length=1)
    new: str
    expected_count: int = Field(default=1, ge=1)


class PatchArgs(PathArgs):
    replacements: list[Replacement] = Field(min_length=1)
    encoding: str = "utf-8"
    expected_hash: str | None = None


class EncodingArgs(PathArgs):
    sample_bytes: int = Field(default=65536, ge=4)


class ConvertArgs(PathArgs):
    destination: str
    source_encoding: str
    target_encoding: str = "utf-8"
    overwrite: bool = False
    expected_hash: str | None = None


class LineEndingArgs(PathArgs):
    newline: Literal["lf", "crlf", "cr"] = "lf"
    encoding: str = "utf-8"
    expected_hash: str | None = None


def _regular(executor, path):
    target = executor.resolve_path(path)
    if target.is_symlink():
        raise ToolError("SymlinkNotAllowed", "Content operations require a regular file, not a symbolic link")
    if not target.is_file():
        raise ToolError("NotAFile", f"Not a regular file: {target}")
    return target


def _read(executor, path, max_bytes=None):
    target = _regular(executor, path)
    maximum = min(max_bytes or executor.limits.max_read_bytes, executor.limits.max_read_bytes)
    if target.stat().st_size > maximum:
        raise ToolError("ReadLimitExceeded", f"File exceeds the {maximum}-byte read limit; use read_bytes or read_lines")
    with target.open("rb") as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise ToolError("ReadLimitExceeded", f"File exceeds the {maximum}-byte read limit; use read_bytes or read_lines")
    return target, data


def _write(executor, path, data, *, overwrite=False, expected_hash=None):
    with executor.lock:
        return _write_locked(executor, path, data, overwrite=overwrite, expected_hash=expected_hash)


def _write_locked(executor, path, data, *, overwrite=False, expected_hash=None):
    if len(data) > executor.limits.max_write_bytes:
        raise ToolError("WriteLimitExceeded", "Encoded content exceeds max_write_bytes")
    target = executor.resolve_path(path)
    if target.is_symlink():
        raise ToolError("SymlinkNotAllowed", "Cannot replace a symbolic link through a content tool")
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
    with atomic_output(target, overwrite=overwrite, expected_hash=expected_hash) as temporary:
        temporary.write_bytes(data)
        if mode is not None:
            temporary.chmod(mode)
    with executor.lock:
        owned = executor.state.get("temporary_paths", {}).get(str(target))
        if owned is not None and not owned["directory"]:
            info = target.stat()
            owned.update(device=info.st_dev, inode=info.st_ino)
    return {"path": str(target), "bytes": len(data), "sha256": hash_path(target)}


@register("Content", "system_read_text", ReadTextArgs)
def read_text(executor, path, encoding="utf-8-sig", max_bytes=None):
    """Read a complete text file within the read limit; strict decoding never silently drops bytes."""
    target, data = _read(executor, path, max_bytes)
    return {"path": str(target), "text": data.decode(encoding), "encoding": encoding, "bytes": len(data), "complete": True}


@register("Content", "system_read_bytes", ReadBytesArgs)
def read_bytes(executor, path, offset=0, length=None):
    """Read a bounded byte page, returning base64 and the next byte offset."""
    target = _regular(executor, path)
    maximum = min(length or executor.limits.max_read_bytes, executor.limits.max_read_bytes)
    with target.open("rb") as stream:
        stream.seek(offset)
        data = stream.read(maximum)
        has_more = bool(stream.read(1))
        size = os.fstat(stream.fileno()).st_size
    return {"path": str(target), "offset": offset, "bytes": len(data), "data_base64": base64.b64encode(data).decode("ascii"), "total_bytes": size, "next_offset": offset + len(data) if has_more else None, "complete": not has_more}


@register("Content", "system_read_lines", LinesArgs)
def read_lines(executor, path, offset=0, limit=100, encoding="utf-8-sig"):
    """Read a bounded page of lines; offsets count physical lines including blank ones."""
    target = _regular(executor, path)
    if limit > executor.limits.max_entries or offset > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "Line offset and limit must not exceed max_entries; use byte pages for larger files")
    lines, used, scanned, has_more = [], 0, 0, False
    # TextIO performs newline/encoding boundaries correctly, unlike arbitrary byte slicing.
    with target.open("r", encoding=encoding, newline="") as stream:
        for index in range(offset + limit + 1):
            line = stream.readline(executor.limits.max_read_bytes + 1)
            if not line:
                break
            size = len(line.encode(encoding))
            if size > executor.limits.max_read_bytes:
                raise ToolError("ReadLimitExceeded", "A line exceeds max_read_bytes; use read_bytes")
            scanned += size
            if scanned > executor.limits.max_read_bytes:
                if index < offset or not lines:
                    raise ToolError("ReadLimitExceeded", "Line offset requires scanning beyond max_read_bytes; use read_bytes")
                has_more = True
                break
            if index < offset:
                continue
            if len(lines) == limit or used + size > executor.limits.max_read_bytes:
                has_more = True
                break
            lines.append(line)
            used += size
    return {"path": str(target), "lines": lines, "offset": offset, "next_offset": offset + len(lines) if has_more else None, "complete": not has_more}


@register("Content", "system_tail_file", TailArgs)
def tail_file(executor, path, lines=50, encoding="utf-8"):
    """Read final lines from a bounded byte window; supports UTF-8 and single-byte encodings."""
    if lines > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "lines exceeds max_entries")
    codec = codecs.lookup(encoding).name
    if codec.startswith(("utf-16", "utf-32")):
        raise ToolError("UnsupportedEncoding", "tail_file requires UTF-8 or a single-byte encoding; use read_lines for UTF-16/32")
    target = _regular(executor, path)
    with target.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        start = max(0, size - executor.limits.max_read_bytes)
        stream.seek(start)
        data = stream.read(executor.limits.max_read_bytes)
    if start:
        # Drop the incomplete leading line, including any partial UTF-8 character.
        cut = data.find(b"\n")
        data = data[cut + 1:] if cut >= 0 else b""
    decoded = data.decode(encoding).splitlines(keepends=True)
    complete = start == 0 or len(decoded) >= lines
    return {"path": str(target), "lines": decoded[-lines:], "requested_lines": lines, "complete": complete, "window_start": start}


@register("Content", "system_write_text", WriteTextArgs, mutates=True)
def write_text(executor, path, text, encoding="utf-8", overwrite=False, expected_hash=None):
    """Atomically write text; an existing target requires overwrite=True."""
    return _write(executor, path, text.encode(encoding), overwrite=overwrite, expected_hash=expected_hash)


@register("Content", "system_write_bytes", WriteBytesArgs, mutates=True)
def write_bytes(executor, path, data_base64, overwrite=False, expected_hash=None):
    """Atomically write strictly validated base64 bytes."""
    if len(data_base64) > ((executor.limits.max_write_bytes + 2) // 3) * 4:
        raise ToolError("WriteLimitExceeded", "Base64 input exceeds max_write_bytes")
    return _write(executor, path, base64.b64decode(data_base64, validate=True), overwrite=overwrite, expected_hash=expected_hash)


@register("Content", "system_append_text", AppendArgs, mutates=True)
def append_text(executor, path, text, encoding="utf-8", create=True, expected_hash=None):
    """Atomically append encoded text, preserving existing bytes; total file size is bounded. For .jsonl/.ndjson every appended line must be valid JSON (prefer system_append_jsonl)."""
    target = executor.resolve_path(path)
    if target.suffix.lower() in {".jsonl", ".ndjson"}:
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                json.loads(line)
            except ValueError as error:
                raise ToolError("InvalidJSONL", f"Appended line {number} is not valid JSON ({error}); "
                                "use system_append_jsonl with the record as an object") from error
    if not target.exists():
        if not create:
            raise FileNotFoundError(target)
        return _write(executor, path, text.encode(encoding), expected_hash=expected_hash)
    target = _regular(executor, path)
    addition = text.encode(encoding)
    codec = codecs.lookup(encoding).name
    if codec == "utf-8-sig":
        addition = text.encode("utf-8")
    elif codec in {"utf-16", "utf-32"}:
        with target.open("rb") as stream:
            marker = stream.read(4)
        known = ((codecs.BOM_UTF32_LE, "utf-32-le"), (codecs.BOM_UTF32_BE, "utf-32-be")) if codec == "utf-32" else ((codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"))
        chosen = next((name for bom, name in known if marker.startswith(bom)), None)
        if chosen is None:
            raise ToolError("EncodingMismatch", "Appending UTF-16/32 requires a matching byte order mark")
        addition = text.encode(chosen)
    if target.stat().st_size + len(addition) > executor.limits.max_write_bytes:
        raise ToolError("WriteLimitExceeded", "Resulting file exceeds max_write_bytes")
    # Capture a baseline so a concurrent writer cannot be overwritten silently.
    baseline = expected_hash or hash_path(target)
    mode = stat.S_IMODE(target.stat().st_mode)
    with executor.lock, atomic_output(target, overwrite=True, expected_hash=baseline) as temporary:
        with target.open("rb") as source, temporary.open("wb") as destination:
            copied = 0
            while block := source.read(1024 * 1024):
                copied += len(block)
                if copied + len(addition) > executor.limits.max_write_bytes:
                    raise ToolError("WriteLimitExceeded", "Source grew beyond max_write_bytes")
                destination.write(block)
            destination.write(addition)
        temporary.chmod(mode)
    with executor.lock:
        owned = executor.state.get("temporary_paths", {}).get(str(target))
        if owned is not None and not owned["directory"]:
            info = target.stat()
            owned.update(device=info.st_dev, inode=info.st_ino)
    return {"path": str(target), "appended_bytes": len(addition), "bytes": target.stat().st_size, "sha256": hash_path(target)}


@register("Content", "system_find_in_files", FindArgs)
def find_in_files(executor, path, text, glob="*", recursive=True, case_sensitive=True, encoding="utf-8-sig", max_matches=100):
    """Find literal text in bounded regular files; report skipped files and incomplete searches explicitly."""
    root = executor.resolve_path(path)
    if root.is_symlink():
        raise ToolError("SymlinkNotAllowed", "Search root cannot be a symbolic link")
    if not root.exists():
        raise FileNotFoundError(root)
    maximum = min(max_matches, executor.limits.max_entries)
    needle = text if case_sensitive else text.casefold()
    matches, skipped, visited, complete, scanned_bytes = [], [], 0, True, 0
    if root.is_file():
        candidates = iter([root])
    else:
        def files():
            def fail(error):
                raise error
            for parent, dirs, filenames in os.walk(root, followlinks=False, onerror=fail):
                dirs[:] = sorted(name for name in dirs if not (Path(parent) / name).is_symlink())
                for name in sorted(filenames):
                    if fnmatch.fnmatch(name, glob):
                        yield Path(parent) / name
                if not recursive:
                    break
        candidates = files()
    for candidate in candidates:
        if visited >= executor.limits.max_entries:
            complete = False
            break
        visited += 1
        if scanned_bytes >= executor.limits.max_read_bytes:
            complete = False
            break
        try:
            _, data = _read(executor, str(candidate), executor.limits.max_read_bytes - scanned_bytes)
            scanned_bytes += len(data)
            content = data.decode(encoding)
        except (OSError, UnicodeError, ToolError) as error:
            skipped.append({"path": str(candidate), "error": str(error)})
            complete = False
            continue
        for line_number, line in enumerate(content.splitlines(), 1):
            if needle in (line if case_sensitive else line.casefold()):
                matches.append({"path": str(candidate), "line": line_number, "text": line[:2000], "text_truncated": len(line) > 2000})
                if len(matches) >= maximum:
                    complete = False
                    break
        if len(matches) >= maximum:
            break
    return {"matches": matches, "files_examined": visited, "skipped": skipped[:100], "skipped_count": len(skipped), "complete": complete}


@register("Content", "system_replace_in_file", ReplaceArgs, mutates=True)
def replace_in_file(executor, path, old, new, count=None, expected_count=None, encoding="utf-8", expected_hash=None):
    """Replace literal text atomically, optionally requiring an exact occurrence count."""
    target, data = _read(executor, path)
    source = data.decode(encoding)
    occurrences = source.count(old)
    if expected_count is not None and occurrences != expected_count:
        raise ToolError("PreconditionFailed", f"Expected {expected_count} occurrences; found {occurrences}")
    changed = source.replace(old, new, count if count is not None else -1)
    baseline = expected_hash or hashlib.sha256(data).hexdigest()
    result = _write(executor, target, changed.encode(encoding), overwrite=True, expected_hash=baseline)
    result["replacements"] = min(count, occurrences) if count is not None else occurrences
    return result


@register("Content", "system_patch_file", PatchArgs, mutates=True)
def patch_file(executor, path, replacements, encoding="utf-8", expected_hash=None):
    """Apply ordered exact-text replacements with expected counts; publish only if every replacement validates."""
    target, data = _read(executor, path)
    if len(replacements) > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "Too many replacements")
    result = data.decode(encoding)
    for replacement in replacements:
        item = replacement if isinstance(replacement, Replacement) else Replacement.model_validate(replacement)
        actual = result.count(item.old)
        if actual != item.expected_count:
            raise ToolError("PreconditionFailed", f"Expected {item.expected_count} occurrences; found {actual}")
        result = result.replace(item.old, item.new)
        if len(result.encode(encoding)) > executor.limits.max_write_bytes:
            raise ToolError("WriteLimitExceeded", "Patched content exceeds max_write_bytes")
    baseline = expected_hash or hashlib.sha256(data).hexdigest()
    output = _write(executor, target, result.encode(encoding), overwrite=True, expected_hash=baseline)
    output["operations"] = len(replacements)
    return output


@register("Content", "system_detect_encoding", EncodingArgs)
def detect_encoding(executor, path, sample_bytes=65536):
    """Detect Unicode BOM or validate sampled UTF-8; other encodings are reported as unknown, never guessed."""
    target = _regular(executor, path)
    maximum = min(sample_bytes, executor.limits.max_read_bytes)
    with target.open("rb") as stream:
        data = stream.read(maximum)
        more = bool(stream.read(1))
    for marker, encoding in ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"), (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"), (codecs.BOM_UTF8, "utf-8-sig")):
        if data.startswith(marker):
            return {"path": str(target), "encoding": encoding, "basis": "byte_order_mark", "sampled_bytes": len(data), "whole_file_checked": False}
    try:
        codecs.getincrementaldecoder("utf-8")().decode(data, final=not more)
        encoding, basis = "utf-8", "sample_decodes_as_utf8; ASCII is compatible with other encodings too"
    except UnicodeDecodeError:
        encoding, basis = None, "No recognized Unicode BOM and sample is not valid UTF-8"
    return {"path": str(target), "encoding": encoding, "basis": basis, "sampled_bytes": len(data), "whole_file_checked": not more}


@register("Content", "system_convert_encoding", ConvertArgs, mutates=True)
def convert_encoding(executor, path, destination, source_encoding, target_encoding="utf-8", overwrite=False, expected_hash=None):
    """Strictly transcode a bounded text file into an explicitly chosen destination."""
    _, data = _read(executor, path)
    return _write(executor, destination, data.decode(source_encoding).encode(target_encoding), overwrite=overwrite, expected_hash=expected_hash)


@register("Content", "system_inspect_encoding", EncodingArgs)
def inspect_encoding(executor, path, sample_bytes=65536):
    """Inspect Unicode encoding evidence and sampled line endings without guessing legacy encodings."""
    result = detect_encoding(executor, path, sample_bytes)
    target = _regular(executor, path)
    with target.open("rb") as stream:
        sample = stream.read(min(sample_bytes, executor.limits.max_read_bytes))
    encoding = result["encoding"]
    if encoding is not None:
        decoder = codecs.getincrementaldecoder(encoding)()
        text = decoder.decode(sample, final=False)
        crlf = text.count("\r\n")
        result["sample_line_endings"] = {"crlf": crlf, "lf": text.count("\n") - crlf, "cr": text.count("\r") - crlf}
    else:
        result["sample_line_endings"] = None
    return result


@register("Content", "system_normalize_line_endings", LineEndingArgs, mutates=True)
def normalize_line_endings(executor, path, newline="lf", encoding="utf-8", expected_hash=None):
    """Atomically normalize CRLF/LF/CR line endings without adding or removing a final line ending."""
    target, data = _read(executor, path)
    text = data.decode(encoding)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    chosen = {"lf": "\n", "crlf": "\r\n", "cr": "\r"}[newline]
    result = _write(executor, target, normalized.replace("\n", chosen).encode(encoding), overwrite=True, expected_hash=expected_hash or hashlib.sha256(data).hexdigest())
    return {**result, "newline": newline, "line_endings": normalized.count("\n")}
