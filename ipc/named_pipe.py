"""Overlapped named-pipe transport for service <-> executor communication.

Why overlapped I/O
------------------
The service must supervise several executions at once and must never block
forever on a dead peer.  Blocking pipe handles offer no read timeout, so every
operation here uses ``FILE_FLAG_OVERLAPPED`` plus a manual-reset event and a
bounded ``WaitForSingleObject``.  A read that times out keeps its ``OVERLAPPED``
alive and re-waits on the next call, so no I/O is ever cancelled mid-flight and
no bytes are lost.

Security
--------
* the server creates the pipe with an explicit DACL (see
  :mod:`ipc.pipe_security`) -- SYSTEM plus the one robot account;
* ``PIPE_REJECT_REMOTE_CLIENTS`` blocks access over SMB;
* ``FILE_FLAG_FIRST_PIPE_INSTANCE`` makes creation fail if somebody squatted
  the name first;
* the server impersonates the connected client and compares its SID with the
  expected robot account;
* the client verifies the pipe object is owned by SYSTEM before sending
  anything.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Iterator, Optional, Sequence

from models.errors import IpcError, IpcPeerValidationError, IpcTimeoutError
from windows import _win32 as w32
from windows import win32_defs as defs

from .framing import FrameDecoder, encode_frame
from .messages import Message, parse_message
from .pipe_security import build_pipe_security_attributes, verify_pipe_server_is_system

__all__ = ["PipeEndpoint", "NamedPipeServer", "NamedPipeClient"]

logger = logging.getLogger("robot_runner.rdp.ipc")

_READ_BUFFER_SIZE = 64 * 1024
_PIPE_BUFFER_SIZE = 64 * 1024

#: Sentinel returned by :meth:`PipeEndpoint.read_chunk` when the peer closed.
EOF = b""

if w32.WINDOWS_AVAILABLE:  # pragma: no cover - Windows only
    import win32event  # type: ignore
    import win32file  # type: ignore
    import win32pipe  # type: ignore
    import winerror  # type: ignore
else:  # pragma: no cover - non-Windows import guard
    win32event = win32file = win32pipe = winerror = None  # type: ignore


def _require() -> None:
    w32.require_windows("named pipe IPC")


def _error_code(exc: BaseException) -> Optional[int]:
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int):
        return args[0]
    return getattr(exc, "winerror", None)


_EOF_CODES = frozenset(
    {
        defs.ERROR_BROKEN_PIPE,
        defs.ERROR_PIPE_NOT_CONNECTED,
        defs.ERROR_NO_DATA,
        defs.ERROR_INVALID_HANDLE,
        defs.ERROR_OPERATION_ABORTED,
    }
)


class PipeEndpoint:
    """One end of a connected pipe: framed send/receive with timeouts."""

    def __init__(self, handle: Any, *, name: str, role: str) -> None:
        self._handle = handle
        self._name = name
        self._role = role
        self._decoder = FrameDecoder()
        self._pending_read: Optional[tuple[Any, Any]] = None
        self._closed = False

    # -- properties --------------------------------------------------------
    @property
    def name(self) -> str:
        return self._name

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def handle(self) -> Any:
        return self._handle

    def __enter__(self) -> "PipeEndpoint":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- raw I/O -----------------------------------------------------------
    def read_chunk(self, timeout: float) -> Optional[bytes]:
        """Read bytes with a timeout.

        Returns the bytes read, ``b""`` (:data:`EOF`) when the peer closed, or
        ``None`` when the timeout expired without data.
        """
        _require()
        if self._closed:
            return EOF

        if self._pending_read is None:
            overlapped = win32file.OVERLAPPED()  # pragma: no cover - Windows only
            overlapped.hEvent = win32event.CreateEvent(None, True, False, None)
            buffer = win32file.AllocateReadBuffer(_READ_BUFFER_SIZE)
            try:
                code, _ = win32file.ReadFile(self._handle, buffer, overlapped)
            except Exception as exc:  # noqa: BLE001
                win32file.CloseHandle(overlapped.hEvent)
                if _error_code(exc) in _EOF_CODES:
                    self._closed = True
                    return EOF
                raise IpcError(
                    "pipe read failed",
                    win32_code=_error_code(exc),
                    win32_message=w32.format_message(_error_code(exc)),
                    details={"pipe": self._name, "role": self._role},
                    cause=exc,
                ) from exc
            if code not in (0, defs.ERROR_IO_PENDING):
                win32file.CloseHandle(overlapped.hEvent)
                if code in _EOF_CODES:
                    self._closed = True
                    return EOF
                raise IpcError(
                    "unexpected result from ReadFile",
                    win32_code=code,
                    win32_message=w32.format_message(code),
                    details={"pipe": self._name},
                )
            self._pending_read = (overlapped, buffer)

        overlapped, buffer = self._pending_read
        wait_ms = max(0, int(float(timeout) * 1000))
        result = win32event.WaitForSingleObject(overlapped.hEvent, wait_ms)
        if result == defs.WAIT_TIMEOUT:
            return None  # keep the I/O pending; retry on the next call
        try:
            transferred = win32file.GetOverlappedResult(self._handle, overlapped, False)
        except Exception as exc:  # noqa: BLE001
            self._release_pending()
            if _error_code(exc) in _EOF_CODES:
                self._closed = True
                return EOF
            raise IpcError(
                "pipe read completion failed",
                win32_code=_error_code(exc),
                win32_message=w32.format_message(_error_code(exc)),
                details={"pipe": self._name, "role": self._role},
                cause=exc,
            ) from exc
        data = bytes(buffer[:transferred])
        self._release_pending()
        if not data:
            self._closed = True
            return EOF
        return data

    def _release_pending(self) -> None:
        if self._pending_read is None:
            return
        overlapped, _buffer = self._pending_read
        self._pending_read = None
        try:  # pragma: no cover - Windows only
            win32file.CloseHandle(overlapped.hEvent)
        except Exception:
            pass

    def write_bytes(self, data: bytes, *, timeout: float = 30.0) -> None:
        """Write raw bytes with a bounded wait."""
        _require()
        if self._closed:
            raise IpcError("cannot write to a closed pipe",
                           details={"pipe": self._name, "role": self._role})
        overlapped = win32file.OVERLAPPED()  # pragma: no cover - Windows only
        overlapped.hEvent = win32event.CreateEvent(None, True, False, None)
        try:
            try:
                code, _ = win32file.WriteFile(self._handle, data, overlapped)
            except Exception as exc:  # noqa: BLE001
                if _error_code(exc) in _EOF_CODES:
                    self._closed = True
                raise IpcError(
                    "pipe write failed",
                    win32_code=_error_code(exc),
                    win32_message=w32.format_message(_error_code(exc)),
                    details={"pipe": self._name, "role": self._role},
                    cause=exc,
                ) from exc
            if code not in (0, defs.ERROR_IO_PENDING):
                raise IpcError(
                    "unexpected result from WriteFile",
                    win32_code=code,
                    win32_message=w32.format_message(code),
                    details={"pipe": self._name},
                )
            result = win32event.WaitForSingleObject(
                overlapped.hEvent, max(0, int(float(timeout) * 1000))
            )
            if result == defs.WAIT_TIMEOUT:
                win32file.CancelIo(self._handle)
                raise IpcTimeoutError(
                    "timed out writing to the pipe",
                    details={"pipe": self._name, "timeout_seconds": timeout},
                )
            win32file.GetOverlappedResult(self._handle, overlapped, False)
        finally:
            try:  # pragma: no cover - Windows only
                win32file.CloseHandle(overlapped.hEvent)
            except Exception:
                pass

    # -- framed messages ---------------------------------------------------
    def send(self, message: Message, *, timeout: float = 30.0) -> None:
        """Send a :class:`~ipc.messages.Message` as one framed write."""
        self.write_bytes(encode_frame(message.to_wire()), timeout=timeout)
        logger.debug(
            "ipc message sent",
            extra={"event": "ipc.send", "detail": message.to_public_dict()},
        )

    def receive(
        self,
        *,
        timeout: float,
        expected_execution_id: Optional[str] = None,
        allowed_types: Optional[Any] = None,
    ) -> Optional[Message]:
        """Return the next message, ``None`` on timeout.

        Raises :class:`IpcError` when the peer closed the pipe.
        """
        deadline = time.monotonic() + float(timeout)
        while True:
            # Drain anything already buffered before touching the pipe.
            for raw in self._decoder.feed(b""):
                return parse_message(
                    raw,
                    expected_execution_id=expected_execution_id,
                    allowed_types=allowed_types,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            chunk = self.read_chunk(min(remaining, 1.0))
            if chunk is None:
                continue
            if chunk == EOF:
                raise IpcError(
                    "the pipe peer closed the connection",
                    details={"pipe": self._name, "role": self._role},
                )
            for raw in self._decoder.feed(chunk):
                return parse_message(
                    raw,
                    expected_execution_id=expected_execution_id,
                    allowed_types=allowed_types,
                )

    def iter_messages(
        self,
        *,
        timeout: float,
        expected_execution_id: Optional[str] = None,
        allowed_types: Optional[Any] = None,
    ) -> "Iterator[Optional[Message]]":
        """Yield messages until the peer closes; yields ``None`` on each idle tick."""
        while not self._closed:
            try:
                yield self.receive(
                    timeout=timeout,
                    expected_execution_id=expected_execution_id,
                    allowed_types=allowed_types,
                )
            except IpcError:
                return

    # -- cleanup -----------------------------------------------------------
    def close(self) -> None:
        """Close the endpoint. Idempotent and never raises."""
        if self._closed and self._handle is None:
            return
        self._closed = True
        if w32.WINDOWS_AVAILABLE and self._handle is not None:  # pragma: no cover
            try:
                win32file.CancelIo(self._handle)
            except Exception:
                pass
        self._release_pending()
        handle, self._handle = self._handle, None
        if handle is not None:
            w32.close_handle(handle)
        self._decoder.reset()


class NamedPipeServer:
    """Service-side pipe: creates the instance and waits for the robot user."""

    def __init__(
        self,
        pipe_name: str,
        *,
        allowed_sids: Sequence[str] = (),
        extra_sddl_sids: Sequence[str] = (),
        max_instances: int = 1,
        first_instance: bool = True,
    ) -> None:
        self._name = pipe_name
        self._allowed_sids = [s for s in allowed_sids if s]
        self._extra_sddl_sids = tuple(extra_sddl_sids)
        self._max_instances = int(max_instances)
        # FILE_FLAG_FIRST_PIPE_INSTANCE must be set on the *first* instance only;
        # the multi-instance control pipe clears it for subsequent instances.
        self._first_instance = bool(first_instance)
        self._handle: Any = None
        self._endpoint: Optional[PipeEndpoint] = None

    @property
    def name(self) -> str:
        return self._name

    @property
    def endpoint(self) -> Optional[PipeEndpoint]:
        return self._endpoint

    def __enter__(self) -> "NamedPipeServer":
        self.create()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def create(self) -> None:
        """Create the pipe instance with its restrictive DACL."""
        _require()
        if self._handle is not None:
            return
        security = build_pipe_security_attributes(
            self._allowed_sids, extra_sddl_sids=self._extra_sddl_sids
        )
        open_mode = defs.PIPE_ACCESS_DUPLEX | defs.FILE_FLAG_OVERLAPPED
        if self._first_instance:
            open_mode |= defs.FILE_FLAG_FIRST_PIPE_INSTANCE
        pipe_mode = (
            defs.PIPE_TYPE_BYTE
            | defs.PIPE_READMODE_BYTE
            | defs.PIPE_WAIT
            | defs.PIPE_REJECT_REMOTE_CLIENTS
        )
        try:  # pragma: no cover - Windows only
            self._handle = win32pipe.CreateNamedPipe(
                self._name,
                open_mode,
                pipe_mode,
                self._max_instances,
                _PIPE_BUFFER_SIZE,
                _PIPE_BUFFER_SIZE,
                0,
                security,
            )
        except Exception as exc:  # noqa: BLE001
            code = _error_code(exc)
            raise IpcError(
                "could not create the named pipe",
                win32_code=code,
                win32_message=w32.format_message(code),
                details={
                    "pipe": self._name,
                    "hint": (
                        "ERROR_ACCESS_DENIED here usually means another process "
                        "already owns this pipe name"
                        if code == defs.ERROR_ACCESS_DENIED else ""
                    ),
                },
                cause=exc,
            ) from exc
        logger.debug("named pipe created", extra={"event": "ipc.create",
                                                  "detail": {"pipe": self._name}})

    def wait_for_client(
        self,
        *,
        timeout: float,
        expected_sids: Optional[Sequence[str]] = None,
        on_poll: Optional[Any] = None,
    ) -> PipeEndpoint:
        """Wait for a client, validate its identity and return the endpoint."""
        _require()
        if self._handle is None:
            self.create()

        overlapped = win32file.OVERLAPPED()  # pragma: no cover - Windows only
        overlapped.hEvent = win32event.CreateEvent(None, True, False, None)
        connected = False
        try:
            code = win32pipe.ConnectNamedPipe(self._handle, overlapped)
            if code == winerror.ERROR_PIPE_CONNECTED:
                connected = True
            elif code not in (0, defs.ERROR_IO_PENDING):
                raise IpcError(
                    "ConnectNamedPipe failed",
                    win32_code=code,
                    win32_message=w32.format_message(code),
                    details={"pipe": self._name},
                )

            if not connected:
                deadline = time.monotonic() + float(timeout)
                while True:
                    if on_poll is not None:
                        on_poll()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        win32file.CancelIo(self._handle)
                        raise IpcTimeoutError(
                            "the executor did not connect to the pipe in time",
                            details={"pipe": self._name, "timeout_seconds": timeout},
                        )
                    result = win32event.WaitForSingleObject(
                        overlapped.hEvent, min(1000, max(1, int(remaining * 1000)))
                    )
                    if result == defs.WAIT_OBJECT_0:
                        win32file.GetOverlappedResult(self._handle, overlapped, False)
                        break
                    if result != defs.WAIT_TIMEOUT:
                        raise IpcError(
                            "unexpected wait result while accepting a pipe client",
                            details={"pipe": self._name, "wait_result": result},
                        )
        finally:
            try:  # pragma: no cover - Windows only
                win32file.CloseHandle(overlapped.hEvent)
            except Exception:
                pass

        self._validate_client(expected_sids or self._allowed_sids)
        self._endpoint = PipeEndpoint(self._handle, name=self._name, role="service")
        # Ownership of the handle moves to the endpoint.
        self._handle = None
        return self._endpoint

    def _validate_client(self, expected_sids: Sequence[str]) -> None:
        """Impersonate the client and verify its SID is one we expect."""
        if not expected_sids:
            return
        expected = {str(sid).upper() for sid in expected_sids if sid}
        try:  # pragma: no cover - Windows only
            with w32.impersonate_named_pipe_client(self._handle):
                actual = w32.get_thread_token_user_sid()
        except Exception as exc:  # noqa: BLE001
            raise IpcPeerValidationError(
                "could not determine the identity of the pipe client",
                details={"pipe": self._name},
                cause=exc,
            ) from exc

        if actual.upper() not in expected:
            try:
                client_pid = w32.get_named_pipe_client_pid(self._handle)
            except Exception:  # noqa: BLE001
                client_pid = -1
            raise IpcPeerValidationError(
                "an unexpected principal connected to the executor pipe",
                details={
                    "pipe": self._name,
                    "client_sid": actual,
                    "client_pid": client_pid,
                    "expected_sids": sorted(expected),
                },
            )
        logger.debug(
            "pipe client validated",
            extra={"event": "ipc.client_validated",
                   "detail": {"pipe": self._name, "sid": actual}},
        )

    def close(self) -> None:
        """Close the listening handle and any accepted endpoint."""
        if self._endpoint is not None:
            self._endpoint.close()
            self._endpoint = None
        handle, self._handle = self._handle, None
        if handle is not None:
            if w32.WINDOWS_AVAILABLE:  # pragma: no cover - Windows only
                try:
                    win32pipe.DisconnectNamedPipe(handle)
                except Exception:
                    pass
            w32.close_handle(handle)


class NamedPipeClient:
    """Executor-side pipe client with bounded connect and reconnect support."""

    def __init__(self, pipe_name: str, *, verify_server_is_system: bool = True) -> None:
        self._name = pipe_name
        self._verify_server = verify_server_is_system
        self._endpoint: Optional[PipeEndpoint] = None

    @property
    def name(self) -> str:
        return self._name

    @property
    def endpoint(self) -> Optional[PipeEndpoint]:
        return self._endpoint

    def __enter__(self) -> "NamedPipeClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def connect(self, *, timeout: float = 30.0,
                retry_interval: float = 0.25) -> PipeEndpoint:
        """Connect to the service pipe, retrying while it is busy or absent."""
        _require()
        deadline = time.monotonic() + float(timeout)
        last_code: Optional[int] = None

        while True:
            try:  # pragma: no cover - Windows only
                handle = win32file.CreateFile(
                    self._name,
                    # Exactly the rights the DACL grants -- see PIPE_CLIENT_ACCESS.
                    defs.PIPE_CLIENT_ACCESS,
                    0,
                    None,
                    defs.OPEN_EXISTING,
                    defs.FILE_FLAG_OVERLAPPED | defs.SECURITY_SQOS_PRESENT
                    | defs.SECURITY_IDENTIFICATION,
                    None,
                )
            except Exception as exc:  # noqa: BLE001
                last_code = _error_code(exc)
                if last_code not in (
                    defs.ERROR_FILE_NOT_FOUND,
                    defs.ERROR_PIPE_BUSY,
                    defs.ERROR_ACCESS_DENIED,
                ):
                    raise IpcError(
                        "could not open the service pipe",
                        win32_code=last_code,
                        win32_message=w32.format_message(last_code),
                        details={"pipe": self._name},
                        cause=exc,
                    ) from exc
                if time.monotonic() >= deadline:
                    raise IpcTimeoutError(
                        "timed out connecting to the service pipe",
                        win32_code=last_code,
                        win32_message=w32.format_message(last_code),
                        details={"pipe": self._name, "timeout_seconds": timeout},
                    ) from exc
                time.sleep(retry_interval)
                continue

            if self._verify_server and not verify_pipe_server_is_system(handle):
                w32.close_handle(handle)
                raise IpcPeerValidationError(
                    "the named pipe is not owned by LocalSystem; refusing to "
                    "send the job payload",
                    details={"pipe": self._name},
                )

            self._endpoint = PipeEndpoint(handle, name=self._name, role="executor")
            return self._endpoint

    def close(self) -> None:
        if self._endpoint is not None:
            self._endpoint.close()
            self._endpoint = None
