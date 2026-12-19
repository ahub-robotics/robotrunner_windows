"""Large task inputs travel by reference instead of through the model's output.

A task may receive a large input, such as a hundred extracted records. Copying it
into the prompt and asking the model to retype it into a tool call is slow,
expensive, error-prone and can be cut off by the provider (for example a content
filter that stops verbatim reproduction of well-known text). Instead:

* make_prompt shows a short summary of each large input (size, keys, a sample);
* the agent writes ``{"$input": "<name>"}`` wherever a tool argument or its final
  JSON needs the data, optionally with a JSON-pointer path, ``columns`` to turn a
  list of objects into rows, ``header`` to prepend a header row and ``start``/``end``
  to take a slice;
* the agent middleware (tool arguments) and the result extractor (final answer)
  replace those references with the real values before anything runs or is
  validated. The model can still inspect any part with the read_task_input tool.

This module is generic: it knows nothing about agents, sites or file formats.
"""
from __future__ import annotations

import json
from typing import Any

REF_KEY = "$input"
REF_OPTIONS = {"columns", "header", "start", "end"}
# Inputs whose JSON is longer than this are passed by reference.
REFERENCE_THRESHOLD_CHARS = 4000
CONFIG_KEY = "rpa_task_inputs"
_SAMPLE_ITEMS = 3
_SAMPLE_TEXT = 160


class InputReferenceError(ValueError):
    """A reference names an unknown input or cannot be shaped as requested."""


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False))


def split_inputs(inputs: dict[str, Any], threshold: int = REFERENCE_THRESHOLD_CHARS
                 ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (inline inputs, referenced inputs) for the prompt."""
    inline: dict[str, Any] = {}
    referenced: dict[str, Any] = {}
    for name, value in inputs.items():
        if isinstance(value, (list, dict)) and _size(value) > threshold:
            referenced[name] = value
        else:
            inline[name] = value
    return inline, referenced


def _shorten(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _SAMPLE_TEXT:
        return value[:_SAMPLE_TEXT] + "…"
    if isinstance(value, dict):
        return {key: _shorten(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_shorten(item) for item in value[:_SAMPLE_ITEMS]]
    return value


def summarize(name: str, value: Any) -> dict[str, Any]:
    """Compact description of a referenced input, for the prompt."""
    summary: dict[str, Any] = {"name": name, "type": "array" if isinstance(value, list) else "object"}
    if isinstance(value, list):
        summary["items"] = len(value)
        keys = sorted({key for item in value if isinstance(item, dict) for key in item})
        if keys:
            summary["item_keys"] = keys
        summary["sample"] = _shorten(value[:_SAMPLE_ITEMS])
    else:
        summary["keys"] = list(value)
        summary["sample"] = _shorten(value)
    return summary


def prompt_section(referenced: dict[str, Any]) -> str:
    if not referenced:
        return ""
    summaries = [summarize(name, value) for name, value in referenced.items()]
    return (
        "ENTRADAS POR REFERENCIA (datos grandes que no se copian aquí):\n"
        f"{json.dumps(summaries, ensure_ascii=False, allow_nan=False)}\n"
        "No reescribas estos datos a mano. Donde una herramienta o tu respuesta final necesite "
        f'el dato, escribe como valor {{"{REF_KEY}": "nombre"}}; el sistema lo sustituye por el '
        f'valor real antes de ejecutar la herramienta o validar tu respuesta. "{REF_KEY}" admite '
        'una ruta, como "records/0/text". Opciones: "columns": ["clave1", "clave2"] convierte una '
        'lista de objetos en filas con esos valores en ese orden; "header": ["Encabezado1", '
        '"Encabezado2"] añade una fila de encabezados delante; "start" y "end" toman un tramo de '
        'la lista. Ejemplo para escribir filas en una hoja: "values": {"' + REF_KEY + '": '
        '"records", "columns": ["text", "author"]}. Usa read_task_input si necesitas ver más '
        "elementos. Para verificar lo escrito, léelo de vuelta con las herramientas del agente.\n\n"
    )


def _is_reference(value: Any) -> bool:
    return (isinstance(value, dict) and REF_KEY in value
            and isinstance(value[REF_KEY], str) and set(value) - {REF_KEY} <= REF_OPTIONS)


def _lookup(path: str, inputs: dict[str, Any]) -> Any:
    name, _, pointer = path.strip().strip("/").partition("/")
    if name not in inputs:
        raise InputReferenceError(
            f"La entrada {name!r} no existe. Entradas disponibles: {sorted(inputs)}.")
    value = inputs[name]
    for part in [p for p in pointer.split("/") if p] if pointer else []:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list):
            try:
                value = value[int(part)]
            except (ValueError, IndexError) as exc:
                raise InputReferenceError(f"Índice {part!r} no válido en {path!r}.") from exc
        elif isinstance(value, dict) and part in value:
            value = value[part]
        else:
            raise InputReferenceError(f"La ruta {path!r} no existe en la entrada.")
    return value


def _shape(reference: dict[str, Any], value: Any) -> Any:
    start, end = reference.get("start"), reference.get("end")
    if start is not None or end is not None:
        if not isinstance(value, list):
            raise InputReferenceError("start/end solo se aplican a listas.")
        value = value[start:end]
    columns = reference.get("columns")
    if columns is not None:
        if not isinstance(value, list) or not all(isinstance(key, str) for key in columns):
            raise InputReferenceError("columns requiere una lista de objetos y claves de texto.")
        rows = []
        for index, item in enumerate(value):
            if not isinstance(item, dict):
                raise InputReferenceError(f"El elemento {index} no es un objeto.")
            missing = [key for key in columns if key not in item]
            if missing:
                raise InputReferenceError(
                    f"Al elemento {index} le faltan las claves {missing}; claves: {sorted(item)}.")
            rows.append([item[key] for key in columns])
        value = rows
    header = reference.get("header")
    if header is not None:
        if not isinstance(value, list) or not isinstance(header, list):
            raise InputReferenceError("header requiere una lista de filas y una lista de encabezados.")
        value = [list(header), *value]
    return value


def resolve(value: Any, inputs: dict[str, Any]) -> Any:
    """Replace every input reference inside ``value`` by the real data."""
    if _is_reference(value):
        return _shape(value, _lookup(value[REF_KEY], inputs))
    if isinstance(value, dict):
        return {key: resolve(item, inputs) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, inputs) for item in value]
    return value


def contains_reference(value: Any) -> bool:
    if _is_reference(value):
        return True
    if isinstance(value, dict):
        return any(contains_reference(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_reference(item) for item in value)
    return False


def read_slice(inputs: dict[str, Any], name: str, offset: int = 0, limit: int = 20) -> dict[str, Any]:
    value = _lookup(name, inputs)
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    if isinstance(value, list):
        chunk = value[offset:offset + limit]
        next_offset = offset + len(chunk) if offset + len(chunk) < len(value) else None
        return {"name": name, "total": len(value), "offset": offset, "items": chunk,
                "next_offset": next_offset}
    return {"name": name, "value": value}
