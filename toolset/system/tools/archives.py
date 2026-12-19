"""Archive operations with preflight validation and bounded extraction."""
from __future__ import annotations

import bz2
import gzip
import lzma
import os
import shutil
import stat
import tarfile
import tempfile
import zipfile
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import Field

from ..catalog import register
from ..common import ToolError, atomic_output, hash_path, page
from ..schemas import PathArgs, SystemArgs
from .content import _regular


class ArchiveReadArgs(PathArgs):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1)


class ArchiveCreateArgs(SystemArgs):
    sources: list[str] = Field(min_length=1)
    destination: str
    format: Literal["zip", "tar", "tar.gz", "tar.bz2", "tar.xz"] = "zip"
    overwrite: bool = False
    expected_hash: str | None = None


class ArchiveExtractArgs(PathArgs):
    destination: str = Field(description="New destination directory; existing destinations are rejected")
    max_expansion_ratio: float = Field(default=1000, gt=0)


class CompressionArgs(PathArgs):
    destination: str
    format: Literal["gzip", "bz2", "xz"] = "gzip"
    overwrite: bool = False
    expected_hash: str | None = None


class TestArchiveArgs(PathArgs):
    max_expansion_ratio: float = Field(default=1000, gt=0)


def _name(name):
    if not name or "\x00" in name or "\\" in name or ":" in name:
        raise ToolError("UnsafeArchive", f"Unsafe archive member name: {name!r}")
    relative = PurePosixPath(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise ToolError("UnsafeArchive", f"Archive member escapes its destination: {name!r}")
    if not relative.parts or any(part.rstrip(" .") != part for part in relative.parts):
        raise ToolError("UnsafeArchive", f"Ambiguous archive member name: {name!r}")
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if any(part.split(".")[0].upper() in reserved for part in relative.parts):
        raise ToolError("UnsafeArchive", f"Platform-reserved archive member: {name!r}")
    return relative.as_posix()


def _open_archive(executor, path):
    target = _regular(executor, path)
    if target.stat().st_size > executor.limits.max_archive_bytes:
        raise ToolError("ArchiveLimitExceeded", "Input archive exceeds max_archive_bytes")
    if zipfile.is_zipfile(target):
        return target, "zip", zipfile.ZipFile(target, "r")
    try:
        return target, "tar", tarfile.open(target, "r:*")
    except tarfile.TarError as error:
        raise ToolError("UnsupportedArchive", "Expected a readable ZIP or TAR archive") from error


def _members(executor, archive, kind, *, validate=False, ratio=1000):
    members, total, seen, file_names, aliases = [], 0, set(), set(), {}
    iterator = archive.infolist() if kind == "zip" else iter(archive)
    for item in iterator:
        if len(members) >= executor.limits.max_archive_members:
            raise ToolError("ArchiveLimitExceeded", "Archive exceeds max_archive_members")
        name = item.filename if kind == "zip" else item.name
        directory = item.is_dir() if kind == "zip" else item.isdir()
        size = item.file_size if kind == "zip" else item.size
        total += size
        if total > executor.limits.max_archive_bytes:
            raise ToolError("ArchiveLimitExceeded", "Expanded archive exceeds max_archive_bytes")
        info = {"name": name, "size": size, "is_directory": directory}
        if kind == "zip":
            info.update(compressed_size=item.compress_size, encrypted=bool(item.flag_bits & 1))
        else:
            info.update(is_link=item.issym() or item.islnk(), type=item.type.decode("ascii", errors="replace"))
        if validate:
            normalized = _name(name.rstrip("/"))
            folded = normalized.casefold()
            parts = PurePosixPath(normalized).parts
            for length in range(1, len(parts) + 1):
                prefix = "/".join(parts[:length])
                canonical = unicodedata.normalize("NFC", prefix).casefold()
                if canonical in aliases and aliases[canonical] != prefix:
                    raise ToolError("UnsafeArchive", f"Case/Unicode-colliding archive path: {name}")
                aliases[canonical] = prefix
            if folded in seen:
                raise ToolError("UnsafeArchive", f"Duplicate or case-colliding archive member: {name}")
            seen.add(folded)
            info["normalized"] = normalized
            if not directory:
                file_names.add(folded)
            if kind == "zip":
                mode = item.external_attr >> 16
                file_type = stat.S_IFMT(mode)
                if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
                    raise ToolError("UnsafeArchive", f"Links and special archive members are unsupported: {name}")
                if item.flag_bits & 1:
                    raise ToolError("EncryptedArchive", "Encrypted ZIP extraction is not supported")
                if size and size / max(item.compress_size, 1) > ratio:
                    raise ToolError("ArchiveExpansionLimit", f"Member exceeds max_expansion_ratio: {name}")
            elif not (item.isfile() or item.isdir()):
                raise ToolError("UnsafeArchive", f"Links and special TAR members are unsupported: {name}")
        members.append((item, info))
    if validate:
        for _, info in members:
            parts = PurePosixPath(info["normalized"]).parts
            if any("/".join(parts[:index]).casefold() in file_names for index in range(1, len(parts))):
                raise ToolError("UnsafeArchive", "An archive file is also an ancestor of another member")
    return members, total


def _copy_bounded(source, destination, budget):
    copied = 0
    while block := source.read(min(1024 * 1024, budget - copied + 1)):
        copied += len(block)
        if copied > budget:
            raise ToolError("ArchiveLimitExceeded", "Expanded data exceeds its permitted size")
        destination.write(block)
    return copied


@register("Archives", "system_list_archive", ArchiveReadArgs)
def list_archive(executor, path, offset=0, limit=100):
    """Inspect ZIP/TAR members without extracting; enforce member and expanded-size limits."""
    target, kind, archive = _open_archive(executor, path)
    if limit > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "limit exceeds max_entries")
    with archive:
        members, size = _members(executor, archive, kind)
    return {"path": str(target), "format": kind, "expanded_bytes": size, **page([info for _, info in members], offset, limit)}


def _sources(executor, sources, destination):
    entries, names, size = [], set(), 0
    for source in sources:
        root = executor.resolve_path(source)
        if root.is_symlink():
            raise ToolError("SymlinkNotAllowed", "Archive creation does not follow links")
        if not root.exists():
            raise FileNotFoundError(root)
        if destination == root or root.is_dir() and destination.is_relative_to(root):
            raise ValueError("Archive destination cannot be inside an archived source")
        def iterate():
            yield root
            if root.is_dir():
                def fail(error):
                    raise error
                for parent, dirs, files in os.walk(root, followlinks=False, onerror=fail):
                    relative = Path(parent).relative_to(root)
                    if len(relative.parts) > 100:
                        raise ToolError("EntryLimitExceeded", "Source directory nesting exceeds 100")
                    for name in sorted(dirs + files):
                        yield Path(parent) / name
        for entry in iterate():
            if len(entries) >= executor.limits.max_archive_members:
                raise ToolError("ArchiveLimitExceeded", "Sources exceed max_archive_members")
            if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
                raise ToolError("UnsupportedFileType", f"Only regular files/directories can be archived: {entry}")
            arcname = _name((Path(root.name) / entry.relative_to(root)).as_posix())
            if arcname.casefold() in names:
                raise ToolError("NameCollision", f"Duplicate archive name: {arcname}")
            names.add(arcname.casefold())
            size += entry.stat().st_size if entry.is_file() else 0
            if size > executor.limits.max_archive_bytes:
                raise ToolError("ArchiveLimitExceeded", "Source contents exceed max_archive_bytes")
            entries.append((entry, arcname))
    return entries, size


@register("Archives", "system_create_archive", ArchiveCreateArgs, mutates=True)
def create_archive(executor, sources, destination, format="zip", overwrite=False, expected_hash=None):
    """Create ZIP/TAR from regular files and directories; root names are retained and links are rejected."""
    target = executor.resolve_path(destination)
    entries, total = _sources(executor, sources, target)
    with atomic_output(target, overwrite=overwrite, expected_hash=expected_hash) as temporary:
        if format == "zip":
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                written = 0
                for entry, name in entries:
                    if entry.is_dir():
                        archive.writestr(name.rstrip("/") + "/", b"")
                    else:
                        with entry.open("rb") as source, archive.open(name, "w", force_zip64=True) as output:
                            written += _copy_bounded(source, output, executor.limits.max_archive_bytes - written)
        else:
            mode = {"tar": "w", "tar.gz": "w:gz", "tar.bz2": "w:bz2", "tar.xz": "w:xz"}[format]
            with tarfile.open(temporary, mode, dereference=False) as archive:
                written = 0
                for entry, name in entries:
                    member = archive.gettarinfo(str(entry), arcname=name)
                    if not (member.isfile() or member.isdir()):
                        raise ToolError("UnsupportedFileType", "Source changed into a link or special file")
                    written += member.size
                    if written > executor.limits.max_archive_bytes:
                        raise ToolError("ArchiveLimitExceeded", "Source grew beyond max_archive_bytes")
                    if member.isfile():
                        with entry.open("rb") as stream:
                            archive.addfile(member, stream)
                    else:
                        archive.addfile(member)
        if temporary.stat().st_size > executor.limits.max_archive_bytes:
            raise ToolError("ArchiveLimitExceeded", "Created archive exceeds max_archive_bytes")
    return {"path": str(target), "format": format, "members": len(entries), "source_bytes": total, "bytes": target.stat().st_size, "sha256": hash_path(target)}


@register("Archives", "system_extract_archive", ArchiveExtractArgs, mutates=True)
def extract_archive(executor, path, destination, max_expansion_ratio=1000):
    """Validate and extract ZIP/TAR into a new directory; reject links, traversal, collisions and excessive expansion."""
    target = executor.resolve_path(destination)
    if os.path.lexists(target):
        raise FileExistsError(target)
    if not target.parent.is_dir():
        raise FileNotFoundError(target.parent)
    source, kind, archive = _open_archive(executor, path)
    with archive:
        members, total = _members(executor, archive, kind, validate=True, ratio=max_expansion_ratio)
        if total and total / max(source.stat().st_size, 1) > max_expansion_ratio:
            raise ToolError("ArchiveExpansionLimit", "Archive exceeds max_expansion_ratio")
        staging = Path(tempfile.mkdtemp(prefix=".system-extract-", dir=target.parent))
        claimed = False
        try:
            copied = 0
            for member, info in members:
                output = staging / info["normalized"]
                if info["is_directory"]:
                    output.mkdir(parents=True, exist_ok=True)
                    continue
                output.parent.mkdir(parents=True, exist_ok=True)
                stream = archive.open(member, "r") if kind == "zip" else archive.extractfile(member)
                if stream is None:
                    raise ToolError("CorruptArchive", f"Cannot read member: {info['name']}")
                with stream, output.open("xb") as destination_stream:
                    count = _copy_bounded(stream, destination_stream, min(info["size"], executor.limits.max_archive_bytes - copied))
                if count != info["size"]:
                    raise ToolError("CorruptArchive", f"Size mismatch: {info['name']}")
                copied += count
            # Exclusive mkdir prevents replacing an existing destination. Moving
            # staged children may be partial if a filesystem error occurs.
            target.mkdir()
            claimed = True
            for child in staging.iterdir():
                shutil.move(str(child), str(target / child.name))
        except Exception as error:
            if claimed:
                raise ToolError("PartialExtraction", str(error), details={"destination": str(target), "partial": True}) from error
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    return {"path": str(source), "destination": str(target), "members": len(members), "expanded_bytes": total, "complete": True, "metadata_preserved": False}


@register("Archives", "system_test_archive", TestArchiveArgs)
def test_archive(executor, path, max_expansion_ratio=1000):
    """Read every regular ZIP/TAR member and verify decompression/ZIP CRC within limits; reject unsafe members."""
    target, kind, archive = _open_archive(executor, path)
    with archive:
        members, total = _members(executor, archive, kind, validate=True, ratio=max_expansion_ratio)
        if total and total / max(target.stat().st_size, 1) > max_expansion_ratio:
            raise ToolError("ArchiveExpansionLimit", "Archive exceeds max_expansion_ratio")
        for member, info in members:
            if info["is_directory"]:
                continue
            stream = archive.open(member, "r") if kind == "zip" else archive.extractfile(member)
            with stream, open(os.devnull, "wb") as sink:
                copied = _copy_bounded(stream, sink, info["size"])
            if copied != info["size"]:
                raise ToolError("CorruptArchive", "Archive member length does not match its header")
    roots = {}
    for _, info in members:
        parts = PurePosixPath(info["normalized"]).parts
        roots[parts[0]] = roots.get(parts[0], False) or len(parts) > 1 or info["is_directory"]
    return {"path": str(target), "format": kind, "valid": True, "members": len(members), "expanded_bytes": total, "checksum_verified": kind == "zip",
            "roots": [{"name": name, "is_directory": is_directory} for name, is_directory in sorted(roots.items())]}


@register("Archives", "system_compress_file", CompressionArgs, mutates=True)
def compress_file(executor, path, destination, format="gzip", overwrite=False, expected_hash=None):
    """Stream a regular file into gzip, bz2 or xz with bounded source and output sizes."""
    source = _regular(executor, path)
    target = executor.resolve_path(destination)
    if source == target:
        raise ValueError("Compression requires a separate destination")
    opener = {"gzip": gzip.open, "bz2": bz2.open, "xz": lzma.open}[format]
    with atomic_output(target, overwrite=overwrite, expected_hash=expected_hash) as temporary:
        with source.open("rb") as stream, opener(temporary, "wb") as output:
            copied = _copy_bounded(stream, output, executor.limits.max_archive_bytes)
        if temporary.stat().st_size > executor.limits.max_archive_bytes:
            raise ToolError("ArchiveLimitExceeded", "Compressed file exceeds max_archive_bytes")
    return {"path": str(target), "source_bytes": copied, "bytes": target.stat().st_size, "sha256": hash_path(target)}


@register("Archives", "system_decompress_file", CompressionArgs, mutates=True)
def decompress_file(executor, path, destination, format="gzip", overwrite=False, expected_hash=None):
    """Stream gzip, bz2 or xz into a separate file; stop before exceeding max_archive_bytes."""
    source = _regular(executor, path)
    target = executor.resolve_path(destination)
    if source == target:
        raise ValueError("Decompression requires a separate destination")
    if source.stat().st_size > executor.limits.max_archive_bytes:
        raise ToolError("ArchiveLimitExceeded", "Compressed file exceeds max_archive_bytes")
    opener = {"gzip": gzip.open, "bz2": bz2.open, "xz": lzma.open}[format]
    with atomic_output(target, overwrite=overwrite, expected_hash=expected_hash) as temporary:
        with opener(source, "rb") as stream, temporary.open("wb") as output:
            copied = _copy_bounded(stream, output, executor.limits.max_archive_bytes)
    return {"path": str(target), "bytes": copied, "sha256": hash_path(target)}
