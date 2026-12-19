"""Streaming integrity checks and portable, bounded file manifests."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import Field

from ..catalog import register
from ..common import ToolError, bounded_walk, page
from ..schemas import PathArgs, SystemArgs
from .content import _read, _regular, _write
from .structured import _dump_json, _load_json

Algorithm = Literal["sha256", "sha512", "blake2b", "sha1", "md5"]


class HashArgs(PathArgs):
    algorithm: Algorithm = "sha256"


class VerifyHashArgs(HashArgs):
    expected: str = Field(min_length=1)


class CompareArgs(SystemArgs):
    first: str
    second: str


class DuplicatesArgs(PathArgs):
    recursive: bool = True
    minimum_bytes: int = Field(default=1, ge=0)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1)


class ValidateFileArgs(PathArgs):
    minimum_bytes: int = Field(default=0, ge=0)
    maximum_bytes: int | None = Field(default=None, ge=0)
    extension: str | None = None
    expected_sha256: str | None = None


class ManifestCreateArgs(PathArgs):
    destination: str
    algorithm: Algorithm = "sha256"
    overwrite: bool = False


class ManifestVerifyArgs(PathArgs):
    root: str | None = Field(default=None, description="Override the recorded root directory")
    check_unexpected: bool = False


class SchemaArgs(PathArgs):
    schema_document: dict[str, Any]
    max_errors: int = Field(default=20, ge=1, le=1000)


def _digest(executor, target, algorithm="sha256"):
    digest = hashlib.new(algorithm)
    with target.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if before.st_size > executor.limits.max_archive_bytes:
            raise ToolError("ReadLimitExceeded", "Hash input exceeds max_archive_bytes; increase the streaming limit explicitly")
        total = 0
        while block := stream.read(1024 * 1024):
            total += len(block)
            if total > executor.limits.max_archive_bytes:
                raise ToolError("ReadLimitExceeded", "Hash input grew beyond max_archive_bytes")
            digest.update(block)
        after = os.fstat(stream.fileno())
    current = target.stat()
    if ((before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino)
            or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)):
        raise ToolError("Conflict", "File changed while its checksum was being computed", retryable=True)
    return digest.hexdigest(), total


@register("Integrity", "system_hash_file", HashArgs)
def hash_file(executor, path, algorithm="sha256"):
    """Compute a streaming file checksum and reject files observed changing during the read."""
    target = _regular(executor, path)
    digest, size = _digest(executor, target, algorithm)
    return {"path": str(target), "algorithm": algorithm, "digest": digest, "bytes": size}


@register("Integrity", "system_verify_hash", VerifyHashArgs)
def verify_hash(executor, path, expected, algorithm="sha256"):
    """Compare an expected hexadecimal checksum with the current file contents."""
    if not re.fullmatch(r"[0-9a-fA-F]+", expected) or len(expected) != hashlib.new(algorithm).digest_size * 2:
        raise ValueError("Expected digest has the wrong hexadecimal format/length for this algorithm")
    result = hash_file(executor, path, algorithm)
    return {**result, "expected": expected.lower(), "matches": result["digest"] == expected.lower()}


@register("Integrity", "system_compare_files", CompareArgs)
def compare_files(executor, first, second):
    """Compare complete byte contents in chunks, reporting the first differing byte when sizes match."""
    left, right = _regular(executor, first), _regular(executor, second)
    first_size, second_size = left.stat().st_size, right.stat().st_size
    if first_size != second_size:
        return {"first": str(left), "second": str(right), "equal": False, "first_size": first_size, "second_size": second_size, "first_difference": None}
    if first_size > executor.limits.max_archive_bytes:
        raise ToolError("ReadLimitExceeded", "Comparison exceeds max_archive_bytes")
    offset = 0
    with left.open("rb") as one, right.open("rb") as two:
        while True:
            a, b = one.read(1024 * 1024), two.read(1024 * 1024)
            if a != b:
                difference = next((index for index, pair in enumerate(zip(a, b)) if pair[0] != pair[1]), min(len(a), len(b)))
                return {"first": str(left), "second": str(right), "equal": False, "first_difference": offset + difference}
            if not a:
                break
            offset += len(a)
            if offset > executor.limits.max_archive_bytes:
                raise ToolError("ReadLimitExceeded", "A compared file grew beyond max_archive_bytes")
    return {"first": str(left), "second": str(right), "equal": True, "bytes_compared": offset}


@register("Integrity", "system_find_duplicates", DuplicatesArgs)
def find_duplicates(executor, path, recursive=True, minimum_bytes=1, offset=0, limit=100):
    """Find equal-size files with matching SHA-256; symlinks are skipped and traversal/read budgets are bounded."""
    root = executor.resolve_path(path)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Duplicate search requires a directory that is not a symlink")
    if limit > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "limit exceeds max_entries")
    groups, skipped, count = {}, [], 0
    candidates = bounded_walk(root, max_entries=executor.limits.max_entries) if recursive else root.iterdir()
    for candidate in candidates:
        count += 1
        if count > executor.limits.max_entries:
            raise ToolError("EntryLimitExceeded", "Directory exceeds max_entries")
        if candidate.is_symlink():
            skipped.append(str(candidate))
        elif candidate.is_file():
            size = candidate.stat().st_size
            if size >= minimum_bytes:
                groups.setdefault(size, []).append(candidate)
    duplicates, read_bytes = [], 0
    for size, paths in sorted(groups.items()):
        if len(paths) < 2:
            continue
        by_hash = {}
        for candidate in paths:
            read_bytes += size
            if read_bytes > executor.limits.max_archive_bytes:
                raise ToolError("ReadLimitExceeded", "Duplicate search exceeds aggregate max_archive_bytes")
            digest, _ = _digest(executor, candidate)
            by_hash.setdefault(digest, []).append(str(candidate))
        for digest, items in by_hash.items():
            if len(items) > 1:
                duplicates.append({"sha256": digest, "bytes_each": size, "paths": items, "duplicate_bytes": size * (len(items) - 1)})
    return {"root": str(root), "algorithm": "sha256", "skipped_symlinks": skipped[:100], "skipped_count": len(skipped), **page(duplicates, offset, limit)}


@register("Integrity", "system_validate_file", ValidateFileArgs)
def validate_file(executor, path, minimum_bytes=0, maximum_bytes=None, extension=None, expected_sha256=None):
    """Validate regular-file existence, size, suffix and optional SHA-256; report each explicit check."""
    target = executor.resolve_path(path)
    checks = {"regular_file": target.is_file() and not target.is_symlink()}
    if checks["regular_file"]:
        size = target.stat().st_size
        checks["minimum_bytes"] = size >= minimum_bytes
        if maximum_bytes is not None:
            checks["maximum_bytes"] = size <= maximum_bytes
        if extension is not None:
            checks["extension"] = target.suffix.casefold() == (extension if extension.startswith(".") else "." + extension).casefold()
        if expected_sha256 is not None:
            checks["sha256"] = verify_hash(executor, path, expected_sha256)["matches"]
    return {"path": str(target), "valid": all(checks.values()), "checks": checks}


def _relative_file(value):
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value or ":" in value:
        raise ValueError("Manifest paths must be safe relative POSIX paths")
    relative = PurePosixPath(value)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ValueError("Manifest path escapes root")
    return relative


@register("Integrity", "system_create_manifest", ManifestCreateArgs, mutates=True)
def create_manifest(executor, path, destination, algorithm="sha256", overwrite=False):
    """Create a checksum manifest for regular files; exclude runtime state and the manifest itself, and reject links."""
    root = executor.resolve_path(path)
    target = executor.resolve_path(destination)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Manifest root must be a directory, not a symlink")
    files, total = [], 0
    exclusions = [target]
    if executor.state_dir.is_relative_to(root):
        exclusions.append(executor.state_dir)
    for candidate in bounded_walk(root, max_entries=executor.limits.max_entries):
        if any(candidate == excluded or candidate.is_relative_to(excluded) for excluded in exclusions):
            continue
        if candidate.is_symlink():
            raise ToolError("SymlinkNotAllowed", f"Manifest cannot follow symlink: {candidate}")
        if candidate.is_dir():
            continue
        if not candidate.is_file():
            raise ToolError("UnsupportedFileType", f"Not a regular file: {candidate}")
        total += candidate.stat().st_size
        if total > executor.limits.max_archive_bytes:
            raise ToolError("ReadLimitExceeded", "Manifest exceeds aggregate max_archive_bytes")
        digest, size = _digest(executor, candidate, algorithm)
        files.append({"path": candidate.relative_to(root).as_posix(), "bytes": size, "digest": digest})
    manifest = {"version": 1, "root": str(root), "algorithm": algorithm, "files": files,
                "excluded": [excluded.relative_to(root).as_posix() for excluded in exclusions if excluded.is_relative_to(root)]}
    result = _write(executor, target, _dump_json(manifest), overwrite=overwrite)
    return {**result, "root": str(root), "files": len(files), "source_bytes": total, "excluded": manifest["excluded"]}


@register("Integrity", "system_verify_manifest", ManifestVerifyArgs)
def verify_manifest(executor, path, root=None, check_unexpected=False):
    """Verify manifest paths, sizes and checksums; reject traversal and links and report missing/changed files."""
    _, raw = _read(executor, path)
    manifest = _load_json(raw.decode("utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("version") != 1 or manifest.get("algorithm") not in {"sha256", "sha512", "blake2b", "sha1", "md5"}:
        raise ValueError("Unsupported manifest version or algorithm")
    records = manifest.get("files")
    if not isinstance(records, list) or len(records) > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "Invalid or oversized manifest files list")
    folder = executor.resolve_path(root if root is not None else manifest["root"])
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("Manifest root must be an existing directory")
    root_real = folder.resolve()
    mismatches, expected, total = [], set(), 0
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Manifest record must be an object")
        relative = _relative_file(record["path"])
        name = relative.as_posix()
        if name in expected:
            raise ValueError("Manifest contains duplicate paths")
        expected.add(name)
        candidate = folder.joinpath(*relative.parts)
        if candidate.is_symlink() or not candidate.resolve().is_relative_to(root_real):
            raise ToolError("UnsafeManifest", f"Manifest path follows a link outside the root: {name}")
        # Reject intermediate links too, including links that still point inside root.
        cursor = candidate
        while cursor != folder:
            if cursor.is_symlink():
                raise ToolError("UnsafeManifest", f"Manifest path contains a symbolic link: {name}")
            cursor = cursor.parent
        if not candidate.is_file():
            mismatches.append({"path": name, "reason": "missing_or_not_file"})
            continue
        total += candidate.stat().st_size
        if total > executor.limits.max_archive_bytes:
            raise ToolError("ReadLimitExceeded", "Manifest verification exceeds aggregate max_archive_bytes")
        digest, size = _digest(executor, candidate, manifest["algorithm"])
        if size != record.get("bytes") or digest != record.get("digest"):
            mismatches.append({"path": name, "reason": "content_changed", "actual_bytes": size, "actual_digest": digest})
    unexpected = []
    if check_unexpected:
        excluded = [_relative_file(value).as_posix() for value in manifest.get("excluded", [])]
        for candidate in bounded_walk(folder, max_entries=executor.limits.max_entries):
            name = candidate.relative_to(folder).as_posix()
            if any(name == item or name.startswith(item + "/") for item in excluded):
                continue
            if (candidate.is_file() or candidate.is_symlink()) and name not in expected:
                unexpected.append(name)
    return {"root": str(folder), "matches": not mismatches and not unexpected, "checked": len(records), "mismatches": mismatches, "unexpected": unexpected}


def _jsonschema_available(executor):
    return None if importlib.util.find_spec("jsonschema") is not None else "Optional dependency jsonschema is not installed"


@register("Integrity", "system_validate_schema", SchemaArgs, available=_jsonschema_available)
def validate_schema(executor, path, schema_document, max_errors=20):
    """Validate a bounded JSON file with JSON Schema 2020-12; external schema references are rejected."""
    from jsonschema import Draft202012Validator
    count = [0]
    def inspect(value, depth=0):
        count[0] += 1
        if depth > 64 or count[0] > executor.limits.max_entries:
            raise ToolError("EntryLimitExceeded", "Schema exceeds nesting or item limits")
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"$ref", "$dynamicRef"} and (not isinstance(child, str) or not child.startswith("#")):
                    raise ValueError("Only local fragment schema references are supported")
                inspect(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                inspect(child, depth + 1)
    inspect(schema_document)
    Draft202012Validator.check_schema(schema_document)
    target, data = _read(executor, path)
    validator = Draft202012Validator(schema_document)
    errors, complete = [], True
    for error in validator.iter_errors(_load_json(data.decode("utf-8-sig"))):
        if len(errors) >= max_errors:
            complete = False
            break
        errors.append({"path": list(error.absolute_path), "schema_path": list(error.absolute_schema_path), "message": error.message})
    return {"path": str(target), "valid": not errors, "errors": errors, "complete": complete, "draft": "2020-12", "format_assertions": False}
