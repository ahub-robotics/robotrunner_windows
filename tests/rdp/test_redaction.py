"""Secret redaction: the control that keeps passwords out of logs."""
from __future__ import annotations

import logging
import pickle

import pytest

from models.credentials import RobotCredential, WindowsUser
from models.errors import RdpAuthenticationError, WindowsApiError
from security.redaction import (
    REDACTED,
    RedactingFilter,
    Secret,
    SecretAlreadyClearedError,
    is_secret_key,
    redact_command,
    redact_mapping,
    redact_text,
    redact_value,
)

pytestmark = pytest.mark.unit

SAMPLE = "hunter2-not-a-real-password"  # nosec - test fixture, not a real secret


# ---------------------------------------------------------------------------
# Secret
# ---------------------------------------------------------------------------
def test_secret_never_renders_its_value():
    secret = Secret(SAMPLE)

    assert SAMPLE not in repr(secret)
    assert SAMPLE not in str(secret)
    assert SAMPLE not in f"{secret}"
    assert SAMPLE not in "{}".format(secret)  # noqa: UP032 - explicit format path
    assert SAMPLE not in f"{secret!r}"


def test_secret_reveals_only_on_demand():
    secret = Secret(SAMPLE)
    assert secret.reveal_str() == SAMPLE
    assert secret.reveal_bytes() == SAMPLE.encode()


def test_secret_clear_zeroes_and_blocks_reuse():
    secret = Secret(SAMPLE)
    secret.clear()

    assert secret.cleared is True
    with pytest.raises(SecretAlreadyClearedError):
        secret.reveal_str()


def test_secret_context_manager_clears_on_exit():
    secret = Secret(SAMPLE)
    with secret:
        assert secret.reveal_str() == SAMPLE
    assert secret.cleared is True


def test_secret_cannot_be_pickled():
    with pytest.raises(TypeError):
        pickle.dumps(Secret(SAMPLE))


def test_credential_repr_is_safe_and_closes():
    credential = RobotCredential(
        user=WindowsUser("robot01", "SRV"), secret=Secret(SAMPLE)
    )
    assert SAMPLE not in repr(credential)
    assert "hidden" in repr(credential)
    assert SAMPLE not in str(credential.to_public_dict())

    with credential:
        pass
    assert credential.secret.cleared is True


# ---------------------------------------------------------------------------
# Key detection
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "key",
    ["password", "Password", "pwd", "api_key", "apiKey", "token", "access_token",
     "client_secret", "license_key", "private_key", "authorization", "passphrase"],
)
def test_secret_keys_are_detected(key):
    assert is_secret_key(key) is True


@pytest.mark.parametrize(
    "key", ["username", "session_id", "hostname", "width", "keyboard", "tokenizer"]
)
def test_ordinary_keys_are_not_detected(key):
    assert is_secret_key(key) is False


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        f"wfreerdp /v:localhost /u:robot01 /p:{SAMPLE}",
        f"password={SAMPLE}",
        f'"password": "{SAMPLE}"',
        f"Authorization: Bearer {SAMPLE}",
        f"https://user:{SAMPLE}@host/path",
        f"token => {SAMPLE}",
    ],
)
def test_redact_text_masks_known_syntaxes(text):
    redacted = redact_text(text)
    assert SAMPLE not in redacted
    assert REDACTED in redacted


def test_redact_text_leaves_ordinary_text_alone():
    assert redact_text("connecting to localhost:3389") == "connecting to localhost:3389"


# ---------------------------------------------------------------------------
# Structures
# ---------------------------------------------------------------------------
def test_redact_value_walks_nested_structures():
    payload = {
        "user": "robot01",
        "credentials": {"password": SAMPLE, "token": SAMPLE},
        "items": [{"api_key": SAMPLE}, "harmless"],
    }

    redacted = redact_value(payload)

    assert redacted["user"] == "robot01"
    assert redacted["credentials"]["password"] == REDACTED
    assert redacted["credentials"]["token"] == REDACTED
    assert redacted["items"][0]["api_key"] == REDACTED
    assert SAMPLE not in str(redacted)


def test_redact_value_keeps_boolean_diagnostics():
    """`user_token_available: True` is a diagnostic, not a credential."""
    assert redact_value({"user_token_available": True}) == {
        "user_token_available": True
    }
    assert redact_value({"password": True}) == {"password": True}
    assert redact_value({"password": 1234}) == {"password": REDACTED}


def test_redact_value_replaces_secret_objects():
    assert redact_value({"anything": Secret(SAMPLE)})["anything"] == REDACTED


def test_redact_value_stops_at_max_depth():
    deep: dict = {}
    node = deep
    for _ in range(30):
        node["next"] = {}
        node = node["next"]
    assert "<max-depth>" in str(redact_value(deep))


def test_redact_mapping_tolerates_none():
    assert redact_mapping(None) == {}


# ---------------------------------------------------------------------------
# Command lines
# ---------------------------------------------------------------------------
def test_redact_command_masks_both_argument_shapes():
    command = [
        "wfreerdp.exe", "/v:localhost", "/u:robot01",
        f"/p:{SAMPLE}", "--password", SAMPLE, "/size:1920x1080",
    ]

    redacted = redact_command(command)

    assert SAMPLE not in " ".join(redacted)
    assert "/v:localhost" in redacted
    assert "/u:robot01" in redacted
    assert "/size:1920x1080" in redacted


def test_redact_command_tolerates_none_and_empty():
    assert redact_command(None) == []
    assert redact_command([]) == []


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
def test_exception_details_are_redacted_on_construction():
    error = RdpAuthenticationError(
        "logon failed", details={"password": SAMPLE, "user": "SRV\\ro***1"}
    )

    assert error.details["password"] == REDACTED
    assert SAMPLE not in str(error)
    assert SAMPLE not in str(error.to_dict())


def test_win32_error_carries_diagnostics_without_secrets():
    error = WindowsApiError(
        "CreateProcessAsUser", win32_code=1314,
        win32_message="A required privilege is not held",
        details={"command": ["python.exe", "--password", SAMPLE]},
    )

    assert error.win32_code == 1314
    assert "1314" in str(error)
    assert SAMPLE not in str(error)


# ---------------------------------------------------------------------------
# Logging filter
# ---------------------------------------------------------------------------
def test_logging_filter_redacts_message_args_and_extras(caplog):
    logger = logging.getLogger("test.redaction")
    logger.setLevel(logging.INFO)
    handler = logging.StreamHandler()
    handler.addFilter(RedactingFilter())
    logger.addHandler(handler)

    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname=__file__, lineno=1,
        msg="connecting with /p:%s", args=(SAMPLE,), exc_info=None,
    )
    record.detail = {"password": SAMPLE}

    RedactingFilter().filter(record)

    assert SAMPLE not in record.getMessage()
    assert record.detail["password"] == REDACTED
    logger.removeHandler(handler)


def test_logging_filter_handles_mapping_messages():
    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname=__file__, lineno=1,
        msg={"password": SAMPLE}, args=None, exc_info=None,
    )
    RedactingFilter().filter(record)
    assert record.msg["password"] == REDACTED
