"""Explicit repair of a failed task's output contract in the live executor.

Call only while the synchronous executor is stopped (for example in ``rpa>``).
No agent is invoked, no result is edited and no retry is performed. JSON files
and SQLite have no shared transaction: durable backups and an audit journal
allow rollback on errors. An abrupt process exit still loses browser guards;
this helper does not reconstruct them or promise crash-safe browser recovery.
"""

from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import hashlib
import inspect
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
from uuid import uuid4

from .data import validate_output
from .engine import WorkflowExecutor, _children


class SchemaRecoveryError(ValueError):
    """The requested repair was refused or could not be applied consistently."""


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _index(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    tasks = {}

    def visit(sequence):
        for task in sequence:
            if task.get("output_schema") is None:
                task.pop("output_schema", None)  # Same normalization as WorkflowExecutor.
            tasks[task["id"]] = task
            visit(_children(task))

    visit(data["tasks"])
    return tasks


def _atomic_write(path: Path, content: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _checkpoint_copy(executor: WorkflowExecutor, path: Path, *, restore=False) -> None:
    # SQLite's backup API includes committed WAL contents, unlike copying .sqlite.
    with closing(sqlite3.connect(path)) as backup, executor.checkpointer.lock:
        connection = executor.checkpointer.conn
        if connection.in_transaction:
            raise SchemaRecoveryError("SQLite tiene una transacción activa; no se puede reparar.")
        if restore:
            backup.backup(connection)
        else:
            connection.backup(backup)
    if not restore:
        with path.open("rb") as stream:
            os.fsync(stream.fileno())


def repair_failed_output_schema(
    executor: WorkflowExecutor, task_id: str, corrected_plan_path: str | Path,
    *, expected_run_id: str | None = None,
) -> dict[str, Any]:
    """Apply only the current failed simple task's output_schema from a full Plan.

    Keeps the same executor, graph, adapters, supervisors and browser module.
    Backups and ``audit.json`` are stored under the run's ``schema_repairs``.
    A failure restores the original live objects, JSON bytes and SQLite backup.
    The caller must inspect the result and request ``retry`` separately.
    """
    if not isinstance(executor, WorkflowExecutor) or executor._closed:
        raise SchemaRecoveryError("Se necesita un WorkflowExecutor abierto.")
    if expected_run_id is not None and executor.run_id != expected_run_id:
        raise SchemaRecoveryError("expected_run_id no coincide con la ejecución activa.")
    snapshot = executor._snapshot()
    before_state = deepcopy(snapshot.values)
    current = before_state.get("current") or {}
    if before_state.get("status") != "failed" or current.get("task_id") != task_id:
        raise SchemaRecoveryError("Solo se puede reparar el contrato de la tarea fallida actual.")
    if executor.tasks[task_id]["kind"] != "simple" or snapshot.next or executor._has_interrupt(snapshot):
        raise SchemaRecoveryError("La tarea debe ser simple y estar detenida sin trabajo pendiente.")

    source = Path(corrected_plan_path).expanduser().resolve()
    plan_path, manifest_path = executor.directory / "plan.json", executor.directory / "run.json"
    if source in {plan_path.resolve(), manifest_path.resolve()}:
        raise SchemaRecoveryError("Usa una copia corregida; no sobrescribas plan.json ni run.json.")
    candidate = type(executor.plan).model_validate_json(source.read_bytes())
    candidate_data = candidate.model_dump(mode="json")
    candidate_tasks = _index(candidate_data)
    if task_id not in candidate_tasks or not candidate_tasks[task_id].get("output_schema"):
        raise SchemaRecoveryError("El plan corregido debe conservar un output_schema explícito.")
    schema = candidate_tasks[task_id]["output_schema"]
    comparison = deepcopy(candidate_data)
    comparison_task = _index(comparison)[task_id]
    if "output_schema" in executor.tasks[task_id]:
        comparison_task["output_schema"] = executor.tasks[task_id]["output_schema"]
    else:
        comparison_task.pop("output_schema", None)
    if _json(comparison) != _json(executor.plan_data):
        raise SchemaRecoveryError("Solo puede cambiar output_schema de la tarea fallida actual.")
    if _json(schema) == _json(executor.tasks[task_id].get("output_schema")):
        raise SchemaRecoveryError("El contrato corregido no contiene cambios.")
    for record in before_state.get("history", []):
        if record.get("task_id") == task_id and record.get("status") == "completed":
            validate_output(record["output"], candidate_tasks[task_id]["output_type"], schema)

    original_plan, original_manifest = plan_path.read_bytes(), manifest_path.read_bytes()
    manifest = json.loads(original_manifest)
    before_hash = hashlib.sha256(_json(executor.plan_data)).hexdigest()
    live_data = executor.plan.model_dump(mode="json")
    _index(live_data)
    if (before_hash != executor.plan_hash or manifest.get("plan_hash") != before_hash
            or before_state.get("plan_hash") != before_hash
            or manifest.get("run_id") != executor.run_id
            or before_state.get("run_id") != executor.run_id
            or _json(json.loads(original_plan)) != _json(executor.plan_data)
            or _json(live_data) != _json(executor.plan_data)
            or candidate.get_supervision_specs() != executor.specifications):
        raise SchemaRecoveryError("Plan, manifiesto, checkpoint o ámbitos no coinciden; no se ha reparado.")

    backup_root = executor.directory / "schema_repairs"
    for pending in backup_root.glob("*/audit.json"):
        if json.loads(pending.read_bytes()).get("status") in {"prepared", "rollback_failed"}:
            raise SchemaRecoveryError(f"Existe una reparación pendiente de recuperación: {pending}")
    backup = backup_root / uuid4().hex
    backup.mkdir(parents=True)
    _atomic_write(backup / "plan.json", original_plan)
    _atomic_write(backup / "run.json", original_manifest)
    _checkpoint_copy(executor, backup / "checkpoints.sqlite")
    after_hash = hashlib.sha256(_json(candidate_data)).hexdigest()
    audit = {
        "status": "prepared", "run_id": executor.run_id, "task_id": task_id,
        "task_path": current["task_path"], "before_plan_hash": before_hash,
        "after_plan_hash": after_hash, "corrected_plan_path": str(source),
        "backup_directory": str(backup.resolve()), "retry_required": True,
        "before_output_schema": executor.tasks[task_id].get("output_schema"),
        "after_output_schema": schema,
    }
    audit_path = backup / "audit.json"
    _atomic_write(audit_path, _json(audit))
    originals = executor.plan, executor.plan_data, executor.tasks, executor.plan_hash
    # Do not roll back another thread's work if the caller ignored the single-thread rule.
    if executor._snapshot().config != snapshot.config:
        audit["status"] = "cancelled"
        _atomic_write(audit_path, _json(audit))
        raise SchemaRecoveryError("El checkpoint cambió durante la reparación; no se ha modificado.")
    try:
        _atomic_write(plan_path, _json(candidate_data))
        _atomic_write(manifest_path, _json({**manifest, "plan_hash": after_hash}))
        updated_current = {**current, "output_schema": deepcopy(schema)}
        executor.graph.update_state(executor.config, {
            "plan_hash": after_hash, "current": updated_current,
        }, as_node="execute")
        executor.plan, executor.plan_data = candidate, candidate_data
        executor.tasks, executor.plan_hash = candidate_tasks, after_hash
        expected_state = {**before_state, "plan_hash": after_hash, "current": updated_current}
        if executor._snapshot().values != expected_state:
            raise SchemaRecoveryError("El checkpoint no conserva el estado original de ejecución.")
        audit["status"] = "applied"
        _atomic_write(audit_path, _json(audit))
    except BaseException as exc:
        executor.plan, executor.plan_data, executor.tasks, executor.plan_hash = originals
        rollback_errors = []
        for restore in (
            lambda: _atomic_write(plan_path, original_plan),
            lambda: _atomic_write(manifest_path, original_manifest),
            lambda: _checkpoint_copy(executor, backup / "checkpoints.sqlite", restore=True),
        ):
            try:
                restore()
            except BaseException as rollback_error:
                rollback_errors.append(f"{type(rollback_error).__name__}: {rollback_error}")
        audit.update(status="rollback_failed" if rollback_errors else "rolled_back",
                     error=f"{type(exc).__name__}: {exc}", rollback_errors=rollback_errors)
        try:
            _atomic_write(audit_path, _json(audit))
        except BaseException as audit_error:
            rollback_errors.append(f"Auditoría: {audit_error}")
        outcome = "No continúes: rollback incompleto" if rollback_errors else "Estado original restaurado"
        raise SchemaRecoveryError(f"{outcome}. Copias y diagnóstico: {backup.resolve()}") from exc

    result = {key: value for key, value in audit.items()
              if key not in {"before_output_schema", "after_output_schema"}}
    try:
        executor.log.event("OUTPUT_SCHEMA_REPAIRED", "Contrato corregido; reintento pendiente",
                           level="WARNING", **result)
    except Exception as exc:
        # audit.json is already durable; a secondary log error must not undo success.
        result["log_warning"] = str(exc)
    return result


def repair_from_debugger(
    task_id: str, corrected_plan_path: str | Path, *, expected_run_id: str | None = None,
) -> dict[str, Any]:
    """Find the active DebugConsole.do_pm on the call stack, without PDB ``up``.

    Example in PDB: ``!repair_from_debugger('task', '/copy/plan.corrected.json',
    expected_run_id='observed-run-id')``. Then ``continue`` returns to ``rpa>``.
    This deliberately fails outside a live console post-mortem session.
    """
    from .console import DebugConsole

    frame = inspect.currentframe()
    try:
        while frame is not None:
            owner = frame.f_locals.get("self")
            if frame.f_code is DebugConsole.do_pm.__code__ and isinstance(owner, DebugConsole):
                return repair_failed_output_schema(
                    owner.executor, task_id, corrected_plan_path, expected_run_id=expected_run_id,
                )
            frame = frame.f_back
    finally:
        del frame
    raise SchemaRecoveryError("Usa este helper dentro de pm en la consola rpa> de la ejecución activa.")
