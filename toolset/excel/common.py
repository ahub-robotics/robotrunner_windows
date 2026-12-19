"""Validation and cell-copy primitives shared by Excel categories."""
from __future__ import annotations

import math
import os
import re
import tempfile
from contextlib import contextmanager
from copy import copy
from datetime import date, datetime
from pathlib import Path

from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.formula.translate import Translator
from openpyxl.utils.cell import get_column_letter, range_boundaries

from .schemas import DateValue

MAX_ROW = 1_048_576
MAX_COLUMN = 16_384


def validate_range(ref: str) -> tuple[int, int, int, int]:
    if not isinstance(ref, str) or not re.fullmatch(r"\$?[A-Za-z]{1,3}\$?[1-9][0-9]*(?::\$?[A-Za-z]{1,3}\$?[1-9][0-9]*)?", ref):
        raise ValueError("Expected a finite A1 cell or rectangular range")
    c1, r1, c2, r2 = range_boundaries(ref.upper())
    if not (1 <= c1 <= c2 <= MAX_COLUMN and 1 <= r1 <= r2 <= MAX_ROW):
        raise ValueError("Range is reversed or exceeds Excel worksheet bounds")
    return c1, r1, c2, r2


def validate_cell(ref: str) -> str:
    c1, r1, c2, r2 = validate_range(ref)
    if ":" in ref or (c1, r1) != (c2, r2):
        raise ValueError("Expected a single cell")
    return f"{get_column_letter(c1)}{r1}"


def validate_sheet_name(title: str) -> str:
    if not title or len(title) > 31 or re.search(r"[\\/*?:\[\]]", title) or ILLEGAL_CHARACTERS_RE.search(title) or title.startswith("'") or title.endswith("'"):
        raise ValueError("Worksheet names must have 1–31 characters and no invalid Excel characters")
    return title


def cell_value(value):
    if isinstance(value, dict):
        value = DateValue.model_validate(value)
    if isinstance(value, DateValue):
        value = date.fromisoformat(value.value) if value.type == "date" else datetime.fromisoformat(value.value)
    if isinstance(value, datetime) and value.tzinfo is not None:
        raise ValueError("Excel datetimes must not contain a timezone")
    if isinstance(value, str) and (len(value) > 32767 or ILLEGAL_CHARACTERS_RE.search(value)):
        raise ValueError("Cell text contains illegal control characters or exceeds 32767 characters")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Excel numeric values must be finite")
    if value is not None and not isinstance(value, (str, int, float, bool, date, datetime)):
        raise ValueError("Unsupported cell value")
    return value


def validate_matrix(values) -> list[list]:
    if not isinstance(values, list) or not values or not all(isinstance(row, list) and row for row in values):
        raise ValueError("Values must be a nonempty matrix")
    if any(len(row) != len(values[0]) for row in values):
        raise ValueError("All matrix rows must have equal length")
    return [[cell_value(value) for value in row] for row in values]


def ensure_cell_limit(count: int, limit: int) -> None:
    if count < 0 or count > limit:
        raise ValueError(f"Operation exceeds the limit of {limit} cells; use smaller ranges")


def copy_cell(source, target, include_style: bool = True, translate: bool = False) -> None:
    value = source.value
    if translate and source.data_type == "f" and isinstance(value, str):
        value = Translator(value, origin=source.coordinate).translate_formula(target.coordinate)
    target.value = value
    target.data_type = source.data_type
    if include_style:
        target._style = copy(source._style)
        target.comment = copy(source.comment)
        target.hyperlink = copy(source.hyperlink)


def free_path(path: Path) -> Path:
    """Primer nombre libre junto a path: nombre_2.ext, nombre_3.ext..."""
    path = Path(path)
    number = 2
    while (candidate := path.with_name(f"{path.stem}_{number}{path.suffix}")).exists():
        number += 1
    return candidate


@contextmanager
def atomic_output(path: Path, *, overwrite: bool = False):
    """Publish only a complete file; the no-overwrite branch is race-safe."""
    path = Path(path)
    if path.exists() and not overwrite:
        raise FileExistsError(
            f"Destination exists: {path}. If it is not this workflow's own file, save to a free name "
            f"such as {free_path(path)} and report it; set overwrite=True only when replacing it was requested")
    if not path.parent.is_dir():
        raise FileNotFoundError(f"Destination directory does not exist: {path.parent}")
    fd, temporary = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=path.suffix, dir=path.parent)
    os.close(fd)
    temporary = Path(temporary)
    try:
        yield temporary
        # Flush bytes before publishing the name. A successful tool return must
        # not merely describe a replacement still pending in userspace buffers.
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        if overwrite:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)
