"""Bounded retries around one model call, leaving tool execution to the graph.

The caller must disable SDK retries for the request. Each invocation of the
handler is then a normal LangChain model call, with its own usage/error callbacks.
These events only describe attempts; they never add costs a second time.
"""
from __future__ import annotations

import asyncio
from datetime import timezone
from email.utils import parsedate_to_datetime
import math
import time
from uuid import uuid4

import httpx
from langchain_core.callbacks.manager import adispatch_custom_event, dispatch_custom_event
from openrouter.errors import OpenRouterError


EVENT_NAME = "rpa.model_http"
MAX_RETRY_DELAY_SECONDS = 60.0
_RETRY_STATUSES = {429, 500, 502, 503, 504}


def _status_code(error):
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code
    if isinstance(error, OpenRouterError):
        return error.status_code
    return None


def _retryable(error):
    return isinstance(error, (httpx.TimeoutException, httpx.NetworkError)) or (
        _status_code(error) in _RETRY_STATUSES
    )


def _retry_after_seconds(error):
    """Honor the largest valid server minimum, including HTTP-date values."""
    if isinstance(error, httpx.HTTPStatusError):
        headers = error.response.headers
    elif isinstance(error, OpenRouterError):
        headers = error.headers
    else:
        return None
    delays = []
    for name, divisor in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        value = headers.get(name)
        if value is None:
            continue
        try:
            seconds = float(value) / divisor
        except (TypeError, ValueError, OverflowError):
            if name != "retry-after":
                continue
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                seconds = max(0.0, date.timestamp() - time.time())
            except (TypeError, ValueError, OverflowError):
                continue
        if math.isfinite(seconds) and seconds >= 0:
            delays.append(seconds)
    return max(delays) if delays else None


def _retry_delay(error, http_attempt, settings):
    minimum = _retry_after_seconds(error)
    if minimum is not None and minimum > MAX_RETRY_DELAY_SECONDS:
        # Capping this minimum would retry earlier than the server allows.
        return None
    backoff = min(
        MAX_RETRY_DELAY_SECONDS,
        settings["retry_backoff_seconds"] * 2 ** (http_attempt - 1),
    )
    return max(backoff, minimum or 0.0)


def _context(request, agent_id, settings):
    return {
        "request_id": str(uuid4()),
        "agent_id": agent_id,
        "model": getattr(request.model, "model_name", None) or request.model._llm_type,
        "max_attempts": settings["max_retries"] + 1,
        "timeout_seconds": settings["timeout_seconds"],
    }


def _failed_event(context, error, http_attempt, started, settings):
    event = {
        **context,
        "phase": "error",
        "http_attempt": http_attempt,
        "duration_s": max(0.0, time.perf_counter() - started),
        "error_type": type(error).__name__,
        "status_code": _status_code(error),
    }
    if _retryable(error) and http_attempt < context["max_attempts"]:
        delay = _retry_delay(error, http_attempt, settings)
        if delay is None:
            event["retry_after_exceeds_limit"] = True
        else:
            event.update(phase="retry", retry_delay_s=delay)
    return event


def _emit(event, config):
    try:
        dispatch_custom_event(EVENT_NAME, event, config=config)
    except Exception:
        # Logging failures (or a standalone caller without a parent run ID)
        # must not hide the model outcome or cause another provider request.
        pass


async def _aemit(event, config):
    try:
        await adispatch_custom_event(EVENT_NAME, event, config=config)
    except Exception:
        pass


def invoke_with_retry(request, handler, *, agent_id, settings, config):
    """Retry only transient model failures; never rerun the graph or its tools."""
    context = _context(request, agent_id, settings)
    for http_attempt in range(1, context["max_attempts"] + 1):
        _emit({**context, "phase": "start", "http_attempt": http_attempt}, config)
        started = time.perf_counter()
        try:
            result = handler(request)
        except Exception as error:
            event = _failed_event(context, error, http_attempt, started, settings)
            _emit(event, config)
            if event["phase"] != "retry":
                raise
            time.sleep(event["retry_delay_s"])
        else:
            _emit({**context, "phase": "end", "http_attempt": http_attempt,
                   "duration_s": max(0.0, time.perf_counter() - started)}, config)
            return result


async def ainvoke_with_retry(request, handler, *, agent_id, settings, config):
    """Async counterpart; cancellation propagates without retries or blocking sleep."""
    context = _context(request, agent_id, settings)
    for http_attempt in range(1, context["max_attempts"] + 1):
        await _aemit({**context, "phase": "start", "http_attempt": http_attempt}, config)
        started = time.perf_counter()
        try:
            result = await handler(request)
        except Exception as error:
            event = _failed_event(context, error, http_attempt, started, settings)
            await _aemit(event, config)
            if event["phase"] != "retry":
                raise
            await asyncio.sleep(event["retry_delay_s"])
        else:
            await _aemit({**context, "phase": "end", "http_attempt": http_attempt,
                         "duration_s": max(0.0, time.perf_counter() - started)}, config)
            return result
