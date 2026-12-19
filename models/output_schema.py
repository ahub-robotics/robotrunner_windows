"""Contratos JSON pequeños para las salidas del plan, sin ejecutar aplicaciones."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, model_validator


OutputType = Literal["object", "array", "string", "number", "integer", "boolean", "null"]
_TYPES = {
    "object": (dict,), "array": (list,), "string": (str,),
    "number": (int, float), "integer": (int,), "boolean": (bool,),
    "null": (type(None),),
}
_INDEX = re.compile(r"(?:0|[1-9][0-9]*)\Z")


class OutputProperty(BaseModel):
    """Una clave obligatoria y su contrato; conserva ``schema`` en JSON."""

    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)
    name: StrictStr
    value_schema: OutputSchema = Field(alias="schema")


class OutputSchema(BaseModel):
    """Todas las propiedades declaradas son obligatorias; admite evidencia extra."""

    model_config = ConfigDict(extra="forbid")
    type: OutputType
    properties: list[OutputProperty] = Field(default_factory=list)
    items: OutputSchema | None = None
    nullable: StrictBool = False

    @model_validator(mode="after")
    def validate_shape(self):
        if self.type == "object":
            if self.items is not None:
                raise ValueError("Un esquema object no admite items.")
            names = [prop.name for prop in self.properties]
            if len(names) != len(set(names)):
                raise ValueError("Las propiedades del esquema no pueden repetir nombres.")
        elif self.type == "array":
            if self.properties:
                raise ValueError("Un esquema array no admite properties.")
            if self.items is None:
                raise ValueError("Un esquema array necesita items.")
        elif self.properties or self.items is not None:
            raise ValueError("Un esquema escalar no admite properties ni items.")
        return self

    def to_json_schema(self) -> dict[str, Any]:
        """Representación estándar para comunicar el contrato al agente ejecutor."""
        result: dict[str, Any] = {
            "type": [self.type, "null"] if self.nullable and self.type != "null" else self.type,
        }
        if self.type == "object":
            result.update(
                properties={prop.name: prop.value_schema.to_json_schema() for prop in self.properties},
                required=[prop.name for prop in self.properties],
                additionalProperties=True,
            )
        elif self.type == "array":
            result["items"] = self.items.to_json_schema()
        return result


OutputProperty.model_rebuild()
OutputSchema.model_rebuild()


def _pointer(parent: str, token: str | int) -> str:
    return parent + "/" + str(token).replace("~", "~0").replace("/", "~1")


def _json_value(value: Any, path: str, active: set[int]) -> None:
    """También la evidencia adicional debe ser JSON finito y sin ciclos."""
    where = path or "<raíz>"
    kind = type(value)
    if value is None or kind in (str, bool, int):
        return
    if kind is float:
        if not math.isfinite(value):
            raise ValueError(f"{where}: JSON no admite NaN ni infinitos.")
        return
    if kind not in (dict, list):
        raise ValueError(f"{where}: {kind.__name__} no es un valor JSON.")
    if id(value) in active:
        raise ValueError(f"{where}: JSON no admite referencias circulares.")
    active.add(id(value))
    try:
        if kind is dict:
            for key, item in value.items():
                if type(key) is not str:
                    raise ValueError(f"{where}: las claves JSON deben ser strings.")
                _json_value(item, _pointer(path, key), active)
        else:
            for index, item in enumerate(value):
                _json_value(item, _pointer(path, index), active)
    finally:
        active.remove(id(value))


def validate_schema_value(value: Any, schema: Mapping[str, Any] | OutputSchema) -> None:
    """Valida sin conversiones; los errores identifican el JSON Pointer exacto."""
    contract = schema if isinstance(schema, OutputSchema) else OutputSchema.model_validate(schema)
    _json_value(value, "", set())

    def visit(item: Any, expected: OutputSchema, path: str) -> None:
        where = path or "<raíz>"
        if item is None and expected.nullable:
            return
        if type(item) not in _TYPES[expected.type]:
            raise ValueError(
                f"{where}: se esperaba {expected.type}, se recibió {type(item).__name__}."
            )
        if expected.type == "object":
            for prop in expected.properties:
                child_path = _pointer(path, prop.name)
                if prop.name not in item:
                    raise ValueError(f"{child_path}: falta la propiedad obligatoria {prop.name!r}.")
                visit(item[prop.name], prop.value_schema, child_path)
        elif expected.type == "array":
            for index, child in enumerate(item):
                visit(child, expected.items, _pointer(path, index))

    visit(value, contract, "")


def resolve_schema_pointer(schema: OutputSchema, pointer: str) -> OutputSchema:
    """Comprueba una ruta declarada; no promete que un índice exista al ejecutar."""
    if not isinstance(pointer, str) or (pointer and not pointer.startswith("/")):
        raise ValueError("Un JSON Pointer debe ser '' o empezar por '/'.")
    if re.search(r"~(?![01])", pointer):
        raise ValueError(f"JSON Pointer {pointer!r}: escape inválido.")
    selected = schema
    traversed = ""
    for raw in pointer.split("/")[1:] if pointer else ():
        token = raw.replace("~1", "/").replace("~0", "~")
        where = traversed or "<raíz>"
        if selected.nullable:
            raise ValueError(f"{where}: no se puede atravesar un valor nullable en {pointer!r}.")
        traversed = _pointer(traversed, token)
        if selected.type == "object":
            properties = {prop.name: prop.value_schema for prop in selected.properties}
            if token not in properties:
                raise ValueError(f"{traversed}: la propiedad {token!r} no está declarada en output_schema.")
            selected = properties[token]
        elif selected.type == "array":
            if _INDEX.fullmatch(token) is None:
                raise ValueError(f"{traversed}: un índice de array debe ser 0 o un entero positivo sin ceros iniciales.")
            selected = selected.items
        else:
            raise ValueError(f"{traversed}: no se puede atravesar un valor {selected.type}.")
    return selected


__all__ = ["OutputType", "OutputProperty", "OutputSchema", "validate_schema_value", "resolve_schema_pointer"]
