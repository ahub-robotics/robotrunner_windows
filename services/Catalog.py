"""Serializable extension contracts; never contain executors or import paths.

DataContract is a deliberately small, versioned schema language. It describes
JSON data, not executable Python validators or arbitrary JSON Schema keywords.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator


Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                            pattern=r"^[A-Za-z_][A-Za-z0-9_.-]*$", strict=True)]
Nonempty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, strict=True)]


class Definition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class DataContract(Definition):
    type: Literal["string", "integer", "number", "boolean", "null", "object", "array", "json"]
    description: str = ""
    properties: dict[str, "DataContract"] = Field(default_factory=dict)
    required: list[str] = Field(default_factory=list)
    items: "DataContract | None" = None
    additional_properties: bool = False
    nullable: bool = False

    @model_validator(mode="after")
    def validate_shape(self) -> "DataContract":
        if self.type == "object":
            if any(not key for key in self.properties):
                raise ValueError("Object property names cannot be empty")
            if len(set(self.required)) != len(self.required):
                raise ValueError("Required property names must be unique")
            if not set(self.required) <= self.properties.keys():
                raise ValueError("Required properties must be declared")
        elif self.properties or self.required or self.additional_properties:
            raise ValueError("Only object contracts declare properties")
        if self.type == "array" and self.items is None:
            raise ValueError("Array contracts require an items contract")
        if self.type != "array" and self.items is not None:
            raise ValueError("Only array contracts declare items")
        return self

    @property
    def fingerprint(self) -> str:
        encoded = json.dumps(self.model_dump(mode="json"), sort_keys=True,
                             ensure_ascii=False, separators=(",", ":")).encode()
        return "sha256:" + hashlib.sha256(encoded).hexdigest()


class AgentDefinition(Definition):
    id: Identifier
    version: Nonempty = "1.0"
    description: Nonempty
    domains: list[Nonempty] = Field(min_length=1)
    connection_types: list[Identifier] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_lists(self) -> "AgentDefinition":
        for field in ("domains", "connection_types"):
            values = getattr(self, field)
            if len(values) != len(set(values)):
                raise ValueError(f"{field} must contain unique values")
        return self


class ConnectionDefinition(Definition):
    id: Identifier
    type: Identifier
    description: str = ""
    # Trusted local configuration. Never serialized in the planner's catalog.
    config: dict[str, JsonValue] = Field(default_factory=dict, repr=False)
    credential_refs: dict[str, Nonempty] = Field(default_factory=dict, repr=False)
    # Explicit allowlist for non-secret planner information, e.g. base directory.
    public_config: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def finite_configuration(self) -> "ConnectionDefinition":
        _json_value(self.config)
        _json_value(self.public_config)
        return self


def _json_value(value) -> None:
    """Reject Python-only values, NaN, non-string keys and recursive containers."""
    def check(item, ancestors):
        if item is None or type(item) in (str, bool, int):
            return
        if type(item) is float:
            if not math.isfinite(item):
                raise ValueError("JSON numbers must be finite")
            return
        if type(item) not in (dict, list):
            raise ValueError(f"Expected JSON data, got {type(item).__name__}")
        if id(item) in ancestors:
            raise ValueError("JSON data cannot contain cycles")
        ancestors = ancestors | {id(item)}
        if isinstance(item, dict):
            if any(type(key) is not str for key in item):
                raise ValueError("JSON object keys must be strings")
            for child in item.values():
                check(child, ancestors)
        else:
            for child in item:
                check(child, ancestors)
    check(value, set())


def validate_value(contract: DataContract, value, *, path: str = "value") -> None:
    """Validate actual JSON data without coercion (a bool is not an integer)."""
    _json_value(value)

    def check(spec, item, location):
        if item is None and (spec.nullable or spec.type in {"null", "json"}):
            return
        if spec.type == "json":
            return
        valid = {
            "string": type(item) is str,
            "integer": type(item) is int,
            "number": type(item) in (int, float),
            "boolean": type(item) is bool,
            "null": item is None,
            "object": type(item) is dict,
            "array": type(item) is list,
        }[spec.type]
        if not valid:
            raise ValueError(f"{location}: expected {spec.type}, got {type(item).__name__}")
        if spec.type == "object":
            missing = set(spec.required) - item.keys()
            extra = item.keys() - spec.properties.keys()
            if missing:
                raise ValueError(f"{location}: missing required properties {sorted(missing)}")
            if extra and not spec.additional_properties:
                raise ValueError(f"{location}: undeclared properties {sorted(extra)}")
            for key, child in item.items():
                if key in spec.properties:
                    check(spec.properties[key], child, f"{location}.{key}")
        elif spec.type == "array":
            for index, child in enumerate(item):
                check(spec.items, child, f"{location}[{index}]")

    check(contract, value, path)


def contract_from_value(value) -> DataContract:
    """Describe known JSON data; mixed/empty arrays have an unknown item shape.

    Use validate_value for actual input values. Inferred contracts cannot prove
    that an empty list contains a particular item type.
    """
    _json_value(value)
    if value is None:
        return DataContract(type="null")
    scalar = {str: "string", bool: "boolean", int: "integer", float: "number"}
    if type(value) in scalar:
        return DataContract(type=scalar[type(value)])
    if isinstance(value, dict):
        return DataContract(type="object", properties={k: contract_from_value(v) for k, v in value.items()},
                            required=list(value))
    contracts = [contract_from_value(item) for item in value]
    item = contracts[0] if contracts and all(c == contracts[0] for c in contracts) else DataContract(type="json")
    return DataContract(type="array", items=item)


def contracts_compatible(source: DataContract, target: DataContract) -> bool:
    """True only when every value the producer permits satisfies the consumer."""
    if target.type == "json":
        return True
    if source.type == "json":
        return False
    if source.type == "null":
        return target.nullable or target.type == "null"
    if source.nullable and not target.nullable:
        return False
    if source.type != target.type:
        return source.type == "integer" and target.type == "number"
    if source.type == "array":
        return contracts_compatible(source.items, target.items)
    if source.type != "object":
        return True
    if not set(target.required) <= set(source.required):
        return False
    if not target.additional_properties:
        if source.additional_properties or not source.properties.keys() <= target.properties.keys():
            return False
    for key, expected in target.properties.items():
        if key in source.properties:
            if not contracts_compatible(source.properties[key], expected):
                return False
        elif source.additional_properties:
            # An undeclared producer property could have any type.
            if expected.type != "json":
                return False
    return True


def resolve_contract(contract: DataContract, path: list[str]) -> DataContract:
    """Resolve guaranteed object properties, never evaluate expressions/indexes."""
    current = contract
    for name in path:
        if current.nullable or current.type != "object":
            raise ValueError(f"Cannot read {name!r} from a nullable or non-object value")
        if name not in current.properties:
            raise ValueError(f"Unknown property {name!r}")
        if name not in current.required:
            raise ValueError(f"Property {name!r} is optional, so its presence is not guaranteed")
        current = current.properties[name]
    return current
