"""Formula text editing and relative-reference translation, without evaluation."""
from __future__ import annotations

from openpyxl.formula.translate import Translator
from pydantic import Field

from toolset.excel.catalog import register
from toolset.excel.common import cell_value, ensure_cell_limit, validate_cell, validate_range
from toolset.excel.schemas import RangeArgs
from .cells import CellArgs, ReadRangeArgs, _bounds_size, _page, _page_parameters, _range_text, _record, _targets


class WriteFormulaArgs(CellArgs):
    formula: str = Field(min_length=2, description="Excel formula beginning with '='; use English function names and commas.")


class FillFormulaArgs(RangeArgs):
    formula: str = Field(min_length=2, description="Formula text beginning with '=', expressed relative to origin_cell.")
    origin_cell: str | None = Field(default=None, description="Formula's source coordinate; defaults to the range's top-left cell.")


def _validate_formula(formula):
    cell_value(formula)
    if not formula.startswith("=") or len(formula) < 2:
        raise ValueError("Formula must begin with '=' and contain an expression")
    return formula


@register("Formulas", "excel_read_formulas", ReadRangeArgs)
def read_formulas(executor, workbook_id: str, sheet: str, range: str,
                  offset: int = 0, limit: int | None = None) -> dict:
    """List formula cells in a page; open in edit/formula mode rather than cached-value mode."""
    if executor.entry(workbook_id).data_only:
        raise ValueError("Formula text is unavailable in a workbook opened with data_only=True")
    bounds = validate_range(range)
    limit, page = _page_parameters(executor, bounds, offset, limit)
    ws = executor.sheet(workbook_id, sheet)
    return {"range": _range_text(bounds),
            "formulas": [_record(address, cell) for address, cell in _page(ws, bounds, offset, limit)
                         if cell.data_type == "f"], **page}


@register("Formulas", "excel_write_formula", WriteFormulaArgs, mutates=True)
def write_formula(executor, workbook_id: str, sheet: str, cell: str, formula: str) -> dict:
    """Store one Excel formula without evaluating it; calculation requires an Excel-compatible application."""
    coordinate = validate_cell(cell)
    formula = _validate_formula(formula)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    target = _targets(ws, validate_range(coordinate))[0]
    target.value = formula
    return {"cell": coordinate, "formula": formula, "calculated": False}


@register("Formulas", "excel_fill_formula", FillFormulaArgs, mutates=True)
def fill_formula(executor, workbook_id: str, sheet: str, range: str, formula: str,
                  origin_cell: str | None = None) -> dict:
    """Fill a range by translating a formula's relative references; formulas are not evaluated."""
    bounds = validate_range(range)
    ensure_cell_limit(_bounds_size(bounds), executor.max_cells)
    formula = _validate_formula(formula)
    origin = validate_cell(origin_cell) if origin_cell is not None else _range_text(bounds).split(":")[0]
    translator = Translator(formula, origin=origin)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    targets = _targets(ws, bounds)
    # Translation can fail on a negative reference; validate every result first.
    translated = [translator.translate_formula(target.coordinate) for target in targets]
    for target, value in zip(targets, translated):
        target.value = value
    return {"range": _range_text(bounds), "written_formulas": len(targets), "calculated": False}
