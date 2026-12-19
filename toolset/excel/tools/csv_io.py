"""CSV interchange with explicit encoding, literal input and atomic output."""
from __future__ import annotations

import codecs
import csv
import re
from datetime import date, datetime, time, timedelta

from openpyxl.cell.cell import MergedCell
from openpyxl.utils import get_column_letter
from pydantic import Field

from toolset.excel.catalog import register
from toolset.excel.common import atomic_output, ensure_cell_limit, validate_cell, validate_matrix, validate_range
from toolset.excel.schemas import RangeArgs, SheetArgs


def _csv_options(delimiter, encoding):
    if len(delimiter) != 1 or delimiter in '\r\n\x00"':
        raise ValueError("Delimiter must be one character other than a newline, null or quote")
    codecs.lookup(encoding)


class ImportCSVArgs(SheetArgs):
    path: str
    start_cell: str = "A1"
    delimiter: str = Field(default=",", min_length=1, max_length=1)
    encoding: str = "utf-8-sig"
    where: dict[str, str] | None = Field(
        default=None, description="Import only the header and the rows whose column equals this exact text, "
        "e.g. {\"hotel_name\": \"Hotel A\"}: one sheet per group without copying and filtering sheets.")
    columns: list[str] | None = Field(default=None, description="Header names to import, in this order.")
    numbers: bool = Field(default=False, description="Store plain numeric text (850.31, -3, 1e3) as numbers so "
                          "they sum and sort; identifiers with leading zeros and formulas stay text.")


_PLAIN_NUMBER = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?([eE][-+]?\d+)?")


def _as_number(value: str):
    if not _PLAIN_NUMBER.fullmatch(value):
        return value
    number = float(value)
    return int(number) if number.is_integer() and "." not in value and "e" not in value.lower() else number


@register("CSV", "excel_import_csv", ImportCSVArgs, mutates=True)
def import_csv(executor, workbook_id, sheet, path, start_cell="A1", delimiter=",", encoding="utf-8-sig",
               where=None, columns=None, numbers=False):
    """Import a rectangular CSV as literal text (or plain numbers with numbers=true), never interpreting formulas.

    where/columns pick rows and columns by the header, so a table can be split into one sheet per group."""
    _csv_options(delimiter, encoding)
    start_cell = validate_cell(start_cell)
    c1, r1, _, _ = validate_range(start_cell)
    source = executor.resolve_path(path)
    rows = []
    count = 0
    header = None
    picks = None
    with source.open("r", encoding=encoding, newline="") as stream:
        for row in csv.reader(stream, delimiter=delimiter, strict=True):
            # Blank physical lines are ignored; a quoted empty field remains a cell.
            if not row:
                continue
            if header is None:
                header = row
                missing = [name for name in [*(where or {}), *(columns or [])] if name not in header]
                if missing:
                    raise ValueError(f"CSV has no columns {missing}; available: {header}")
                picks = [header.index(name) for name in columns] if columns else None
            elif where and any(row[header.index(name)] != str(value) for name, value in where.items()
                               if header.index(name) < len(row)):
                continue
            if picks is not None:
                row = [row[index] if index < len(row) else "" for index in picks]
            count += len(row)
            ensure_cell_limit(count, executor.max_file_cells)
            rows.append(row)
    if not rows:
        executor.sheet(workbook_id, sheet, writable=True)
        return {"path": str(source), "rows": 0, "columns": 0, "written_cells": 0}
    rows = validate_matrix(rows)
    r2, c2 = r1 + len(rows) - 1, c1 + len(rows[0]) - 1
    # Check numeric bounds before constructing a column letter outside Excel.
    if c2 > 16384 or r2 > 1048576:
        raise ValueError("CSV data exceeds Excel worksheet bounds")
    target_range = f"{start_cell}:{get_column_letter(c2)}{r2}"
    ws = executor.sheet(workbook_id, sheet, writable=True)
    targets = []
    for row_offset, row in enumerate(rows):
        for col_offset, value in enumerate(row):
            cell = ws.cell(r1 + row_offset, c1 + col_offset)
            if isinstance(cell, MergedCell):
                raise ValueError("CSV destination includes merged cells; unmerge them before importing")
            targets.append((cell, value))
    for position, (cell, value) in enumerate(targets):
        typed = _as_number(value) if numbers and position >= len(rows[0]) and isinstance(value, str) else value
        cell.value = typed
        if isinstance(typed, str):
            cell.data_type = "s"
    return {"path": str(source), "range": target_range, "rows": len(rows),
            "columns": len(rows[0]), "written_cells": count,
            "values_mode": "numbers_and_text" if numbers else "literal_text",
            **({"data_rows": len(rows) - 1} if where else {})}


class ExportCSVArgs(RangeArgs):
    path: str
    delimiter: str = Field(default=",", min_length=1, max_length=1)
    encoding: str = "utf-8-sig"
    overwrite: bool = False


def _csv_value(value):
    if value is None:
        return ""
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value.total_seconds())
    return value


@register("CSV", "excel_export_csv", ExportCSVArgs)
def export_csv(executor, workbook_id, sheet, range, path, delimiter=",", encoding="utf-8-sig", overwrite=False):
    """Atomically export a range; editable books export formula text, data-only books export cached values."""
    _csv_options(delimiter, encoding)
    c1, r1, c2, r2 = validate_range(range)
    ensure_cell_limit((r2 - r1 + 1) * (c2 - c1 + 1), executor.max_file_cells)
    destination = executor.resolve_path(path)
    if destination.suffix.lower() != ".csv":
        raise ValueError("CSV output must have a .csv extension")
    ws = executor.sheet(workbook_id, sheet)
    with atomic_output(destination, overwrite=overwrite) as temporary:
        with temporary.open("w", encoding=encoding, newline="") as stream:
            writer = csv.writer(stream, delimiter=delimiter)
            for row in ws.iter_rows(min_row=r1, max_row=r2, min_col=c1, max_col=c2, values_only=True):
                writer.writerow([_csv_value(value) for value in row])
    return {"path": str(destination), "range": range, "rows": r2 - r1 + 1,
            "columns": c2 - c1 + 1, "bytes": destination.stat().st_size,
            "formula_mode": "cached_values" if executor.entry(workbook_id).data_only else "formula_text"}
