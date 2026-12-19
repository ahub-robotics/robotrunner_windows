"""Declarative extraction from cached OCR and deterministic field validation."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
import re

from ..backend import DocumentError, remaining
from ..catalog import register
from ..schemas import ExtractArgs, ValidateArgs


def _regex():
    try:
        import regex
    except ImportError as exc:
        raise DocumentError("Unavailable", "Install the document extra (regex) for bounded field matching") from exc
    return regex


def _scope(page, region):
    if not region:
        return page["text"], page["words"]
    if region.left + region.width > page["width"] or region.top + region.height > page["height"]:
        raise DocumentError("InvalidRegion", "Extraction region extends outside the rendered OCR page")
    selected = []
    for word in page["words"]:
        box = word["box"]
        if (region.left <= box["left"] + box["width"] / 2 < region.left + region.width
                and region.top <= box["top"] + box["height"] / 2 < region.top + region.height):
            selected.append(word)
    chunks, words, position, previous = [], [], 0, None
    for original in selected:
        word = dict(original)
        line_id = word["line_id"]
        if words:
            separator = "\n" if line_id != previous else " "
            chunks.append(separator)
            position += len(separator)
        word.update(start=position, end=position + len(word["text"]),
                    source_start=original["start"], source_end=original["end"])
        chunks.append(word["text"])
        words.append(word)
        position = word["end"]
        previous = line_id
    return "".join(chunks), words


def _evidence(page, words, start, end, raw, value, source_sha):
    tokens = [word for word in words if word["start"] < end and word["end"] > start]
    if not tokens:
        raise DocumentError("UngroundedMatch", "Matched value has no observed OCR word evidence")
    left = min(word["box"]["left"] for word in tokens)
    top = min(word["box"]["top"] for word in tokens)
    right = max(word["box"]["left"] + word["box"]["width"] for word in tokens)
    bottom = max(word["box"]["top"] + word["box"]["height"] for word in tokens)
    return {"page": page["page"], "value": value, "raw_text": raw,
            "source_sha256": source_sha, "word_indices": [word["index"] for word in tokens],
            "box": {"left": left, "top": top, "width": right - left, "height": bottom - top},
            "confidence_min": min(word["confidence"] for word in tokens),
            "confidence_mean": sum(word["confidence"] for word in tokens) / len(tokens)}


@register("Extraction", "document_extract_fields", ExtractArgs)
def extract_fields(executor, document_id, fields, timeout_seconds=30):
    """Extract declared regex fields from cached OCR with word/region evidence. Different observed candidates are ambiguous unless occurrence is explicitly selected. No model or invented values are used."""
    regex = _regex()
    deadline = executor.deadline(timeout_seconds)
    document = executor.document(document_id)
    values, evidence, issues = {}, {}, []
    recognized = {page["page"] for page in document["pages"]}
    for field in fields:
        if field.page is not None and field.page not in recognized:
            raise DocumentError("PageNotFound", f"Field {field.name} requests a page not present in this OCR evidence")
        try:
            pattern = regex.compile(field.pattern, regex.MULTILINE | (0 if field.case_sensitive else regex.IGNORECASE))
        except regex.error as exc:
            raise DocumentError("InvalidPattern", f"Field {field.name} has an invalid regular expression: {exc}") from exc
        candidates = []
        for page in document["pages"]:
            if field.page is not None and field.page != page["page"]:
                continue
            text, words = _scope(page, field.region)
            try:
                for match in pattern.finditer(text, timeout=min(1, remaining(deadline))):
                    try:
                        raw = match.group(field.group)
                        start, end = match.span(field.group)
                    except (IndexError, KeyError) as exc:
                        raise DocumentError("InvalidGroup", f"Field {field.name} selects a nonexistent capture group") from exc
                    if raw is None or not raw.strip():
                        continue
                    candidates.append(_evidence(page, words, start, end, raw, raw.strip(), document["sha256"]))
                    if len(candidates) > 1000:
                        raise DocumentError("MatchLimitExceeded", f"Field {field.name} matches too many values; narrow its page or region")
            except TimeoutError as exc:
                raise DocumentError("PatternTimeout", f"Field {field.name} exceeded the regex time budget") from exc
        distinct = list(dict.fromkeys(candidate["value"] for candidate in candidates))
        selected = candidates
        if field.occurrence is not None:
            selected = candidates[field.occurrence:field.occurrence + 1]
            distinct = [selected[0]["value"]] if selected else []
        if not distinct:
            values[field.name], evidence[field.name] = None, []
            if field.required:
                issues.append({"field": field.name, "type": "MissingField", "message": "No observed value matched the declared extraction rule"})
        elif len(distinct) > 1:
            values[field.name], evidence[field.name] = None, candidates
            issues.append({"field": field.name, "type": "AmbiguousField", "candidates": distinct,
                           "message": "Different observed values match; inspect context or narrow the rule"})
        else:
            values[field.name], evidence[field.name] = distinct[0], selected
    return {"document_id": document_id, "path": document["path"], "sha256": document["sha256"],
            "valid": not issues, "values": values, "evidence": evidence, "issues": issues}


_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}
_MONTHS.update({key[:3]: value for key, value in list(_MONTHS.items())})


def _date(value, formats):
    dates = set()
    for pattern in formats:
        tokens = set(re.findall(r"%([A-Za-z])", pattern.replace("%%", "")))
        if not ("Y" in tokens and "d" in tokens and tokens.intersection({"m", "b", "B"})):
            raise ValueError("Date formats must include an explicit four-digit year, month and day (%Y, %m/%b/%B, %d)")
        text = value
        if "%b" in pattern or "%B" in pattern:
            text = re.sub(r"\b[A-Za-z]+\b", lambda match: str(_MONTHS.get(match[0].lower(), match[0])).zfill(2), value)
            pattern = pattern.replace("%b", "%m").replace("%B", "%m")
        try:
            dates.add(datetime.strptime(text, pattern).date())
        except ValueError:
            pass
    if len(dates) != 1:
        raise ValueError("Date is invalid or ambiguous under the declared formats")
    return next(iter(dates)).isoformat()


def _decimal(value, field):
    grouping, decimal = field.grouping_separator, field.decimal_separator
    if grouping == decimal:
        raise ValueError("Decimal and grouping separators must differ")
    parts = value.lstrip("+-").split(decimal)
    if len(parts) > 2 or not parts[0] or (len(parts) == 2 and not parts[1]):
        raise ValueError("Invalid decimal text")
    whole = parts[0]
    if grouping and grouping in whole:
        groups = whole.split(grouping)
        if not (1 <= len(groups[0]) <= 3 and all(len(group) == 3 for group in groups[1:])):
            raise ValueError("Invalid thousands grouping")
        whole = "".join(groups)
    if not whole.isascii() or not whole.isdigit() or (len(parts) == 2 and (not parts[1].isascii() or not parts[1].isdigit())):
        raise ValueError("Decimal contains unexpected characters")
    normalized = value.replace(grouping, "") if grouping else value
    number = Decimal(normalized.replace(decimal, "."))
    if not number.is_finite():
        raise ValueError("Decimal must be finite")
    if field.minimum is not None and number < Decimal(field.minimum):
        raise ValueError("Value is below minimum")
    if field.maximum is not None and number > Decimal(field.maximum):
        raise ValueError("Value is above maximum")
    if field.scale is not None:
        quantum = Decimal(1).scaleb(-field.scale)
        quantized = number.quantize(quantum)
        if quantized != number:
            raise ValueError("Value would require rounding to fit the requested scale")
        return format(quantized, f".{field.scale}f")
    return format(number, "f")


@register("Validation", "document_validate_fields", ValidateArgs)
def validate_fields(executor, values, fields, allow_extra=False, timeout_seconds=30):
    """Validate required extracted strings and explicit date/number formats without guessing or rounding. Returns valid=false with issues; validation does not prove the OCR read the correct business field."""
    regex = _regex()
    deadline = executor.deadline(timeout_seconds)
    normalized, issues = {}, []
    names = {field.name for field in fields}
    if not allow_extra:
        for key in sorted(set(values) - names):
            issues.append({"field": key, "type": "UnexpectedField", "message": "Field is not declared in the validation contract"})
    for field in fields:
        remaining(deadline)
        value = values.get(field.name)
        if value is None or not value.strip():
            normalized[field.name] = None
            if field.required:
                issues.append({"field": field.name, "type": "MissingField", "message": "Required field is absent or empty"})
            continue
        try:
            if field.pattern is not None and regex.fullmatch(field.pattern, value, timeout=min(1, remaining(deadline))) is None:
                raise ValueError("Value does not match its required pattern")
            if field.allowed_values is not None and value not in field.allowed_values:
                raise ValueError("Value is not in allowed_values")
            if field.kind == "date":
                normalized[field.name] = _date(value, field.date_formats)
            elif field.kind == "decimal":
                normalized[field.name] = _decimal(value, field)
            elif field.kind == "integer":
                if not re.fullmatch(r"[+-]?[0-9]+", value):
                    raise ValueError("Integer must contain only an optional sign and digits")
                # Preserve identifiers and leading zeros rather than casting to float.
                number = Decimal(value)
                if field.minimum is not None and number < Decimal(field.minimum):
                    raise ValueError("Value is below minimum")
                if field.maximum is not None and number > Decimal(field.maximum):
                    raise ValueError("Value is above maximum")
                normalized[field.name] = value
            else:
                normalized[field.name] = value
        except (ValueError, InvalidOperation, TimeoutError, regex.error) as exc:
            normalized[field.name] = None
            issues.append({"field": field.name, "type": "InvalidField", "message": str(exc)})
    return {"valid": not issues, "values": normalized, "issues": issues}
