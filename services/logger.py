"""LangChain callbacks with explicitly configured, instance-owned logging."""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import traceback
from functools import wraps
from pathlib import Path
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler

from services.cost import CHARS_PER_TOKEN, CostTracker

PROJECT_ROOT = Path(__file__).resolve().parents[1]

_TEXT_BLOCKS = {"text", "output_text"}
_MEDIA_BLOCKS = {"image", "image_url", "input_image", "audio", "input_audio", "video", "file"}
_PRIVATE_BLOCKS = {"reasoning", "thinking", "redacted_thinking", "analysis"}
_INLINE_MEDIA = re.compile(r"data:([a-z0-9.+-]+/[a-z0-9.+-]+)(?:;[a-z0-9=.+-]+)*;base64,[a-z0-9+/=_-]+", re.I)


def strip_inline_media(text: str) -> str:
    """Never serialize a base64 data URL into a text log or character estimate."""
    return _INLINE_MEDIA.sub(lambda match: f"<datos {match[1]} omitidos>", text)


def model_http_event(data):
    """Allow only transport telemetry, never request/response bodies or headers."""
    if not isinstance(data, dict) or data.get("phase") not in ("start", "retry", "end", "error"):
        return None
    attempt, maximum = data.get("http_attempt"), data.get("max_attempts")
    if type(attempt) is not int or type(maximum) is not int or not 1 <= attempt <= maximum:
        return None
    if data["phase"] == "retry" and attempt == maximum:
        return None
    request_id = data.get("request_id")
    if not isinstance(request_id, (str, UUID)):
        return None
    try:
        request_id = str(UUID(str(request_id)))
    except ValueError:
        return None
    fields = {
        "phase": data["phase"], "request_id": request_id,
        "http_attempt": attempt, "max_attempts": maximum,
    }
    for key in ("agent_id", "model", "error_type"):
        value = data.get(key)
        pattern = r"[A-Za-z_][A-Za-z0-9_.]{0,119}" if key == "error_type" else r"[A-Za-z0-9][A-Za-z0-9_./:+@-]{0,199}"
        if isinstance(value, str) and re.fullmatch(pattern, value):
            fields[key] = value
    for key in ("timeout_seconds", "duration_s", "retry_delay_s"):
        value = data.get(key)
        if type(value) not in (int, float):
            continue
        try:
            if math.isfinite(value) and value >= 0:
                fields[key] = value
        except OverflowError:
            pass
    status = data.get("status_code")
    if type(status) is int and 100 <= status <= 599:
        fields["status_code"] = status
    if data.get("retry_after_exceeds_limit") is True:
        fields["retry_after_exceeds_limit"] = True
    return fields


def model_http_message(fields):
    """Describe the next HTTP attempt on retry; task attempts stay separate."""
    phase = fields["phase"]
    attempt = fields["http_attempt"] + (phase == "retry")
    parts = [fields.get("model") or "modelo", f"HTTP {attempt}/{fields['max_attempts']}"]
    if phase == "retry":
        if "retry_delay_s" in fields:
            parts[-1] += f" en {fields['retry_delay_s']:g} s"
    elif phase == "start" and "timeout_seconds" in fields:
        parts.append(f"timeout HTTP {fields['timeout_seconds']:g} s")
    elif phase in ("end", "error"):
        state = "completado" if phase == "end" else "fallido"
        if "duration_s" in fields:
            state += f" en {fields['duration_s']:.2f} s"
        parts.append(state)
    if phase in ("retry", "error"):
        if fields.get("error_type"):
            parts.append(fields["error_type"])
        if "status_code" in fields:
            parts.append(f"estado HTTP {fields['status_code']}")
        if fields.get("retry_after_exceeds_limit") is True:
            parts.append(
                "Retry-After supera el límite de espera (60 s); se detienen los "
                "reintentos para respetar el mínimo indicado por el servidor"
            )
    return " · ".join(parts)


def _content_block_type(block):
    kind = block.get("type") if isinstance(block, dict) else None
    return kind if isinstance(kind, str) else ""


def tool_content_blocks(output):
    """Recognize message content without treating ordinary result arrays as media."""
    content = getattr(output, "content", output)
    is_message = content is not output
    if isinstance(content, str) and content.lstrip().startswith("["):
        try:
            content = json.loads(content)
        except (TypeError, ValueError):
            return None
    known = _TEXT_BLOCKS | _MEDIA_BLOCKS | _PRIVATE_BLOCKS
    if _content_block_type(content) in known:
        return [content]
    if isinstance(content, (list, tuple)) and (
        any(_content_block_type(block) in known for block in content)
        or is_message and all(isinstance(block, (str, dict)) for block in content)
    ):
        return content
    return None


def tool_text_parts(output):
    """Return public text blocks, or None when the value is ordinary tool data."""
    blocks = tool_content_blocks(output)
    if blocks is None:
        return None
    return [
        strip_inline_media(block if isinstance(block, str) else block["text"])
        for block in blocks
        if isinstance(block, str) or (
            isinstance(block, dict) and _content_block_type(block) in _TEXT_BLOCKS
            and isinstance(block.get("text"), str)
        )
    ]


def tool_output_text(output):
    parts = tool_text_parts(output)
    if parts is not None:
        return "\n".join(parts)
    return strip_inline_media(str(getattr(output, "content", output)))


def tool_media_metadata(output):
    """Public placeholders only; no remote URLs, embedded data or arbitrary fields."""
    media = []
    for block in tool_content_blocks(output) or ():
        if not isinstance(block, dict) or _content_block_type(block) not in _MEDIA_BLOCKS:
            continue
        block_type = block["type"]
        kind = "image" if block_type in {"image", "image_url", "input_image"} else block_type
        item = {"type": kind, "omitted": True}
        if block.get("omitted") is True and block.get("source") in ("inline", "remote"):
            item["source"] = block["source"]
        image = block.get("image_url", {})
        source = block.get("source", {})
        image = image if isinstance(image, dict) else {"url": image}
        source = source if isinstance(source, dict) else {}
        url = image.get("url") or block.get("url") or source.get("url")
        mime = block.get("mime_type") or block.get("mimeType") or source.get("media_type") or source.get("mime_type")
        if isinstance(url, str):
            item["source"] = "inline" if url.startswith("data:") else "remote"
            match = re.match(r"data:([a-z0-9.+-]+/[a-z0-9.+-]+)[;,]", url, re.I)
            if match:
                mime = match[1]
        elif source.get("type") == "base64" or "data" in block or "base64" in block:
            item["source"] = "inline"
        if isinstance(mime, str) and re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", mime, re.I):
            item["mime_type"] = mime
        detail = image.get("detail") or block.get("detail")
        if detail in ("auto", "low", "high", "original"):
            item["detail"] = detail
        for dimension in ("width", "height"):
            if type(block.get(dimension)) is int and block[dimension] > 0:
                item[dimension] = block[dimension]
        media.append(item)
    return media


def _resolve_path(path: str | Path) -> Path:
    """Resolve explicitly supplied relative paths against the project root."""
    resolved = Path(path).expanduser()
    return (resolved if resolved.is_absolute() else PROJECT_ROOT / resolved).resolve()


def _synchronized(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return locked


class AgentLogger(BaseCallbackHandler):
    """Track calls without configuring global logging or writing during import.

    An injected logger and tracker belong to the caller. ``close`` releases
    only the handlers created by this instance. Text logging is silent unless
    ``logger``, ``log_path`` or ``console=True`` is provided. Cost tracking is
    enabled by default at ``<project>/logs/cost.jsonl`` when no tracker is given.
    """

    run_inline = True

    def __init__(
        self,
        tracker=None,
        jsonl_path: str | Path | None = None,
        *,
        logger: logging.Logger | logging.LoggerAdapter | None = None,
        log_path: str | Path | None = None,
        console: bool = False,
        workflow_run_id: str | None = None,
    ):
        if logger is not None and (log_path is not None or console):
            raise ValueError("Configure log_path/console or inject a logger, not both.")
        self.start_times = {}
        self.tool_names = {}
        self.workflow_run_id = workflow_run_id
        self._lock = threading.RLock()
        self._contexts = {}
        self._parents = {}
        self._models = {}
        self._tool_ids = {}
        self._tool_kinds = {}
        self._finished = set()
        self._root_runs = set()
        self._owned_handlers: list[logging.Handler] = []
        self._owns_logger = logger is None
        self._closed = False
        self.tracker = (
            tracker if tracker is not None else CostTracker(
                jsonl_path=_resolve_path(jsonl_path if jsonl_path is not None else "logs/cost.jsonl")
            )
        )
        self.logger = logger if logger is not None else logging.Logger("langchain_agent")
        if self._owns_logger:
            self.logger.setLevel(logging.DEBUG)
            self.logger.propagate = False
            formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
            try:
                if log_path is not None:
                    path = _resolve_path(log_path)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    self._add_handler(logging.FileHandler(path, encoding="utf-8"), formatter)
                if console:
                    self._add_handler(logging.StreamHandler(), formatter)
                if not self._owned_handlers:
                    self._add_handler(logging.NullHandler(), formatter)
            except Exception:
                self.close()
                raise

    def _add_handler(self, handler: logging.Handler, formatter: logging.Formatter) -> None:
        handler.setFormatter(formatter)
        self.logger.addHandler(handler)
        self._owned_handlers.append(handler)

    def close(self) -> None:
        """Release owned handlers, leaving caller-owned logging untouched."""
        if self._closed:
            return
        self._closed = True
        for handler in self._owned_handlers:
            self.logger.removeHandler(handler)
            try:
                handler.flush()
            finally:
                handler.close()
        self._owned_handlers.clear()
        if self._owns_logger:
            self.logger.disabled = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    @staticmethod
    def _extract_llm_info(response):
        """Extrae coste, tokens, modelo y herramientas de la respuesta del LLM."""
        info = {
            "cost": None,
            "input_tokens": 0,
            "output_tokens": 0,
            "model": None,
            "tools": [],
            "tool_calls": [],
        }

        generations = getattr(response, "generations", None) or []
        for generation in generations:
            candidates = generation if isinstance(generation, list) else [generation]
            for candidate in candidates:
                message = getattr(candidate, "message", None)
                if message is None:
                    continue

                metadata = getattr(message, "response_metadata", None) or {}
                raw_cost = metadata.get("cost")
                if raw_cost is not None and not isinstance(raw_cost, bool):
                    try:
                        info["cost"] = float(raw_cost)
                        if not math.isfinite(info["cost"]) or info["cost"] < 0:
                            info["cost"] = None
                    except (TypeError, ValueError, OverflowError):
                        info["cost"] = None

                usage = getattr(message, "usage_metadata", None) or {}
                info["input_tokens"] += int(usage.get("input_tokens", 0) or 0)
                info["output_tokens"] += int(usage.get("output_tokens", 0) or 0)
                info["model"] = metadata.get("model_name") or info["model"]

                for call in getattr(message, "tool_calls", None) or []:
                    name = (
                        call.get("name")
                        if isinstance(call, dict)
                        else getattr(call, "name", None)
                    )
                    if name:
                        info["tools"].append(name)
                        call_id = call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
                        info["tool_calls"].append({
                            "id": str(call_id) if call_id else None, "name": name,
                        })
                break
            break

        llm_output = getattr(response, "llm_output", None) or {}
        info["model"] = info["model"] or llm_output.get("model_name")
        return info

    @staticmethod
    def _output_text(output):
        return tool_output_text(output)

    @staticmethod
    def _tool_output_failed(output):
        """Count explicit protocol failures, never business data or error prose."""
        # Keep this module's import free of optional message-stack side effects.
        from langchain_core.messages import ToolMessage

        parts = tool_text_parts(output)
        if isinstance(output, ToolMessage):
            if output.status == "error":
                return True
            output = output.content

        def payload(value):
            if isinstance(value, str):
                text = value.strip()
                fence = chr(96) * 3
                if text.startswith(fence) and text.endswith(fence):
                    lines = text.splitlines()
                    if lines[0].lower() in {fence, fence + "json"}:
                        text = "\n".join(lines[1:-1]).strip()
                try:
                    return json.loads(text)
                except (TypeError, ValueError):
                    return None
            return value

        def failed(value):
            return isinstance(value, dict) and (
                "__rpa_failure__" in value
                or value.get("ok") is False or value.get("success") is False
                or value.get("isError") is True
            )

        candidates = [payload(output)] if parts is None else [payload("\n".join(parts)), *map(payload, parts)]
        for result in candidates:
            if failed(result):
                return True
            # A command wrapper can succeed while its structured application result
            # reports failure. Do not traverse arbitrary nested business records.
            if isinstance(result, dict) and isinstance(result.get("stdout"), str) and failed(payload(result["stdout"])):
                return True
        return False

    def _context(self, metadata=None):
        metadata = metadata if isinstance(metadata, dict) else {}
        context = {key: metadata[key] for key in (
            "agent_id", "task_id", "task_path", "attempt", "scope_id",
        ) if key in metadata}
        workflow_id = metadata.get("run_id") or self.workflow_run_id
        if workflow_id is not None:
            context["workflow_run_id"] = str(workflow_id)
        return context

    def _ensure_execution(self, context, *, root=False):
        workflow_id = context.get("workflow_run_id")
        if workflow_id is not None:
            self.tracker.start_execution(workflow_id)
        elif root or self.tracker.current_execution == 0:
            self.tracker.start_execution()

    def _start(self, kind, run_id, metadata=None, parent_run_id=None):
        if run_id in self.start_times or (kind, run_id) in self._finished:
            return False
        context = self._context(metadata)
        self._ensure_execution(context)
        self.start_times[run_id] = time.perf_counter()
        self._contexts[run_id] = context
        self._parents[run_id] = str(parent_run_id) if parent_run_id is not None else None
        return True

    def _finish(self, kind, run_id):
        if (kind, run_id) in self._finished:
            return None
        self._finished.add((kind, run_id))
        start = self.start_times.pop(run_id, None)
        duration = round(time.perf_counter() - start, 4) if start is not None else None
        return duration, self._contexts.pop(run_id, self._context()), self._parents.pop(run_id, None)

    @_synchronized
    def on_chain_start(
        self, serialized, inputs, *, run_id, parent_run_id=None, metadata=None, **kwargs
    ):
        if parent_run_id is None and run_id not in self._root_runs:
            self._root_runs.add(run_id)
            self._ensure_execution(self._context(metadata), root=True)
            self.logger.info("EXECUTION START | execution=%s", self.tracker.current_execution)

    def on_chain_end(self, outputs, *, run_id, parent_run_id=None, **kwargs):
        if parent_run_id is None:
            self.logger.info(
                "EXECUTION END | execution=%s",
                self.tracker.current_execution
            )

    @_synchronized
    def on_custom_event(self, name, data, *, run_id, metadata=None, **kwargs):
        if name != "rpa.model_http" or self._closed:
            return
        fields = model_http_event(data)
        if fields is None:
            return
        # Ordinary LLM callbacks own cost accounting. HTTP telemetry must not
        # start executions, consume steps, or record a second model charge.
        level = logging.WARNING if fields["phase"] == "retry" else logging.DEBUG
        tag = "REINTENTO" if fields["phase"] == "retry" else "MODELO HTTP"
        context = self._context(metadata)
        agent = context.get("agent_id") or fields.get("agent_id")
        suffix = []
        for label, value in (
            ("Agente", agent),
            ("Tarea", context.get("task_path") or context.get("task_id")),
            ("Intento de tarea", context.get("attempt")),
        ):
            if isinstance(value, str):
                value = " ".join(strip_inline_media(value).split())[:200]
            elif type(value) is not int:
                continue
            suffix.append(f"{label}: {value}")
        message = model_http_message(fields)
        if suffix:
            message += " · " + " · ".join(suffix)
        self.logger.log(level, "[%s] %s", tag, message)

    def _model_start(self, serialized, run_id, metadata, parent_run_id):
        if self._start("llm", run_id, metadata, parent_run_id):
            metadata = metadata if isinstance(metadata, dict) else {}
            self._models[run_id] = metadata.get("ls_model_name") or (serialized or {}).get("name")
            self.logger.info("LLM START | run_id=%s", run_id)

    @_synchronized
    def on_chat_model_start(
        self, serialized, messages, *, run_id, metadata=None, parent_run_id=None, **kwargs
    ):
        self._model_start(serialized, run_id, metadata, parent_run_id)

    @_synchronized
    def on_llm_start(
        self, serialized, prompts, *, run_id, metadata=None, parent_run_id=None, **kwargs
    ):
        self._model_start(serialized, run_id, metadata, parent_run_id)

    @_synchronized
    def on_llm_end(self, response, *, run_id, **kwargs):
        finished = self._finish("llm", run_id)
        if finished is None:
            return
        duration, context, parent_run_id = finished
        info = self._extract_llm_info(response)
        info["model"] = info["model"] or self._models.get(run_id)
        self._models.pop(run_id, None)
        cost = info["cost"]
        self.logger.info(
            "LLM END | run_id=%s | duration=%ss | cost=$%s | "
            "tokens=%sin/%sout | model=%s | tools=%s",
            run_id,
            duration,
            f"{cost:.6f}" if cost is not None else "n/a",
            info["input_tokens"],
            info["output_tokens"],
            info["model"],
            ",".join(info["tools"]) or "-",
        )
        self.tracker.record_llm(
            run_id=run_id,
            cost_usd=cost,
            input_tokens=info["input_tokens"],
            output_tokens=info["output_tokens"],
            duration_s=duration,
            model=info["model"],
            tools=info["tools"],
            tool_calls=info["tool_calls"],
            context=context,
            parent_run_id=parent_run_id,
        )

    @_synchronized
    def on_llm_error(self, error, *, run_id, **kwargs):
        finished = self._finish("llm", run_id)
        if finished is None:
            return
        duration, context, parent_run_id = finished
        info = self._extract_llm_info(kwargs.get("response"))
        model = info["model"] or self._models.get(run_id)
        self._models.pop(run_id, None)
        self.logger.error(
            "LLM ERROR | run_id=%s | %s", run_id, strip_inline_media(str(error))
        )
        self.tracker.record_llm(
            run_id=run_id, cost_usd=info["cost"],
            input_tokens=info["input_tokens"], output_tokens=info["output_tokens"],
            duration_s=duration, model=model, context=context,
            parent_run_id=parent_run_id, error=True, error_type=type(error).__name__,
        )

    @_synchronized
    def on_tool_start(
        self, serialized, input_str, *, run_id, metadata=None, parent_run_id=None,
        tool_call_id=None, **kwargs
    ):
        if not self._start("tool", run_id, metadata, parent_run_id):
            return
        name = (serialized or {}).get("name") or kwargs.get("name") or "unknown"
        self.tool_names[run_id] = name
        self._tool_ids[run_id] = tool_call_id
        self._tool_kinds[run_id] = (
            "agent" if isinstance(metadata, dict) and metadata.get("agent_tool_name") == name else "tool"
        )
        cost = self.tracker.claim_tool_cost(
            run_id, tool_call_id=tool_call_id, context=self._contexts[run_id],
        )
        self.logger.info(
            "TOOL START | %s | cost=$%.6f | input=%s",
            name,
            cost,
            tool_output_text(input_str)[:500]
        )

    @_synchronized
    def on_tool_end(self, output, *, run_id, **kwargs):
        finished = self._finish("tool", run_id)
        if finished is None:
            return
        duration, context, _ = finished
        name = self.tool_names.pop(run_id, None) or kwargs.get("name") or "unknown"
        pending = self.tracker.release_tool_cost(run_id)
        text = self._output_text(output)
        failed = self._tool_output_failed(output)
        output_chars = len(text)
        output_tokens_est = round(output_chars / CHARS_PER_TOKEN)
        media = tool_media_metadata(output)
        if media:
            self.logger.debug("TOOL MEDIA | %s | %s", name, json.dumps(media, ensure_ascii=False))
        log = self.logger.error if failed else self.logger.info
        log(
            "TOOL END | %s | duration=%ss | cost=$%.6f | "
            "out_chars=%s | est_tokens=%s | status=%s",
            name,
            duration,
            pending["cost"],
            output_chars,
            output_tokens_est,
            "error" if failed else "returned",
        )
        if not failed and name in {"excel_save_workbook", "excel_export_csv"}:
            try:
                result = json.loads(text)
            except (TypeError, ValueError):
                result = None
            if isinstance(result, dict) and result.get("ok") is True:
                data = result.get("data")
                path = data.get("path") if isinstance(data, dict) else None
                if isinstance(path, str) and path:
                    self.logger.info("FILE SAVED | %s | path=%s", name, path)
        self.tracker.record_tool(
            run_id=run_id,
            name=name,
            cost_usd=pending["cost"],
            duration_s=duration,
            output_chars=output_chars,
            output_tokens_est=output_tokens_est,
            error=failed,
            context=context,
            kind=self._tool_kinds.pop(run_id, "tool"),
            tool_call_id=self._tool_ids.pop(run_id, None),
            source_llm_run_id=pending.get("source_llm_run_id"),
            source_step=pending.get("step"),
        )

    @_synchronized
    def on_tool_error(self, error, *, run_id, **kwargs):
        finished = self._finish("tool", run_id)
        if finished is None:
            return
        duration, context, _ = finished
        name = self.tool_names.pop(run_id, None) or kwargs.get("name") or "unknown"
        pending = self.tracker.release_tool_cost(run_id)
        self.logger.error(
            "TOOL ERROR | %s | run_id=%s | duration=%ss | cost=$%.6f | %s",
            name,
            run_id,
            duration,
            pending["cost"],
            strip_inline_media(str(error))
        )
        self.tracker.record_tool(
            run_id=run_id,
            name=name,
            cost_usd=pending["cost"],
            duration_s=duration,
            output_chars=0,
            output_tokens_est=0,
            error=True,
            context=context,
            kind=self._tool_kinds.pop(run_id, "tool"),
            tool_call_id=self._tool_ids.pop(run_id, None),
            source_llm_run_id=pending.get("source_llm_run_id"),
            source_step=pending.get("step"),
        )

    def on_chain_error(self, error, **kwargs):
        trace = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        self.logger.error("CHAIN ERROR | %s", strip_inline_media(trace))

    def summary(self):
        return self.tracker.summary()

    def format_summary(self):
        return self.tracker.format_summary()
