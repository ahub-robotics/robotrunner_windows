"""Durable, reviewable file batches with per-item preconditions and recovery."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field, model_validator

from ..catalog import register
from ..common import ToolError, hash_path, page
from ..schemas import SystemArgs
from .coordination import _guard, _id_path, _save


def _fingerprint(path):
    if path is None or not os.path.lexists(path):
        return None
    target = Path(path)
    st = target.lstat()
    return {"device": st.st_dev, "inode": st.st_ino, "size": st.st_size,
            "mtime_ns": st.st_mtime_ns, "symlink": os.readlink(target) if target.is_symlink() else None,
            "directory": target.is_dir(), "sha256": hash_path(target) if target.is_file() and not target.is_symlink() else None}


class FileOperation(SystemArgs):
    action: Literal["copy", "move", "rename", "delete", "mkdir"]
    source: str | None = None
    destination: str | None = None
    overwrite: bool = False

    @model_validator(mode="after")
    def validate_fields(self):
        if self.action != "mkdir" and not self.source:
            raise ValueError("File operation requires source")
        if self.action != "delete" and not self.destination:
            raise ValueError("Operation requires destination")
        if self.action == "mkdir" and self.source or self.action == "delete" and self.destination:
            raise ValueError("Unexpected source/destination for action")
        return self


class PlanArgs(SystemArgs):
    operations: list[FileOperation] = Field(min_length=1)


@register("Operations", "system_plan_file_operations", PlanArgs, mutates=True)
def plan_file_operations(executor, operations):
    """Persist explicit independent file operations and observed source/destination fingerprints before execution."""
    if len(operations) > executor.limits.max_entries:
        raise ToolError("EntryLimit", "Too many operations")
    items = []
    touched = set()
    for index, item in enumerate(operations):
        operation = item.model_dump() if isinstance(item, FileOperation) else dict(item)
        for name in ("source", "destination"):
            if operation[name] is not None:
                operation[name] = str(executor.resolve_path(operation[name]))
        source, destination = operation["source"], operation["destination"]
        if source is not None and (not Path(source).is_file() or Path(source).is_symlink()):
            raise ValueError("Batch sources must be existing regular non-symlink files")
        current_paths = {path for path in (source, destination) if path}
        canonical_paths = {str(Path(path).resolve()) for path in current_paths}
        if source and destination and Path(source).resolve() == Path(destination).resolve():
            raise ValueError("Source equals destination")
        overlaps = touched & canonical_paths or any(
            Path(previous) in Path(current).parents or Path(current) in Path(previous).parents
            for previous in touched for current in canonical_paths)
        if overlaps:
            raise ValueError("Batch operations must have independent paths; use separate batches for dependent steps")
        touched.update(canonical_paths)
        if destination and os.path.lexists(destination) and not operation["overwrite"]:
            raise FileExistsError(destination)
        if destination and Path(destination).is_symlink():
            raise ValueError("Batch destinations cannot be symlinks")
        items.append({"index": index, **operation, "source_before": _fingerprint(source),
                      "destination_before": _fingerprint(destination), "status": "pending"})
    identifier = uuid4().hex
    record = {"operation_id": identifier, "status": "planned", "created_at": time.time(), "items": items}
    _save(_id_path(executor, "operations", identifier), record)
    return {"operation_id": identifier, "count": len(items), "status": "planned",
            "message": "Inspect with inspect_file_plan; execution rechecks every precondition"}


class OperationArgs(SystemArgs):
    operation_id: str


class OperationPageArgs(OperationArgs):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=10000)


def _load(executor, identifier):
    location = _id_path(executor, "operations", identifier)
    return location, json.loads(location.read_text(encoding="utf-8"))


@register("Operations", "system_inspect_file_plan", OperationPageArgs)
def inspect_file_plan(executor, operation_id, offset=0, limit=100):
    """Read a persisted batch's selected paths, preconditions and item states with pagination."""
    _, record = _load(executor, operation_id)
    return {"operation_id": operation_id, "status": record["status"], **page(record["items"], offset, limit)}


def _cancel_path(location):
    return location.with_suffix(".cancel")


def _execute(executor, identifier, continue_on_error):
    location = _id_path(executor, "operations", identifier)
    with _guard(location.with_suffix(".execute.guard")):
        _, record = _load(executor, identifier)
        if record["status"] not in {"planned", "reconciled", "cancelled"}:
            raise ToolError("BatchState", "Batch must be planned or reconciled before execution")
        _cancel_path(location).unlink(missing_ok=True)
        record["status"] = "running"
        record["pid"] = os.getpid()
        _save(location, record)
        for item in record["items"]:
            if _cancel_path(location).exists():
                record["status"] = "cancelled"
                break
            if item["status"] != "pending":
                continue
            try:
                if _fingerprint(item["source"]) != item["source_before"] or _fingerprint(item["destination"]) != item["destination_before"]:
                    raise ToolError("Conflict", "Source or destination changed after the plan was prepared")
                item["status"] = "in_progress"
                _save(location, record)
                action = item["action"]
                if action == "mkdir":
                    name, args = "system_create_directory", {"path": item["destination"]}
                elif action == "delete":
                    name, args = "system_delete_file", {"path": item["source"], "expected_hash": item["source_before"]["sha256"]}
                else:
                    name = {"copy": "system_copy_file", "move": "system_move_file", "rename": "system_rename_file"}[action]
                    args = {"source": item["source"], "destination": item["destination"],
                            "collision": "overwrite" if item["overwrite"] else "error"}
                result = json.loads(executor.run(name, **args))
                item["result"] = result
                item["status"] = "completed" if result["ok"] else "failed"
            except Exception as exc:
                item["status"] = "failed"
                item["result"] = {"ok": False, "error": {"type": type(exc).__name__, "message": str(exc)}}
            _save(location, record)
            if item["status"] == "failed" and not continue_on_error:
                record["status"] = "failed"
                break
        else:
            record["status"] = "completed" if all(i["status"] == "completed" for i in record["items"]) else "failed"
        record["updated_at"] = time.time()
        _save(location, record)
    return record


class ExecuteArgs(OperationArgs):
    background: bool = False
    continue_on_error: bool = False


@register("Operations", "system_execute_file_plan", ExecuteArgs, mutates=True)
def execute_file_plan(executor, operation_id, background=False, continue_on_error=False):
    """Execute a prepared file batch, optionally in a background worker; failures retain per-item results and are never rolled back implicitly."""
    location, record = _load(executor, operation_id)
    if background:
        def worker():
            try:
                _execute(executor, operation_id, continue_on_error)
            except Exception as exc:
                with executor.lock:
                    executor.state.setdefault("batch_errors", {})[operation_id] = str(exc)
        thread = threading.Thread(target=worker, name=f"system-batch-{operation_id[:8]}", daemon=True)
        with executor.lock:
            workers = executor.state.setdefault("batch_workers", {})
            if operation_id in workers and workers[operation_id].is_alive():
                raise ToolError("ResourceBusy", "Batch is already executing")
            workers[operation_id] = thread
        def cleanup():
            _cancel_path(location).touch()
            thread.join(timeout=5)
            if thread.is_alive():
                raise ToolError("ResourceBusy", "Batch is finishing its current operation; retry close after completion")
        executor.register_cleanup(cleanup)
        thread.start()
        return {"operation_id": operation_id, "status": "submitted"}
    result = _execute(executor, operation_id, continue_on_error)
    summary = _summary(result)
    if result["status"] != "completed":
        raise ToolError("PartialBatch", "Batch did not complete every operation", details=summary)
    return summary


def _summary(record):
    states = {}
    for item in record["items"]:
        states[item["status"]] = states.get(item["status"], 0) + 1
    return {"operation_id": record["operation_id"], "status": record["status"], "counts": states}


@register("Operations", "system_operation_status", OperationArgs)
def operation_status(executor, operation_id):
    """Read durable batch progress; a running state after a crash requires reconciliation."""
    _, record = _load(executor, operation_id)
    error = executor.state.get("batch_errors", {}).get(operation_id)
    return {**_summary(record), **({"worker_error": error} if error else {})}


@register("Operations", "system_cancel_operation", OperationArgs, mutates=True)
def cancel_operation(executor, operation_id):
    """Request cancellation between file operations; an in-progress copy is allowed to finish publication."""
    location, record = _load(executor, operation_id)
    _cancel_path(location).touch()
    return {"operation_id": operation_id, "cancel_requested": True, "last_status": record["status"]}


@register("Operations", "system_operation_results", OperationPageArgs)
def operation_results(executor, operation_id, offset=0, limit=100):
    """Read per-file batch effects and errors, including completed items in a failed batch."""
    return inspect_file_plan(executor, operation_id, offset, limit)


@register("Operations", "system_reconcile_operation", OperationArgs, mutates=True)
def reconcile_operation(executor, operation_id):
    """Reconcile an interrupted batch by reading actual resources. Resume only provably unchanged operations; ambiguous effects stay failed."""
    location = _id_path(executor, "operations", operation_id)
    with _guard(location.with_suffix(".execute.guard")):
        _, record = _load(executor, operation_id)
        for item in record["items"]:
            if item["status"] not in {"in_progress", "failed"}:
                continue
            src, dst = _fingerprint(item["source"]), _fingerprint(item["destination"])
            original = item["source_before"]
            action = item["action"]
            completed = (action == "delete" and src is None or
                         action == "mkdir" and dst is not None and dst["directory"] and dst["symlink"] is None or
                         action in {"copy", "move", "rename"} and dst is not None and
                         dst["sha256"] == original["sha256"] and
                         (action == "copy" and src == original or action != "copy" and src is None))
            unchanged = src == original and dst == item["destination_before"]
            item["status"] = "completed" if completed else "pending" if unchanged else "failed"
            item["reconciled"] = {"postcondition_observed": completed, "unchanged": unchanged,
                                  "attribution": "Observed resource state, not proof of which actor changed it"}
        record["status"] = ("completed" if all(i["status"] == "completed" for i in record["items"])
                            else "failed" if any(i["status"] == "failed" for i in record["items"]) else "reconciled")
        _save(location, record)
    return _summary(record)
