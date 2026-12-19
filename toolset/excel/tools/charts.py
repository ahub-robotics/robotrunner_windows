"""Create and manage charts whose data is stored in worksheet cells."""
from __future__ import annotations

from typing import Literal

from openpyxl.chart import BarChart, LineChart, PieChart, Reference
from openpyxl.utils import get_column_letter
from pydantic import Field

from toolset.excel.catalog import register
from toolset.excel.common import validate_cell, validate_range
from toolset.excel.schemas import SheetArgs


class ChartArgs(SheetArgs):
    kind: Literal["bar", "line", "pie"]
    data_range: str = Field(description="Numeric series in columns; include the header row when titles_from_data is true")
    categories_range: str | None = Field(default=None, description="One column with one category per data row, excluding headers")
    anchor: str = "E2"
    title: str | None = Field(default=None, max_length=255)
    titles_from_data: bool = True
    width: float = Field(default=15, gt=0, le=100)
    height: float = Field(default=7.5, gt=0, le=100)


@register("Charts", "excel_create_chart", ChartArgs, mutates=True)
def create_chart(executor, workbook_id, sheet, kind, data_range, categories_range=None,
                 anchor="E2", title=None, titles_from_data=True, width=15, height=7.5):
    """Create a bar, line or pie chart using column-oriented series from the same worksheet."""
    c1, r1, c2, r2 = validate_range(data_range)
    anchor = validate_cell(anchor)
    points = r2 - r1 + 1 - int(titles_from_data)
    if points < 1:
        raise ValueError("Chart data needs at least one data row beyond its optional header")
    if kind == "pie" and c1 != c2:
        raise ValueError("Pie charts require exactly one data column")
    category_bounds = None
    if categories_range is not None:
        category_bounds = validate_range(categories_range)
        a, b, c, d = category_bounds
        if a != c or d - b + 1 != points:
            raise ValueError("Categories must be one column with the same number of rows as the data, excluding headers")
    ws = executor.sheet(workbook_id, sheet, writable=True)
    chart = {"bar": BarChart, "line": LineChart, "pie": PieChart}[kind]()
    chart.width = width
    chart.height = height
    if title is not None:
        chart.title = title
    chart.add_data(Reference(ws, min_col=c1, min_row=r1, max_col=c2, max_row=r2),
                   titles_from_data=titles_from_data)
    if category_bounds is not None:
        a, b, c, d = category_bounds
        chart.set_categories(Reference(ws, min_col=a, min_row=b, max_col=c, max_row=d))
    ws.add_chart(chart, anchor)
    return {"chart_index": len(ws._charts) - 1, "kind": kind, "anchor": anchor,
            "series": len(chart.series), "data_points_per_series": points}


def _title(chart):
    title = chart.title
    if title is None or title.tx is None or title.tx.rich is None:
        return None
    return "\n".join("".join(run.t for run in paragraph.r) for paragraph in title.tx.rich.p)


@register("Charts", "excel_list_charts", SheetArgs)
def list_charts(executor, workbook_id, sheet):
    """List charts with zero-based indexes, type, title and anchor cell when available."""
    if executor.entry(workbook_id).read_only:
        raise ValueError("Chart metadata is unavailable in read_only mode; reopen in edit mode to inspect it")
    ws = executor.sheet(workbook_id, sheet)
    charts = []
    # openpyxl has add_chart(), but its chart collection has no public accessor.
    # Keep this version-specific access confined to this category.
    for index, chart in enumerate(ws._charts):
        anchor = chart.anchor
        if not isinstance(anchor, str):
            marker = getattr(anchor, "_from", None)
            anchor = f"{get_column_letter(marker.col + 1)}{marker.row + 1}" if marker is not None else None
        charts.append({"index": index, "kind": type(chart).__name__, "title": _title(chart),
                       "anchor": anchor, "series": len(chart.series)})
    return {"charts": charts}


class DeleteChartArgs(SheetArgs):
    index: int = Field(ge=0)


@register("Charts", "excel_delete_chart", DeleteChartArgs, mutates=True)
def delete_chart(executor, workbook_id, sheet, index):
    """Delete a chart by its zero-based index from the latest chart listing."""
    ws = executor.sheet(workbook_id, sheet, writable=True)
    if index >= len(ws._charts):
        raise ValueError("Chart index does not exist; list charts again")
    del ws._charts[index]
    return {"deleted_index": index}
