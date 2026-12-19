"""Workbook lifecycle and persistence."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Literal

from openpyxl import Workbook, load_workbook
from pydantic import Field

from ..catalog import register
from ..common import atomic_output, validate_sheet_name
from ..schemas import ExcelArgs, WorkbookArgs


class CreateArgs(ExcelArgs):
    sheet_name: str = Field(default="Sheet1", description="Initial visible worksheet name")


class OpenArgs(ExcelArgs):
    path: str = Field(description=(
        "Existing file; accepts absolute paths, paths relative to base_dir, and ~/ for the "
        "runtime user's home. Verify with excel_resolve_path first."
    ))
    mode: Literal["edit", "read_only"] = "edit"
    data_only: bool = Field(default=False, description="Read last cached formula values; requires read_only mode")


class SaveArgs(WorkbookArgs):
    path: str | None = Field(default=None, description=(
        "Destination; accepts absolute paths, paths relative to base_dir, and ~/. "
        "Verify a new destination with excel_resolve_path first; its parent must exist. "
        "Omit to save to the previously opened/saved path."
    ))
    overwrite: bool = False


class ResolvePathArgs(ExcelArgs):
    path: str = Field(min_length=1, description=(
        "File or directory to inspect. ~ is the runtime user's home; relative paths use "
        "base_dir. No shell or environment-variable expansion."
    ))


class CloseArgs(WorkbookArgs):
    discard_changes: bool = False


def _info(workbook_id, entry):
    return {"workbook_id": workbook_id, "path": str(entry.path) if entry.path else None,
            "sheets": entry.workbook.sheetnames, "read_only": entry.read_only,
            "data_only": entry.data_only, "dirty": entry.dirty, "keep_vba": entry.keep_vba}


@register("Workbooks", "excel_resolve_path", ResolvePathArgs)
def resolve_path(executor, path):
    """Resolve and inspect a local file or directory without creating anything.

    Returns the absolute path, existence/type, parent directory status, runtime home,
    base_dir and platform. Use before opening or saving a new path; for macOS Desktop
    verify ~/Desktop/<filename>.xlsx. A missing output file is normal when parent_is_dir
    is true; this does not guarantee write permission.
    """
    target = executor.resolve_path(path)
    return {"path": str(target), "exists": target.exists(),
            "is_file": target.is_file(), "is_dir": target.is_dir(),
            "parent": str(target.parent), "parent_is_dir": target.parent.is_dir(),
            "base_dir": str(executor.base_dir), "home_dir": str(Path.home().resolve()),
            "platform": sys.platform}


@register("Workbooks", "excel_create_workbook", CreateArgs)
def create_workbook(executor, sheet_name="Sheet1"):
    """Create an unsaved .xlsx workbook and return its session workbook_id."""
    validate_sheet_name(sheet_name)
    book = Workbook()
    book.active.title = sheet_name
    workbook_id = executor.add_workbook(book, dirty=True)
    return _info(workbook_id, executor.entry(workbook_id))


@register("Workbooks", "excel_open_workbook", OpenArgs)
def open_workbook(executor, path, mode="edit", data_only=False):
    """Open .xlsx or .xlsm; preserve VBA in .xlsm without executing it. Cached formula values may be absent or stale."""
    path = executor.resolve_path(path)
    if path.suffix.lower() not in {".xlsx", ".xlsm"}:
        raise ValueError("Only .xlsx and .xlsm workbooks are supported")
    if data_only and mode != "read_only":
        raise ValueError("data_only=True requires mode='read_only' to preserve formulas in editable books")
    if mode == "edit" and any(entry.path == path and not entry.read_only for entry in executor._workbooks.values()):
        raise ValueError("This path is already open for editing in this session")
    read_only = mode == "read_only"
    keep_vba = path.suffix.lower() == ".xlsm"
    book = load_workbook(path, read_only=read_only, data_only=data_only,
                         keep_vba=keep_vba, keep_links=True, rich_text=True)
    workbook_id = executor.add_workbook(book, path=path, read_only=read_only,
                                        data_only=data_only, keep_vba=keep_vba)
    return _info(workbook_id, executor.entry(workbook_id))


@register("Workbooks", "excel_list_workbooks", ExcelArgs)
def list_workbooks(executor):
    """List books open in this executor, their paths, sheets and pending changes."""
    return {"workbooks": [_info(key, entry) for key, entry in executor._workbooks.items()]}


@register("Workbooks", "excel_workbook_info", WorkbookArgs)
def workbook_info(executor, workbook_id):
    """Inspect workbook metadata without changing its contents."""
    return _info(workbook_id, executor.entry(workbook_id))


@register("Workbooks", "excel_save_workbook", SaveArgs)
def save_workbook(executor, workbook_id, path=None, overwrite=False):
    """Atomically save a workbook. Supply path for Save As; replacing any existing file requires overwrite=True."""
    entry = executor.entry(workbook_id, writable=True)
    target = executor.resolve_path(path) if path is not None else entry.path
    if target is None:
        raise ValueError("Provide a path when saving a new workbook")
    expected = ".xlsm" if entry.keep_vba else ".xlsx"
    if target.suffix.lower() != expected:
        raise ValueError(f"This workbook must be saved with extension {expected}")
    if any(key != workbook_id and other.path == target and not other.read_only
           for key, other in executor._workbooks.items()):
        raise ValueError("Destination belongs to another editable workbook in this session")
    if not any(sheet.sheet_state == "visible" for sheet in entry.workbook.worksheets):
        raise ValueError("At least one worksheet must remain visible")
    context = executor.persistence_context
    if context is not None:
        context.before_save(entry, target)
    # Guardar en la ruta de la que se abrió o en la que ya se guardó este mismo libro es un
    # «Guardar» normal, no sobrescribir un archivo ajeno: no exige overwrite=True.
    same_file = entry.path is not None and target == entry.path
    with atomic_output(target, overwrite=overwrite or same_file) as temporary:
        entry.workbook.save(temporary)
        if context is not None:
            # Recheck after serialization, immediately before replacement.
            context.check_baseline()
    entry.path = target
    entry.dirty = False
    result = {**_info(workbook_id, entry), "bytes": target.stat().st_size}
    if context is not None:
        result["persistence"] = context.after_save()
    return result


@register("Workbooks", "excel_close_workbook", CloseArgs)
def close_workbook(executor, workbook_id, discard_changes=False):
    """Close a book; save first or explicitly discard its pending changes."""
    entry = executor.entry(workbook_id)
    if entry.dirty and not discard_changes:
        raise ValueError("Workbook has unsaved changes; save it or set discard_changes=True")
    entry.workbook.close()
    if entry.workbook.vba_archive is not None:
        entry.workbook.vba_archive.close()
    del executor._workbooks[workbook_id]
    return {"workbook_id": workbook_id, "closed": True, "discarded_changes": entry.dirty}
