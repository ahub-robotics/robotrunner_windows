"""Bound browser observations without cutting their JSON transport in half.

``max_output`` limits the serialized stdout observation, not the outer transport
wrapper. A very small budget may require a minimum diagnostic envelope (512
characters). Arrays retain complete prefix items; only known prose/HTML fields
are shortened. Any omitted observation is explicitly incomplete.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
from typing import Any


_MISSING = object()
_MIN_ENVELOPE = 512
_FLAGS = ("success", "ok", "isError", "error")
_FIRST = (*_FLAGS, "error_type", "code", "complete", "exhausted", "site_exhausted",
          "has_more", "next_offset", "application_verified", "message")
_TEXT_FIELDS = {"content", "html", "snapshot", "text", "message", "error", "description"}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _pointer(parent: str, key: Any) -> str:
    return parent + "/" + str(key).replace("~", "~0").replace("/", "~1")


@dataclass
class _Omissions:
    truncated_paths: list[str] = field(default_factory=list)
    dropped_fields: list[str] = field(default_factory=list)
    omitted_items: int = 0
    omitted_fields: int = 0
    unlisted_paths: int = 0

    def add(self, path: str, *, field: bool = False) -> None:
        target = self.dropped_fields if field else self.truncated_paths
        if field:
            self.omitted_fields += 1
        if len(target) < 8 and len(path) <= 240:
            target.append(path)
        else:
            self.unlisted_paths += 1

    def metadata(self, original_chars: int) -> dict:
        return {"truncated": True, "complete": False, "original_chars": original_chars,
                "truncated_paths": self.truncated_paths, "dropped_fields": self.dropped_fields,
                "omitted_items": self.omitted_items, "omitted_fields": self.omitted_fields,
                "unlisted_paths": self.unlisted_paths}


def _text_prefix(value: str, budget: int) -> str | object:
    if budget < 2:
        return _MISSING
    low, high = 0, min(len(value), budget)
    while low < high:
        middle = (low + high + 1) // 2
        if len(_json(value[:middle])) <= budget:
            low = middle
        else:
            high = middle - 1
    return value[:low]


def _fit(value: Any, budget: int, path: str, omitted: _Omissions,
         *, text: bool = False, depth: int = 0) -> Any:
    if budget < 1 or depth > 40:
        return _MISSING
    if len(_json(value)) <= budget:
        return value
    if isinstance(value, str):
        if not text:
            return _MISSING  # Never invent a shorter URL, identifier or scalar.
        prefix = _text_prefix(value, budget)
        if prefix is not _MISSING:
            omitted.add(path)
        return prefix
    if isinstance(value, list):
        if budget < 2:
            return _MISSING
        result, used = [], 2
        for item in value:
            size = len(_json(item)) + bool(result)
            if used + size > budget:
                break
            result.append(item)
            used += size
        omitted.omitted_items += len(value) - len(result)
        omitted.add(path)
        return result
    if isinstance(value, dict):
        if budget < 2:
            return _MISSING
        result = {}
        # Keep error/completeness flags ahead of bulky observations.
        keys = [key for key in _FIRST if key in value]
        keys.extend(key for key in value if key not in _FIRST)
        used = 2
        for key in keys:
            overhead = len(_json(key)) + 1 + bool(result)
            child_path = _pointer(path, key)
            child = _fit(value[key], budget - used - overhead, child_path, omitted,
                         text=key in _TEXT_FIELDS, depth=depth + 1)
            if child is _MISSING:
                omitted.add(child_path, field=True)
                continue
            result[key] = child
            used += overhead + len(_json(child))
        return result
    return _MISSING  # Numbers, booleans and null are indivisible.


def _minimum_envelope(payload: dict, original_chars: int) -> dict:
    """Retain upstream status when the requested budget cannot hold its data."""
    result = {}
    for key in _FLAGS:
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, str):
            result[key] = value[:100]
        elif isinstance(value, (dict, list)):
            # An upstream error must stay truthy even if its details cannot fit.
            result[key] = {"message": "Upstream error details omitted by output limit"} if value else value
        else:
            result[key] = value
    result["_rpa_output"] = {
        "truncated": True, "complete": False, "original_chars": original_chars,
        "truncated_paths": [""], "reason": "Output budget cannot retain the full observation",
    }
    return result


def _compact(payload: dict, maximum: int, original_chars: int) -> tuple[str, dict]:
    target = max(maximum, _MIN_ENVELOPE)
    budget = max(2, min(maximum, target - 180))
    for _ in range(8):
        omitted = _Omissions()
        result = _fit(payload, budget, "", omitted)
        if not isinstance(result, dict) or any(key in payload and key not in result for key in _FLAGS):
            break
        metadata = omitted.metadata(original_chars)
        result = {**result, "_rpa_output": metadata}
        encoded = _json(result)
        if len(encoded) <= target:
            return encoded, metadata
        budget -= max(32, len(encoded) - target)
        if budget < 2:
            break
    result = _minimum_envelope(payload, original_chars)
    return _json(result), result["_rpa_output"]


def _invalid_output(original: str, reason: str, maximum: int) -> tuple[str, dict]:
    metadata = {"truncated": True, "complete": False, "original_chars": len(original),
                "reason": reason}
    result = {"success": False, "error": reason, "error_type": "IncompleteBrowserOutput",
              "data": None, "_rpa_output": metadata}
    # The preview is evidence only, never an attempted reconstruction of data.
    available = max(maximum, _MIN_ENVELOPE) - len(_json(result)) - len(',"stdout_preview":')
    preview = _text_prefix(original[:2000], available)
    if preview is not _MISSING and preview:
        result["stdout_preview"] = preview
    return _json(result), metadata


def _reject_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON value: {value}")


def _finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("JSON number is outside the supported finite range")
    return result


def format_cli_output(stdout: str, stderr: str, exit_code: int, max_output: int) -> str:
    """Preserve small CLI JSON; explicitly mark any incomplete observation.

    Successful process execution is separate from completeness. Consumers that
    need a complete result must reject ``output_complete=False`` before using
    data. A shortened stderr warning does not make stdout incomplete.
    """
    if type(max_output) is not int or max_output < 1:
        raise ValueError("max_output must be a positive integer")
    stdout, stderr = stdout or "", stderr or ""  # un lector que falló deja None: se trata como vacío
    original = stdout.strip()
    outer = {"ok": exit_code == 0, "exit_code": exit_code,
             "stdout": original, "stderr": stderr[:4000]}
    if len(stderr) > 4000:
        outer.update(stderr_truncated=True, stderr_original_chars=len(stderr))
    try:
        payload = json.loads(original, parse_constant=_reject_constant, parse_float=_finite_float)
    except (ValueError, RecursionError):
        encoded, metadata = _invalid_output(original, "CLI output is not complete valid JSON", max_output)
        outer.update(ok=False, error="CLI output is not complete valid JSON", stdout=encoded,
                     truncated=True, output_complete=False, original_chars=len(original), truncation=metadata)
        return _json(outer)
    if len(original) <= max_output:
        return _json(outer)
    try:
        compact = _json(payload)
    except (ValueError, RecursionError):
        compact = None
    if compact is not None and len(compact) <= max_output:
        # Whitespace normalization alone does not discard observations.
        outer["stdout"] = compact
        return _json(outer)
    if isinstance(payload, dict):
        try:
            encoded, metadata = _compact(payload, max_output, len(original))
        except (ValueError, RecursionError):
            encoded, metadata = _invalid_output(original, "CLI JSON cannot be safely represented within the output budget", max_output)
            outer.update(ok=False, error="CLI JSON cannot be safely represented within the output budget")
    else:
        encoded, metadata = _invalid_output(original, "Non-object CLI JSON exceeds the output budget", max_output)
        outer.update(ok=False, error="Non-object CLI JSON exceeds the output budget")
    outer.update(stdout=encoded, truncated=True, output_complete=False,
                 original_chars=len(original), truncation=metadata)
    return _json(outer)
