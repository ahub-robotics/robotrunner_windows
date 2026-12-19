"""Logs legibles de RPA y callbacks pequeños para LangChain.

El ejecutor registra las tareas; el callback registra modelos y herramientas.
No se modifica el logger raíz ni se instalan callbacks globales.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from datetime import date, datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage, ToolMessage
from pydantic import BaseModel
from services.logger import (
    model_http_event, model_http_message, strip_inline_media,
    tool_content_blocks, tool_media_metadata, tool_output_text,
    tool_text_parts,
)

from .log_format import ConsoleFormatter, FileFormatter


TRACE_LIMIT = 400_000
_CONTEXT_KEYS = ("run_id", "task_id", "task_path", "agent_id", "attempt")
_PRIVATE_KEYS = {
    "reasoning", "reasoningcontent", "reasoningsummary", "thinking",
    "redactedthinking", "additionalkwargs", "artifact",
}
_SECRET_KEYS = {
    "apikey", "password", "passwd", "token", "accesstoken", "refreshtoken",
    "authorization", "secret", "clientsecret", "secretkey", "bearertoken",
}
_SECRET_TEXT = re.compile(
    r"(?i)(\b(?:api[_-]?key|password|passwd|access[_-]?token|refresh[_-]?token|"
    r"token|authorization|client[_-]?secret|secret)\b[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&}\]]+)"
)
_AUTH_TEXT = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_THINKING_TEXT = re.compile(
    r"<(think|thinking|reasoning)\b[^>]*>.*?(?:</\1>|$)", re.I | re.S
)


def _text(value: Any) -> str:
    """Convertir un texto sin dejar que un __str__ defectuoso rompa el proceso."""
    try:
        return str(value)
    except Exception:
        return f"<{type(value).__name__}: texto no disponible>"


def _redact(text: str) -> str:
    text = strip_inline_media(text)
    text = _THINKING_TEXT.sub("[CONTENIDO OMITIDO]", text)
    text = _AUTH_TEXT.sub(r"\1 [REDACTADO]", text)
    return _SECRET_TEXT.sub(r"\1[REDACTADO]", text)


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", _text(value).lower())


def _public_text(content: Any) -> str:
    """Extraer únicamente texto; no serializar bloques de razonamiento o medios."""
    block_text = tool_text_parts(content)
    if block_text is not None:
        return _redact(" ".join(block_text))
    if isinstance(content, str):
        return _redact(content)
    if not isinstance(content, (list, tuple)):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") in {"text", "output_text"}:
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return _redact(" ".join(parts))


def _safe_value(value: Any, *, limit: int, seen: set[int] | None = None, depth: int = 0) -> Any:
    """Crear datos JSON acotados, sin credenciales ni representaciones privadas."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        blocks = tool_content_blocks(value)
        if blocks is not None:
            return _safe_value(blocks, limit=limit, seen=seen, depth=depth + 1)
        return _shorten(_redact(value), limit)
    if isinstance(value, float):
        return value if math.isfinite(value) else _text(value)
    if isinstance(value, BaseMessage):
        media = tool_media_metadata(value)
        if media:
            return {"text": _shorten(_public_text(value.content), limit), "media": media}
        return _shorten(_public_text(value.content), limit)
    if isinstance(value, (Path, UUID, date, datetime)):
        return _shorten(_redact(_text(value)), limit)
    if isinstance(value, Enum):
        return _safe_value(value.value, limit=limit, seen=seen, depth=depth + 1)
    if isinstance(value, BaseException):
        return {"type": type(value).__name__, "message": _shorten(_redact(_text(value)), limit)}
    if isinstance(value, bytes):
        return f"<bytes: {len(value)}>"
    if depth >= 6:
        return "<profundidad máxima>"
    if seen is None:
        seen = set()
    if id(value) in seen:
        return "<referencia circular>"
    seen.add(id(value))
    try:
        if isinstance(value, BaseModel):
            return _safe_value(value.model_dump(mode="python"), limit=limit, seen=seen, depth=depth + 1)
        if isinstance(value, dict):
            block_type = _key(value.get("type", ""))
            if block_type in {"reasoning", "thinking", "redactedthinking", "analysis"}:
                return "<contenido omitido>"
            if block_type in {"image", "imageurl", "inputimage", "audio", "inputaudio", "video", "file"}:
                media = tool_media_metadata(value)
                return media[0] if media else f"<contenido {block_type} omitido>"
            result: dict[str, Any] = {}
            for index, (name, item) in enumerate(value.items()):
                if index >= 30:
                    result["…"] = "más campos omitidos"
                    break
                normalized = _key(name)
                if normalized in _PRIVATE_KEYS:
                    continue
                name_text = _shorten(_redact(_text(name)), 120)
                if normalized in _SECRET_KEYS or normalized.endswith(("password", "secret", "apikey")):
                    result[name_text] = "[REDACTADO]"
                else:
                    result[name_text] = _safe_value(item, limit=limit, seen=seen, depth=depth + 1)
            return result
        if isinstance(value, (list, tuple, set, frozenset)):
            result = []
            for index, item in enumerate(value):
                if index >= 20:
                    result.append("<más elementos omitidos>")
                    break
                result.append(_safe_value(item, limit=limit, seen=seen, depth=depth + 1))
            return result
        # No usar repr de objetos desconocidos: puede incluir secretos o historiales.
        return f"<{type(value).__name__}>"
    except Exception:
        return f"<{type(value).__name__}: resumen no disponible>"
    finally:
        seen.discard(id(value))


def preview(value: Any, max_length: int = 300) -> str:
    """Resumen público, redactado y de una línea para consola y resultados."""
    limit = max(1, int(max_length))
    try:
        safe = _safe_value(value, limit=limit)
        text = safe if isinstance(safe, str) else json.dumps(safe, ensure_ascii=False)
        return _shorten(" ".join(text.split()), limit)
    except Exception:
        return _shorten(f"<{type(value).__name__}: resumen no disponible>", limit)


class _ConsoleFilter(logging.Filter):
    """La tarea ya anuncia el wrapper del agente; conservarlo en los archivos."""

    def filter(self, record: logging.LogRecord) -> bool:
        fields = getattr(record, "event_data", {})
        agent = fields.get("agent_id")
        name = fields.get("name")
        wrapper = (
            agent and name and fields.get("parent_call_id") is None
            and str(name).casefold() == f"{agent}agent".casefold()
        )
        return not (
            wrapper and getattr(record, "event_code", "") in {"TOOL_START", "TOOL_END"}
            and record.levelno < logging.WARNING
        )


def _json_payload(value: Any) -> Any:
    """Decodificar JSON de transporte; el texto libre sigue siendo texto."""
    parts = tool_text_parts(value)
    if parts is not None:
        value = "\n".join(parts)
    elif isinstance(value, ToolMessage):
        value = tool_output_text(value)
    if isinstance(value, str):
        text = value.strip()
        fence = chr(96) * 3
        if text.startswith(fence) and text.endswith(fence):
            lines = text.splitlines()
            if lines[0].lower() in {fence, fence + "json"}:
                text = "\n".join(lines[1:-1]).strip()
        try:
            return json.loads(text)
        except (ValueError, TypeError):
            pass
    return value


def _tool_log_result(value: Any) -> tuple[Any, bool]:
    """Reconocer fallos de protocolo sin interpretar datos de negocio anidados."""
    failed = isinstance(value, ToolMessage) and value.status == "error"
    payload = _json_payload(value)

    def is_failure(result: Any) -> bool:
        return isinstance(result, dict) and (
            "__rpa_failure__" in result
            or result.get("ok") is False or result.get("success") is False
            or result.get("isError") is True
        )

    failed = failed or is_failure(payload)
    # stdout es la respuesta de la aplicación envuelta por el adaptador CLI.
    # No buscar flags dentro de data: pueden pertenecer al registro consultado.
    if isinstance(payload, dict) and isinstance(payload.get("stdout"), str):
        inner = _json_payload(payload["stdout"])
        inner_failed = is_failure(inner)
        if inner_failed or (not failed and isinstance(inner, (dict, list))):
            payload = inner
        failed = failed or inner_failed
    # More than one public text block may contain a JSON envelope plus a note.
    # Examine only those block roots, never nested business data or media fields.
    if not failed:
        parts = tool_text_parts(value)
        if parts is not None and len(parts) > 1:
            for part in parts:
                candidate, candidate_failed = _tool_log_result(part)
                if candidate_failed:
                    return candidate, True
    return payload, failed


class RunLogger:
    """Un logger por ejecución con consola, execution.log y events.jsonl."""

    def __init__(self, directory: str | Path, *, console_level: str = "INFO", max_preview: int = 300):
        if max_preview < 1:
            raise ValueError("max_preview debe ser mayor que cero")
        level = logging.getLevelNamesMapping().get(console_level.upper())
        if level is None:
            raise ValueError(f"Nivel de logging desconocido: {console_level}")
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.log_path = self.directory / "execution.log"
        self.events_path = self.directory / "events.jsonl"
        self.max_preview = max_preview
        self._lock = threading.RLock()
        self._closed = False
        # Logger independiente: no añade handlers al root ni a un nombre reutilizado.
        self.logger = logging.Logger(f"rpa.executor.{uuid4().hex}", level=logging.DEBUG)
        self.logger.propagate = False
        console = logging.StreamHandler(sys.stdout)
        console.setLevel(level)
        console.setFormatter(ConsoleFormatter(max_preview))
        console.addFilter(_ConsoleFilter())
        file_handler = logging.FileHandler(self.log_path, mode="a", encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(FileFormatter(max_preview))
        self.logger.addHandler(console)
        self.logger.addHandler(file_handler)
        self._events = self.events_path.open("a", encoding="utf-8", buffering=1)
        # Traza completa de herramientas (argumentos y resultados sin recortar): permite grabar
        # los pasos con IA que salieron bien y repetirlos después sin modelo.
        self.trace_path = self.directory / "tool_trace.jsonl"
        self._trace = self.trace_path.open("a", encoding="utf-8", buffering=1)

    def trace(self, record: dict) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                line = json.dumps(record, ensure_ascii=False, default=str)
                if len(line) > TRACE_LIMIT:
                    record = {**record, "output": preview(record.get("output"), 2000), "output_truncated": True}
                    line = json.dumps(record, ensure_ascii=False, default=str)
                self._trace.write(_redact(line) + "\n")
            except Exception:
                pass

    def preview(self, value: Any) -> str:
        return preview(value, self.max_preview)

    def event(self, code: str, message: str, *, level: str = "INFO", **fields: Any) -> None:
        """Registrar un evento sin dejar que su formateo detenga la automatización."""
        with self._lock:
            if self._closed:
                return
            try:
                level_number = logging.getLevelNamesMapping().get(_text(level).upper(), logging.INFO)
                safe_fields = _safe_value(fields, limit=max(self.max_preview, 2000))
                if not isinstance(safe_fields, dict):
                    safe_fields = {}
                for name in ("result", "output"):
                    if isinstance(fields.get(name), list):
                        safe_fields[f"{name}_count"] = len(fields[name])
                safe_message = _shorten(_redact(_text(message)), 20000)
                safe_code = _shorten(_redact(_text(code)), 100)
                payload = dict(safe_fields)
                payload.update(
                    timestamp=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                    code=safe_code,
                    level=logging.getLevelName(level_number),
                    message=safe_message,
                )
                labels = [safe_code]
                task = safe_fields.get("task_path") or safe_fields.get("task_id")
                if task:
                    labels.append(f"tarea={preview(task, 100)}")
                if safe_fields.get("agent_id"):
                    labels.append(f"agente={preview(safe_fields['agent_id'], 80)}")
                if safe_fields.get("attempt") is not None:
                    labels.append(f"intento={safe_fields['attempt']}")
                labels.append(safe_message)
                self.logger.log(
                    level_number, " | ".join(labels),
                    extra={
                        "event_fields": json.dumps(safe_fields, ensure_ascii=False, allow_nan=False),
                        "event_code": safe_code, "event_data": safe_fields,
                        "event_message": safe_message,
                    },
                )
                self._events.write(json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n")
            except Exception as exc:
                # El fallo del logger no debe sustituir al de una herramienta.
                try:
                    sys.stderr.write(f"No se pudo escribir un evento de log ({type(exc).__name__}).\n")
                except Exception:
                    pass

    def callback(self, **context: Any) -> AgentLogCallback:
        """Crear el callback que se pasa en config['callbacks'] al invocar el agente."""
        return AgentLogCallback(self, **context)

    def close(self) -> None:
        """Cerrar únicamente los recursos de esta instancia; admite llamadas repetidas."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for handler in self.logger.handlers[:]:
                handler.flush()
                handler.close()
                self.logger.removeHandler(handler)
            self._events.close()
            self._trace.close()


@dataclass(slots=True)
class _Call:
    kind: str
    name: str
    started: float
    context: dict[str, Any]
    inputs: Any = None


class AgentLogCallback(BaseCallbackHandler):
    """Observar modelos y herramientas; no imprime tokens ni cadenas internas."""

    run_inline = True
    raise_error = False

    def __init__(self, run_logger: RunLogger, **context: Any):
        super().__init__()
        self.run_logger = run_logger
        self.context = {key: value for key, value in context.items() if key in _CONTEXT_KEYS}
        self._calls: dict[UUID, _Call] = {}
        self._lock = threading.RLock()

    def _start(self, kind: str, operation_name: str, run_id: UUID, parent_run_id: UUID | None, metadata: Any, message: str, **fields: Any) -> None:
        context = dict(self.context)
        if isinstance(metadata, dict):
            context.update({key: value for key, value in metadata.items() if key in _CONTEXT_KEYS})
        context.update(call_id=str(run_id), parent_call_id=str(parent_run_id) if parent_run_id else None)
        with self._lock:
            if run_id in self._calls:
                return  # La misma instancia no imprime dos inicios del mismo evento.
            self._calls[run_id] = _Call(kind, operation_name, time.perf_counter(), context, fields.get("inputs"))
        self.run_logger.event(
            f"{kind}_START", message, level="DEBUG" if kind == "MODEL" else "INFO",
            **context, **fields,
        )

    def _finish(self, run_id: UUID, *, output: Any = None, error: BaseException | None = None, tool_names: list[str] | None = None) -> None:
        with self._lock:
            call = self._calls.pop(run_id, None)
        if call is None:
            return
        elapsed = round(max(0.0, time.perf_counter() - call.started), 4)
        # Un resultado arbitrario puede tener propiedades que fallen al accederlas.
        result, tool_failed = _tool_log_result(output) if call.kind == "TOOL" else (output, False)
        failed = error is not None or tool_failed
        result_preview = self.run_logger.preview(error if error is not None else output)
        fields: dict[str, Any] = dict(call.context)
        fields.update(name=call.name, duration_s=elapsed, output_preview=result_preview)
        if call.kind == "TOOL":
            self.run_logger.trace({
                **call.context, "tool": call.name, "inputs": call.inputs, "output": _json_payload(output),
                "error": str(error) if error is not None else None, "failed": failed,
                "duration_s": elapsed})
            fields["output"] = result
            text_parts = tool_text_parts(output)
            if text_parts is not None and len(text_parts) > 1:
                fields["output_text"] = "\n".join(text_parts)
            media = tool_media_metadata(output)
            if media:
                fields["media"] = media
            transport = _json_payload(output)
            if isinstance(transport, dict) and "stdout" in transport:
                details = {key: transport[key] for key in (
                    "exit_code", "stderr", "truncated", "output_complete", "original_chars",
                    "truncation", "stderr_truncated", "stderr_original_chars",
                ) if key in transport}
                if details:
                    fields["transport"] = details
        if tool_names:
            fields["tool_names"] = tool_names
        label = "Herramienta" if call.kind == "TOOL" else "Modelo"
        if failed:
            cause = str(error) if error is not None else (
                result.get("error") or result.get("stderr") or result
                if isinstance(result, dict) else result
            )
            fields.update(
                error_type=type(error).__name__ if error is not None else "ToolResultError",
                error=cause,
            )
            self.run_logger.event(
                f"{call.kind}_ERROR", f"{label} {call.name}: error tras {elapsed:.2f} s; {result_preview}",
                level="ERROR", **fields,
            )
            if error is not None and error.__traceback__ is not None:
                try:
                    detail = "".join(traceback.format_exception(type(error), error, error.__traceback__))
                except Exception:
                    detail = "Traceback no disponible."
                self.run_logger.event(f"{call.kind}_TRACEBACK", detail, level="DEBUG", **call.context, name=call.name)
        else:
            suffix = f"; solicita {len(tool_names)} herramienta(s): {', '.join(tool_names)}" if tool_names else ""
            if result_preview and result_preview not in {"null", '""'}:
                suffix += f"; {result_preview}"
            self.run_logger.event(
                f"{call.kind}_END", f"{label} {call.name}: fin en {elapsed:.2f} s{suffix}",
                level="DEBUG" if call.kind == "MODEL" else "INFO", **fields,
            )

    @staticmethod
    def _name(serialized: Any, metadata: Any = None, **kwargs: Any) -> str:
        if isinstance(metadata, dict) and metadata.get("ls_model_name"):
            return preview(metadata["ls_model_name"], 100)
        if isinstance(serialized, dict):
            if serialized.get("name"):
                return preview(serialized["name"], 100)
            identifiers = serialized.get("id")
            if isinstance(identifiers, list) and identifiers:
                return preview(identifiers[-1], 100)
        return preview(kwargs.get("name", "sin_nombre"), 100)

    def on_chat_model_start(self, serialized: Any, messages: Any, *, run_id: UUID, parent_run_id: UUID | None = None, metadata: Any = None, **kwargs: Any) -> None:
        name = self._name(serialized, metadata, **kwargs)
        count = sum(len(batch) for batch in messages if isinstance(batch, (list, tuple))) if isinstance(messages, (list, tuple)) else 0
        self._start("MODEL", name, run_id, parent_run_id, metadata, f"Modelo {name}: inicio ({count} mensajes)", name=name, message_count=count)

    def on_llm_start(self, serialized: Any, prompts: Any, *, run_id: UUID, parent_run_id: UUID | None = None, metadata: Any = None, **kwargs: Any) -> None:
        name = self._name(serialized, metadata, **kwargs)
        self._start("MODEL", name, run_id, parent_run_id, metadata, f"Modelo {name}: inicio", name=name)

    def on_llm_end(self, response: Any, *, run_id: UUID, **kwargs: Any) -> None:
        texts: list[str] = []
        tool_names: list[str] = []
        for batch in getattr(response, "generations", []) or []:
            for generation in batch[:3]:
                message = getattr(generation, "message", None)
                if message is not None:
                    texts.append(_public_text(getattr(message, "content", "")))
                    for tool_call in getattr(message, "tool_calls", []) or []:
                        if isinstance(tool_call, dict):
                            tool_names.append(preview(tool_call.get("name", "sin_nombre"), 100))
                else:
                    texts.append(_public_text(getattr(generation, "text", "")))
        self._finish(run_id, output=" ".join(filter(None, texts)), tool_names=tool_names)

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        self._finish(run_id, error=error)

    def on_custom_event(self, name: str, data: Any, *, run_id: UUID, metadata: Any = None, **kwargs: Any) -> None:
        if name != "rpa.model_http":
            return
        fields = model_http_event(data)
        if fields is None:
            return
        context = dict(self.context)
        if isinstance(metadata, dict):
            context.update({key: value for key, value in metadata.items() if key in _CONTEXT_KEYS})
        event_agent = fields.pop("agent_id", None)
        if not context.get("agent_id") and event_agent:
            context["agent_id"] = event_agent
        # The custom-event run belongs to its enclosing Runnable. request_id
        # correlates HTTP attempts; neither replaces the workflow/task attempt.
        context["call_id"] = str(run_id)
        self.run_logger.event(
            f"MODEL_HTTP_{fields['phase'].upper()}", model_http_message(fields),
            level="WARNING" if fields["phase"] == "retry" else "DEBUG",
            **context, **fields,
        )

    def on_tool_start(self, serialized: Any, input_str: str, *, run_id: UUID, parent_run_id: UUID | None = None, metadata: Any = None, inputs: Any = None, **kwargs: Any) -> None:
        name = self._name(serialized, **kwargs)
        tool_inputs = _json_payload(inputs if inputs is not None else input_str)
        input_preview = self.run_logger.preview(tool_inputs)
        self._start(
            "TOOL", name, run_id, parent_run_id, metadata,
            f"Herramienta {name}: inicio; {input_preview}",
            name=name, input_preview=input_preview, inputs=tool_inputs,
        )

    def on_tool_end(self, output: Any, *, run_id: UUID, **kwargs: Any) -> None:
        self._finish(run_id, output=output)

    def on_tool_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        self._finish(run_id, error=error)

