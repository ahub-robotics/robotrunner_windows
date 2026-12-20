"""Structured, secret-free logging for the RDP session subsystem.

Every record is emitted as one JSON object carrying the fields the operations
team needs to correlate a failure:

``execution_id``, ``session_id``, ``user`` (masked), ``event``, ``status``,
``duration_seconds``, ``freerdp_pid``, ``executor_pid``, ``win32_code``,
``win32_message``.

:class:`~security.redaction.RedactingFilter` is attached to every *handler*
(not to the logger) so records propagated from child loggers are redacted too.
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import sys
import threading
import time
from typing import Any, Mapping, Optional

from models.config import LoggingConfig
from security.redaction import RedactingFilter, redact_value

__all__ = [
    "ROOT_LOGGER_NAME",
    "JsonFormatter",
    "configure_logging",
    "get_logger",
    "log_event",
    "EventLogHandler",
]

ROOT_LOGGER_NAME = "robot_runner.rdp"

#: Record attributes that logging itself owns; anything else is "extra".
_RESERVED = frozenset(
    {
        "args", "asctime", "created", "exc_info", "exc_text", "filename",
        "funcName", "levelname", "levelno", "lineno", "message", "module",
        "msecs", "msg", "name", "pathname", "process", "processName",
        "relativeCreated", "stack_info", "thread", "threadName", "taskName",
    }
)

#: Fields promoted to the top level of the JSON document when present.
_PROMOTED = (
    "execution_id",
    "session_id",
    "user",
    "event",
    "status",
    "duration_seconds",
    "freerdp_pid",
    "executor_pid",
    "win32_code",
    "win32_message",
    "error_code",
)

_configured = False
_configure_lock = threading.Lock()


class JsonFormatter(logging.Formatter):
    """Render a record as a single-line JSON object."""

    def __init__(self, *, include_source: bool = False) -> None:
        super().__init__()
        self._include_source = include_source

    def format(self, record: logging.LogRecord) -> str:  # noqa: D102
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created))
            + f".{int(record.msecs):03d}",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        for field in _PROMOTED:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value

        extras = {
            key: value
            for key, value in record.__dict__.items()
            if key not in _RESERVED and key not in _PROMOTED and not key.startswith("_")
        }
        if extras:
            payload["detail"] = redact_value(extras)

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if self._include_source:
            payload["source"] = f"{record.pathname}:{record.lineno}"

        try:
            return json.dumps(payload, ensure_ascii=False, default=str)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return json.dumps(
                {"level": record.levelname, "message": record.getMessage()}
            )


class ConsoleFormatter(logging.Formatter):
    """Compact human-readable format used when running in console mode."""

    def format(self, record: logging.LogRecord) -> str:  # noqa: D102
        prefix_parts = []
        for field in ("execution_id", "session_id", "event"):
            value = getattr(record, field, None)
            if value is not None:
                prefix_parts.append(f"{field}={value}")
        prefix = f" [{' '.join(prefix_parts)}]" if prefix_parts else ""
        base = (
            f"{time.strftime('%H:%M:%S', time.localtime(record.created))} "
            f"{record.levelname:<7}{prefix} {record.getMessage()}"
        )
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return base


class EventLogHandler(logging.Handler):
    """Write WARNING+ records to the Windows Application event log.

    Silently degrades to a no-op when pywin32 or the event source is missing,
    so logging can never take the service down.
    """

    def __init__(self, source: str = "RobotRunnerRdp",
                 level: int = logging.WARNING) -> None:
        super().__init__(level=level)
        self._source = source
        self._available = False
        try:  # pragma: no cover - Windows only
            import win32evtlogutil  # type: ignore  # noqa: F401

            self._available = True
        except Exception:  # noqa: BLE001
            self._available = False

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - Windows
        if not self._available:
            return
        try:
            import win32evtlog  # type: ignore
            import win32evtlogutil  # type: ignore

            event_type = (
                win32evtlog.EVENTLOG_ERROR_TYPE
                if record.levelno >= logging.ERROR
                else win32evtlog.EVENTLOG_WARNING_TYPE
            )
            win32evtlogutil.ReportEvent(
                self._source,
                eventID=1,
                eventType=event_type,
                strings=[self.format(record)],
            )
        except Exception:  # noqa: BLE001 - logging must never raise
            pass


def configure_logging(
    config: Optional[LoggingConfig] = None,
    *,
    force: bool = False,
    service_name: str = "RobotRunnerRdp",
) -> logging.Logger:
    """Configure the ``robot_runner.rdp`` logger tree. Idempotent."""
    global _configured

    config = config or LoggingConfig()
    with _configure_lock:
        logger = logging.getLogger(ROOT_LOGGER_NAME)
        if _configured and not force:
            return logger

        logger.setLevel(getattr(logging, config.level, logging.INFO))
        logger.propagate = False
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001
                pass

        redactor = RedactingFilter()

        # File handler (rotating).
        try:
            os.makedirs(config.directory, exist_ok=True)
            file_handler = logging.handlers.RotatingFileHandler(
                os.path.join(config.directory, "rdp-sessions.log"),
                maxBytes=config.max_bytes,
                backupCount=config.backup_count,
                encoding="utf-8",
            )
            file_handler.setFormatter(
                JsonFormatter() if config.json_format else ConsoleFormatter()
            )
            file_handler.addFilter(redactor)
            logger.addHandler(file_handler)
        except OSError as exc:
            # A missing/unwritable log directory must not stop the service.
            sys.stderr.write(
                f"[robot-runner] could not open the log directory "
                f"{config.directory!r}: {exc}\n"
            )

        if config.console:
            console = logging.StreamHandler(stream=sys.stderr)
            console.setFormatter(ConsoleFormatter())
            console.addFilter(redactor)
            logger.addHandler(console)

        if config.event_log:
            event_handler = EventLogHandler(source=service_name)
            event_handler.setFormatter(ConsoleFormatter())
            event_handler.addFilter(redactor)
            logger.addHandler(event_handler)

        if not logger.handlers:  # pragma: no cover - defensive
            logger.addHandler(logging.NullHandler())

        _configured = True
        return logger


def get_logger(name: str) -> logging.Logger:
    """Return a child of the subsystem root logger."""
    if name.startswith(ROOT_LOGGER_NAME):
        return logging.getLogger(name)
    return logging.getLogger(f"{ROOT_LOGGER_NAME}.{name}")


def log_event(
    logger: logging.Logger,
    event: str,
    message: str = "",
    *,
    level: int = logging.INFO,
    execution_id: Optional[str] = None,
    session_id: Optional[int] = None,
    user: Optional[str] = None,
    status: Optional[str] = None,
    duration_seconds: Optional[float] = None,
    freerdp_pid: Optional[int] = None,
    executor_pid: Optional[int] = None,
    win32_code: Optional[int] = None,
    win32_message: Optional[str] = None,
    error_code: Optional[str] = None,
    detail: Optional[Mapping[str, Any]] = None,
    exc_info: Any = None,
) -> None:
    """Emit one structured event with the standard field set."""
    extra: dict[str, Any] = {"event": event}
    for key, value in (
        ("execution_id", execution_id),
        ("session_id", session_id),
        ("user", user),
        ("status", status),
        ("duration_seconds", duration_seconds),
        ("freerdp_pid", freerdp_pid),
        ("executor_pid", executor_pid),
        ("win32_code", win32_code),
        ("win32_message", win32_message),
        ("error_code", error_code),
    ):
        if value is not None:
            extra[key] = value
    if detail:
        extra["detail"] = dict(detail)
    logger.log(level, message or event, extra=extra, exc_info=exc_info)
