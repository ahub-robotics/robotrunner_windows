"""Bounded cell operations with explicit types and predictable pagination."""
from __future__ import annotations

import builtins
import re
from copy import copy

from openpyxl.cell.cell import MergedCell
from openpyxl.cell.read_only import EMPTY_CELL
from openpyxl.cell.rich_text import CellRichText
from openpyxl.utils import get_column_letter
from pydantic import Field

from toolset.excel.catalog import register
from toolset.excel.common import (
    cell_value, copy_cell, ensure_cell_limit, validate_cell, validate_matrix, validate_range,
)
from toolset.excel.schemas import CellValue, RangeArgs, SheetArgs


class CellArgs(SheetArgs):
    cell: str = Field(description="Single A1 coordinate, for example B3.")


class WriteCellArgs(CellArgs):
    value: CellValue = Field(description="Scalar value; dates use {type: date|datetime, value: ISO string}.")


class ReadRangeArgs(RangeArgs):
    offset: int = Field(default=0, ge=0, description="Zero-based cell offset in row-major order.")
    limit: int | None = Field(default=None, ge=1, description="Maximum cells returned; defaults to executor limit.")


class WriteRangeArgs(SheetArgs):
    start_cell: str = Field(description="Top-left A1 coordinate for the rectangular values matrix.")
    values: list[list[CellValue]] = Field(min_length=1, description="Nonempty rectangular matrix; strings remain text.")


class AppendRowsArgs(SheetArgs):
    values: list[list[CellValue]] = Field(min_length=1, description="Rectangular rows to append after the last nonempty row.")


class CopyRangeArgs(RangeArgs):
    target_sheet: str = Field(description="Destination worksheet in the same workbook.")
    start_cell: str = Field(description="Destination top-left A1 coordinate.")
    include_style: bool = Field(default=True, description="Copy formatting as well as values.")
    translate_formulas: bool = Field(default=False, description="Translate relative references in copied formulas.")


class FindArgs(ReadRangeArgs):
    search: str = Field(min_length=1, description="Literal text to find in cell values or formulas.")
    case_sensitive: bool = False
    exact: bool = Field(default=False, description="Match the entire textual value instead of a substring.")


class ReplaceArgs(RangeArgs):
    search: str = Field(min_length=1, description="Literal text to replace in text cells.")
    replacement: str = Field(description="Replacement text, interpreted literally.")
    case_sensitive: bool = False
    exact: bool = False
    include_formulas: bool = Field(default=False, description="Also replace formula text; references are not otherwise adjusted.")


def _reference(col: int, row: int) -> str:
    return f"{get_column_letter(col)}{row}"


def _bounds_size(bounds) -> int:
    min_col, min_row, max_col, max_row = bounds
    return (max_col - min_col + 1) * (max_row - min_row + 1)


def _range_text(bounds) -> str:
    min_col, min_row, max_col, max_row = bounds
    return f"{_reference(min_col, min_row)}:{_reference(max_col, max_row)}"


def _page(ws, bounds, offset: int, limit: int):
    """Visit just the requested cell page, also supporting streaming worksheets."""
    min_col, min_row, max_col, max_row = bounds
    width = max_col - min_col + 1
    total = _bounds_size(bounds)
    stop = min(total, offset + limit)
    if offset >= stop:
        return
    first_row = min_row + offset // width
    last_row = min_row + (stop - 1) // width
    rows = iter(ws.iter_rows(min_row=first_row, max_row=last_row, min_col=min_col, max_col=max_col))
    for row_index in builtins.range(first_row, last_row + 1):
        # Streaming worksheets can stop at the stored sheet dimension even when
        # a larger max_row is explicit; requested empty cells still belong to the page.
        cells = next(rows, ())
        for col_index in builtins.range(min_col, max_col + 1):
            cell_index = col_index - min_col
            cell = cells[cell_index] if cell_index < len(cells) else EMPTY_CELL
            index = (row_index - min_row) * width + col_index - min_col
            if offset <= index < stop:
                yield _reference(col_index, row_index), cell


def _page_parameters(executor, bounds, offset, limit):
    limit = executor.max_cells if limit is None else limit
    ensure_cell_limit(limit, executor.max_cells)
    total = _bounds_size(bounds)
    end = min(total, offset + limit)
    return limit, {"total_cells": total, "offset": offset,
                   "next_offset": end if end < total else None}


def _value_for_read(value):
    if isinstance(value, CellRichText):
        return str(value)
    # Array/data-table formulas are objects in openpyxl rather than JSON scalars.
    if hasattr(value, "text") and hasattr(value, "ref"):
        return {"type": "array_formula", "formula": value.text, "range": value.ref}
    if value is not None and type(value).__name__ == "DataTableFormula":
        return {"type": "data_table_formula", "range": value.ref}
    return value


def _record(coordinate, cell):
    record = {"cell": coordinate, "value": _value_for_read(cell.value),
              "data_type": cell.data_type}
    # Only non-default formats are reported, so ordinary reads stay compact while
    # tasks that must preserve dates, decimals or leading zeros can observe them.
    number_format = getattr(cell, "number_format", None)
    if isinstance(number_format, str) and number_format != "General":
        record["number_format"] = number_format
    return record


def _put(cell, value):
    """Data-writing tools preserve strings literally; formula tools write formulas."""
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"


def _targets(ws, bounds):
    min_col, min_row, max_col, max_row = bounds
    cells = [ws.cell(row=row, column=col)
             for row in builtins.range(min_row, max_row + 1)
             for col in builtins.range(min_col, max_col + 1)]
    if any(isinstance(cell, MergedCell) for cell in cells):
        raise ValueError("The destination includes a merged cell other than its top-left anchor")
    return cells


def _matrix_destination(start_cell, values):
    coordinate = validate_cell(start_cell)
    start_col, start_row, _, _ = validate_range(coordinate)
    bounds = (start_col, start_row, start_col + len(values[0]) - 1,
              start_row + len(values) - 1)
    validate_range(_range_text(bounds))
    return bounds


@register("Cells", "excel_read_cell", CellArgs)
def read_cell(executor, workbook_id: str, sheet: str, cell: str) -> dict:
    """Read one cell's value and Excel data type; dates are returned in ISO format."""
    coordinate = validate_cell(cell)
    ws = executor.sheet(workbook_id, sheet)
    return _record(coordinate, ws[coordinate])


@register("Cells", "excel_read_range", ReadRangeArgs)
def read_range(executor, workbook_id: str, sheet: str, range: str,
               offset: int = 0, limit: int | None = None) -> dict:
    """Read a bounded page of cells in row-major order (value, data_type and any non-General number_format); follow next_offset for more."""
    bounds = validate_range(range)
    limit, page = _page_parameters(executor, bounds, offset, limit)
    ws = executor.sheet(workbook_id, sheet)
    cells = [_record(address, cell) for address, cell in _page(ws, bounds, offset, limit)]
    return {"range": _range_text(bounds), "cells": cells, **page}


@register("Cells", "excel_write_cell", WriteCellArgs, mutates=True)
def write_cell(executor, workbook_id: str, sheet: str, cell: str, value) -> dict:
    """Write one literal value; use formula tools to write executable Excel formulas."""
    coordinate = validate_cell(cell)
    normalized = cell_value(value)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    target = _targets(ws, validate_range(coordinate))[0]
    _put(target, normalized)
    return _record(coordinate, target)


@register("Cells", "excel_write_range", WriteRangeArgs, mutates=True)
def write_range(executor, workbook_id: str, sheet: str, start_cell: str, values) -> dict:
    """Write a rectangular matrix starting at an A1 cell, preserving string values as text."""
    normalized = validate_matrix(values)
    bounds = _matrix_destination(start_cell, normalized)
    ensure_cell_limit(_bounds_size(bounds), executor.max_cells)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    targets = _targets(ws, bounds)
    flat_values = [value for row in normalized for value in row]
    for target, value in zip(targets, flat_values):
        _put(target, value)
    return {"range": _range_text(bounds), "written_cells": len(targets)}


@register("Cells", "excel_append_rows", AppendRowsArgs, mutates=True)
def append_rows(executor, workbook_id: str, sheet: str, values) -> dict:
    """Append rows after the last nonempty row, ignoring empty styled or inspected cells."""
    normalized = validate_matrix(values)
    ensure_cell_limit(len(normalized) * len(normalized[0]), executor.max_cells)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    # Only stored cells are visited, avoiding a dense iteration over sparse sheets.
    last_row = max((cell.row for cell in ws._cells.values() if cell.value is not None), default=0)
    bounds = _matrix_destination(f"A{last_row + 1}", normalized)
    targets = _targets(ws, bounds)
    for target, value in zip(targets, (value for row in normalized for value in row)):
        _put(target, value)
    return {"range": _range_text(bounds), "appended_rows": len(normalized)}


@register("Cells", "excel_clear_range", RangeArgs, mutates=True)
def clear_range(executor, workbook_id: str, sheet: str, range: str) -> dict:
    """Clear values and formulas in a range while retaining styles and merged-cell layout."""
    bounds = validate_range(range)
    ensure_cell_limit(_bounds_size(bounds), executor.max_cells)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    changed = 0
    for _, cell in _page(ws, bounds, 0, _bounds_size(bounds)):
        if not isinstance(cell, MergedCell):
            changed += cell.value is not None
            cell.value = None
    return {"range": _range_text(bounds), "cleared_cells": changed}


@register("Cells", "excel_copy_range", CopyRangeArgs, mutates=True)
def copy_range(executor, workbook_id: str, sheet: str, range: str, target_sheet: str,
               start_cell: str, include_style: bool = True, translate_formulas: bool = False) -> dict:
    """Copy cells within a workbook, including overlapping ranges, with optional formula translation."""
    from openpyxl.formula.translate import Translator

    bounds = validate_range(range)
    count = _bounds_size(bounds)
    ensure_cell_limit(count, executor.max_cells)
    source_ws = executor.sheet(workbook_id, sheet)
    destination_ws = executor.sheet(workbook_id, target_sheet, writable=True)
    min_col, min_row, max_col, max_row = bounds
    dest_col, dest_row, _, _ = validate_range(validate_cell(start_cell))
    dest_bounds = (dest_col, dest_row, dest_col + max_col - min_col, dest_row + max_row - min_row)
    validate_range(_range_text(dest_bounds))
    # Snapshot before writing so overlapping copies cannot overwrite later source cells.
    source_cells = [copy(cell) for _, cell in _page(source_ws, bounds, 0, count)]
    targets = _targets(destination_ws, dest_bounds)
    formulas = []
    for source, target in zip(source_cells, targets):
        if not isinstance(source, MergedCell) and source.data_type == "f":
            if not isinstance(source.value, str):
                raise ValueError("Array and data-table formulas cannot be copied with this tool")
            formulas.append(Translator(source.value, origin=source.coordinate).translate_formula(target.coordinate)
                            if translate_formulas else source.value)
        else:
            formulas.append(None)
    for source, target, formula in zip(source_cells, targets, formulas):
        if isinstance(source, MergedCell):
            target.value = None
            if include_style:
                target._style = copy(source._style)
        else:
            copy_cell(source, target, include_style=include_style, translate=False)
            if formula is not None:
                target.value = formula
    return {"source_range": _range_text(bounds), "target_sheet": target_sheet,
            "target_range": _range_text(dest_bounds), "copied_cells": count,
            "warnings": ["Merged-cell layout, validation and conditional formatting are not copied."]}


@register("Cells", "excel_find", FindArgs)
def find(executor, workbook_id: str, sheet: str, range: str, search: str,
         offset: int = 0, limit: int | None = None, case_sensitive: bool = False,
         exact: bool = False) -> dict:
    """Find literal text within one page of source cells; next_offset continues the scan."""
    bounds = validate_range(range)
    limit, page = _page_parameters(executor, bounds, offset, limit)
    ws = executor.sheet(workbook_id, sheet)
    query = search if case_sensitive else search.casefold()
    matches, scanned = [], 0
    for address, cell in _page(ws, bounds, offset, limit):
        scanned += 1
        if cell.value is None:
            continue
        text = str(cell.value)
        candidate = text if case_sensitive else text.casefold()
        matches_query = candidate == query if exact else query in candidate
        if matches_query:
            matches.append(_record(address, cell))
    return {"matches": matches, "scanned_cells": scanned, **page}


@register("Cells", "excel_replace", ReplaceArgs, mutates=True)
def replace(executor, workbook_id: str, sheet: str, range: str, search: str,
            replacement: str, case_sensitive: bool = False, exact: bool = False,
            include_formulas: bool = False) -> dict:
    """Replace literal text in a bounded range, skipping formulas unless explicitly requested."""
    bounds = validate_range(range)
    count = _bounds_size(bounds)
    ensure_cell_limit(count, executor.max_cells)
    cell_value(replacement)
    pattern = re.escape(search)
    if exact:
        pattern = f"^{pattern}$"
    compiled = re.compile(pattern, flags=0 if case_sensitive else re.IGNORECASE)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    updates = []
    for _, cell in _page(ws, bounds, 0, count):
        if not isinstance(cell.value, str) or (cell.data_type == "f" and not include_formulas):
            continue
        value, replacements = compiled.subn(lambda _: replacement, cell.value)
        if replacements:
            normalized = cell_value(value)
            if cell.data_type == "f" and not normalized.startswith("="):
                raise ValueError("Replacing formula text must retain its leading '='")
            updates.append((cell, normalized, cell.data_type))
    for cell, value, data_type in updates:
        cell.value = value
        cell.data_type = data_type
    return {"range": _range_text(bounds), "changed_cells": len(updates)}
