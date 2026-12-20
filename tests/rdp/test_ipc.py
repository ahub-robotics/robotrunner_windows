"""Named-pipe framing, protocol validation and ACL construction.

These tests are pure: they never touch a real pipe, so they run on any OS.
The live pipe round-trip lives in ``tests/integration/test_windows_rdp.py``.
"""
from __future__ import annotations

import json

import pytest

from ipc.framing import (
    HEADER_SIZE,
    MAX_FRAME_BYTES,
    FrameDecoder,
    decode_frame,
    encode_frame,
)
from ipc.messages import (
    EXECUTOR_MESSAGES,
    PROTOCOL_VERSION,
    SERVICE_MESSAGES,
    MessageType,
    build_message,
    cancel_message,
    completed_message,
    heartbeat_message,
    log_message,
    parse_message,
    start_message,
    started_message,
)
from ipc.pipe_security import build_pipe_sddl, executor_pipe_name, sanitize_pipe_component
from models.errors import IpcError, IpcProtocolError

pytestmark = pytest.mark.unit

ROBOT_SID = "S-1-5-21-1111111111-2222222222-3333333333-1001"


# ---------------------------------------------------------------------------
# Framing
# ---------------------------------------------------------------------------
def test_frame_round_trip():
    payload = {"type": "log", "payload": {"line": "hello"}}
    frame = encode_frame(payload)

    assert len(frame) == HEADER_SIZE + len(json.dumps(payload,
                                                      ensure_ascii=False).encode())
    assert decode_frame(frame[HEADER_SIZE:]) == payload


def test_decoder_yields_a_single_complete_message():
    decoder = FrameDecoder()
    messages = list(decoder.feed(encode_frame({"a": 1})))
    assert messages == [{"a": 1}]


def test_decoder_handles_a_message_split_across_reads():
    """The core requirement: never assume one read == one message."""
    frame = encode_frame({"type": "heartbeat", "sequence": 7})
    decoder = FrameDecoder()

    # Feed the frame one byte at a time.
    produced = []
    for index in range(len(frame)):
        produced.extend(decoder.feed(frame[index:index + 1]))

    assert produced == [{"type": "heartbeat", "sequence": 7}]
    assert decoder.pending_bytes == 0


def test_decoder_handles_a_split_inside_the_header():
    frame = encode_frame({"x": "y"})
    decoder = FrameDecoder()

    assert list(decoder.feed(frame[:2])) == []       # half a length prefix
    assert decoder.awaiting_body_bytes is None
    assert list(decoder.feed(frame[2:])) == [{"x": "y"}]


def test_decoder_handles_several_messages_in_one_read():
    blob = encode_frame({"n": 1}) + encode_frame({"n": 2}) + encode_frame({"n": 3})
    decoder = FrameDecoder()

    assert list(decoder.feed(blob)) == [{"n": 1}, {"n": 2}, {"n": 3}]


def test_decoder_handles_a_partial_trailing_message():
    complete = encode_frame({"n": 1})
    partial = encode_frame({"n": 2})[:5]
    decoder = FrameDecoder()

    assert list(decoder.feed(complete + partial)) == [{"n": 1}]
    assert decoder.pending_bytes > 0
    assert decoder.awaiting_body_bytes is not None


def test_decoder_reports_remaining_body_bytes():
    frame = encode_frame({"value": "x" * 100})
    decoder = FrameDecoder()
    list(decoder.feed(frame[:HEADER_SIZE + 10]))

    assert decoder.awaiting_body_bytes == len(frame) - HEADER_SIZE - 10


def test_decoder_rejects_an_oversized_length_prefix():
    decoder = FrameDecoder(max_frame_bytes=64)
    hostile = (10_000_000).to_bytes(4, "big")

    with pytest.raises(IpcProtocolError, match="maximum"):
        list(decoder.feed(hostile))
    assert decoder.pending_bytes == 0  # decoder reset itself


def test_encode_rejects_oversized_payloads():
    with pytest.raises(IpcProtocolError):
        encode_frame({"blob": "x" * (MAX_FRAME_BYTES + 1)})


def test_decoder_rejects_invalid_json():
    body = b"{not json"
    frame = len(body).to_bytes(4, "big") + body

    with pytest.raises(IpcProtocolError, match="JSON"):
        list(FrameDecoder().feed(frame))


def test_encode_rejects_unserialisable_payload():
    class Weird:
        pass

    # `default=str` handles most things; a key that is not a string does not.
    with pytest.raises(IpcProtocolError):
        encode_frame({("tuple", "key"): Weird()})


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------
def test_build_and_parse_round_trip():
    message = build_message(MessageType.LOG, "exec-1", {"line": "hi"})
    parsed = parse_message(message.to_wire())

    assert parsed.type is MessageType.LOG
    assert parsed.execution_id == "exec-1"
    assert parsed.payload == {"line": "hi"}
    assert parsed.version == PROTOCOL_VERSION


def test_message_ids_increase():
    first = build_message(MessageType.HEARTBEAT, "exec-1")
    second = build_message(MessageType.HEARTBEAT, "exec-1")
    assert second.message_id > first.message_id


@pytest.mark.parametrize(
    "factory",
    [
        lambda: start_message("e", command=["a"], arguments={},
                              working_directory=None, timeout_seconds=None,
                              heartbeat_seconds=5, max_output_chars=10),
        lambda: started_message("e", session_id=2, username="u", pid=1),
        lambda: heartbeat_message("e", sequence=1),
        lambda: log_message("e", "line"),
        lambda: cancel_message("e", reason="stop"),
        lambda: completed_message("e", exit_code=0, duration_seconds=1.0),
    ],
)
def test_all_message_builders_produce_parsable_messages(factory):
    parsed = parse_message(factory().to_wire())
    assert parsed.execution_id == "e"


def test_parse_rejects_a_non_object():
    with pytest.raises(IpcProtocolError, match="JSON object"):
        parse_message(["not", "an", "object"])


def test_parse_rejects_an_unknown_type():
    with pytest.raises(IpcProtocolError, match="unknown message type"):
        parse_message({"type": "explode", "execution_id": "e"})


def test_parse_rejects_a_missing_execution_id():
    with pytest.raises(IpcProtocolError, match="execution_id"):
        parse_message({"type": "log", "payload": {}})


def test_parse_rejects_a_mismatched_execution_id():
    wire = log_message("exec-1", "hi").to_wire()
    with pytest.raises(IpcProtocolError, match="different execution"):
        parse_message(wire, expected_execution_id="exec-2")


def test_parse_rejects_an_unsupported_version():
    wire = log_message("exec-1", "hi").to_wire()
    wire["v"] = 99
    with pytest.raises(IpcProtocolError, match="version"):
        parse_message(wire)


def test_parse_enforces_the_peer_direction():
    """A compromised executor must not be able to inject a 'cancel'."""
    wire = cancel_message("exec-1").to_wire()

    with pytest.raises(IpcProtocolError, match="not allowed"):
        parse_message(wire, allowed_types=EXECUTOR_MESSAGES)

    # The same message is fine when it comes from the service.
    assert parse_message(wire, allowed_types=SERVICE_MESSAGES).type is MessageType.CANCEL


def test_parse_rejects_a_non_object_payload():
    with pytest.raises(IpcProtocolError, match="payload"):
        parse_message({"type": "log", "execution_id": "e", "payload": "oops"})


def test_message_public_dict_is_redacted():
    message = build_message(MessageType.LOG, "e", {"password": "s3cret"})
    assert message.to_public_dict()["payload"]["password"] == "***REDACTED***"


# ---------------------------------------------------------------------------
# Pipe naming and ACL
# ---------------------------------------------------------------------------
def test_pipe_name_is_sanitised():
    name = executor_pipe_name("abc/../..\\evil id")
    assert "\\\\.\\pipe\\" in name
    assert ".." not in name.split("pipe\\", 1)[1]


def test_sanitize_rejects_an_empty_component():
    with pytest.raises(IpcError):
        sanitize_pipe_component("///")


def test_sddl_grants_only_system_and_the_robot():
    sddl = build_pipe_sddl([ROBOT_SID])

    assert sddl.startswith("O:SYG:SY")
    assert "D:P" in sddl                    # protected DACL, no inheritance
    assert "(A;;FA;;;SY)" in sddl           # SYSTEM full control
    assert f"(A;;0x00120183;;;{ROBOT_SID})" in sddl
    assert "(D;;FA;;;AN)" in sddl           # anonymous explicitly denied
    assert ";;;WD)" not in sddl             # Everyone gets nothing
    assert ";;;BA)" not in sddl             # admins are not implicitly allowed


def test_sddl_never_grants_create_pipe_instance():
    """FILE_APPEND_DATA on a pipe means 'create a new instance' -- an escalation."""
    sddl = build_pipe_sddl([ROBOT_SID])
    granted = int(sddl.split(f";;;{ROBOT_SID}")[0].split("(A;;")[-1], 16)
    assert granted & 0x0004 == 0            # FILE_CREATE_PIPE_INSTANCE
    assert granted & 0x00040000 == 0        # WRITE_DAC
    assert granted & 0x00080000 == 0        # WRITE_OWNER


def test_sddl_supports_extra_aliases_for_the_control_pipe():
    sddl = build_pipe_sddl([], extra_sddl_sids=("BA",))
    assert ";;;BA)" in sddl


def test_sddl_rejects_a_malformed_sid():
    with pytest.raises(IpcError, match="invalid SID"):
        build_pipe_sddl(["not a sid; DROP"])
