r"""Control channel between the existing Robot Runner controller and the service.

The Flask/Celery side of Robot Runner runs as a normal user process; the RDP
session work must happen in a ``LocalSystem`` service.  They talk over a named
pipe (``\\.\pipe\RobotRunnerControl`` by default) using the same
length-delimited JSON framing as the executor channel.

The control pipe's DACL grants ``LocalSystem`` and, by default, the local
Administrators group -- the controller must run elevated to submit jobs.
Commands are plain JSON objects::

    {"command": "start_execution", "request_id": "...", "params": {...}}
    {"ok": true, "result": {...}}                       <- success
    {"ok": false, "error": {"code": "...", "message": ...}} <- failure
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from models.errors import IpcError, IpcTimeoutError, RobotRunnerError
from security.redaction import redact_value

from .logging_setup import get_logger, log_event

__all__ = ["ControlServer", "ControlClient", "COMMANDS"]

logger = get_logger("control")

#: Commands the service understands.
COMMANDS = (
    "ping",
    "start_execution",
    "get_execution_status",
    "list_executions",
    "cancel_execution",
    "list_sessions",
    "disconnect_session",
    "logoff_session",
    "diagnostics",
)

_ACCEPT_POLL_SECONDS = 1.0
_REQUEST_TIMEOUT_SECONDS = 30.0


def _ok(result: Any) -> "dict[str, Any]":
    return {"ok": True, "result": result}


def _error(exc: BaseException) -> "dict[str, Any]":
    if isinstance(exc, RobotRunnerError):
        payload = exc.to_dict()
    else:
        payload = {"code": type(exc).__name__, "message": str(exc)}
    return {"ok": False, "error": payload}


class ControlServer:
    """Accepts control connections and dispatches them to the manager."""

    def __init__(
        self,
        manager: Any,
        *,
        pipe_name: str = "RobotRunnerControl",
        allowed_sddl_sids: Sequence[str] = ("BA",),
        max_instances: int = 8,
    ) -> None:
        self._manager = manager
        self._pipe_alias = pipe_name
        self._allowed_sddl_sids = tuple(allowed_sddl_sids)
        self._max_instances = int(max_instances)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._first_instance = True
        self._handlers: "dict[str, Callable[[Mapping[str, Any]], Any]]" = {
            "ping": self._ping,
            "start_execution": self._start_execution,
            "get_execution_status": self._get_execution_status,
            "list_executions": self._list_executions,
            "cancel_execution": self._cancel_execution,
            "list_sessions": self._list_sessions,
            "disconnect_session": self._disconnect_session,
            "logoff_session": self._logoff_session,
            "diagnostics": self._diagnostics,
        }

    @property
    def pipe_path(self) -> str:
        from ipc.pipe_security import control_pipe_name

        return control_pipe_name(self._pipe_alias)

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        """Start the accept loop on a background thread."""
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._accept_loop, name="rdp-control-accept", daemon=True
        )
        self._thread.start()
        log_event(logger, "control.started", "control channel listening",
                  detail={"pipe": self.pipe_path})

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
        log_event(logger, "control.stopped", "control channel stopped")

    # -- accept loop -------------------------------------------------------
    def _accept_loop(self) -> None:
        from ipc.named_pipe import NamedPipeServer

        while not self._stop.is_set():
            server: Optional[Any] = None
            try:
                server = NamedPipeServer(
                    self.pipe_path,
                    allowed_sids=(),
                    extra_sddl_sids=self._allowed_sddl_sids,
                    max_instances=self._max_instances,
                    first_instance=self._first_instance,
                )
                server.create()
                self._first_instance = False
                endpoint = server.wait_for_client(
                    timeout=_ACCEPT_POLL_SECONDS * 5,
                    # The DACL already restricts who may connect; we do not pin
                    # a specific SID because any local administrator is allowed.
                    expected_sids=(),
                    on_poll=self._raise_if_stopping,
                )
            except IpcTimeoutError:
                if server is not None:
                    server.close()
                continue
            except _Stopping:
                if server is not None:
                    server.close()
                return
            except Exception as exc:  # noqa: BLE001
                if server is not None:
                    server.close()
                if self._stop.is_set():
                    return
                log_event(
                    logger, "control.accept_failed",
                    "could not accept a control connection",
                    level=logging.ERROR, detail={"error": str(exc)},
                )
                time.sleep(1.0)
                continue

            threading.Thread(
                target=self._serve_connection,
                args=(server, endpoint),
                name="rdp-control-conn",
                daemon=True,
            ).start()

    def _raise_if_stopping(self) -> None:
        if self._stop.is_set():
            raise _Stopping()

    def _serve_connection(self, server: Any, endpoint: Any) -> None:
        from ipc.framing import FrameDecoder, encode_frame

        decoder = FrameDecoder()
        try:
            deadline = time.monotonic() + _REQUEST_TIMEOUT_SECONDS
            while not self._stop.is_set() and time.monotonic() < deadline:
                chunk = endpoint.read_chunk(1.0)
                if chunk is None:
                    continue
                if chunk == b"":
                    return
                for raw in decoder.feed(chunk):
                    response = self._dispatch(raw)
                    endpoint.write_bytes(encode_frame(response), timeout=15.0)
                    deadline = time.monotonic() + _REQUEST_TIMEOUT_SECONDS
        except Exception as exc:  # noqa: BLE001 - one bad client must not matter
            logger.debug("control connection ended: %s", exc)
        finally:
            try:
                endpoint.close()
            finally:
                server.close()

    # -- dispatch ----------------------------------------------------------
    def _dispatch(self, raw: Any) -> "dict[str, Any]":
        if not isinstance(raw, Mapping):
            return _error(IpcError("the control request must be a JSON object"))
        command = str(raw.get("command", ""))
        request_id = raw.get("request_id")
        handler = self._handlers.get(command)

        log_event(
            logger, "control.request", f"control command '{command}'",
            detail={"command": command, "request_id": request_id,
                    "params": redact_value(raw.get("params") or {})},
        )

        if handler is None:
            return {
                **_error(IpcError("unknown control command",
                                  details={"command": command,
                                           "known": list(COMMANDS)})),
                "request_id": request_id,
            }
        try:
            params = raw.get("params") or {}
            if not isinstance(params, Mapping):
                raise IpcError("'params' must be a JSON object")
            response = _ok(handler(params))
        except Exception as exc:  # noqa: BLE001 - report, never crash the server
            log_event(
                logger, "control.failed", f"control command '{command}' failed",
                level=logging.WARNING, detail={"error": str(exc)},
            )
            response = _error(exc)
        response["request_id"] = request_id
        return response

    # -- handlers ----------------------------------------------------------
    def _ping(self, _params: Mapping[str, Any]) -> "dict[str, Any]":
        return {"pong": True, "time": time.time()}

    def _start_execution(self, params: Mapping[str, Any]) -> "dict[str, Any]":
        execution = self._manager.start_execution(
            windows_user=params["windows_user"],
            command=params["command"],
            arguments=params.get("arguments") or {},
            execution_id=params.get("execution_id"),
            working_directory=params.get("working_directory"),
            environment=params.get("environment") or None,
            timeout_seconds=params.get("timeout_seconds"),
            existing_session_policy=params.get("existing_session_policy"),
            completion_policy=params.get("completion_policy"),
            ui_job=bool(params.get("ui_job", True)),
            labels=params.get("labels") or None,
        )
        return {"execution_id": execution.execution_id,
                "status": execution.status.value}

    def _get_execution_status(self, params: Mapping[str, Any]) -> Any:
        return self._manager.get_execution_status(str(params["execution_id"]))

    def _list_executions(self, _params: Mapping[str, Any]) -> Any:
        return self._manager.list_executions()

    def _cancel_execution(self, params: Mapping[str, Any]) -> "dict[str, Any]":
        execution_id = str(params["execution_id"])
        execution = self._manager.get_execution(execution_id)
        if execution is None:
            raise RobotRunnerError("no such running execution",
                                   details={"execution_id": execution_id})
        stopped = execution.cancel(
            reason=str(params.get("reason", "cancelled via control channel")),
            timeout=params.get("timeout"),
        )
        return {"execution_id": execution_id, "stopped": bool(stopped)}

    def _list_sessions(self, _params: Mapping[str, Any]) -> Any:
        return self._manager.list_sessions()

    def _disconnect_session(self, params: Mapping[str, Any]) -> "dict[str, Any]":
        session_id = int(params["session_id"])
        return {"session_id": session_id,
                "disconnected": bool(self._manager.disconnect(session_id))}

    def _logoff_session(self, params: Mapping[str, Any]) -> "dict[str, Any]":
        session_id = int(params["session_id"])
        return {"session_id": session_id,
                "logged_off": bool(self._manager.logoff(session_id))}

    def _diagnostics(self, _params: Mapping[str, Any]) -> "dict[str, Any]":
        return {
            "config": self._manager.config.to_public_dict(),
            "executions": self._manager.list_executions(),
            "sessions": self._manager.list_sessions(),
        }


class _Stopping(Exception):
    """Internal signal used to break out of the accept loop."""


class ControlClient:
    """Client used by the existing controller to talk to the service."""

    def __init__(self, pipe_name: str = "RobotRunnerControl", *,
                 timeout: float = 30.0) -> None:
        self._alias = pipe_name
        self._timeout = float(timeout)

    @property
    def pipe_path(self) -> str:
        from ipc.pipe_security import control_pipe_name

        return control_pipe_name(self._alias)

    def call(self, command_name: str, **params: Any) -> Any:
        """Send one command and return its result.

        The parameter is deliberately *not* called ``command``: callers such as
        :meth:`start_execution` pass a ``command=[...]`` argv through
        ``**params``, which would collide and raise ``TypeError``.

        Raises :class:`~models.errors.RobotRunnerError` carrying the service's
        error payload when the command fails.
        """
        from ipc.framing import FrameDecoder, encode_frame
        from ipc.named_pipe import NamedPipeClient

        request_id = f"{command_name}-{int(time.time() * 1000)}"
        payload = {"command": command_name, "request_id": request_id,
                   "params": params}

        client = NamedPipeClient(self.pipe_path, verify_server_is_system=True)
        try:
            endpoint = client.connect(timeout=self._timeout)
            endpoint.write_bytes(encode_frame(payload), timeout=self._timeout)

            decoder = FrameDecoder()
            deadline = time.monotonic() + self._timeout
            while time.monotonic() < deadline:
                chunk = endpoint.read_chunk(1.0)
                if chunk is None:
                    continue
                if chunk == b"":
                    raise IpcError("the service closed the control connection")
                for response in decoder.feed(chunk):
                    if not isinstance(response, Mapping):
                        raise IpcError("malformed control response")
                    if response.get("ok"):
                        return response.get("result")
                    error = response.get("error") or {}
                    raise RobotRunnerError(
                        str(error.get("message", "the control command failed")),
                        details={"code": error.get("code"),
                                 "command": command_name,
                                 "service_details": error.get("details")},
                    )
            raise IpcTimeoutError(
                "timed out waiting for the service response",
                details={"command": command_name,
                         "timeout_seconds": self._timeout},
            )
        finally:
            client.close()

    # -- convenience wrappers ---------------------------------------------
    def ping(self) -> Any:
        return self.call("ping")

    def start_execution(self, windows_user: str, command: Sequence[str],
                        **kwargs: Any) -> Any:
        return self.call("start_execution", windows_user=windows_user,
                         command=list(command), **kwargs)

    def get_execution_status(self, execution_id: str) -> Any:
        return self.call("get_execution_status", execution_id=execution_id)

    def cancel_execution(self, execution_id: str, **kwargs: Any) -> Any:
        return self.call("cancel_execution", execution_id=execution_id, **kwargs)

    def list_sessions(self) -> Any:
        return self.call("list_sessions")

    def disconnect_session(self, session_id: int) -> Any:
        return self.call("disconnect_session", session_id=int(session_id))

    def logoff_session(self, session_id: int) -> Any:
        return self.call("logoff_session", session_id=int(session_id))
