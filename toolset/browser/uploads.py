"""Select one locally verified file without a validation/upload race.

The selected path is a private, read-only snapshot with the original basename.
It is retained after dispatch because Chrome or page JavaScript may read the
File asynchronously. A successful selection is not proof of server acceptance.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import stat
import tempfile
import time
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from toolset.browser import downloads
from toolset.browser.foreground import reported_not_dispatched


_CHUNK_BYTES = 1024 * 1024


class VerifiedUploadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selector: str = Field(min_length=1, max_length=8192,
                          description="Observed file input selector or current @ref; selecting may automatically submit the file")
    path: str = Field(min_length=1, max_length=32768,
                      description="Local file path already validated by the producing agent")
    expected_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$",
                                 description="Actual 64-character SHA-256 digest returned by validation; never a path or an invented value")
    guard_id: str | None = Field(default=None, min_length=1, max_length=200,
                                 description="State guard returned after starting the protected workflow; pass it to verify the exact protected tab before selecting the file")
    timeout_seconds: float = Field(default=90, gt=0, le=600, allow_inf_nan=False)
    max_bytes: int = Field(default=64 * 1024 * 1024, gt=0, le=512 * 1024 * 1024, strict=True)


class UploadError(Exception):
    pass


def _remaining(deadline: float) -> float:
    budget = deadline - time.monotonic()
    if budget <= 0:
        raise TimeoutError("Verified upload time budget exhausted")
    return budget


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _assert_upload_state(executor, guard_id, deadline):
    from toolset.browser.state_guard import StateGuardError, assert_active_state

    try:
        assert_active_state(executor, guard_id=guard_id, timeout_seconds=_remaining(deadline))
    except StateGuardError as exc:
        raise UploadError(str(exc)) from exc


def _snapshot(source: Path, destination: Path, expected_sha256: str,
              max_bytes: int, deadline: float) -> dict:
    """Copy bounded regular-file bytes, reject changes, then seal the copy."""
    _remaining(deadline)
    observed = source.lstat()
    if not stat.S_ISREG(observed.st_mode):
        raise UploadError("Upload source must be a regular file, not a symlink or directory")
    if observed.st_size > max_bytes:
        raise UploadError("Upload source exceeds max_bytes")
    descriptor = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or _identity(before) != _identity(observed):
            raise UploadError("Upload source changed before verification")
        digest = hashlib.sha256()
        total = 0
        with destination.open("xb") as output:
            while True:
                _remaining(deadline)
                body = stream.read(min(_CHUNK_BYTES, max_bytes - total + 1))
                _remaining(deadline)
                if not body:
                    break
                total += len(body)
                if total > max_bytes:
                    raise UploadError("Upload source exceeds max_bytes")
                digest.update(body)
                output.write(body)
            output.flush()
            os.fsync(output.fileno())
        after = os.fstat(stream.fileno())
        current = source.lstat()
        if (_identity(before) != _identity(after) or _identity(before) != _identity(current)
                or not stat.S_ISREG(current.st_mode) or total != before.st_size):
            raise UploadError("Upload source changed during verification")
    actual_sha256 = digest.hexdigest()
    if actual_sha256 != expected_sha256.lower():
        raise UploadError("Upload source SHA-256 does not match the validated artifact")
    _remaining(deadline)
    destination.chmod(stat.S_IRUSR)
    return {"sha256": actual_sha256, "bytes": total, "local_verified": True}


def verified_upload(executor: Any, **kwargs) -> str:
    """Verify, snapshot and select one file exactly once; never infer acceptance."""
    stage = staged_path = None
    selection_dispatched = False
    selection_confirmed = False
    data = {"local_verified": False, "application_verified": False}
    error = None
    cleanup_warnings = []
    try:
        args = VerifiedUploadArgs.model_validate(kwargs)
        if not args.selector.strip() or any(ord(char) < 32 for char in args.selector):
            raise UploadError("Upload selector must be a nonempty observed selector without control characters")
        if any(ord(char) < 32 or ord(char) == 127 for char in args.path):
            raise UploadError("Upload path contains invalid characters")
        source = Path(args.path).expanduser().absolute()
        if source.name in {"", ".", ".."}:
            raise UploadError("Upload source must identify a regular file")
        deadline = time.monotonic() + args.timeout_seconds
        data["source_path"] = str(source)
        if args.guard_id is not None:
            data["guard_id"] = args.guard_id
        with downloads._transaction(executor, args.timeout_seconds):
            _remaining(deadline)
            _assert_upload_state(executor, args.guard_id, deadline)
            stage = Path(tempfile.mkdtemp(prefix="rpa-browser-upload-"))
            staged_path = stage / source.name
            data.update(_snapshot(source, staged_path, args.expected_sha256, args.max_bytes, deadline))
            data.update(upload_path=str(staged_path), filename=source.name)
            # The active executor propagates transaction deadlines. The legacy
            # adapter exposes only a lock; also bound its subprocess timeout
            # while that same lock prevents concurrent changes to this handle.
            previous_timeout = getattr(executor, "timeout", None)
            adjusted_timeout = (type(previous_timeout) in (int, float)
                                and math.isfinite(previous_timeout) and previous_timeout > 0)
            if adjusted_timeout:
                executor.timeout = min(previous_timeout, _remaining(deadline))
            try:
                _assert_upload_state(executor, args.guard_id, deadline)
                _remaining(deadline)
                selection_dispatched = True  # a failed reply may still have selected/submitted
                raw = executor.run(["upload", args.selector, str(staged_path)])
                if reported_not_dispatched(raw):
                    # Refused before reaching the page (e.g. hidden tab): nothing
                    # was selected, so a later corrected attempt is safe.
                    selection_dispatched = False
                downloads._cli_data(raw)
                selection_confirmed = True
                _remaining(deadline)
            finally:
                if adjusted_timeout:
                    executor.timeout = previous_timeout
    except ValidationError as exc:
        problems = exc.errors(include_url=False, include_input=False)
        error = "; ".join(f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in problems)
    except (UploadError, downloads.DownloadError, TimeoutError, OSError, ValueError) as exc:
        error = str(exc) or type(exc).__name__
    except Exception as exc:
        error = type(exc).__name__
    finally:
        if stage is not None and not selection_dispatched:
            try:
                if staged_path is not None:
                    staged_path.unlink(missing_ok=True)
                stage.rmdir()
                if "upload_path" in data:
                    data["upload_path"] = None
            except OSError:
                cleanup_warnings.append("Unused upload snapshot cleanup could not be confirmed")
    data.update(selection_dispatched=selection_dispatched,
                selection_confirmed=selection_confirmed,
                application_verified=False)
    if selection_dispatched:
        data.update(retained_directory=str(stage),
                    retention_reason="The browser may read the selected file asynchronously; retain this snapshot until the application outcome is confirmed and the file input is no longer in use.")
        if error:
            data["recovery"] = "A file selection was attempted and may have submitted automatically. Inspect the page and server outcome; do not select or submit again blindly. The verified snapshot is retained."
        else:
            data["next_step"] = "Observe the application's acceptance or rejection. Successful file selection alone does not verify submission or acceptance."
    else:
        data["recovery"] = "No file selection was dispatched. Correct the source, digest, selector or configuration before selecting a file."
    if cleanup_warnings:
        data["cleanup_warnings"] = cleanup_warnings
        data["retained_directory"] = str(stage)
    return downloads._result(error is None, data, error)


def make_verified_upload_tool(executor: Any) -> StructuredTool:
    return StructuredTool.from_function(
        func=lambda **kwargs: verified_upload(executor, **kwargs),
        name="browser_upload_verified", args_schema=VerifiedUploadArgs,
        description="Verify a local file against the actual SHA-256 returned by validation, then select a private read-only snapshot in the observed file input exactly once. Required expected_sha256 is a digest, never a path. Preserves the filename and refuses changed, mismatched, oversized or nonregular sources before selection. Selecting may auto-submit. selection_dispatched records a potential selection even after an uncertain reply; never retry blindly. application_verified remains false until you observe the site's response. Retains the upload snapshot for deferred browser reads.",
    )
