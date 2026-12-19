"""Cell styles and conditional formatting using typed, bounded options."""
from __future__ import annotations

from copy import copy
from typing import Annotated, Literal

from openpyxl.formatting.rule import CellIsRule, ColorScaleRule, DataBarRule
from openpyxl.styles import PatternFill, Side
from pydantic import Field

from toolset.excel.catalog import register
from toolset.excel.common import ensure_cell_limit, validate_range
from toolset.excel.schemas import ExcelArgs, RangeArgs, SheetArgs

Color = Annotated[str, Field(pattern=r"^(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")]
BorderStyle = Literal["dashDot", "dashDotDot", "dashed", "dotted", "double", "hair", "medium", "mediumDashDot", "mediumDashDotDot", "mediumDashed", "slantDashDot", "thick", "thin"]
Comparison = Literal["equal", "notEqual", "lessThan", "lessThanOrEqual", "greaterThan", "greaterThanOrEqual", "between", "notBetween"]


def _color(value: str) -> str:
    return ("FF" + value if len(value) == 6 else value).upper()


class FontOptions(ExcelArgs):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    size: float | None = Field(default=None, gt=0, le=409)
    bold: bool | None = None
    italic: bool | None = None
    underline: Literal["single", "double", "singleAccounting", "doubleAccounting", "none"] | None = None
    strike: bool | None = None
    color: Color | None = None


class FillOptions(ExcelArgs):
    color: Color


class BorderSide(ExcelArgs):
    style: BorderStyle | None = None
    color: Color | None = None


class BorderOptions(ExcelArgs):
    left: BorderSide | None = None
    right: BorderSide | None = None
    top: BorderSide | None = None
    bottom: BorderSide | None = None


class AlignmentOptions(ExcelArgs):
    horizontal: Literal["general", "left", "center", "right", "fill", "justify", "centerContinuous", "distributed"] | None = None
    vertical: Literal["top", "center", "bottom", "justify", "distributed"] | None = None
    wrap_text: bool | None = None
    shrink_to_fit: bool | None = None
    text_rotation: int | None = Field(default=None, ge=0, le=180)
    indent: float | None = Field(default=None, ge=0, le=250)


class FormatArgs(RangeArgs):
    font: FontOptions | None = None
    fill: FillOptions | None = None
    border: BorderOptions | None = None
    alignment: AlignmentOptions | None = None
    number_format: str | None = Field(default=None, min_length=1, max_length=255)


@register("Formatting", "excel_format_range", FormatArgs, mutates=True)
def format_range(executor, workbook_id, sheet, range, font=None, fill=None, border=None,
                 alignment=None, number_format=None):
    """Apply selected style properties to an A1 range, preserving unspecified properties."""
    min_col, min_row, max_col, max_row = validate_range(range)
    count = (max_col - min_col + 1) * (max_row - min_row + 1)
    ensure_cell_limit(count, executor.max_cells)
    if all(option is None for option in (font, fill, border, alignment, number_format)):
        raise ValueError("Provide at least one formatting option")
    ws = executor.sheet(workbook_id, sheet, writable=True)
    # Construct every replacement before assigning anything, so descriptor errors
    # cannot leave a partially formatted range.
    prepared = []
    for row in ws.iter_rows(min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col):
        for cell in row:
            changes = {}
            if font is not None:
                value = copy(cell.font)
                for key, item in font.model_dump(exclude_none=True).items():
                    setattr(value, "sz" if key == "size" else key,
                            _color(item) if key == "color" else (None if key == "underline" and item == "none" else item))
                changes["font"] = value
            if fill is not None:
                changes["fill"] = PatternFill(fill_type="solid", fgColor=_color(fill.color))
            if border is not None:
                value = copy(cell.border)
                for side_name in ("left", "right", "top", "bottom"):
                    side = getattr(border, side_name)
                    if side is not None:
                        setattr(value, side_name, Side(style=side.style, color=_color(side.color) if side.color else None))
                changes["border"] = value
            if alignment is not None:
                value = copy(cell.alignment)
                for key, item in alignment.model_dump(exclude_none=True).items():
                    setattr(value, key, item)
                changes["alignment"] = value
            if number_format is not None:
                changes["number_format"] = number_format
            prepared.append((cell, changes))
    for cell, changes in prepared:
        for key, value in changes.items():
            setattr(cell, key, value)
    return {"range": range, "formatted_cells": count}


class ConditionalArgs(RangeArgs):
    kind: Literal["comparison", "color_scale", "data_bar"]
    operator: Comparison | None = None
    formulas: list[str] = Field(default_factory=list, max_length=2)
    color: Color = "638EC6"
    start_color: Color = "F8696B"
    end_color: Color = "63BE7B"
    stop_if_true: bool = False


@register("Formatting", "excel_add_conditional_format", ConditionalArgs, mutates=True)
def add_conditional_format(executor, workbook_id, sheet, range, kind, operator=None,
                           formulas=None, color="638EC6", start_color="F8696B",
                           end_color="63BE7B", stop_if_true=False):
    """Add comparison, minimum/maximum color scale, or minimum/maximum data-bar formatting."""
    validate_range(range)
    formulas = formulas or []
    if kind == "comparison":
        needed = 2 if operator in ("between", "notBetween") else 1
        if operator is None or len(formulas) != needed or any(not f.strip() for f in formulas):
            raise ValueError("Comparison formatting requires an operator and one formula (two for between/notBetween)")
        rule = CellIsRule(operator=operator, formula=formulas, stopIfTrue=stop_if_true,
                          fill=PatternFill(fill_type="solid", fgColor=_color(color)))
    else:
        if operator is not None or formulas:
            raise ValueError("operator and formulas apply only to comparison rules")
        if kind == "color_scale":
            rule = ColorScaleRule(start_type="min", start_color=_color(start_color),
                                  end_type="max", end_color=_color(end_color))
        else:
            rule = DataBarRule(start_type="min", end_type="max", color=_color(color), showValue=True)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    ws.conditional_formatting.add(range, rule)
    return {"range": range, "kind": kind, "rule_count": sum(len(ws.conditional_formatting[item]) for item in ws.conditional_formatting)}


@register("Formatting", "excel_list_conditional_formats", SheetArgs)
def list_conditional_formats(executor, workbook_id, sheet):
    """List conditional-format ranges and the type and formulas of their rules."""
    if executor.entry(workbook_id).read_only:
        raise ValueError("Conditional-format metadata is unavailable in read_only mode; reopen in edit mode to inspect it")
    ws = executor.sheet(workbook_id, sheet)
    return {"formats": [{"range": str(item.sqref), "rules": [
        {"type": rule.type, "operator": rule.operator, "formulas": rule.formula}
        for rule in ws.conditional_formatting[item]]} for item in ws.conditional_formatting]}


@register("Formatting", "excel_clear_conditional_formats", RangeArgs, mutates=True)
def clear_conditional_formats(executor, workbook_id, sheet, range):
    """Remove all conditional-format rules registered for the exact A1 range."""
    validate_range(range)
    ws = executor.sheet(workbook_id, sheet, writable=True)
    try:
        count = len(ws.conditional_formatting[range])
    except KeyError as exc:
        raise ValueError("No conditional formatting exists for that exact range") from exc
    del ws.conditional_formatting[range]
    return {"range": range, "removed_rules": count}
