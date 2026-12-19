"""Session-local Excel books and LangChain tool execution."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4

from openpyxl.workbook.workbook import Workbook
from openpyxl.workbook.properties import CalcProperties
from pydantic import ValidationError

from toolset.toolUtils import build_toolsets, flatten_toolsets
from .catalog import CATALOG, Spec


def _json_default(value):
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def _json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, default=_json_default, allow_nan=False)


def validation_error(error: ValidationError) -> str:
    return _json({"ok": False, "error": {"type": "ValidationError", "message": str(error)}})


@dataclass
class WorkbookState:
    workbook: Workbook
    path: Path | None = None
    read_only: bool = False
    data_only: bool = False
    dirty: bool = False
    keep_vba: bool = False


def _mark_modified(entry: WorkbookState) -> None:
    entry.dirty = True
    if entry.workbook.calculation is None:
        entry.workbook.calculation = CalcProperties()
    # openpyxl cannot refresh caches. Request a fresh calculation by the app
    # opening the saved book, including books previously in manual mode.
    entry.workbook.calculation.fullCalcOnLoad = True
    entry.workbook.calculation.forceFullCalc = True
    entry.workbook.calculation.calcMode = "auto"


class ExcelExecutor:
    """Manage multiple independent books; changes reach disk only through save."""

    def __init__(self, base_dir: str | Path | None = None, groups: list[str] | None = None,
                 max_cells: int = 10_000, max_file_cells: int = 1_000_000):
        if isinstance(max_cells, bool) or not isinstance(max_cells, int) or max_cells < 1:
            raise ValueError("max_cells must be a positive integer")
        self.base_dir = Path(base_dir or Path.cwd()).expanduser().resolve()
        self.max_cells = max_cells
        # Importar/exportar CSV mueve datos de archivo a libro sin pasar por el modelo:
        # su límite protege memoria y tiempo, no el contexto, y puede ser mucho mayor.
        self.max_file_cells = max(max_cells, max_file_cells)
        self.lock = RLock()
        # Installed only by trusted adapter/runtime code, never tool arguments.
        self.persistence_context = None
        self._workbooks: dict[str, WorkbookState] = {}
        self.tools = get_toolset(self, groups)

    def resolve_path(self, path: str | Path) -> Path:
        path = Path(path).expanduser()
        return (path if path.is_absolute() else self.base_dir / path).resolve()

    def add_workbook(self, workbook: Workbook, **state) -> str:
        workbook_id = "wb_" + uuid4().hex[:12]
        self._workbooks[workbook_id] = WorkbookState(workbook, **state)
        return workbook_id

    def entry(self, workbook_id: str, writable: bool = False) -> WorkbookState:
        try:
            entry = self._workbooks[workbook_id]
        except KeyError:
            raise ValueError(f"Unknown or closed workbook_id: {workbook_id}") from None
        if writable and entry.read_only:
            raise ValueError("Workbook is read-only; open it in edit mode to make changes")
        return entry

    def book(self, workbook_id: str, writable: bool = False) -> Workbook:
        return self.entry(workbook_id, writable).workbook

    def sheet(self, workbook_id: str, sheet: str, writable: bool = False):
        workbook = self.book(workbook_id, writable)
        if sheet not in workbook.sheetnames:
            raise ValueError(f"Worksheet does not exist: {sheet}")
        return workbook[sheet]

    def run(self, operation: str | Spec, **kwargs: Any) -> str:
        """Invoke a registered tool directly with the same validation as LangChain."""
        with self.lock:
            entry = None
            started = False
            try:
                spec = operation if isinstance(operation, Spec) else next(
                    (s for group in CATALOG.values() for s in group if s.name == operation), None)
                if spec is None:
                    raise ValueError(f"Unknown Excel operation: {operation}")
                args = spec.args_schema.model_validate(kwargs)
                values = {name: getattr(args, name) for name in type(args).model_fields}
                if self.persistence_context is not None:
                    self.persistence_context.before_tool(spec, values)
                workbook_id = values.get("workbook_id")
                if spec.mutates and workbook_id:
                    entry = self.entry(workbook_id, writable=True)
                started = True
                result = spec.handler(self, **values)
                if entry is not None:
                    _mark_modified(entry)
                return _json({"ok": True, "data": result})
            except Exception as exc:
                # A backend error can happen after a partial edit. Never conceal
                # such changes by claiming the in-memory book is clean.
                if entry is not None and started:
                    _mark_modified(entry)
                context = {key: kwargs[key] for key in ("workbook_id", "sheet", "range", "cell") if key in kwargs}
                if getattr(exc, "failure_scope", None) == "resource" or isinstance(exc, (ConnectionError, PermissionError)):
                    scope, action = "resource", "reopen"
                else:
                    scope, action = "item", "retry"
                return _json({"ok": False, "error": {"type": type(exc).__name__, "message": str(exc)},
                              "technical_error": {"code": type(exc).__name__, "scope": scope,
                                                  "cause": str(exc), "action": action}, **context})

    def close(self, *, discard_changes: bool = False) -> None:
        """Close the session, refusing to discard any unsaved book implicitly."""
        with self.lock:
            if not discard_changes and any(entry.dirty for entry in self._workbooks.values()):
                raise ValueError("Unsaved workbooks remain; save them or set discard_changes=True")
            for entry in self._workbooks.values():
                entry.workbook.close()
                if entry.workbook.vba_archive is not None:
                    entry.workbook.vba_archive.close()
            self._workbooks.clear()


def get_toolsets(executor: ExcelExecutor | None = None, groups: list[str] | None = None):
    executor = executor if executor is not None else ExcelExecutor(groups=[])
    return build_toolsets(
        CATALOG, lambda spec, values: executor.run(spec, **values), groups=groups,
        schema_for=lambda spec: spec.args_schema, validation_error_handler=validation_error,
    )


def get_toolset(executor: ExcelExecutor | None = None, groups: list[str] | None = None):
    return flatten_toolsets(get_toolsets(executor, groups))
