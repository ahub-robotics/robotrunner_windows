"""Apply explicit, bounded JSON patches to a rejected planner draft.

This module never repairs or accepts a plan by itself. It preserves the input,
checks the patch's base digest, and returns a candidate for full Plan validation.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import hmac
import json
import math
import re
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr,
    ValidationError, field_validator, model_validator,
)


MAX_OPERATIONS = 32
MAX_PATH_LENGTH = 4096
MAX_VALUE_JSON_LENGTH = 262_144
MAX_PATCH_VALUE_LENGTH = 1_048_576
MAX_DRAFT_BYTES = 4_194_304
MAX_JSON_DEPTH = 128
MAX_JSON_NODES = 100_000
_INDEX = re.compile(r"(?:0|[1-9][0-9]*)\Z")
_HASH = re.compile(r"[0-9a-fA-F]{64}\Z")
NativeScalar = (
    Annotated[StrictStr, Field(max_length=MAX_VALUE_JSON_LENGTH)]
    | StrictInt
    | Annotated[StrictFloat, Field(allow_inf_nan=False)]
    | StrictBool
    | None
)


class PlanRepairError(ValueError):
    """The requested patch cannot be applied to this exact draft."""


def _check_json(value: Any) -> None:
    """Reject non-JSON Python values, cycles and excessive nesting/size."""
    active: set[int] = set()
    count = 0

    def visit(item: Any, depth: int) -> None:
        nonlocal count
        count += 1
        if count > MAX_JSON_NODES or depth > MAX_JSON_DEPTH:
            raise PlanRepairError("JSON exceeds the node or nesting limit")
        kind = type(item)
        if item is None or kind in (str, bool, int):
            return
        if kind is float:
            if not math.isfinite(item):
                raise PlanRepairError("JSON numbers must be finite")
            return
        if kind not in (dict, list):
            raise PlanRepairError(f"Unsupported JSON value: {kind.__name__}")
        if id(item) in active:
            raise PlanRepairError("JSON cannot contain cycles")
        active.add(id(item))
        try:
            if kind is dict:
                for key, child in item.items():
                    if type(key) is not str:
                        raise PlanRepairError("JSON object keys must be strings")
                    visit(child, depth + 1)
            else:
                for child in item:
                    visit(child, depth + 1)
        finally:
            active.remove(id(item))

    visit(value, 0)


def _canonical_draft(draft: Any) -> bytes:
    if type(draft) is not dict:
        raise PlanRepairError("The draft must be a JSON object")
    _check_json(draft)
    try:
        encoded = json.dumps(draft, ensure_ascii=True, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode("ascii")
    except (TypeError, ValueError, RecursionError) as exc:
        raise PlanRepairError("The draft cannot be serialized as bounded JSON") from exc
    if len(encoded) > MAX_DRAFT_BYTES:
        raise PlanRepairError("The draft exceeds the serialized size limit")
    return encoded


def hash_draft(draft: dict[str, Any]) -> str:
    """Hash the exact JSON values independently of object-key order/spacing."""
    return hashlib.sha256(_canonical_draft(draft)).hexdigest()


def _strict_json(text: str) -> Any:
    def pairs(entries):
        result = {}
        for key, value in entries:
            if key in result:
                raise PlanRepairError("value_json contains a duplicate object key")
            result[key] = value
        return result

    def number(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise PlanRepairError("value_json numbers must be finite")
        return parsed

    def constant(_):
        raise PlanRepairError("value_json cannot contain NaN or Infinity")

    try:
        value = json.loads(text, object_pairs_hook=pairs, parse_float=number,
                           parse_constant=constant)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise PlanRepairError("value_json must contain one complete, bounded JSON value") from exc
    except ValueError as exc:
        if isinstance(exc, PlanRepairError):
            raise
        raise PlanRepairError("value_json contains an invalid JSON value") from exc
    _check_json(value)
    return value


def _tokens(path: str) -> list[str]:
    if not path or not path.startswith("/"):
        raise PlanRepairError("path must be a non-root JSON Pointer starting with '/'")
    if re.search(r"~(?![01])", path):
        raise PlanRepairError("path contains an invalid JSON Pointer escape")
    return [token.replace("~1", "/").replace("~0", "~")
            for token in path.split("/")[1:]]


class PatchOperation(BaseModel):
    """Una modificación explícita del borrador; no genera ni deduce cambios."""

    model_config = ConfigDict(extra="forbid", strict=True)

    op: Literal["add", "remove", "replace", "test"]
    path: StrictStr = Field(min_length=1, max_length=MAX_PATH_LENGTH,
                           description="JSON Pointer RFC 6901 exacto. No admite la raíz vacía.")
    value: NativeScalar = Field(default=None,
                                description="Preferido para escalares: escribe directamente texto, número, booleano "
                                            "o null, sin codificar JSON dentro del texto. Para remove usa null. "
                                            "Con value no nulo, value_json debe ser null.")
    value_json: StrictStr | None = Field(default=None, min_length=1, max_length=MAX_VALUE_JSON_LENGTH,
                                        description="Para objetos o arrays, escribe texto JSON estricto y deja value=null. "
                                                    "Ejemplos: [] o {\"value\":false,\"tasks\":[]}. También admite "
                                                    "escalares JSON ya codificados por compatibilidad; para un texto "
                                                    "normal utiliza value y deja este campo en null.")

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        _tokens(value)
        return value

    @model_validator(mode="after")
    def validate_value(self):
        value = resolve_operation_value(self)
        if self.op == "remove" and value is not None:
            raise ValueError("A remove operation requires a null value")
        return self


def resolve_operation_value(operation: PatchOperation) -> Any:
    """Resolve native scalars or strict JSON text without guessing an encoding."""
    if operation.value is not None and operation.value_json is not None:
        raise PlanRepairError("Use value or value_json, not both non-null")
    if operation.value_json is not None:
        return _strict_json(operation.value_json)
    value = operation.value
    if value is not None and type(value) not in (str, int, float, bool):
        raise PlanRepairError("value accepts only native JSON scalars; use value_json for objects or arrays")
    _check_json(value)
    return value


class PlanPatch(BaseModel):
    """Corrige únicamente campos concretos del último borrador rechazado.

    Conserva el resto del plan. La aplicación devuelve un candidato que aún
    debe superar la validación completa; un parche no acepta el plan.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    base_sha256: StrictStr = Field(min_length=64, max_length=64,
                                  description="SHA-256 del borrador exacto indicado en el diagnóstico.")
    operations: list[PatchOperation] = Field(min_length=1, max_length=MAX_OPERATIONS,
                                            description="Operaciones locales, aplicadas en este orden.")

    @field_validator("base_sha256")
    @classmethod
    def validate_hash(cls, value: str) -> str:
        if not _HASH.fullmatch(value):
            raise ValueError("base_sha256 must contain exactly 64 hexadecimal characters")
        return value.lower()

    @model_validator(mode="after")
    def validate_total_size(self):
        total = sum(len(operation.value_json) if operation.value_json is not None else
                    len(json.dumps(operation.value, ensure_ascii=True, allow_nan=False))
                    for operation in self.operations)
        if total > MAX_PATCH_VALUE_LENGTH:
            raise ValueError("The combined patch values exceed the size limit")
        return self


def _index(token: str, length: int, *, adding: bool = False) -> int:
    if adding and token == "-":
        return length
    if not _INDEX.fullmatch(token):
        raise PlanRepairError("Array indices must be canonical nonnegative integers; '-' only appends")
    index = int(token)
    if index > length or (not adding and index == length):
        raise PlanRepairError("Array index is out of bounds")
    return index


def _parent(document: dict[str, Any], tokens: list[str]):
    current: Any = document
    for token in tokens[:-1]:
        if type(current) is dict:
            if token not in current:
                raise PlanRepairError("The patch path has a missing parent")
            current = current[token]
        elif type(current) is list:
            current = current[_index(token, len(current))]
        else:
            raise PlanRepairError("The patch path traverses a scalar")
    if type(current) not in (dict, list):
        raise PlanRepairError("The patch parent must be an object or array")
    return current, tokens[-1]


def _equal(first: Any, second: Any) -> bool:
    """RFC 6902 test equality: numeric equality, with booleans kept distinct."""
    if type(first) in (int, float) and type(second) in (int, float):
        return first == second
    if type(first) is not type(second):
        return False
    if type(first) is dict:
        return first.keys() == second.keys() and all(_equal(value, second[key]) for key, value in first.items())
    if type(first) is list:
        return len(first) == len(second) and all(_equal(a, b) for a, b in zip(first, second))
    return first == second


def apply_plan_patch(draft: dict[str, Any], patch: PlanPatch | dict[str, Any]) -> dict[str, Any]:
    """Apply a patch atomically to a deep copy; full Plan validation is separate."""
    try:
        # Revalidate model instances too: callers can otherwise bypass Pydantic
        # with model_construct or mutate an existing instance after validation.
        payload = patch.model_dump(mode="python") if isinstance(patch, PlanPatch) else patch
        parsed = PlanPatch.model_validate(payload)
    except ValidationError as exc:
        raise PlanRepairError(f"Invalid PlanPatch: {exc}") from exc
    current_hash = hash_draft(draft)
    if not hmac.compare_digest(parsed.base_sha256, current_hash):
        raise PlanRepairError("base_sha256 does not match the current draft; the patch is stale")
    candidate = deepcopy(draft)
    for position, operation in enumerate(parsed.operations):
        try:
            parent, token = _parent(candidate, _tokens(operation.path))
            value = resolve_operation_value(operation)
            if type(parent) is dict:
                if operation.op != "add" and token not in parent:
                    raise PlanRepairError("The target of remove, replace or test must exist")
                if operation.op in {"add", "replace"}:
                    parent[token] = value
                elif operation.op == "remove":
                    del parent[token]
                elif not _equal(parent[token], value):
                    raise PlanRepairError("The test operation did not match the current value")
            else:
                index = _index(token, len(parent), adding=operation.op == "add")
                if operation.op == "add":
                    parent.insert(index, value)
                elif operation.op == "replace":
                    parent[index] = value
                elif operation.op == "remove":
                    parent.pop(index)
                elif not _equal(parent[index], value):
                    raise PlanRepairError("The test operation did not match the current value")
        except PlanRepairError as exc:
            raise PlanRepairError(f"operations[{position}] {operation.op} {operation.path}: {exc}") from exc
    _canonical_draft(candidate)  # Also enforce the candidate's aggregate limits.
    return candidate


__all__ = ["PlanPatch", "PatchOperation", "PlanRepairError", "hash_draft", "apply_plan_patch",
           "resolve_operation_value"]
