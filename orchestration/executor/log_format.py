"""Human-readable views of already-sanitized execution events.

The structured journal remains the source of correlation IDs and raw event
fields. These formatters only present LogRecords; they never mutate them.
"""

from __future__ import annotations

import json
import logging
import re
import textwrap
from typing import Any


_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_CORRELATION = {"run_id", "call_id", "parent_call_id", "scope_id", "request_id"}
_CONTEXT = {"task_id", "task_path", "agent_id", "attempt"}
_PRIORITY = (
    "estado", "status", "ruta", "path", "url", "URL", "tab_id", "workbook_id",
    "processed_count", "failed_count", "filas_escritas", "count", "total",
    "collected_count", "added_count", "batch_count", "next_offset", "has_more",
    "total_unique", "offset", "urls",
)


def _clean(value: Any, *, multiline: bool = False) -> str:
    text = _CONTROLS.sub(" ", _ANSI.sub("", str(value)))
    return text if multiline else " ".join(text.split())


def _decode(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            pass
    return value


def _list_size(value: list[Any]) -> str:
    if value and value[-1] == "<más elementos omitidos>":
        return f"más de {len(value) - 1} elementos"
    return f"{len(value)} elemento{'s' if len(value) != 1 else ''}"


def _compact(value: Any, limit: int, *, depth: int = 0) -> str:
    """Summarize data without dumping nested browser snapshots or tool prompts."""
    value = _decode(value)
    if isinstance(value, dict) and depth < 3 and (
        value.get("ok") is True or value.get("success") is True
    ):
        if "stdout" in value and isinstance(_decode(value["stdout"]), dict):
            return _compact(_decode(value["stdout"]), limit, depth=depth + 1)
        if "data" in value:
            return _compact(value["data"], limit, depth=depth + 1)
    if value is None:
        text = "null"
    elif isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, list):
        text = _list_size(value)
        if value and depth == 0 and all(isinstance(item, str) for item in value[:2]):
            text += ": " + "; ".join(_clean(item) for item in value[:2])
            if len(value) > 2:
                text += "; …"
    elif isinstance(value, dict):
        if not value:
            return "sin datos"
        keys = [key for key in _PRIORITY if key in value]
        keys.extend(key for key in value if key not in keys and key not in _CORRELATION and key != "_boundary")
        parts = []
        for key in keys[:5]:
            child = value[key]
            if isinstance(child, dict):
                rendered = f"{len(child)} campos"
            elif isinstance(child, list):
                rendered = _list_size(child)
            else:
                rendered = _compact(child, min(limit, 160), depth=depth + 1)
            parts.append(f"{_clean(key)}={rendered}")
        if len(keys) > 5:
            parts.append(f"+{len(keys) - 5} campos")
        text = "; ".join(parts) or "sin datos"
    else:
        text = _clean(value)
    return text if len(text) <= limit else text[:max(0, limit - 1)] + "…"


def summarize_value(value: Any, max_length: int = 300) -> str:
    """Summarize an already-sanitized value; this is not a secret redactor."""
    return _compact(value, max(1, int(max_length)))


def _wrap(value: Any, *, prefix: str = "", indent: str = "", width: int = 110) -> str:
    return textwrap.fill(
        _clean(value), width=width, initial_indent=indent + prefix,
        subsequent_indent=indent + " " * len(prefix),
        break_long_words=False, break_on_hyphens=False,
    )


def _duration(data: dict[str, Any]) -> str:
    value = data.get("duration_s")
    return f" · {value:.2f} s" if isinstance(value, (int, float)) and not isinstance(value, bool) else ""


def _event(record: logging.LogRecord) -> tuple[str, dict[str, Any], str]:
    data = getattr(record, "event_data", {})
    return (
        _clean(getattr(record, "event_code", record.levelname)),
        data if isinstance(data, dict) else {},
        _clean(getattr(record, "event_message", record.getMessage()), multiline=True),
    )


def _headline(code: str, data: dict[str, Any], message: str) -> tuple[str, str]:
    name = _clean(data.get("name") or data.get("task_id") or "")
    if code.startswith("MODEL_HTTP_"):
        return ("REINTENTO" if code == "MODEL_HTTP_RETRY" else "MODELO"), _clean(message)
    if code.endswith("ERROR"):
        return "ERROR", (name or "Ejecución") + _duration(data)
    if code == "TASK_START":
        return "TAREA", _clean(message)
    if code == "TASK_RETRY":
        return "REINTENTO", f"{name} · intento {data.get('next_attempt', '?')}/{data.get('max_attempts', '?')}"
    if code == "ITERATION_SKIPPED":
        index, total = data.get("index"), data.get("total")
        title = (f"Transacción {index + 1}/{total} descartada"
                 if type(index) is int and type(total) is int else _clean(message))
        return "DESCARTE", title
    if code == "TASK_END":
        return "FIN", name + _duration(data)
    if code == "TOOL_START":
        return "PASO", name
    if code == "TOOL_END":
        return "OK", name + _duration(data)
    if code.startswith("MODEL_"):
        return "MODELO", name + _duration(data)
    if "TRACEBACK" in code:
        return "DEBUG", "Detalle del error"
    if code.startswith("WAIT_"):
        return "ESPERA", _clean(message)
    if code == "EXECUTOR_READY":
        count = data.get("tasks")
        suffix = f" · {count} tareas" if isinstance(count, int) else ""
        return "INICIO", _clean(message) + suffix
    if code == "WORKFLOW_END":
        return "FIN", _clean(message)
    if code == "WORKFLOW_ABORTED":
        return "DETENIDO", _clean(message)
    if code.startswith("ITERATION_"):
        return "ITEM", _clean(message)
    return "PASO", _clean(message)


def _context(data: dict[str, Any], *, full: bool) -> str:
    task = data.get("task_path") if full else data.get("task_id")
    task = task or data.get("task_id") or data.get("task_path")
    values = [f"Tarea: {_clean(task)}"] if task else []
    if data.get("agent_id"):
        values.append(f"Agente: {_clean(data['agent_id'])}")
    if data.get("attempt") is not None:
        values.append(f"Intento: {_clean(data['attempt'])}")
    return " · ".join(values)


def _cause(data: dict[str, Any], message: str) -> str:
    value = _decode(data.get("error", message))
    error_type = _clean(data.get("error_type") or (value.get("type") if isinstance(value, dict) else "") or "")
    if isinstance(value, dict):
        value = value.get("message") or value.get("cause") or value.get("error") or json.dumps(value, ensure_ascii=False)
    text = _clean(value)
    return f"{error_type}: {text}" if error_type and not text.startswith(error_type + ":") else text


class ConsoleFormatter(logging.Formatter):
    """Compact task blocks with wrapped errors and concise tool results."""

    def __init__(self, max_preview: int = 300):
        super().__init__(datefmt="%H:%M:%S")
        self.max_preview = max(1, int(max_preview))

    def format(self, record: logging.LogRecord) -> str:
        code, data, message = _event(record)
        tag, title = _headline(code, data, message)
        nested = code.startswith(("TOOL_", "MODEL_"))
        margin = "  " if nested else ""
        stamp = self.formatTime(record, self.datefmt)
        lines = [_wrap(title, prefix=f"{stamp}  {margin}[{tag}] ")]
        indent = " " * (12 if nested else 10)
        if code in {"TASK_START", "TASK_ERROR", "TASK_RETRY", "ITERATION_SKIPPED"} or code.startswith("MODEL_HTTP_") or (code.endswith("ERROR") and data.get("task_id")):
            context = _context(data, full=False)
            if context:
                lines.append(_wrap(context, indent=indent))
        if code in {"TASK_RETRY", "ITERATION_SKIPPED"}:
            lines.append(_wrap(_cause(data, message), prefix="Causa: ", indent=indent))
            if code == "ITERATION_SKIPPED" and "item" in data:
                lines.append(_wrap(_compact(data['item'], self.max_preview), prefix="Elemento: ", indent=indent))
        elif code.endswith("ERROR") and not code.startswith("MODEL_HTTP_"):
            lines.append(_wrap(_cause(data, message), prefix="Causa: ", indent=indent))
        elif "TRACEBACK" in code:
            lines.extend(indent + line for line in message.splitlines())
        elif code == "TASK_START":
            inputs = data.get("inputs")
            if inputs:
                lines.append(_wrap(_compact(inputs, self.max_preview), prefix="Entrada: ", indent=indent))
        elif code == "TOOL_START":
            inputs = data.get("inputs", data.get("input_preview"))
            if inputs not in (None, "", "{}", {}):
                lines.append(_wrap(_compact(inputs, self.max_preview), prefix="Entrada: ", indent=indent))
        elif code in {"TASK_END", "TOOL_END", "MODEL_END"}:
            result = data.get("result", data.get("output", data.get("output_preview")))
            if result not in (None, "", '""'):
                count = data.get("result_count" if "result" in data else "output_count")
                summary = (
                    f"{count} elementos" if isinstance(result, list) and isinstance(count, int) and count > len(result)
                    else _compact(result, self.max_preview)
                )
                lines.append(_wrap(summary, prefix="Resultado: ", indent=indent))
            if code == "TOOL_END":
                transport = data.get("transport")
                observation = _decode(result)
                marker = observation.get("_rpa_output") if isinstance(observation, dict) else None
                if (isinstance(transport, dict) and (
                    transport.get("truncated") is True or transport.get("output_complete") is False
                )) or (isinstance(marker, dict) and marker.get("complete") is False):
                    lines.append(_wrap(
                        "Salida recortada; esta lectura no acredita una recopilación completa.",
                        prefix="Observación incompleta: ", indent=indent,
                    ))
            if data.get("tool_names"):
                lines.append(_wrap(", ".join(data['tool_names']), prefix="Herramientas: ", indent=indent))
            if code == "TASK_END" and data.get("validation"):
                validation = {
                    "type_only": "solo tipo JSON",
                    "schema": "esquema de salida (claves y tipos)",
                    "business": "contrato de negocio",
                }.get(data['validation'], data['validation'])
                lines.append(_wrap(validation, prefix="Validación: ", indent=indent))
        elif code == "EXECUTOR_READY" and data.get("directory"):
            lines.append(_wrap(data['directory'], prefix="Logs: ", indent=indent))
        media = data.get("media")
        if isinstance(media, list) and media:
            images = all(isinstance(item, dict) and item.get("type") == "image" for item in media)
            label = ("imagen" if len(media) == 1 else "imágenes") if images else ("medio" if len(media) == 1 else "medios")
            mime_types = sorted({item["mime_type"] for item in media
                                 if isinstance(item, dict) and isinstance(item.get("mime_type"), str)})
            description = f"{len(media)} {label} · contenido omitido"
            if mime_types:
                description += " · " + ", ".join(mime_types[:3])
            lines.append(_wrap(description, prefix="Medios: ", indent=indent))
        return ("\n" if code == "TASK_START" else "") + "\n".join(lines)


class FileFormatter(logging.Formatter):
    """Readable audit blocks; full sanitized values remain on their own lines."""

    def __init__(self, max_preview: int = 300):
        super().__init__(datefmt="%Y-%m-%d %H:%M:%S")
        self.max_preview = max(1, int(max_preview))

    @staticmethod
    def _detail(label: str, value: Any) -> list[str]:
        value = _decode(value)
        if isinstance(value, (dict, list)):
            encoded = json.dumps(value, ensure_ascii=False, indent=2)
            return [f"  {label}:", *["    " + _clean(line, multiline=True) for line in encoded.splitlines()]]
        return [_wrap(value, prefix=f"{label}: ", indent="  ")]

    def format(self, record: logging.LogRecord) -> str:
        code, data, message = _event(record)
        tag, title = _headline(code, data, message)
        stamp = self.formatTime(record, self.datefmt)
        label = f"{code} · {tag}" if code in {"TASK_RETRY", "ITERATION_SKIPPED"} else code
        lines = [f"{stamp}  [{label}] {_clean(title)}"]
        context = _context(data, full=True)
        if context:
            lines.append(_wrap(context, indent="  "))
        used = _CORRELATION | _CONTEXT | {"name", "duration_s", "input_preview", "output_preview"}
        if code in {"TASK_RETRY", "ITERATION_SKIPPED"} or (code.endswith("ERROR") and not code.startswith("MODEL_HTTP_")):
            lines.append(_wrap(_cause(data, message), prefix="Causa: ", indent="  "))
            used |= {"error", "error_type"}
        elif "TRACEBACK" in code:
            lines.extend("  " + line for line in message.splitlines())
        if code == "EXECUTOR_READY" and data.get("run_id"):
            lines.append(f"  Ejecución: {_clean(data['run_id'])}")
        for key, label in (
            ("instructions", "Instrucciones"), ("inputs", "Entradas"),
            ("expected_results", "Resultado esperado"), ("result", "Resultado"),
            ("output", "Salida"),
        ):
            if key in data and key not in used:
                lines.extend(self._detail(label, data[key]))
                used.add(key)
        if "inputs" not in data and data.get("input_preview"):
            lines.extend(self._detail("Entradas", data['input_preview']))
        if not code.endswith("ERROR") and "output" not in data and "result" not in data and data.get("output_preview"):
            lines.extend(self._detail("Salida", data['output_preview']))
        remaining = {key: value for key, value in data.items() if key not in used}
        if remaining:
            lines.extend(self._detail("Detalle", remaining))
        return ("\n" if code in {"TASK_START", "EXECUTOR_READY"} else "") + "\n".join(lines)


__all__ = ["ConsoleFormatter", "FileFormatter", "summarize_value"]
