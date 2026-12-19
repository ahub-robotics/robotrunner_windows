"""Shared, JSON-friendly argument types for Excel tools."""
from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, model_validator


class ExcelArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorkbookArgs(ExcelArgs):
    workbook_id: str = Field(description="ID returned by excel_create_workbook or excel_open_workbook")


class SheetArgs(WorkbookArgs):
    sheet: str = Field(description="Exact worksheet name")


class RangeArgs(SheetArgs):
    range: str = Field(description="Finite A1 range, e.g. A1:D20 (no whole-column references)")


class DateValue(ExcelArgs):
    """Explicit dates keep date-like strings and identifiers as text."""

    type: Literal["date", "datetime"]
    value: str = Field(description="ISO 8601 date or timezone-free datetime")

    @model_validator(mode="after")
    def validate_date(self):
        parsed = date.fromisoformat(self.value) if self.type == "date" else datetime.fromisoformat(self.value)
        if isinstance(parsed, datetime) and parsed.tzinfo is not None:
            raise ValueError("Excel datetimes must not contain a timezone")
        return self


CellValue = StrictStr | StrictInt | StrictFloat | StrictBool | DateValue | None
