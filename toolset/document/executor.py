"""Local document tool execution with immutable OCR evidence per invocation."""
from __future__ import annotations

import base64
from collections import OrderedDict
import importlib
import json
import os
from pathlib import Path
from threading import RLock, local
import time
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from toolset.toolUtils import build_toolsets, flatten_toolsets
from .backend import DocumentError
from .catalog import CATALOG, Spec
from .schemas import DocumentLimits


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def validation_error(error):
    return encode({"ok": False, "error": {"type": "ValidationError", "message": "Invalid document tool arguments",
                                          "details": error.errors(include_input=False, include_url=False, include_context=False)}})


class ImageResult:
    def __init__(self, metadata, png):
        self.metadata, self.png = metadata, png


class DocumentExecutor:
    """No files, model clients or external processes are created at construction."""

    def __init__(self, base_dir: str | Path | None = None, groups: list[str] | None = None,
                 limits: DocumentLimits | dict | None = None, *, tesseract="tesseract",
                 pdftoppm="pdftoppm", pdfinfo="pdfinfo"):
        importlib.import_module("toolset.document.tools")
        self.base_dir = Path(base_dir or Path.cwd()).expanduser().resolve()
        self.limits = limits if isinstance(limits, DocumentLimits) else DocumentLimits.model_validate(limits or {})
        self.environment = dict(os.environ)
        self.tesseract, self.pdftoppm, self.pdfinfo = tesseract, pdftoppm, pdfinfo
        for executable in (tesseract, pdftoppm, pdfinfo):
            if not isinstance(executable, str) or not executable or "\x00" in executable:
                raise ValueError("Document executable names must be nonempty strings")
        self.groups = groups
        if groups is not None and set(groups) - set(CATALOG):
            raise ValueError(f"Unknown document groups: {set(groups) - set(CATALOG)}")
        self.lock = RLock()
        self._operation = local()
        self._documents: OrderedDict[str, dict] = OrderedDict()
        self._closed = False
        self.tools = get_toolset(self, groups)

    def resolve_path(self, path):
        if not os.fspath(path) or "\x00" in os.fspath(path):
            raise ValueError("Document path must be nonempty and contain no NUL")
        target = Path(path).expanduser()
        return (target if target.is_absolute() else self.base_dir / target).resolve()

    def deadline(self, timeout_seconds):
        if timeout_seconds > self.limits.max_timeout:
            raise DocumentError("TimeoutLimitExceeded", "Requested timeout exceeds configured max_timeout")
        proposed = time.monotonic() + timeout_seconds
        current = getattr(self._operation, "deadline", None)
        return min(proposed, current) if current is not None else proposed

    def remember(self, data):
        identifier = "doc_" + uuid4().hex
        data["document_id"] = identifier
        self._documents[identifier] = data
        while len(self._documents) > self.limits.max_cached_documents:
            self._documents.popitem(last=False)
        return identifier

    def document(self, document_id):
        if document_id not in self._documents:
            raise DocumentError("UnknownDocument", "OCR evidence is absent or expired; call document_ocr again")
        self._documents.move_to_end(document_id)
        return self._documents[document_id]

    def _execute(self, operation, kwargs, *, image_content=False):
        started = time.monotonic()
        try:
            spec = operation if isinstance(operation, Spec) else next(
                (spec for group in CATALOG.values() for spec in group if spec.name == operation), None)
            if spec is None or not any(spec in values for values in CATALOG.values()):
                raise DocumentError("UnknownTool", f"Unknown document operation: {operation}")
            args = spec.args_schema.model_validate(kwargs)
            values = {name: getattr(args, name) for name in type(args).model_fields}
            timeout = values.get("timeout_seconds", self.limits.max_timeout)
            if timeout > self.limits.max_timeout:
                raise DocumentError("TimeoutLimitExceeded", "Requested timeout exceeds configured max_timeout")
            deadline = min(started + timeout, getattr(self._operation, "deadline", float("inf")))
            if not self.lock.acquire(timeout=max(0, deadline - time.monotonic())):
                raise DocumentError("Timeout", "Timed out waiting for another document operation")
            previous = getattr(self._operation, "deadline", None)
            try:
                self._operation.deadline = deadline
                if self._closed:
                    raise DocumentError("Closed", "Document executor is closed")
                if time.monotonic() >= deadline:
                    raise DocumentError("Timeout", "Document operation exhausted its time budget")
                group = next(name for name, values in CATALOG.items() if spec in values)
                if self.groups is not None and group not in self.groups:
                    raise DocumentError("Unavailable", f"Document tool group is disabled: {group}")
                data = spec.handler(self, **values)
                if time.monotonic() >= deadline:
                    raise DocumentError("Timeout", "Document operation exhausted its time budget")
                picture = data if isinstance(data, ImageResult) else None
                payload = {"ok": True, "data": ({**picture.metadata, "image_included": image_content}
                                                if picture else data)}
                rendered = encode(payload)
                if len(rendered.encode("utf-8")) > self.limits.max_output_bytes:
                    reference = data.get("document_id") if isinstance(data, dict) else None
                    raise DocumentError("OutputLimitExceeded", "Tool output exceeds max_output_bytes; use smaller OCR pages or document_read_ocr batches",
                                        document_id=reference)
                if picture and image_content:
                    return [{"type": "text", "text": rendered}, {"type": "image_url", "image_url": {
                        "url": "data:image/png;base64," + base64.b64encode(picture.png).decode("ascii"),
                    }}]
                return rendered
            finally:
                if previous is None:
                    del self._operation.deadline
                else:
                    self._operation.deadline = previous
                self.lock.release()
        except ValidationError as exc:
            return validation_error(exc)
        except Exception as exc:
            return encode({"ok": False, "error": {
                "type": exc.code if isinstance(exc, DocumentError) else type(exc).__name__,
                "message": str(exc), "details": exc.details if isinstance(exc, DocumentError) else {},
            }})

    def run(self, operation, **kwargs):
        """Invoke an operation and return its JSON metadata envelope."""
        return self._execute(operation, kwargs)

    def close(self):
        with self.lock:
            self._documents.clear()
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def get_toolsets(executor=None, groups=None):
    executor = executor or DocumentExecutor()
    return build_toolsets(CATALOG, lambda spec, values: executor._execute(spec, values, image_content=True),
                          groups=groups, schema_for=lambda spec: spec.args_schema,
                          validation_error_handler=validation_error)


def get_toolset(executor=None, groups=None):
    return flatten_toolsets(get_toolsets(executor, groups))
