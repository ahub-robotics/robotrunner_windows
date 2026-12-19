"""Bounded inputs and explicit extraction rules for document tools."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DocumentArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class DocumentLimits(DocumentArgs):
    max_file_bytes: int = Field(default=64 * 1024 * 1024, gt=0)
    max_pixels: int = Field(default=40_000_000, gt=0)
    max_pages: int = Field(default=20, ge=1, le=200)
    max_ocr_words: int = Field(default=50_000, ge=1)
    max_output_bytes: int = Field(default=16 * 1024 * 1024, ge=1024)
    max_timeout: float = Field(default=300, gt=0, le=3600)
    max_cached_documents: int = Field(default=100, ge=1, le=10000)


class PathArgs(DocumentArgs):
    path: str = Field(min_length=1, description="Local file path, absolute, ~/path or relative to base_dir")


class InspectArgs(PathArgs):
    timeout_seconds: float = Field(default=15, gt=0, le=300)


class Region(DocumentArgs):
    left: int = Field(ge=0)
    top: int = Field(ge=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)


class OCRArgs(PathArgs):
    pages: list[int] | None = Field(default=None, min_length=1, description="One-based pages; omitted reads all pages within the configured limit")
    language: str = Field(default="eng", pattern=r"^[A-Za-z0-9_]+(?:\+[A-Za-z0-9_]+)*$")
    psm: int = Field(default=3, ge=3, le=13, description="Tesseract page segmentation mode; 3 auto, 6 uniform text, 11 sparse text")
    dpi: int = Field(default=200, ge=72, le=400)
    timeout_seconds: float = Field(default=60, gt=0, le=3600)

    @model_validator(mode="after")
    def unique_pages(self):
        if self.pages is not None and (any(page < 1 for page in self.pages) or len(set(self.pages)) != len(self.pages)):
            raise ValueError("pages must contain distinct positive one-based page numbers")
        return self


class ViewArgs(PathArgs):
    page: int = Field(default=1, ge=1)
    region: Region | None = None
    dpi: int = Field(default=150, ge=72, le=400)
    max_dimension: int = Field(default=1600, ge=64, le=3000)
    timeout_seconds: float = Field(default=30, gt=0, le=300)


class ReadOCRArgs(DocumentArgs):
    document_id: str = Field(min_length=1)
    page: int = Field(ge=1)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=500, ge=1, le=5000)


class ExtractionField(DocumentArgs):
    name: str = Field(min_length=1, max_length=128)
    pattern: str = Field(min_length=1, max_length=2000, description="Regular expression over observed OCR text, with capture group for the value")
    group: int | str = Field(default=1, description="Capture group number or name; use 0 for entire match")
    page: int | None = Field(default=None, ge=1)
    region: Region | None = None
    case_sensitive: bool = False
    required: bool = True
    occurrence: int | None = Field(default=None, ge=0, description="Explicit zero-based occurrence. Omit to require one distinct observed value")


class ExtractArgs(DocumentArgs):
    document_id: str = Field(min_length=1, description="Opaque identifier returned by document_ocr in this executor")
    fields: list[ExtractionField] = Field(min_length=1, max_length=100)
    timeout_seconds: float = Field(default=30, gt=0, le=300)

    @model_validator(mode="after")
    def unique_names(self):
        if len({field.name for field in self.fields}) != len(self.fields):
            raise ValueError("Extraction field names must be unique")
        return self


class ValidationField(DocumentArgs):
    name: str = Field(min_length=1)
    kind: Literal["string", "date", "decimal", "integer"] = "string"
    required: bool = True
    pattern: str | None = Field(default=None, max_length=2000)
    allowed_values: list[str] | None = None
    date_formats: list[str] = Field(default_factory=lambda: ["%Y-%m-%d"], max_length=20)
    decimal_separator: Literal[".", ","] = "."
    grouping_separator: Literal[".", ",", " ", ""] = ""
    scale: int | None = Field(default=None, ge=0, le=12)
    minimum: str | None = None
    maximum: str | None = None


class ValidateArgs(DocumentArgs):
    values: dict[str, str | None]
    fields: list[ValidationField] = Field(min_length=1, max_length=100)
    allow_extra: bool = False
    timeout_seconds: float = Field(default=30, gt=0, le=300)

    @model_validator(mode="after")
    def unique_names(self):
        if len({field.name for field in self.fields}) != len(self.fields):
            raise ValueError("Validation field names must be unique")
        return self
