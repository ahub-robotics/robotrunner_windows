"""Worksheet management without implicit worksheet selection."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from toolset.excel.catalog import register
from toolset.excel.common import validate_sheet_name
from toolset.excel.schemas import SheetArgs, WorkbookArgs


class CreateSheetArgs(WorkbookArgs):
    title: str = Field(description="Unique worksheet name (maximum 31 characters).")
    index: int | None = Field(default=None, ge=0, description="Zero-based position; omit to append.")


class RenameSheetArgs(SheetArgs):
    title: str = Field(description="New unique worksheet name.")


class ReorderSheetArgs(SheetArgs):
    index: int = Field(ge=0, description="New zero-based worksheet position.")


class VisibilityArgs(SheetArgs):
    state: Literal["visible", "hidden", "veryHidden"] = Field(description="Worksheet visibility.")


def _unique_title(wb, title: str, *, current=None) -> None:
    validate_sheet_name(title)
    if any(ws is not current and ws.title.casefold() == title.casefold() for ws in wb):
        raise ValueError(f"A worksheet named {title!r} already exists")


def _summary(ws) -> dict:
    return {"name": ws.title, "state": ws.sheet_state,
            "max_row": ws.max_row, "max_column": ws.max_column}


def _require_other_visible(wb, ws) -> None:
    if not any(other is not ws and other.sheet_state == "visible" for other in wb):
        raise ValueError("The workbook must retain at least one visible worksheet")


def _activate_visible(wb) -> None:
    if wb.active is None or wb.active.sheet_state != "visible":
        wb.active = next(ws for ws in wb if ws.sheet_state == "visible")


@register("Worksheets", "excel_list_sheets", WorkbookArgs)
def list_sheets(executor, workbook_id: str) -> dict:
    """List worksheet names, dimensions, visibility and the active worksheet."""
    wb = executor.book(workbook_id)
    return {"sheets": [_summary(ws) for ws in wb],
            "active_sheet": wb.active.title if wb.active is not None else None}


@register("Worksheets", "excel_sheet_info", SheetArgs)
def sheet_info(executor, workbook_id: str, sheet: str) -> dict:
    """Inspect one worksheet, including used bounds and editable-mode structure."""
    ws = executor.sheet(workbook_id, sheet)
    result = _summary(ws)
    # ReadOnlyWorksheet intentionally does not load these structures.
    if hasattr(ws, "merged_cells"):
        result.update({"merged_ranges": sorted(str(ref) for ref in ws.merged_cells.ranges),
                       "freeze_panes": ws.freeze_panes,
                       "tables": list(ws.tables),
                       "autofilter": ws.auto_filter.ref})
    else:
        result["structure_available"] = False
    return result


@register("Worksheets", "excel_create_sheet", CreateSheetArgs, mutates=True)
def create_sheet(executor, workbook_id: str, title: str, index: int | None = None) -> dict:
    """Create an empty worksheet at a zero-based position or append it."""
    wb = executor.book(workbook_id, writable=True)
    _unique_title(wb, title)
    if index is not None and index > len(wb.worksheets):
        raise ValueError("index is beyond the worksheet list")
    ws = wb.create_sheet(title=title, index=index)
    return _summary(ws)


@register("Worksheets", "excel_copy_sheet", RenameSheetArgs, mutates=True)
def copy_sheet(executor, workbook_id: str, sheet: str, title: str) -> dict:
    """Copy cells, styles and supported sheet attributes within the same workbook."""
    wb = executor.book(workbook_id, writable=True)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    _unique_title(wb, title)
    copied = wb.copy_worksheet(ws)
    copied.title = title
    return {**_summary(copied), "warnings": [
        "Worksheet copies include cells and supported attributes; charts, images, tables, "
        "data validation and conditional formatting are not copied by openpyxl."
    ]}


@register("Worksheets", "excel_rename_sheet", RenameSheetArgs, mutates=True)
def rename_sheet(executor, workbook_id: str, sheet: str, title: str) -> dict:
    """Rename a worksheet; formulas referencing its old name are not rewritten."""
    wb = executor.book(workbook_id, writable=True)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    _unique_title(wb, title, current=ws)
    ws.title = title
    return {**_summary(ws), "warnings": [
        "References to the previous sheet name in formulas, charts and defined names are not rewritten."
    ]}


@register("Worksheets", "excel_reorder_sheet", ReorderSheetArgs, mutates=True)
def reorder_sheet(executor, workbook_id: str, sheet: str, index: int) -> dict:
    """Move a worksheet to a zero-based position while preserving the active sheet."""
    wb = executor.book(workbook_id, writable=True)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    if index >= len(wb.worksheets):
        raise ValueError("index is beyond the worksheet list")
    active = wb.active
    wb.move_sheet(ws, offset=index - wb.index(ws))
    if active is not None:
        wb.active = active
    return {"sheets": wb.sheetnames}


@register("Worksheets", "excel_delete_sheet", SheetArgs, mutates=True)
def delete_sheet(executor, workbook_id: str, sheet: str) -> dict:
    """Delete a worksheet while retaining at least one visible worksheet."""
    wb = executor.book(workbook_id, writable=True)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    _require_other_visible(wb, ws)
    active = wb.active
    wb.remove(ws)
    if active is not None and active is not ws:
        wb.active = active
    _activate_visible(wb)
    return {"deleted": sheet, "sheets": wb.sheetnames, "warnings": [
        "References to the deleted worksheet are not rewritten."
    ]}


@register("Worksheets", "excel_activate_sheet", SheetArgs, mutates=True)
def activate_sheet(executor, workbook_id: str, sheet: str) -> dict:
    """Choose the visible worksheet that Excel displays when the workbook opens."""
    wb = executor.book(workbook_id, writable=True)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    if ws.sheet_state != "visible":
        raise ValueError("A hidden worksheet cannot be activated")
    wb.active = ws
    return {"active_sheet": ws.title}


@register("Worksheets", "excel_set_sheet_visibility", VisibilityArgs, mutates=True)
def set_sheet_visibility(executor, workbook_id: str, sheet: str, state: str) -> dict:
    """Show or hide a worksheet, preserving a visible active worksheet."""
    wb = executor.book(workbook_id, writable=True)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    if state != "visible":
        _require_other_visible(wb, ws)
    ws.sheet_state = state
    _activate_visible(wb)
    return _summary(ws)
