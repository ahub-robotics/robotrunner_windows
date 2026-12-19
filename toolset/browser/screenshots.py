"""Deliver CLI screenshots as real multimodal tool content."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
from typing import Any

from langchain_core.tools import StructuredTool


MAX_IMAGE_BYTES = 10 * 1024 * 1024


def _text(payload: dict[str, Any]) -> dict[str, Any]:
    return {"type": "text", "text": json.dumps(payload, ensure_ascii=False)}


def _failure(message: str) -> list[dict[str, Any]]:
    return [_text({"ok": False, "success": False, "error": message})]


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _image_type(content: bytes) -> str:
    # Identify bytes, not the filename supplied by the caller or CLI. These
    # checks also reject empty output and obviously incomplete image files.
    if (content.startswith(b"\x89PNG\r\n\x1a\n") and len(content) >= 45
            and content[12:16] == b"IHDR"
            and content.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82")):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff") and len(content) >= 4 and content.endswith(b"\xff\xd9"):
        return "image/jpeg"
    raise ValueError("Screenshot output is not a complete PNG or JPEG image.")


def _cli_data(raw: Any) -> dict[str, Any]:
    try:
        outer = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(outer, dict):
            raise ValueError("Screenshot transport did not return an object.")
        if outer.get("truncated") is True or outer.get("output_complete") is False:
            raise ValueError("Screenshot metadata is incomplete or truncated.")
        if outer.get("ok") is not True or outer.get("exit_code", 0) != 0:
            try:
                diagnostic = json.loads(outer.get("stdout", ""))
            except (ValueError, TypeError):
                diagnostic = {}
            reason = diagnostic.get("error") if isinstance(diagnostic, dict) else None
            raise ValueError(str(outer.get("error") or reason or outer.get("stderr") or "Screenshot command failed."))
        inner = json.loads(outer["stdout"])
        if not isinstance(inner, dict) or inner.get("success") is not True:
            reason = inner.get("error") if isinstance(inner, dict) else None
            raise ValueError(str(reason or "Screenshot application did not report success."))
        if inner.get("error"):
            raise ValueError(str(inner["error"]))
        if isinstance(inner.get("_rpa_output"), dict) and inner["_rpa_output"].get("complete") is False:
            raise ValueError("Screenshot metadata is incomplete or truncated.")
        data = inner.get("data")
        if not isinstance(data, dict):
            raise ValueError("Screenshot application did not return metadata.")
        return data
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise ValueError("Screenshot command returned malformed JSON metadata.") from exc


def _capture(executor: Any, spec: Any, render: Any, values: dict[str, Any]) -> list[dict[str, Any]]:
    owned_directory: Path | None = None
    keep_owned_file = False
    try:
        supplied_path = values.get("path")
        if supplied_path:
            expected = Path(supplied_path).expanduser().resolve()
        else:
            # Never trust an unsolicited stdout path. Reserve our own unique
            # directory and retain the successful file for callers to inspect.
            output_directory = values.get("screenshot_dir")
            if output_directory:
                output_directory = Path(output_directory).expanduser().resolve()
                output_directory.mkdir(parents=True, exist_ok=True)
            owned_directory = Path(tempfile.mkdtemp(
                prefix="rpa-browser-screenshot-", dir=output_directory or None,
            )).resolve()
            suffix = ".jpg" if values.get("format") in {"jpeg", "jpg"} else ".png"
            expected = owned_directory / ("capture" + suffix)
        try:
            previous = _signature(expected.stat())
        except FileNotFoundError:
            previous = None

        arguments = {**values, "path": str(expected)}
        argv, stdin = render(spec, arguments)
        data = _cli_data(executor.run(argv, stdin=stdin))
        reported_path = data.get("path")
        if reported_path is not None:
            if not isinstance(reported_path, str) or not reported_path:
                raise ValueError("Screenshot returned an invalid output path.")
            if Path(reported_path).expanduser().resolve() != expected:
                raise ValueError("Screenshot returned a different path from the requested capture.")

        skipped = (
            data.get("skipped") is True or data.get("unchanged") is True
            or (values.get("if_changed") is True and data.get("changed") is False)
        )
        # Only documented metadata belongs in the text block. Image bytes from
        # a future CLI version must not be duplicated into text/log metadata.
        metadata = {key: data[key] for key in (
            "path", "changed", "revision", "pixelChangeRatio", "threshold", "annotations",
        ) if key in data}
        if skipped:
            metadata.update(skipped=True, image_included=False)
            return [_text({"ok": True, "success": True, "data": metadata})]
        if reported_path is None:
            raise ValueError("Screenshot reported success without the expected output path.")

        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(expected, flags), "rb") as stream:
            before_read = os.fstat(stream.fileno())
            if not stat.S_ISREG(before_read.st_mode):
                raise ValueError("Screenshot output is not a regular image file.")
            if previous is not None and _signature(before_read) == previous:
                raise ValueError("Screenshot output was not refreshed; refusing a stale image.")
            if before_read.st_size > MAX_IMAGE_BYTES:
                raise ValueError(f"Screenshot exceeds the {MAX_IMAGE_BYTES} byte image limit.")
            content = stream.read(MAX_IMAGE_BYTES + 1)
            if len(content) > MAX_IMAGE_BYTES:
                raise ValueError(f"Screenshot exceeds the {MAX_IMAGE_BYTES} byte image limit.")
            if _signature(before_read) != _signature(os.fstat(stream.fileno())):
                raise ValueError("Screenshot changed while its image was being read.")

        mime = _image_type(content)
        metadata.update(path=str(expected), mime_type=mime, bytes=len(content),
                        sha256=hashlib.sha256(content).hexdigest(), image_included=True, temporary=owned_directory is not None)
        image = {"type": "image_url", "image_url": {
            "url": f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}",
        }}
        keep_owned_file = True
        return [_text({"ok": True, "success": True, "data": metadata}), image]
    except (OSError, ValueError) as exc:
        return _failure(str(exc))
    finally:
        if owned_directory is not None and not keep_owned_file:
            shutil.rmtree(owned_directory, ignore_errors=True)


def make_screenshot_tool(executor: Any, spec: Any, args_schema: Any, render: Any) -> StructuredTool:
    """Keep the existing arguments while returning text plus an image block.

    A ToolCall invocation is wrapped by LangChain in a ToolMessage without
    stringifying these blocks. Capture, validation and file reading share the
    executor's reentrant transaction so another command cannot change the tab
    midway through a screenshot operation.
    """
    def capture(**kwargs: Any) -> list[dict[str, Any]]:
        with executor.transaction():
            return _capture(executor, spec, render, kwargs)

    return StructuredTool.from_function(
        func=capture, name=spec.name,
        description=spec.description + " Returns the captured image for visual inspection and file metadata (path, mime_type, bytes, sha256); unchanged captures return metadata only.",
        args_schema=args_schema, infer_schema=False,
    )


__all__ = ["MAX_IMAGE_BYTES", "make_screenshot_tool"]
