"""Configuration model validation and YAML loading."""
from __future__ import annotations

import json
import os

import pytest

from models.config import (
    CertificateMode,
    CompletionPolicy,
    ExecutorConfig,
    ExistingSessionPolicy,
    LoggingConfig,
    RdpConfig,
    RunnerConfig,
    ServiceConfig,
    SessionsConfig,
)
from models.errors import ConfigurationError
from service.config import candidate_config_paths, load_config, load_mapping

pytestmark = pytest.mark.unit

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EXAMPLE = os.path.join(REPO_ROOT, "config", "rdp_session.example.yaml")


# ---------------------------------------------------------------------------
# The shipped example must always be valid
# ---------------------------------------------------------------------------
def test_the_example_config_loads():
    config = load_config(EXAMPLE)

    assert config.rdp.target == "localhost"
    assert config.rdp.width == 1920
    assert config.rdp.height == 1080
    assert config.rdp.color_depth == 32
    assert config.rdp.certificate_mode is CertificateMode.VERIFY
    assert config.sessions.existing_session_policy is ExistingSessionPolicy.REUSE
    assert config.sessions.completion_policy is CompletionPolicy.LOGOFF
    assert config.sessions.one_ui_job_per_session is True
    assert config.executor.heartbeat_seconds == 5
    assert config.executor.heartbeat_timeout_seconds == 20
    assert config.logging.level == "INFO"
    assert config.logging.redact_secrets is True


def test_the_example_config_contains_no_credentials():
    with open(EXAMPLE, encoding="utf-8") as handle:
        text = handle.read().lower()

    # Only commentary about passwords is allowed, never an assignment.
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or not stripped:
            continue
        assert "password:" not in stripped
        assert "secret:" not in stripped


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def test_unknown_section_is_rejected():
    with pytest.raises(ConfigurationError, match="unknown top-level"):
        RunnerConfig.from_mapping({"nope": {}})


def test_unknown_key_is_rejected():
    with pytest.raises(ConfigurationError, match="unknown key"):
        RunnerConfig.from_mapping({"rdp": {"colour_depth": 32}})


def test_section_must_be_a_mapping():
    with pytest.raises(ConfigurationError, match="must be a mapping"):
        RunnerConfig.from_mapping({"rdp": ["a", "b"]})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("width", 10),
        ("height", 99999),
        ("color_depth", 7),
        ("port", 0),
        ("port", 70000),
        ("connect_timeout_seconds", 0),
        ("connect_timeout_seconds", -5),
        ("executable", ""),
        ("target", ""),
    ],
)
def test_invalid_rdp_values_are_rejected(field, value):
    with pytest.raises(ConfigurationError):
        RdpConfig(**{field: value})


def test_invalid_certificate_mode_lists_the_allowed_values():
    with pytest.raises(ConfigurationError) as info:
        RdpConfig(certificate_mode="whatever")
    assert "verify" in info.value.details["allowed"]


def test_password_switch_in_extra_args_is_rejected():
    with pytest.raises(ConfigurationError, match="password switch"):
        RdpConfig(extra_args=["/p:secret"])
    with pytest.raises(ConfigurationError, match="password switch"):
        RdpConfig(extra_args=["/gp:secret"])


def test_heartbeat_timeout_must_exceed_the_interval():
    with pytest.raises(ConfigurationError, match="must exceed"):
        ExecutorConfig(heartbeat_seconds=10, heartbeat_timeout_seconds=5)


def test_redaction_cannot_be_disabled():
    """Secret redaction is a security control, not a preference."""
    with pytest.raises(ConfigurationError, match="cannot be disabled"):
        LoggingConfig(redact_secrets=False)


def test_invalid_log_level_is_rejected():
    with pytest.raises(ConfigurationError, match="valid level"):
        LoggingConfig(level="CHATTY")


def test_control_pipe_name_must_be_bare():
    with pytest.raises(ConfigurationError, match="bare name"):
        ServiceConfig(control_pipe_name=r"\\.\pipe\x")


def test_max_concurrency_must_be_positive():
    with pytest.raises(ConfigurationError):
        ServiceConfig(max_concurrent_executions=0)


def test_policies_accept_strings_and_enums():
    config = SessionsConfig(existing_session_policy="recreate",
                            completion_policy=CompletionPolicy.KEEP)
    assert config.existing_session_policy is ExistingSessionPolicy.RECREATE
    assert config.completion_policy is CompletionPolicy.KEEP


def test_invalid_policy_is_rejected():
    with pytest.raises(ConfigurationError):
        SessionsConfig(existing_session_policy="destroy")


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def test_load_rejects_a_password_in_the_file(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("rdp:\n  password: hunter2\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="must not contain credentials"):
        load_config(str(path))


def test_load_accepts_json(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"rdp": {"target": "127.0.0.1"}}), encoding="utf-8")

    assert load_config(str(path)).rdp.target == "127.0.0.1"


def test_load_reports_invalid_yaml(tmp_path):
    path = tmp_path / "broken.yaml"
    path.write_text("rdp:\n  - [unclosed\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="valid YAML"):
        load_config(str(path))


def test_load_reports_a_missing_file():
    with pytest.raises(ConfigurationError, match="not found"):
        load_mapping("/definitely/not/here.yaml")


def test_load_falls_back_to_defaults(monkeypatch):
    monkeypatch.setattr("service.config.find_config_file", lambda: None)

    config = load_config()
    assert config.source_path is None
    assert config.rdp.target == "localhost"


def test_load_can_refuse_defaults(monkeypatch):
    monkeypatch.setattr("service.config.find_config_file", lambda: None)

    with pytest.raises(ConfigurationError, match="no configuration file"):
        load_config(allow_defaults=False)


def test_env_var_is_searched_first(monkeypatch, tmp_path):
    target = tmp_path / "from-env.yaml"
    target.write_text("rdp:\n  target: envhost\n", encoding="utf-8")
    monkeypatch.setenv("ROBOT_RUNNER_RDP_CONFIG", str(target))

    assert candidate_config_paths()[0] == str(target)
    assert load_config().rdp.target == "envhost"


def test_empty_file_yields_defaults(tmp_path):
    path = tmp_path / "empty.yaml"
    path.write_text("", encoding="utf-8")

    assert load_config(str(path)).rdp.target == "localhost"


def test_public_dict_is_serialisable():
    payload = RunnerConfig().to_public_dict()

    assert json.dumps(payload)  # must not raise
    assert payload["rdp"]["certificate_mode"] == "verify"


def test_close_all_user_sessions_defaults_to_off():
    assert SessionsConfig().close_all_user_sessions is False


def test_close_all_user_sessions_parses_from_yaml(tmp_path):
    path = tmp_path / "rdp_session.yaml"
    path.write_text("sessions:\n  close_all_user_sessions: true\n", encoding="utf-8")
    assert load_config(str(path)).sessions.close_all_user_sessions is True


def test_close_all_user_sessions_rejects_a_quoted_string():
    with pytest.raises(ConfigurationError):
        SessionsConfig(close_all_user_sessions="false")


def test_attach_to_console_defaults_to_off_and_is_strict():
    assert SessionsConfig().attach_to_console is False
    assert SessionsConfig(attach_to_console=True).attach_to_console is True
    with pytest.raises(ConfigurationError):
        SessionsConfig(attach_to_console="yes")


def test_console_settle_seconds_defaults_to_zero_and_accepts_integers():
    assert SessionsConfig().console_settle_seconds == 0
    assert SessionsConfig(console_settle_seconds=30).console_settle_seconds == 30
    assert SessionsConfig(console_settle_seconds=300).console_settle_seconds == 300


@pytest.mark.parametrize("bad", [-1, 301, 1.5, "30", True, None])
def test_console_settle_seconds_rejects_bad_values(bad):
    with pytest.raises(ConfigurationError):
        SessionsConfig(console_settle_seconds=bad)


def test_console_settle_seconds_parses_from_yaml(tmp_path):
    path = tmp_path / "rdp_session.yaml"
    path.write_text("sessions:\n  attach_to_console: true\n"
                    "  console_settle_seconds: 30\n", encoding="utf-8")
    assert load_config(str(path)).sessions.console_settle_seconds == 30
