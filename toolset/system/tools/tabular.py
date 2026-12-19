"""Locale-independent dates, exact decimal strings and complete CSV contracts."""
from __future__ import annotations

import codecs
import csv
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
import hashlib
import io
import re
from typing import Literal

from pydantic import Field

from ..catalog import register
from ..common import ToolError
from ..schemas import PathArgs, SystemArgs
from .content import _read


_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December")
_MONTH_NUMBERS = {name.casefold(): i for i, name in enumerate(_MONTHS, 1)}
_MONTH_NUMBERS.update({name[:3].casefold(): i for i, name in enumerate(_MONTHS, 1)})
_DATE_TOKENS = {"Y": r"(?P<year>[0-9]{4})", "m": r"(?P<month>[0-9]{1,2})",
                "d": r"(?P<day>[0-9]{1,2})", "b": r"(?P<month_name>[A-Za-z]{3})",
                "B": r"(?P<month_name>[A-Za-z]+)"}


class NormalizeDateArgs(SystemArgs):
    value: str = Field(min_length=1, max_length=256)
    input_formats: list[str] = Field(min_length=1, max_length=16,
                                    description="Explicit date formats using %Y, %m, %d, %b or %B (English month names); no locale or date-order guessing")
    output_format: str = "%Y-%m-%d"


class CompareDatesArgs(SystemArgs):
    value: str = Field(min_length=1, max_length=256)
    reference: str = Field(min_length=1, max_length=256, description="Explicit reference date captured once for this workflow, not an implicit moving clock")
    input_formats: list[str] = Field(min_length=1, max_length=16)
    reference_format: str | None = Field(None, description="Format of reference; omitted: ISO %Y-%m-%d or one of input_formats, ambiguity fails")


class NormalizeDecimalArgs(SystemArgs):
    value: str = Field(min_length=1, max_length=256, description="Original numeric text, not a binary float")
    decimal_separator: Literal[".", ","] = "."
    group_separator: str | None = Field(default=None, min_length=1, max_length=1)
    currency_symbols: list[str] = Field(default_factory=list, max_length=16)
    scale: int = Field(default=2, ge=0, le=12)
    rounding: Literal["reject", "half_even", "half_up"] = "reject"


class InspectCSVArgs(PathArgs):
    delimiter: str | None = Field(default=None, min_length=1, max_length=1,
                                  description="Omit to detect among comma, semicolon, tab and pipe; ambiguity fails")
    encoding: str | None = Field(default=None, description="Omit for BOM detection or strict UTF-8; never guesses a legacy code page")
    quotechar: str = Field(default='"', min_length=1, max_length=1)


class ValidateCSVArgs(PathArgs):
    columns: list[str] = Field(min_length=1, description="Exact expected column names in order")
    reference_path: str | None = Field(default=None, description="Optional example CSV whose header, encoding/BOM and record separator must be matched")
    delimiter: str = Field(default=",", min_length=1, max_length=1)
    encoding: str = "utf-8"
    line_terminator: Literal["\n", "\r\n", "\r"] = "\r\n"
    quotechar: str = Field(default='"', min_length=1, max_length=1)
    date_columns: dict[str, str] = Field(default_factory=dict, description="Column name -> exact output date format")
    decimal_columns: dict[str, int] = Field(default_factory=dict, description="Column name -> exact fixed decimal scale, using point and no grouping/currency")
    id_column: str | None = None
    expected_ids: list[str] | None = Field(default=None, description="Complete eligible IDs in required order; validates missing, extra, duplicate and reordered rows")
    required_columns: list[str] = Field(default_factory=list, description="Columns whose data cells must not be empty")
    expected_rows: list[list[str]] | None = Field(default=None, description="Optional exact expected data rows for a final read-back check")
    pattern_columns: dict[str, str] = Field(default_factory=dict, description="Column name -> regex every data cell must fully match (e.g. InvoiceNo -> ^[0-9]+$ when the example has no '#' prefix)")


_DIGITS = re.compile(r"[0-9]+")


def _date_pattern(format_string: str) -> re.Pattern:
    if not isinstance(format_string, str) or not format_string or len(format_string) > 128:
        raise ValueError("Date format must be nonempty and at most 128 characters")
    parts, fields = [], []
    index = 0
    while index < len(format_string):
        character = format_string[index]
        if character == "%":
            index += 1
            token = format_string[index] if index < len(format_string) else ""
            if token == "%":
                parts.append("%")
            elif token in _DATE_TOKENS:
                field = "month" if token in {"m", "b", "B"} else token
                if field in fields:
                    raise ValueError("Date format repeats a calendar component")
                fields.append(field)
                parts.append(_DATE_TOKENS[token])
            else:
                raise ValueError("Supported date directives are %Y, %m, %d, %b and %B; years must include four digits")
        else:
            parts.append(re.escape(character))
        index += 1
    if set(fields) != {"Y", "month", "d"}:
        raise ValueError("A complete date format must contain year, month and day")
    return re.compile("".join(parts), re.IGNORECASE)


def parse_date(value: str, input_formats: list[str]) -> tuple[date, list[str]]:
    """Parse all explicit alternatives and reject dates with conflicting interpretations."""
    if not isinstance(value, str) or not value or len(value) > 256 or not input_formats:
        raise ValueError("A date string and explicit input formats are required")
    candidates: dict[date, list[str]] = {}
    for format_string in input_formats:
        match = _date_pattern(format_string).fullmatch(value.strip())
        if match is None:
            continue
        groups = match.groupdict()
        try:
            month = (int(groups["month"]) if groups.get("month") else
                     _MONTH_NUMBERS[groups["month_name"].casefold()])
            if "%b" in format_string and groups.get("month_name") and len(groups["month_name"]) != 3:
                continue
            if "%B" in format_string and groups.get("month_name") and groups["month_name"].casefold() not in {m.casefold() for m in _MONTHS}:
                continue
            parsed = date(int(groups["year"]), month, int(groups["day"]))
        except (ValueError, KeyError):
            continue
        candidates.setdefault(parsed, []).append(format_string)
    if not candidates:
        raise ToolError("InvalidDate", "Value is not a valid calendar date in the supplied formats")
    if len(candidates) != 1:
        raise ToolError("AmbiguousDate", "Supplied date formats give different dates",
                        details={"candidate_dates": sorted(item.isoformat() for item in candidates)})
    parsed = next(iter(candidates))
    return parsed, candidates[parsed]


def format_date(value: date, format_string: str) -> str:
    _date_pattern(format_string)  # validate exact supported directives before formatting
    replacements = {"Y": f"{value.year:04d}", "m": f"{value.month:02d}", "d": f"{value.day:02d}",
                    "b": _MONTHS[value.month - 1][:3], "B": _MONTHS[value.month - 1], "%": "%"}
    return re.sub(r"%(.)", lambda match: replacements[match[1]], format_string)


@register("Data validation", "system_normalize_date", NormalizeDateArgs)
def normalize_date(executor, value, input_formats, output_format="%Y-%m-%d"):
    """Normalize an explicitly formatted date without locale guessing; ambiguous interpretations fail."""
    parsed, matched = parse_date(value, input_formats)
    return {"value": format_date(parsed, output_format), "iso_date": parsed.isoformat(), "matched_formats": matched}


@register("Data validation", "system_compare_dates", CompareDatesArgs)
def compare_dates(executor, value, reference, input_formats, reference_format=None):
    """Compare a date to an explicit reference date; is_due includes equality and never reads a moving clock."""
    left, _ = parse_date(value, input_formats)
    reference_formats = [reference_format] if reference_format else list(dict.fromkeys(["%Y-%m-%d", *input_formats]))
    right, _ = parse_date(reference, reference_formats)
    return {"value_iso": left.isoformat(), "reference_iso": right.isoformat(),
            "comparison": (left > right) - (left < right), "is_due": left <= right}


def decimal_text(value: str, decimal_separator=".", group_separator=None,
                 currency_symbols=None, scale=2, rounding="reject") -> str:
    """Return fixed-point text; malformed grouping, floats and silent rounding are rejected."""
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ValueError("Numeric input must be a nonempty string of at most 256 characters")
    if decimal_separator not in {".", ","} or group_separator == decimal_separator:
        raise ValueError("Decimal and group separators must differ")
    if group_separator is not None and (len(group_separator) != 1 or group_separator in "+-0123456789\r\n"):
        raise ValueError("Invalid grouping separator")
    if type(scale) is not int or not 0 <= scale <= 12 or rounding not in {"reject", "half_even", "half_up"}:
        raise ValueError("Invalid decimal scale or rounding policy")
    currencies = currency_symbols or []
    if any(not isinstance(symbol, str) or not symbol.strip() or len(symbol) > 16
           or any(character in symbol for character in "0123456789+-\r\n") for symbol in currencies):
        raise ValueError("Currency markers must be nonempty nonnumeric text")
    text, sign = value.strip(), ""
    if text[:1] in {"-", "+"}:
        sign, text = text[:1], text[1:].strip()
    for symbol in sorted(currencies, key=len, reverse=True):
        if text.startswith(symbol):
            text = text[len(symbol):].strip()
            break
        if text.endswith(symbol):
            text = text[:-len(symbol)].strip()
            break
    if text[:1] in {"-", "+"}:
        if sign:
            raise ToolError("InvalidDecimal", "Multiple signs in numeric text")
        sign, text = text[:1], text[1:]
    integer = r"[0-9]+"
    if group_separator:
        separator = re.escape(group_separator)
        integer = rf"(?:[0-9]+|[0-9]{{1,3}}(?:{separator}[0-9]{{3}})+)"
    pattern = integer + rf"(?:{re.escape(decimal_separator)}[0-9]+)?"
    if not re.fullmatch(pattern, text):
        raise ToolError("InvalidDecimal", "Numeric text does not match the explicit separators and currency markers")
    canonical = text.replace(group_separator, "") if group_separator else text
    canonical = sign + canonical.replace(decimal_separator, ".")
    try:
        with localcontext() as context:
            context.prec = max(32, len(canonical) + scale + 4)
            number = Decimal(canonical)
            target = Decimal(1).scaleb(-scale)
            rounded = number.quantize(target, rounding=ROUND_HALF_UP if rounding == "half_up" else ROUND_HALF_EVEN)
            if rounding == "reject" and rounded != number:
                raise ToolError("PrecisionLoss", "Value requires rounding; select an explicit rounding policy")
            # Zero has one canonical spelling, independent of a source's sign.
            if rounded == 0:
                rounded = abs(rounded)
            return format(rounded, f".{scale}f")
    except InvalidOperation as exc:
        raise ToolError("InvalidDecimal", "Numeric value cannot be represented at the requested precision") from exc


@register("Data validation", "system_normalize_decimal", NormalizeDecimalArgs)
def normalize_decimal(executor, value, decimal_separator=".", group_separator=None,
                      currency_symbols=None, scale=2, rounding="reject"):
    """Normalize decimal text exactly, preserving fixed scale and rejecting implicit precision loss."""
    result = decimal_text(value, decimal_separator, group_separator, currency_symbols, scale, rounding)
    return {"value": result, "scale": scale, "rounding": rounding}


def _decode(raw: bytes, encoding: str | None):
    detected = next(((name, bom) for bom, name in (
        (codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
    ) if raw.startswith(bom)), ("utf-8", b""))
    selected = encoding or detected[0]
    name = codecs.lookup(selected).name
    text = raw.decode(selected, errors="strict")
    if text.startswith("\ufeff"):
        text = text[1:]
    return text, {"encoding": name, "has_bom": bool(detected[1]), "bom_hex": detected[1].hex()}


def _record_breaks(text: str, delimiter: str, quotechar: str) -> tuple[dict[str, int], bool]:
    """Count record separators while ignoring newlines inside quoted fields."""
    result: dict[str, int] = {}
    quoted, field_start, index, last_end = False, True, 0, -1
    while index < len(text):
        character = text[index]
        if quoted:
            if character == quotechar:
                if index + 1 < len(text) and text[index + 1] == quotechar:
                    index += 2
                    continue
                quoted = False
        elif character == quotechar and field_start:
            quoted = True
            field_start = False
        elif character == delimiter:
            field_start = True
        elif character in "\r\n":
            terminator = "\r\n" if character == "\r" and text[index:index + 2] == "\r\n" else character
            result[terminator] = result.get(terminator, 0) + 1
            index += len(terminator)
            last_end, field_start = index, True
            continue
        else:
            field_start = False
        index += 1
    return result, last_end == len(text)


def _csv_contents(executor, path, delimiter=None, encoding=None, quotechar='"'):
    target, raw = _read(executor, path)
    text, encoding_info = _decode(raw, encoding)
    if len(quotechar) != 1 or quotechar in "\r\n\x00":
        raise ValueError("Invalid CSV quote character")
    if delimiter is None:
        # Sniffer's line statistics fail on valid multiline quoted fields. Test
        # candidate dialects with the actual CSV parser and require a unique
        # rectangular interpretation with more than one column.
        candidates = []
        for candidate in ",;\t|":
            if candidate == quotechar:
                continue
            try:
                reader = csv.reader(io.StringIO(text, newline=""), delimiter=candidate,
                                    quotechar=quotechar, strict=True)
                header = next(reader, [])
                if len(header) > 1 and all(len(row) == len(header) for row in reader):
                    candidates.append(candidate)
            except csv.Error:
                continue
        if len(candidates) != 1:
            raise ToolError("AmbiguousDialect", "CSV delimiter cannot be established; supply it explicitly")
        delimiter = candidates[0]
    if (len(delimiter) != 1 or delimiter in "\r\n\x00" or len(quotechar) != 1
            or quotechar in "\r\n\x00" or delimiter == quotechar):
        raise ValueError("Invalid CSV delimiter or quote character")
    rows = []
    try:
        for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, quotechar=quotechar, strict=True):
            if len(rows) > executor.limits.max_entries:
                raise ToolError("EntryLimitExceeded", "CSV exceeds max_entries")
            rows.append(row)
    except csv.Error as exc:
        raise ToolError("InvalidCSV", str(exc)) from exc
    breaks, terminal = _record_breaks(text, delimiter, quotechar)
    columns = rows[0] if rows else []
    data = rows[1:]
    return {"path": str(target), "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw),
            "columns": columns, "row_count": len(data), "delimiter": delimiter, "quotechar": quotechar,
            **encoding_info, "line_terminator": next(iter(breaks)) if len(breaks) == 1 else None,
            "line_terminators": breaks, "final_line_terminator": terminal,
            "rectangular": all(len(row) == len(columns) for row in data),
            "unique_headers": len(columns) == len(set(columns))}, data


@register("Data validation", "system_inspect_csv", InspectCSVArgs)
def inspect_csv(executor, path, delimiter=None, encoding=None, quotechar='"'):
    """Inspect complete CSV metadata, BOM and actual record separators without exposing or converting its cells."""
    metadata, _ = _csv_contents(executor, path, delimiter, encoding, quotechar)
    return metadata


@register("Data validation", "system_validate_csv", ValidateCSVArgs)
def validate_csv(executor, path, columns, reference_path=None, delimiter=",", encoding="utf-8",
                 line_terminator="\r\n", quotechar='"', date_columns=None, decimal_columns=None,
                 id_column=None, expected_ids=None, required_columns=None, expected_rows=None,
                 pattern_columns=None):
    """Validate the whole CSV against exact schema, dialect, typed strings and complete ordered eligible IDs; valid=false blocks publication."""
    if not columns or any(not isinstance(column, str) or not column for column in columns) or len(set(columns)) != len(columns):
        raise ValueError("Expected columns must be nonempty unique names")
    date_columns, decimal_columns = date_columns or {}, decimal_columns or {}
    required_columns, pattern_columns = required_columns or [], pattern_columns or {}
    referenced = (set(date_columns) | set(decimal_columns) | set(required_columns) | set(pattern_columns)
                  | ({id_column} if id_column else set()))
    if referenced - set(columns):
        raise ValueError("Validation rules refer to columns outside the expected schema")
    for date_format in date_columns.values():
        _date_pattern(date_format)
    patterns = {}
    for name, pattern in pattern_columns.items():
        if not isinstance(pattern, str) or not pattern or len(pattern) > 256:
            raise ValueError("Column patterns must be nonempty regexes of at most 256 characters")
        try:
            patterns[name] = re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"Invalid pattern for column {name}: {exc}") from exc
    if any(type(scale) is not int or not 0 <= scale <= 12 for scale in decimal_columns.values()):
        raise ValueError("Decimal scales must be integers between 0 and 12")
    if expected_ids is not None and (not id_column or len(set(expected_ids)) != len(expected_ids)
                                     or any(not isinstance(item, str) or not item for item in expected_ids)):
        raise ValueError("expected_ids requires an id_column and unique nonempty strings")
    if expected_rows is not None and any(len(row) != len(columns) for row in expected_rows):
        raise ValueError("Expected data rows must match the schema width")
    errors = []
    def error(code, **details):
        errors.append({"code": code, **details})
    reference = None
    if reference_path:
        reference, _ = _csv_contents(executor, reference_path, None, None, quotechar)
        if reference["columns"] != columns:
            raise ValueError("Reference CSV headers differ from the requested contract")
        if not reference["rectangular"] or reference["line_terminator"] is None:
            raise ValueError("Reference CSV must be rectangular with one consistent record separator")
        expected_encoding, expected_bom = reference["encoding"], reference["has_bom"]
        expected_delimiter, expected_terminator = reference["delimiter"], reference["line_terminator"]
        expected_final = reference["final_line_terminator"]
        metadata, rows = _csv_contents(executor, path, expected_delimiter, None, quotechar)
        # Shape inherited from the example: a column whose example values are all
        # plain digits must stay plain digits (no "#", currency or labels copied
        # from the source document). Explicit rules for the column take precedence.
        explicit = set(date_columns) | set(decimal_columns) | set(patterns)
        reference_rows = _csv_contents(executor, reference_path, expected_delimiter, None, quotechar)[1]
        for index, name in enumerate(columns):
            values = [row[index] for row in reference_rows if len(row) == len(columns)]
            if name not in explicit and values and all(_DIGITS.fullmatch(value) for value in values):
                patterns[name] = _DIGITS
    else:
        expected_encoding = codecs.lookup(encoding).name
        expected_bom = expected_encoding in {"utf-8-sig", "utf-16", "utf-32"}
        expected_delimiter, expected_terminator = delimiter, line_terminator
        expected_final = True
        metadata, rows = _csv_contents(executor, path, delimiter, encoding, quotechar)
    # A UTF-8 BOM is reported independently of decoding; utf-8 and utf-8-sig
    # have the same character encoding but different publication contracts.
    comparable_encoding = lambda value: "utf-8" if value == "utf-8-sig" else value
    if (comparable_encoding(metadata["encoding"]) != comparable_encoding(expected_encoding)
            or metadata["has_bom"] != expected_bom
            or (reference is not None and reference["bom_hex"] != metadata["bom_hex"])):
        error("encoding", expected=expected_encoding, expected_bom=expected_bom,
              actual=metadata["encoding"], actual_bom=metadata["has_bom"])
    if metadata["delimiter"] != expected_delimiter:
        error("delimiter", expected=expected_delimiter, actual=metadata["delimiter"])
    if metadata["columns"] != columns:
        error("headers", expected=columns, actual=metadata["columns"])
    if metadata["line_terminator"] != expected_terminator or metadata["final_line_terminator"] != expected_final:
        error("line_terminator", expected=expected_terminator, actual=metadata["line_terminator"],
              expected_final=expected_final, final=metadata["final_line_terminator"])
    positions = {name: index for index, name in enumerate(columns)}
    actual_ids = []
    for row_number, row in enumerate(rows, 2):
        if len(row) != len(columns):
            error("row_width", row=row_number, expected=len(columns), actual=len(row))
            continue
        for name in required_columns:
            if not row[positions[name]].strip():
                error("empty_value", row=row_number, column=name)
        for name, date_format in date_columns.items():
            raw_value = row[positions[name]]
            try:
                parsed, _ = parse_date(raw_value, [date_format])
                if format_date(parsed, date_format) != raw_value:
                    raise ValueError("Noncanonical date")
            except (ToolError, ValueError):
                error("date_format", row=row_number, column=name, expected=date_format)
        for name, pattern in patterns.items():
            if not pattern.fullmatch(row[positions[name]]):
                error("value_pattern", row=row_number, column=name, expected=pattern.pattern,
                      actual=row[positions[name]][:80])
        for name, scale in decimal_columns.items():
            raw_value = row[positions[name]]
            try:
                if decimal_text(raw_value, scale=scale) != raw_value:
                    raise ValueError("Noncanonical decimal")
            except (ToolError, ValueError):
                error("decimal_format", row=row_number, column=name, scale=scale)
        if id_column:
            identifier = row[positions[id_column]]
            if not identifier:
                error("empty_id", row=row_number, column=id_column)
            if identifier in actual_ids:
                error("duplicate_id", row=row_number, id=identifier)
            actual_ids.append(identifier)
    if expected_ids is not None and actual_ids != expected_ids:
        error("eligible_ids_or_order", expected=expected_ids, actual=actual_ids,
              missing=[item for item in expected_ids if item not in actual_ids],
              unexpected=[item for item in actual_ids if item not in expected_ids])
    if expected_rows is not None and rows != expected_rows:
        error("row_values", message="Data rows do not match the exact expected values and order")
    return {"valid": not errors, "path": metadata["path"], "sha256": metadata["sha256"],
            "row_count": len(rows), "columns": metadata["columns"], "ids": actual_ids,
            "errors": errors[:100], "error_count": len(errors), "errors_complete": len(errors) <= 100,
            "reference_path": reference["path"] if reference else None}
