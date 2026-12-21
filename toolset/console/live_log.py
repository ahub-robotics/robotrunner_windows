"""Logs de la ejecución en Robot Console, sin frenar nunca al robot.

Cuando Robot Runner lanza el motor, ``apply_launch_arguments`` deja en el entorno
la URL, el token y el ExecutionId. :class:`ConsoleLogStream` envía cada línea con
``POST {url}/api/logs/`` (``Authorization: Token …``) desde un hilo en segundo
plano: quien registra solo encola y sigue. Si la consola no responde, la línea
queda en el archivo local de respaldo y, tras varios fallos seguidos, se deja de
intentar la red durante el resto de la ejecución. ``close`` vacía la cola con un
límite de tiempo.

:class:`ConsoleEventHandler` es un ``logging.Handler`` para el ``RunLogger`` del
motor: traduce los eventos importantes (inicio y fin de cada paso, reintentos,
errores, fin del proceso) a líneas legibles para la consola.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import random
import re
import string
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from toolset import secret_refs

#: Tipos que admite la consola, con los alias que usa el resto del motor.
LOG_TYPES = {"log": "log", "info": "log", "warning": "log", "debug": "debug", "trace": "trace",
             "syex": "syex", "system_exception": "syex", "error": "syex",
             "byex": "byex", "business_exception": "byex"}
MAX_LOG_DATA = 10000
LOG_ID_SIZE = 64
_ID_CHARS = string.ascii_uppercase + string.digits
_STOP = object()


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_id() -> str:
    return "".join(random.SystemRandom().choice(_ID_CHARS) for _ in range(LOG_ID_SIZE))


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = " …[truncado]"
    return text[: limit - len(marker)] + marker


class ConsoleLogStream:
    """Cola + hilo que envía logs a Robot Console; nunca lanza hacia quien registra."""

    def __init__(self, url: str, token: str, execution_id: str, *, timeout: float = 5.0,
                 max_queue: int = 2000, max_failures: int = 5,
                 fallback_path: str | os.PathLike | None = None,
                 session: Any = None, clock: Callable[[], float] = time.monotonic):
        parts = urlsplit((url or "").strip())
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("La URL de la consola debe empezar por http:// o https://")
        if not token or not execution_id:
            raise ValueError("Faltan el token o el ExecutionId de Robot Console")
        self.endpoint = f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}/api/logs/"
        self.execution_id = execution_id
        self.timeout = timeout
        self.max_failures = max_failures
        self.fallback_path = Path(fallback_path) if fallback_path else None
        self._token = token
        self._session = session
        self._clock = clock
        self._queue: queue.Queue = queue.Queue(maxsize=max_queue)
        self._lock = threading.Lock()
        self._closed = False
        self._failures = 0
        self._disabled = False
        self._warned = False
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self._thread = threading.Thread(target=self._worker, name="console-log", daemon=True)
        self._thread.start()

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None, **kwargs) -> "ConsoleLogStream | None":
        """El flujo de la ejecución lanzada por la consola, o ``None`` si no lo es."""
        env = os.environ if environ is None else environ
        url = env.get("ROBOT_CONSOLE_URL") or env.get("IBOTT_URL")
        token = env.get("ROBOT_CONSOLE_TOKEN") or env.get("IBOTT_TOKEN")
        execution_id = env.get("ROBOT_CONSOLE_EXECUTION_ID")
        if not (url and token and execution_id):
            return None
        try:
            return cls(url, token, execution_id, **kwargs)
        except ValueError:
            return None

    # -- productor ------------------------------------------------------------
    def send(self, message: Any, level: str = "log") -> bool:
        """Encola una línea. Devuelve False si se descartó (cerrado o cola llena)."""
        try:
            log_type = LOG_TYPES.get(str(level).lower(), "log")
            text = _clip(secret_refs.redact(str(message)).replace(self._token, "[REDACTED]"), MAX_LOG_DATA)
            record = {"ExecutionId": self.execution_id, "LogId": _new_id(), "LogType": log_type,
                      "LogData": text, "DateTime": _now()}
        except Exception:  # noqa: BLE001 - registrar nunca rompe al robot
            return False
        with self._lock:
            if self._closed:
                return False
            try:
                self._queue.put_nowait(record)
            except queue.Full:
                self.dropped += 1
                self._fallback(record, "cola llena")
                return False
        return True

    # -- consumidor -----------------------------------------------------------
    def _worker(self) -> None:
        while True:
            record = self._queue.get()
            try:
                if record is _STOP:
                    return
                self._deliver(record)
            finally:
                self._queue.task_done()

    def _deliver(self, record: dict) -> None:
        if self._disabled:
            self.failed += 1
            self._fallback(record, "consola desactivada tras fallos seguidos")
            return
        try:
            response = self._http().post(
                self.endpoint, data=record, timeout=self.timeout,
                headers={"Authorization": f"Token {self._token}", "Accept": "application/json"})
            status = getattr(response, "status_code", 0)
            if not 200 <= status < 300:
                raise RuntimeError(f"HTTP {status}")
        except Exception as exc:  # noqa: BLE001
            self.failed += 1
            self._failures += 1
            reason = str(exc).replace(self._token, "[REDACTED]")[:200]
            if self._failures >= self.max_failures:
                self._disabled = True
            self._fallback(record, reason)
            return
        self._failures = 0
        self.sent += 1

    def _http(self):
        if self._session is None:
            import requests

            self._session = requests.Session()
        return self._session

    def _fallback(self, record: dict, reason: str) -> None:
        if not self._warned:
            self._warned = True
            where = f" (quedan en {self.fallback_path})" if self.fallback_path else ""
            print(f"⚠️  Robot Console no recibe los logs: {reason}{where}", file=sys.stderr)
        if self.fallback_path is None:
            return
        try:
            self.fallback_path.parent.mkdir(parents=True, exist_ok=True)
            with self.fallback_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({**record, "error": reason}, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass

    # -- cierre ---------------------------------------------------------------
    def close(self, timeout: float = 15.0) -> dict:
        """Deja de aceptar líneas y espera a vaciar la cola, como mucho ``timeout`` s."""
        with self._lock:
            if self._closed:
                return self.stats()
            self._closed = True
        deadline = self._clock() + max(0.0, timeout)
        while self._clock() < deadline:
            try:
                self._queue.put(_STOP, timeout=max(0.01, min(0.2, deadline - self._clock())))
                break
            except queue.Full:
                continue
        self._thread.join(max(0.0, deadline - self._clock()))
        pending = self._queue.qsize()
        if self._thread.is_alive() and pending:
            # Lo que no dio tiempo a enviar queda al menos en el respaldo local.
            while True:
                try:
                    record = self._queue.get_nowait()
                except queue.Empty:
                    break
                if record is not _STOP:
                    self.dropped += 1
                    self._fallback(record, "sin tiempo para enviarlo antes de salir")
        return self.stats()

    def stats(self) -> dict:
        return {"sent": self.sent, "failed": self.failed, "dropped": self.dropped,
                "disabled": self._disabled}


def _short(value: Any, limit: int = 300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class ConsoleEventHandler(logging.Handler):
    """Envía a la consola los eventos clave del ``RunLogger`` del motor."""

    #: código del evento -> tipo de log en la consola
    CODES = {"EXECUTOR_READY": "log", "TASK_START": "log", "TASK_END": "log",
             "TASK_RETRY": "log", "TASK_RETRY_SKIPPED": "log", "RETRY_REQUESTED": "log",
             "TASK_ERROR": "syex", "WAIT_PREPARED": "log", "WAIT_BLOCKED": "syex",
             "WORKFLOW_END": "log", "WORKFLOW_ABORTED": "syex"}

    def __init__(self, stream: ConsoleLogStream):
        super().__init__(level=logging.DEBUG)
        self.stream = stream

    def emit(self, record: logging.LogRecord) -> None:
        try:
            code = getattr(record, "event_code", None)
            level = self.CODES.get(code)
            if level is None:
                return
            data = getattr(record, "event_data", None) or {}
            message = getattr(record, "event_message", "") or record.getMessage()
            text = self.format_event(code, data, message)
            if text:
                self.stream.send(text, level)
            if code == "TASK_END":
                for notice in renamed_outputs(data.get("result")):
                    self.stream.send(notice, "warning")
        except Exception:  # noqa: BLE001 - nunca interfiere con el motor
            pass

    @staticmethod
    def format_event(code: str, data: dict, message: str) -> str:
        task = data.get("task_path") or data.get("task_id") or ""
        agent = data.get("agent_id")
        attempt = data.get("attempt")
        where = f"{task}" + (f" · agente {agent}" if agent else "") + (
            f" · intento {attempt}" if attempt and attempt != 1 else "")
        if code == "TASK_START":
            return f"▶ Paso {where}: {_short(message, 200)}"
        if code == "TASK_END":
            duration = data.get("duration_s")
            took = f" en {duration:.1f} s" if isinstance(duration, (int, float)) else ""
            result = data.get("result")
            summary = (f"{len(result)} elementos" if isinstance(result, list)
                       else _short(result, 300) if result is not None else "")
            return f"✔ Paso {where} terminado{took}" + (f": {summary}" if summary else "")
        if code in {"TASK_RETRY", "RETRY_REQUESTED"}:
            return f"↻ Reintento {where}: {_short(message, 500)}"
        if code == "TASK_RETRY_SKIPPED":
            return f"↻ Sin reintento {where}: {_short(message, 500)}"
        if code == "TASK_ERROR":
            return f"✖ Error en {where}: {_short(message, 2000)}"
        if code == "WAIT_PREPARED":
            return f"⏸ Espera en {where}: {_short(message, 300)}"
        if code == "WAIT_BLOCKED":
            return f"⏸ Bloqueado en {where}: {_short(message, 500)}"
        if code == "EXECUTOR_READY":
            return f"Motor listo: {_short(message, 300)}"
        if code == "WORKFLOW_END":
            return f"■ {_short(message, 300)}"
        if code == "WORKFLOW_ABORTED":
            return f"■ {_short(message, 300)}"
        return _short(message, 500)


_NUMBERED = re.compile(r"^(?P<stem>.+)_(?P<n>\d{1,2})(?P<ext>\.[A-Za-z0-9]{1,6})$")


def _numbered_sibling(path_text: str) -> str | None:
    """Si path es nombre_N.ext y nombre.ext existe y es anterior, devuelve nombre.ext.

    Es lo que hacen los agentes cuando el destino pedido ya existe y no se pidió sobrescribirlo
    (transform guarda en nombre_2, el agente excel recibe la sugerencia y elige otro número).
    """
    name = path_text.replace("\\", "/").rsplit("/", 1)[-1]
    match = _NUMBERED.match(name)
    if not match:
        return None
    try:
        target = Path(path_text)
        original = target.with_name(match["stem"] + match["ext"])
        if original.is_file() and target.is_file() and original.stat().st_mtime <= target.stat().st_mtime:
            return str(original)
    except (OSError, ValueError):
        return None
    return None


def renamed_outputs(value: Any, depth: int = 0, _seen: set | None = None) -> list[str]:
    """Avisos de archivos guardados con otro nombre porque el pedido ya existía.

    Usa la marca explícita (saved_to_free_name + requested_path) y, para cualquier agente, una ruta
    de salida nombre_N.ext junto a un nombre.ext anterior."""
    seen = set() if _seen is None else _seen
    found: list[str] = []
    if depth > 5:
        return found

    def notice(requested: str, target: str) -> None:
        if target not in seen:
            seen.add(target)
            found.append(f"⚠ {requested} ya existía y no se sobrescribió: guardado como {target}")

    if isinstance(value, dict):
        if value.get("saved_to_free_name"):
            notice(str(value.get("requested_path") or "?"), str(value.get("path") or "?"))
        for item in value.values():
            if isinstance(item, (dict, list)):
                found.extend(renamed_outputs(item, depth + 1, seen))
            elif isinstance(item, str):
                original = _numbered_sibling(item)
                if original:
                    notice(original, item)
    elif isinstance(value, list):
        for item in value[:200]:
            if isinstance(item, str):
                original = _numbered_sibling(item)
                if original:
                    notice(original, item)
            else:
                found.extend(renamed_outputs(item, depth + 1, seen))
    elif isinstance(value, str) and depth == 0:
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            found.extend(renamed_outputs(parsed, depth + 1, seen))
    return found

