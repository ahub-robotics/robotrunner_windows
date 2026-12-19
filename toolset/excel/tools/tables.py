"""Structured tables, workbook names, filter definitions and cell validation."""
from __future__ import annotations

import re
from typing import Literal

from openpyxl.utils import absolute_coordinate, quote_sheetname
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.filters import AutoFilter
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.workbook.defined_name import DefinedName
from pydantic import Field

from toolset.excel.catalog import register
from toolset.excel.common import validate_range
from toolset.excel.schemas import ExcelArgs, RangeArgs, SheetArgs, WorkbookArgs


def _validate_name(name):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,254}", name) or name.upper() in {"R", "C"}:
        raise ValueError("Name must start with a letter or underscore and contain letters, digits, underscores or periods")
    if re.fullmatch(r"[A-Za-z]{1,3}[1-9][0-9]*", name) or re.fullmatch(r"[Rr][0-9]+[Cc][0-9]+", name):
        raise ValueError("Name cannot look like a cell reference")


def _ensure_unused_name(wb, name):
    existing = list(wb.defined_names)
    for ws in wb.worksheets:
        existing.extend(ws.tables)
        existing.extend(ws.defined_names)
    if name.casefold() in {value.casefold() for value in existing}:
        raise ValueError(f"Name already exists in the workbook: {name}")


def _overlaps(left, right):
    a, b, c, d = left
    e, f, g, h = right
    return a <= g and e <= c and b <= h and f <= d


class CreateTableArgs(RangeArgs):
    name: str
    style: str = Field(default="TableStyleMedium9", pattern=r"^TableStyle(?:Light(?:[1-9]|1[0-9]|2[01])|Medium(?:[1-9]|1[0-9]|2[0-8])|Dark(?:[1-9]|1[01]))$")
    row_stripes: bool = True
    column_stripes: bool = False


@register("Tables", "excel_create_table", CreateTableArgs, mutates=True)
def create_table(executor, workbook_id, sheet, range, name, style="TableStyleMedium9", row_stripes=True, column_stripes=False):
    """Create a structured table with unique nonempty text headers and a workbook-wide unique name."""
    bounds = validate_range(range)
    _validate_name(name)
    wb = executor.book(workbook_id, writable=True)
    _ensure_unused_name(wb, name)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    min_col, min_row, max_col, _ = bounds
    headers = [ws.cell(min_row, col).value for col in range_builtin(min_col, max_col + 1)]
    if any(not isinstance(item, str) or not item.strip() for item in headers):
        raise ValueError("All table headers must be nonempty strings")
    if len({item.casefold() for item in headers}) != len(headers):
        raise ValueError("Table headers must be unique, ignoring case")
    if any(ws.cell(min_row, col).data_type == "f" for col in range_builtin(min_col, max_col + 1)):
        raise ValueError("Table headers cannot be formulas")
    if any(_overlaps(bounds, validate_range(table.ref)) for table in ws.tables.values()):
        raise ValueError("Tables cannot overlap")
    if any(_overlaps(bounds, tuple(merged.bounds)) for merged in ws.merged_cells.ranges):
        raise ValueError("Tables cannot include merged cells")
    table = Table(displayName=name, ref=range)
    table.tableStyleInfo = TableStyleInfo(name=style, showFirstColumn=False, showLastColumn=False,
                                         showRowStripes=row_stripes, showColumnStripes=column_stripes)
    ws.add_table(table)
    return {"name": name, "range": range}


# The public argument is named range for consistency with all range tools.
range_builtin = range


@register("Tables", "excel_list_tables", SheetArgs)
def list_tables(executor, workbook_id, sheet):
    """List structured table names, ranges and styles in a worksheet."""
    if executor.entry(workbook_id).read_only:
        raise ValueError("Table metadata is unavailable in read_only mode; reopen in edit mode to inspect it")
    ws = executor.sheet(workbook_id, sheet)
    return {"tables": [{"name": item.displayName, "range": item.ref,
                        "style": item.tableStyleInfo.name if item.tableStyleInfo else None}
                       for item in ws.tables.values()]}


class NamedSheetArgs(SheetArgs):
    name: str


@register("Tables", "excel_delete_table", NamedSheetArgs, mutates=True)
def delete_table(executor, workbook_id, sheet, name):
    """Remove a structured-table definition, retaining its cell values and formatting."""
    ws = executor.sheet(workbook_id, sheet, writable=True)
    if name not in ws.tables:
        raise ValueError(f"Table does not exist: {name}")
    del ws.tables[name]
    return {"deleted_table": name}


class NamedRangeArgs(RangeArgs):
    name: str


@register("Tables", "excel_create_named_range", NamedRangeArgs, mutates=True)
def create_named_range(executor, workbook_id, sheet, range, name):
    """Create a workbook-scoped name referring to one absolute range in an existing worksheet."""
    validate_range(range)
    _validate_name(name)
    wb = executor.book(workbook_id, writable=True)
    executor.sheet(workbook_id, sheet)
    _ensure_unused_name(wb, name)
    ref = f"{quote_sheetname(sheet)}!{absolute_coordinate(range)}"
    wb.defined_names.add(DefinedName(name=name, attr_text=ref))
    return {"name": name, "reference": ref}


@register("Tables", "excel_list_named_ranges", WorkbookArgs)
def list_named_ranges(executor, workbook_id):
    """List workbook-scoped defined names and their stored references or formulas."""
    wb = executor.book(workbook_id)
    return {"names": [{"name": item.name, "reference": item.attr_text}
                      for item in wb.defined_names.values()]}


class NamedWorkbookArgs(WorkbookArgs):
    name: str


@register("Tables", "excel_delete_named_range", NamedWorkbookArgs, mutates=True)
def delete_named_range(executor, workbook_id, name):
    """Delete a workbook-scoped defined name without changing its cells."""
    wb = executor.book(workbook_id, writable=True)
    if name not in wb.defined_names:
        raise ValueError(f"Workbook name does not exist: {name}")
    del wb.defined_names[name]
    return {"deleted_name": name}


class FilterColumn(ExcelArgs):
    column: int = Field(ge=0, description="Zero-based column offset inside the filter range")
    values: list[str]
    include_blanks: bool = False


class FilterArgs(RangeArgs):
    filters: list[FilterColumn] = Field(default_factory=list)


@register("Tables", "excel_set_autofilter", FilterArgs, mutates=True)
def set_autofilter(executor, workbook_id, sheet, range, filters=None):
    """Configure Excel autofilter values; filtering is applied by Excel when the workbook opens."""
    min_col, _, max_col, _ = validate_range(range)
    filters = filters or []
    if any(item.column >= max_col - min_col + 1 for item in filters):
        raise ValueError("Filter column is outside the filter range")
    if len({item.column for item in filters}) != len(filters):
        raise ValueError("Each filter column may be configured only once")
    auto_filter = AutoFilter(ref=range)
    for item in filters:
        auto_filter.add_filter_column(item.column, item.values, blank=item.include_blanks)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    ws.auto_filter = auto_filter
    return {"range": range, "filter_columns": len(filters),
            "warnings": ["This defines filters; openpyxl does not hide or reorder matching rows."]}


@register("Tables", "excel_clear_autofilter", SheetArgs, mutates=True)
def clear_autofilter(executor, workbook_id, sheet):
    """Remove worksheet autofilter settings without changing row visibility."""
    executor.sheet(workbook_id, sheet, writable=True).auto_filter = AutoFilter()
    return {"cleared": True}


class ValidationArgs(RangeArgs):
    kind: Literal["list", "whole", "decimal", "date", "formula"]
    operator: Literal["equal", "notEqual", "lessThan", "lessThanOrEqual", "greaterThan", "greaterThanOrEqual", "between", "notBetween"] | None = None
    formula1: str | None = None
    formula2: str | None = None
    values: list[str] | None = None
    allow_blank: bool = True
    error_message: str = Field(default="The value does not satisfy this cell's validation rule.", max_length=225)


@register("Tables", "excel_add_validation", ValidationArgs, mutates=True)
def add_validation(executor, workbook_id, sheet, range, kind, operator=None,
                   formula1=None, formula2=None, values=None, allow_blank=True,
                   error_message="The value does not satisfy this cell's validation rule."):
    """Add a list, number, date or custom formula rule; Excel enforces it when users edit cells."""
    validate_range(range)
    if kind == "list":
        if (values is None) == (formula1 is None):
            raise ValueError("List validation requires either values or formula1, exclusively")
        if operator is not None or formula2 is not None:
            raise ValueError("List validation does not accept operator or formula2")
        if values is not None:
            if not values or any(not value or any(c in value for c in ',"\r\n') for value in values):
                raise ValueError("Literal list values must be nonempty and cannot contain commas, quotes or newlines; use a range formula instead")
            text = ",".join(values)
            if len(text) > 255:
                raise ValueError("Literal validation lists are limited to 255 characters; use a range formula")
            formula1 = '"' + text + '"'
    elif kind == "formula":
        if not formula1 or not formula1.strip() or values is not None or operator is not None or formula2 is not None:
            raise ValueError("Formula validation requires only formula1")
    else:
        if values is not None or operator is None or not formula1 or not formula1.strip():
            raise ValueError("Number/date validation requires operator and formula1")
        needs_second = operator in ("between", "notBetween")
        if needs_second != (formula2 is not None and bool(formula2.strip())):
            raise ValueError("formula2 is required only for between/notBetween")
    if formula1 is not None and not formula1.strip():
        raise ValueError("formula1 must be nonempty")
    validation = DataValidation(type="custom" if kind == "formula" else kind,
                                operator=operator, formula1=formula1, formula2=formula2,
                                allow_blank=allow_blank, showErrorMessage=True,
                                errorStyle="stop", error=error_message, showDropDown=False)
    validation.add(range)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    ws.add_data_validation(validation)
    return {"validation_index": len(ws.data_validations.dataValidation) - 1, "range": range, "kind": kind}


@register("Tables", "excel_list_validations", SheetArgs)
def list_validations(executor, workbook_id, sheet):
    """List validation rules with zero-based indexes, ranges and formulas."""
    if executor.entry(workbook_id).read_only:
        raise ValueError("Validation metadata is unavailable in read_only mode; reopen in edit mode to inspect it")
    ws = executor.sheet(workbook_id, sheet)
    return {"validations": [{"index": i, "range": str(item.sqref), "kind": item.type,
                             "operator": item.operator, "formula1": item.formula1,
                             "formula2": item.formula2, "allow_blank": item.allow_blank}
                            for i, item in enumerate(ws.data_validations.dataValidation)]}


class DeleteValidationArgs(SheetArgs):
    index: int = Field(ge=0)


@register("Tables", "excel_delete_validation", DeleteValidationArgs, mutates=True)
def delete_validation(executor, workbook_id, sheet, index):
    """Remove the validation rule at a zero-based index from the latest listing."""
    ws = executor.sheet(workbook_id, sheet, writable=True)
    validations = ws.data_validations.dataValidation
    if index >= len(validations):
        raise ValueError("Validation index does not exist; list validations again")
    del validations[index]
    return {"deleted_index": index}
