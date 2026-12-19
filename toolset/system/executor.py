"""System tool execution, capability filtering and durable mutation receipts."""
from __future__ import annotations

import importlib
import json
import os
import re
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from toolset.toolUtils import build_toolsets, flatten_toolsets
from .catalog import CATALOG, Spec
from .common import ToolError, atomic_output
from .schemas import SystemLimits


def _default(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, set):
        return sorted(value)
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, default=_default)


def validation_error(error: ValidationError) -> str:
    # Exclude input values: they can contain a password or entire input document.
    return encode({"ok": False, "error": {"type": "ValidationError",
                   "message": "Invalid tool arguments", "details": error.errors(include_input=False, include_url=False, include_context=False)}})


def _register_tools():
    importlib.import_module("toolset.system.tools")


class SystemExecutor:
    """One isolated working directory/environment with explicitly owned jobs.

    base_dir resolves paths; it is not a filesystem sandbox. Persistent receipts
    describe tool effects, not completion of the enclosing business transaction.
    """
    def __init__(self, base_dir: str | Path | None = None, groups: list[str] | None = None,
                 limits: SystemLimits | dict | None = None, state_dir: str | Path | None = None,
                 environment: dict[str, str] | None = None):
        _register_tools()
        self.base_dir = Path(base_dir or Path.cwd()).expanduser().resolve()
        self.working_dir = self.base_dir
        self.environment = dict(os.environ if environment is None else environment)
        self.limits = limits if isinstance(limits, SystemLimits) else SystemLimits.model_validate(limits or {})
        self.state_dir = self.resolve_path(state_dir) if state_dir is not None else self.base_dir / ".rpa-system"
        self.groups = None if groups is None else list(dict.fromkeys(["Capabilities", *groups])) if groups else []
        unknown = set(groups or []) - set(CATALOG)
        if unknown:
            raise ValueError(f"Unknown system tool groups: {', '.join(sorted(unknown))}")
        self.state: dict[str, Any] = {}
        self.lock = threading.RLock()
        self._close_lock = threading.RLock()
        self._cleanups = []
        self._closed = False
        self._secret_values: set[str] = {
            value for name, value in self.environment.items()
            if value and re.search(r"key|token|secret|password|passwd|credential|cookie|authorization", name, re.I)
        }
        self.tools = get_toolset(self, self.groups)
        self.reset_active_groups()

    def reset_active_groups(self):
        defaults = {"Capabilities", "Context", "Paths", "Discovery", "Files", "Directories", "Integrity"}
        enabled = set(CATALOG) if self.groups is None else set(self.groups)
        self.active_groups = ((enabled if len(self.tools) <= 96 else defaults & enabled) | {"Capabilities"})

    def model_tools(self):
        selected = {s.name for group, specs in CATALOG.items() if group in self.active_groups for s in specs}
        return [tool for tool in self.tools if tool.name in selected]

    def resolve_path(self, path: str | Path, follow_symlinks: bool = False) -> Path:
        value = os.fspath(path)
        if not value or "\x00" in value:
            raise ValueError("Path must be nonempty and contain no NUL")
        target = Path(value).expanduser()
        if not target.is_absolute():
            target = self.working_dir / target
        # Resolve parent links before '..' (OS path semantics), retaining a final
        # symlink as an object for unlink/move. This also makes alias-parent paths
        # share their actual location in collision and ancestor checks.
        if follow_symlinks or not target.name or target.name == "..":
            return target.resolve()
        return target.parent.resolve() / target.name

    def register_cleanup(self, callback):
        with self.lock:
            self._cleanups.append(callback)

    def credential(self, reference: str) -> str:
        """Resolve a secret at execution time without returning it to the model."""
        if reference.startswith("env:"):
            name = reference[4:]
            if not name or name not in self.environment:
                raise ToolError("CredentialMissing", "Referenced environment credential is absent")
            value = self.environment[name]
        elif reference.startswith("keyring:"):
            try:
                import keyring
            except ImportError as exc:
                raise ToolError("Unavailable", "Install the keyring extra for this credential reference") from exc
            service, separator, user = reference[8:].partition("/")
            if not separator or not service or not user:
                raise ValueError("Use keyring:service/user")
            value = keyring.get_password(service, user)
            if value is None:
                raise ToolError("CredentialMissing", "Referenced keyring credential is absent")
        elif reference.startswith("secret:"):
            from toolset import secret_refs
            try:
                value = secret_refs.resolve(reference)
            except KeyError as exc:
                raise ToolError("CredentialMissing", str(exc)) from exc
        else:
            raise ValueError("Credential references must start with env:, keyring: or secret:")
        if value:
            with self.lock:
                self._secret_values.add(value)
        return value

    def redact(self, value: str) -> str:
        with self.lock:
            secrets = tuple(self._secret_values)
        for secret in sorted(secrets, key=len, reverse=True):
            value = value.replace(secret, "[REDACTED]")
        return value

    def _encode_redacted(self, value) -> str:
        # Redact the JSON string values before encoding, including quotes/newlines in secrets.
        def visit(item):
            if isinstance(item, str):
                return self.redact(item)
            if isinstance(item, dict):
                return {key: visit(child) for key, child in item.items()}
            if isinstance(item, (list, tuple)):
                return [visit(child) for child in item]
            return item
        return encode(visit(value))

    def capabilities(self):
        result = []
        for group, specs in CATALOG.items():
            for spec in specs:
                reason = spec.unavailable_reason(self)
                enabled = self.groups is None or group in self.groups
                result.append({"name": spec.name, "group": group, "mutates": spec.mutates,
                               "available": reason is None and enabled,
                               "reason": reason or (None if enabled else "Group disabled for this executor")})
        return result

    def _receipt(self, receipt):
        folder = self.state_dir / "receipts"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{receipt['receipt_id']}.json"
        with atomic_output(target, overwrite=target.exists()) as temporary:
            temporary.write_text(self._encode_redacted(receipt), encoding="utf-8")

    def _render_payload(self, payload):
        rendered = self._encode_redacted(payload)
        if len(rendered.encode("utf-8")) <= self.limits.max_output_bytes:
            return rendered
        folder = self.state_dir / "results"
        folder.mkdir(parents=True, exist_ok=True)
        artifact = folder / f"{uuid4().hex}.json"
        with atomic_output(artifact) as temporary:
            temporary.write_text(rendered, encoding="utf-8")
        reference = {"result_path": str(artifact), "inline": False,
                     "bytes": len(rendered.encode("utf-8")),
                     "message": "Complete result persisted; inspect it with bounded read tools"}
        if payload["ok"]:
            summary = {"ok": True, "data": reference}
        else:
            error = payload["error"]
            summary = {"ok": False, "error": {"type": error["type"], "message": error["message"][:160],
                                               "details": reference},
                       "technical_error": {k: v for k, v in payload.get("technical_error", {}).items()
                                           if k in {"code", "scope", "action", "retryable", "effects"}}}
        if payload.get("receipt"):
            summary["receipt_id"] = payload["receipt"]["receipt_id"]
        return self._encode_redacted(summary)

    def run(self, operation: str | Spec, **kwargs) -> str:
        spec = None
        receipt = None
        started = time.monotonic()
        invoked = False
        try:
            if self._closed:
                raise ToolError("Closed", "System executor is closed")
            spec = operation if isinstance(operation, Spec) else next(
                (s for specs in CATALOG.values() for s in specs if s.name == operation), None)
            if spec is None or not any(spec in specs for specs in CATALOG.values()):
                raise ValueError(f"Unknown system operation: {operation}")
            group = next(group for group, specs in CATALOG.items() if spec in specs)
            if self.groups is not None and group not in self.groups:
                raise ToolError("Unavailable", f"Tool group is disabled: {group}")
            reason = spec.unavailable_reason(self)
            if reason:
                raise ToolError("Unavailable", reason)
            args = spec.args_schema.model_validate(kwargs)
            values = {name: getattr(args, name) for name in type(args).model_fields}
            if spec.mutates:
                receipt = {"receipt_id": uuid4().hex, "tool": spec.name, "state": "started",
                           "started_at": datetime.now(timezone.utc).isoformat(),
                           "resources": {k: str(v) for k, v in values.items()
                                         if k in {"path", "source", "destination", "target", "job_id", "operation_id"}
                                         and isinstance(v, (str, Path))}}
                self._receipt(receipt)  # If intent cannot persist, do not start mutation.
            invoked = True
            data = spec.handler(self, **values)
            payload = {"ok": True, "data": data}
            # Serialize before recording successful completion.
            self._encode_redacted(payload)
            if receipt is not None:
                receipt.update(state="succeeded", duration_seconds=round(time.monotonic() - started, 6))
                self._receipt(receipt)
                payload["receipt"] = receipt
            return self._render_payload(payload)
        except ValidationError as exc:
            return validation_error(exc)
        except Exception as exc:
            code = exc.code if isinstance(exc, ToolError) else type(exc).__name__
            details = exc.details if isinstance(exc, ToolError) else {}
            retryable = exc.retryable if isinstance(exc, ToolError) else False
            if receipt is not None:
                receipt.update(state="error", error_code=code,
                               effects="may_have_occurred" if invoked else "not_started",
                               duration_seconds=round(time.monotonic() - started, 6))
                try:
                    self._receipt(receipt)
                except Exception as journal_error:
                    details = {**details, "receipt_error": str(journal_error)}
            payload = {"ok": False,
                "error": {"type": code, "message": str(exc), "details": details},
                "technical_error": {"code": code, "scope": "resource" if isinstance(exc, (OSError, ConnectionError)) else "item",
                                    "cause": str(exc), "action": "inspect", "retryable": retryable,
                                    "effects": "may_have_occurred" if invoked and spec and spec.mutates else "none"},
                **({"receipt": receipt} if receipt else {})}
            try:
                return self._render_payload(payload)
            except Exception as render_error:
                # Disk-full/unwritable state must still return a small, valid error.
                return self._encode_redacted({"ok": False,
                    "error": {"type": code, "message": str(exc)[:160],
                              "details": {"result_truncated": True, "output_error": str(render_error)[:160]}},
                    "technical_error": {"code": code, "action": "inspect", "retryable": False,
                                        "effects": payload["technical_error"]["effects"]}})

    def close(self):
        # A cleanup can join a worker that needs self.lock to finish a tool result.
        # Serialize close calls separately and never hold the state lock while joining.
        with self._close_lock:
            with self.lock:
                if self._closed:
                    return
                pending, self._cleanups = self._cleanups, []
            failures, remaining = [], []
            for cleanup in reversed(pending):
                try:
                    cleanup()
                except Exception as exc:
                    failures.append(str(exc))
                    remaining.append(cleanup)
            with self.lock:
                self._cleanups = list(reversed(remaining)) + self._cleanups
                if failures:
                    raise ToolError("CleanupFailed", "Some owned resources could not be closed", details={"errors": failures})
                if self._cleanups:
                    raise ToolError("ResourceBusy", "Resources were registered during cleanup; call close again")
                self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self.close()
        except Exception as cleanup_error:
            if exc is None:
                raise
            exc.add_note(f"System cleanup also failed: {cleanup_error}")


def get_toolsets(executor: SystemExecutor | None = None, groups: list[str] | None = None):
    if executor is None:
        executor = SystemExecutor(groups=groups)
    elif groups is None:
        groups = executor.groups
    return build_toolsets(CATALOG, lambda spec, values: executor.run(spec, **values), groups=groups,
                         include=lambda spec: spec.unavailable_reason(executor) is None,
                         schema_for=lambda spec: spec.args_schema, validation_error_handler=validation_error)


def get_toolset(executor: SystemExecutor | None = None, groups: list[str] | None = None):
    return flatten_toolsets(get_toolsets(executor, groups))
