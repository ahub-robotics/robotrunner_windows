"""Worksheet layout and bounded structural edits."""
from __future__ import annotations

import builtins

from openpyxl.utils import get_column_letter
from pydantic import Field

from toolset.excel.catalog import register
from toolset.excel.common import ensure_cell_limit, validate_cell, validate_range
from toolset.excel.schemas import RangeArgs, SheetArgs


MAX_ROW = 1_048_576
MAX_COLUMN = 16_384
DEPENDENCY_WARNING = (
    "openpyxl does not update dependent formulas, table/chart ranges, defined names, "
    "validation, conditional formatting or row/column dimension metadata after structural edits."
)


class AxisEditArgs(SheetArgs):
    index: int = Field(ge=1, description="One-based row or column position.")
    amount: int = Field(default=1, ge=1, description="Number of rows or columns to insert or delete.")


class RowDimensionsArgs(SheetArgs):
    start: int = Field(ge=1, le=MAX_ROW, description="First one-based row index.")
    end: int | None = Field(default=None, ge=1, le=MAX_ROW, description="Last row; omit for one row.")
    height: float | None = Field(default=None, gt=0, le=409, description="Row height in points.")
    hidden: bool | None = Field(default=None, description="Hide or show these rows.")


class ColumnDimensionsArgs(SheetArgs):
    start: int = Field(ge=1, le=MAX_COLUMN, description="First one-based column index (A=1).")
    end: int | None = Field(default=None, ge=1, le=MAX_COLUMN, description="Last column; omit for one column.")
    width: float | None = Field(default=None, gt=0, le=255, description="Column width in Excel character units.")
    hidden: bool | None = Field(default=None, description="Hide or show these columns.")


class MergeArgs(RangeArgs):
    allow_data_loss: bool = Field(default=False, description="Allow discarding populated cells other than the top-left cell.")


class FreezeArgs(SheetArgs):
    cell: str | None = Field(default=None, description="First scrolling cell, e.g. B2; null or A1 removes frozen panes.")


def _edit_axis(executor, workbook_id, sheet, index, amount, *, axis, insert):
    maximum = MAX_ROW if axis == "rows" else MAX_COLUMN
    if index > maximum or index + amount - 1 > maximum:
        raise ValueError("Requested rows or columns exceed Excel bounds")
    ws = executor.sheet(workbook_id, sheet, writable=True)
    used = ws.max_row if axis == "rows" else ws.max_column
    breadth = ws.max_column if axis == "rows" else ws.max_row
    if insert and used >= index and used + amount > maximum:
        raise ValueError("Insertion would shift existing cells beyond Excel bounds")
    # openpyxl moves a dense bounding rectangle, even for sparse worksheets.
    footprint = max(max(0, used - index + 1), amount) * breadth
    ensure_cell_limit(footprint, executor.max_cells)
    for merged in ws.merged_cells.ranges:
        merge_end = merged.max_row if axis == "rows" else merged.max_col
        if merge_end >= index:
            raise ValueError("Unmerge affected cell ranges before inserting or deleting rows/columns")
    method = getattr(ws, ("insert_" if insert else "delete_") + ("rows" if axis == "rows" else "cols"))
    method(index, amount)
    return {"axis": axis, "index": index, "amount": amount,
            "operation": "insert" if insert else "delete", "warnings": [DEPENDENCY_WARNING]}


@register("Structure", "excel_insert_rows", AxisEditArgs, mutates=True)
def insert_rows(executor, workbook_id: str, sheet: str, index: int, amount: int = 1) -> dict:
    """Insert rows before an index; dependent references are not rewritten. Unmerge affected ranges first."""
    return _edit_axis(executor, workbook_id, sheet, index, amount, axis="rows", insert=True)


@register("Structure", "excel_delete_rows", AxisEditArgs, mutates=True)
def delete_rows(executor, workbook_id: str, sheet: str, index: int, amount: int = 1) -> dict:
    """Delete rows at an index; dependent references are not rewritten. Unmerge affected ranges first."""
    return _edit_axis(executor, workbook_id, sheet, index, amount, axis="rows", insert=False)


@register("Structure", "excel_insert_columns", AxisEditArgs, mutates=True)
def insert_columns(executor, workbook_id: str, sheet: str, index: int, amount: int = 1) -> dict:
    """Insert columns before a one-based index; dependent references are not rewritten."""
    return _edit_axis(executor, workbook_id, sheet, index, amount, axis="columns", insert=True)


@register("Structure", "excel_delete_columns", AxisEditArgs, mutates=True)
def delete_columns(executor, workbook_id: str, sheet: str, index: int, amount: int = 1) -> dict:
    """Delete columns at a one-based index; dependent references are not rewritten."""
    return _edit_axis(executor, workbook_id, sheet, index, amount, axis="columns", insert=False)


@register("Structure", "excel_set_row_dimensions", RowDimensionsArgs, mutates=True)
def set_row_dimensions(executor, workbook_id: str, sheet: str, start: int,
                       end: int | None = None, height: float | None = None,
                       hidden: bool | None = None) -> dict:
    """Set row heights and/or visibility for an inclusive row interval."""
    end = start if end is None else end
    if end < start:
        raise ValueError("end must be greater than or equal to start")
    if height is None and hidden is None:
        raise ValueError("Provide height or hidden")
    ensure_cell_limit(end - start + 1, executor.max_cells)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    for index in builtins.range(start, end + 1):
        dimension = ws.row_dimensions[index]
        if height is not None:
            dimension.height = height
        if hidden is not None:
            dimension.hidden = hidden
    return {"start": start, "end": end, "height": height, "hidden": hidden}


@register("Structure", "excel_set_column_dimensions", ColumnDimensionsArgs, mutates=True)
def set_column_dimensions(executor, workbook_id: str, sheet: str, start: int,
                          end: int | None = None, width: float | None = None,
                          hidden: bool | None = None) -> dict:
    """Set column widths and/or visibility for an inclusive one-based interval."""
    end = start if end is None else end
    if end < start:
        raise ValueError("end must be greater than or equal to start")
    if width is None and hidden is None:
        raise ValueError("Provide width or hidden")
    ensure_cell_limit(end - start + 1, executor.max_cells)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    # Existing grouped dimensions may cover multiple columns. Split those groups
    # before applying individual overrides so a hidden group cannot override them.
    from copy import copy
    replacements = []
    for key, dimension in list(ws.column_dimensions.items()):
        dimension.reindex()
        first, last = dimension.min, dimension.max
        if first < last and first <= end and last >= start:
            replacements.append((key, dimension, first, last))
    for key, dimension, first, last in replacements:
        del ws.column_dimensions[key]
        spans = []
        if first < start:
            spans.append((first, start - 1))
        spans.extend((index, index) for index in builtins.range(max(first, start), min(last, end) + 1))
        if last > end:
            spans.append((end + 1, last))
        for first_index, last_index in spans:
            split = copy(dimension)
            split.index = get_column_letter(first_index)
            split.min, split.max = first_index, last_index
            ws.column_dimensions[split.index] = split
    for index in builtins.range(start, end + 1):
        dimension = ws.column_dimensions[get_column_letter(index)]
        if width is not None:
            dimension.width = width
        if hidden is not None:
            dimension.hidden = hidden
    return {"start": start, "end": end, "width": width, "hidden": hidden}


@register("Structure", "excel_merge_cells", MergeArgs, mutates=True)
def merge_cells(executor, workbook_id: str, sheet: str, range: str,
                allow_data_loss: bool = False) -> dict:
    """Merge a rectangle; populated non-anchor cells require allow_data_loss=True."""
    min_col, min_row, max_col, max_row = bounds = validate_range(range)
    ensure_cell_limit((max_col - min_col + 1) * (max_row - min_row + 1), executor.max_cells)
    if min_col == max_col and min_row == max_row:
        raise ValueError("A merge requires at least two cells")
    ws = executor.sheet(workbook_id, sheet, writable=True)
    normalized = f"{get_column_letter(min_col)}{min_row}:{get_column_letter(max_col)}{max_row}"
    for existing in ws.merged_cells.ranges:
        if str(existing) == normalized:
            return {"merged_range": normalized}
        if (existing.min_col <= max_col and existing.max_col >= min_col
                and existing.min_row <= max_row and existing.max_row >= min_row):
            raise ValueError("The requested merge overlaps an existing merged range")
    discarded = []
    for row in ws.iter_rows(min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col):
        for cell in row:
            if (cell.row, cell.column) != (min_row, min_col) and cell.value is not None:
                discarded.append(cell.coordinate)
    if discarded and not allow_data_loss:
        raise ValueError("Merge would discard populated cells; clear them or set allow_data_loss=True")
    ws.merge_cells(normalized)
    return {"merged_range": normalized, "discarded_cells": discarded}


@register("Structure", "excel_unmerge_cells", RangeArgs, mutates=True)
def unmerge_cells(executor, workbook_id: str, sheet: str, range: str) -> dict:
    """Unmerge one exact merged range; its value remains in the top-left cell."""
    min_col, min_row, max_col, max_row = validate_range(range)
    normalized = f"{get_column_letter(min_col)}{min_row}:{get_column_letter(max_col)}{max_row}"
    ws = executor.sheet(workbook_id, sheet, writable=True)
    if normalized not in {str(existing) for existing in ws.merged_cells.ranges}:
        raise ValueError("The range is not an existing merged range")
    ensure_cell_limit((max_col - min_col + 1) * (max_row - min_row + 1), executor.max_cells)
    ws.unmerge_cells(normalized)
    return {"unmerged_range": normalized}


@register("Structure", "excel_freeze_panes", FreezeArgs, mutates=True)
def freeze_panes(executor, workbook_id: str, sheet: str, cell: str | None = None) -> dict:
    """Freeze rows above and columns left of a cell; null or A1 removes frozen panes."""
    coordinate = validate_cell(cell) if cell is not None else None
    ws = executor.sheet(workbook_id, sheet, writable=True)
    ws.freeze_panes = coordinate
    return {"freeze_panes": ws.freeze_panes}
