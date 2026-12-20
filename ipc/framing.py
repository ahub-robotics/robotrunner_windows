"""Length-delimited JSON framing for the Robot Runner named-pipe protocol.

A byte-mode named pipe gives no message boundaries: one ``ReadFile`` may return
half a message, or three messages at once.  Every frame is therefore::

    +--------------------+------------------------+
    | 4-byte BE length N | N bytes of UTF-8 JSON  |
    +--------------------+------------------------+

:class:`FrameDecoder` buffers whatever arrives and yields only complete frames.
"""
from __future__ import annotations

import json
import struct
from typing import Any, Iterator, Optional

from models.errors import IpcProtocolError

__all__ = [
    "HEADER_SIZE",
    "MAX_FRAME_BYTES",
    "encode_frame",
    "decode_frame",
    "FrameDecoder",
]

HEADER_SIZE = 4
_HEADER = struct.Struct(">I")

#: Hard cap so a corrupt / hostile length prefix cannot exhaust memory.
MAX_FRAME_BYTES = 8 * 1024 * 1024


def encode_frame(payload: Any) -> bytes:
    """Serialise *payload* to a length-prefixed JSON frame."""
    try:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise IpcProtocolError(
            "message payload is not JSON-serialisable",
            details={"error": str(exc)},
        ) from exc
    if len(body) > MAX_FRAME_BYTES:
        raise IpcProtocolError(
            "message exceeds the maximum frame size",
            details={"size": len(body), "max_size": MAX_FRAME_BYTES},
        )
    return _HEADER.pack(len(body)) + body


def decode_frame(body: bytes) -> Any:
    """Parse the JSON body of a single frame."""
    try:
        return json.loads(body.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise IpcProtocolError("frame body is not valid UTF-8",
                               details={"error": str(exc)}) from exc
    except json.JSONDecodeError as exc:
        raise IpcProtocolError("frame body is not valid JSON",
                               details={"error": str(exc)}) from exc


class FrameDecoder:
    """Incremental decoder tolerant of partial and coalesced reads.

    Example::

        decoder = FrameDecoder()
        for message in decoder.feed(chunk):
            handle(message)
    """

    __slots__ = ("_buffer", "_expected", "_max_frame_bytes")

    def __init__(self, *, max_frame_bytes: int = MAX_FRAME_BYTES) -> None:
        self._buffer = bytearray()
        self._expected: Optional[int] = None
        self._max_frame_bytes = int(max_frame_bytes)

    def feed(self, chunk: bytes) -> "Iterator[Any]":
        """Add received bytes and yield every complete message they contain."""
        if chunk:
            self._buffer.extend(chunk)
        while True:
            if self._expected is None:
                if len(self._buffer) < HEADER_SIZE:
                    return
                (length,) = _HEADER.unpack_from(self._buffer, 0)
                if length > self._max_frame_bytes:
                    # Unrecoverable: the stream is desynchronised or hostile.
                    self.reset()
                    raise IpcProtocolError(
                        "declared frame length exceeds the maximum",
                        details={"declared": int(length),
                                 "max_size": self._max_frame_bytes},
                    )
                del self._buffer[:HEADER_SIZE]
                self._expected = int(length)
            if len(self._buffer) < self._expected:
                return
            body = bytes(self._buffer[: self._expected])
            del self._buffer[: self._expected]
            self._expected = None
            yield decode_frame(body)

    @property
    def pending_bytes(self) -> int:
        """Bytes buffered but not yet forming a complete frame."""
        return len(self._buffer)

    @property
    def awaiting_body_bytes(self) -> Optional[int]:
        """Remaining bytes of the frame currently being assembled."""
        if self._expected is None:
            return None
        return max(0, self._expected - len(self._buffer))

    def reset(self) -> None:
        """Drop all buffered state (used after a protocol error)."""
        self._buffer.clear()
        self._expected = None
