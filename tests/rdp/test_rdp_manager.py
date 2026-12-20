"""FreeRDP capability detection, argument building and failure classification."""
from __future__ import annotations

import subprocess

import pytest

from models.config import RdpConfig
from models.credentials import RobotCredential, WindowsUser
from models.errors import (
    RdpAuthenticationError,
    RdpCertificateError,
    RdpLicensingError,
    RdpUnavailableError,
)
from rdp.freerdp_capabilities import (
    FreeRdpCapabilities,
    clear_capability_cache,
    detect_capabilities,
)
from rdp.local_rdp_manager import LocalRdpManager, classify_freerdp_output
from security.redaction import Secret

pytestmark = pytest.mark.unit

PASSWORD = "not-a-real-password"  # nosec - test fixture

FREERDP3_HELP = """
FreeRDP - A Free Remote Desktop Protocol Implementation
Usage: wfreerdp [file] [options] [/v:<server>[:port]]
    /args-from:<file>|stdin|fd:<number>  Read command line from a file
    /cert:[deny,ignore,name:<name>,tofu,fingerprint:...]
    /size:<width>x<height>
    /bpp:<depth>
    /u:<user>
    /d:<domain>
    /dynamic-resolution
    /timeout:<time in ms>
    /sec:nla
This is FreeRDP version 3.5.1 (commit deadbeef)
"""

FREERDP2_HELP = """
FreeRDP - A Free Remote Desktop Protocol Implementation
Usage: wfreerdp [options]
    /from-stdin[:force]      Read credentials from stdin
    /cert-ignore             Ignore certificate
    /size:<width>x<height>
    /bpp:<depth>
    /u:<user>
This is FreeRDP version 2.11.2
"""

INSECURE_HELP = """
Some ancient RDP client
    -u user
    -p password
"""


def _capabilities(help_text: str, executable: str) -> FreeRdpCapabilities:
    from rdp.freerdp_capabilities import _parse

    return _parse(executable, help_text, help_text)


@pytest.fixture
def credential() -> RobotCredential:
    return RobotCredential(
        user=WindowsUser("robot01", "TESTSRV"), secret=Secret(PASSWORD)
    )


@pytest.fixture(autouse=True)
def _clear_cache():
    clear_capability_cache()
    yield
    clear_capability_cache()


# ---------------------------------------------------------------------------
# Capability detection
# ---------------------------------------------------------------------------
def test_detects_freerdp3_args_from_stdin(tmp_path):
    caps = _capabilities(FREERDP3_HELP, str(tmp_path / "wfreerdp.exe"))

    assert caps.supports_args_from_stdin is True
    assert caps.credential_delivery == "args-from-stdin"
    assert caps.can_deliver_password_securely is True
    assert caps.certificate_ignore_argument() == "/cert:ignore"
    assert caps.major_version == 3
    assert caps.supports_dynamic_resolution is True


def test_detects_freerdp2_from_stdin(tmp_path):
    caps = _capabilities(FREERDP2_HELP, str(tmp_path / "wfreerdp.exe"))

    assert caps.supports_password_from_stdin is True
    assert caps.supports_args_from_stdin is False
    assert caps.credential_delivery == "password-from-stdin"
    assert caps.certificate_ignore_argument() == "/cert-ignore"
    assert caps.major_version == 2


def test_insecure_client_is_rejected_instead_of_leaking_the_password(tmp_path):
    caps = _capabilities(INSECURE_HELP, str(tmp_path / "old.exe"))

    assert caps.can_deliver_password_securely is False
    with pytest.raises(RdpUnavailableError, match="args-from:stdin"):
        caps.require_secure_credentials()


def test_missing_executable_raises(tmp_path):
    with pytest.raises(RdpUnavailableError, match="does not exist"):
        detect_capabilities(str(tmp_path / "nope.exe"))


def test_empty_executable_raises():
    with pytest.raises(RdpUnavailableError, match="not configured"):
        detect_capabilities("")


def test_detection_runs_help_and_caches(tmp_path, monkeypatch):
    executable = tmp_path / "wfreerdp.exe"
    executable.write_bytes(b"MZ")
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(list(command))
        return subprocess.CompletedProcess(
            command, 0, FREERDP3_HELP.encode(), b""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    first = detect_capabilities(str(executable))
    second = detect_capabilities(str(executable))

    assert first.supports_args_from_stdin is True
    assert second is first                      # cached
    assert ["/help"] in [c[1:] for c in calls]  # /help really was executed


# ---------------------------------------------------------------------------
# Argument building
# ---------------------------------------------------------------------------
def _manager(tmp_path, help_text=FREERDP3_HELP, **overrides) -> LocalRdpManager:
    executable = tmp_path / "wfreerdp.exe"
    executable.write_bytes(b"MZ")
    config = RdpConfig(executable=str(executable), **overrides)
    return LocalRdpManager(
        config, capabilities=_capabilities(help_text, str(executable))
    )


def test_arguments_never_contain_the_password(tmp_path, credential):
    args = _manager(tmp_path).build_arguments(credential)

    joined = " ".join(args)
    assert PASSWORD not in joined
    assert "/p:" not in joined


def test_arguments_carry_target_user_domain_and_geometry(tmp_path, credential):
    args = _manager(tmp_path, width=1280, height=720, color_depth=24) \
        .build_arguments(credential)

    assert "/v:localhost:3389" in args
    assert "/u:robot01" in args
    assert "/d:TESTSRV" in args
    assert "/size:1280x720" in args
    assert "/bpp:24" in args


def test_local_account_omits_the_domain_switch(tmp_path):
    credential = RobotCredential(
        user=WindowsUser("robot01", "."), secret=Secret(PASSWORD)
    )
    args = _manager(tmp_path).build_arguments(credential)

    assert not any(a.startswith("/d:") for a in args)


def test_verify_mode_adds_no_certificate_bypass(tmp_path, credential):
    args = _manager(tmp_path, certificate_mode="verify").build_arguments(credential)

    assert "/cert:ignore" not in args
    assert "/cert-ignore" not in args


def test_certificate_bypass_requires_the_explicit_development_optin(tmp_path):
    executable = tmp_path / "wfreerdp.exe"
    executable.write_bytes(b"MZ")
    config = RdpConfig(executable=str(executable),
                       certificate_mode="ignore_development")
    manager = LocalRdpManager(
        config, capabilities=_capabilities(FREERDP3_HELP, str(executable))
    )

    with pytest.raises(RdpCertificateError, match="development"):
        manager.preflight()


def test_certificate_bypass_works_when_explicitly_enabled(tmp_path, credential):
    executable = tmp_path / "wfreerdp.exe"
    executable.write_bytes(b"MZ")
    config = RdpConfig(executable=str(executable),
                       certificate_mode="ignore_development")
    manager = LocalRdpManager(
        config,
        capabilities=_capabilities(FREERDP3_HELP, str(executable)),
        allow_development_certificate_bypass=True,
    )

    manager.preflight()
    assert "/cert:ignore" in manager.build_arguments(credential)


def test_config_rejects_a_password_in_extra_args(tmp_path):
    from models.errors import ConfigurationError

    executable = tmp_path / "wfreerdp.exe"
    executable.write_bytes(b"MZ")
    with pytest.raises(ConfigurationError, match="password switch"):
        RdpConfig(executable=str(executable), extra_args=[f"/p:{PASSWORD}"])


def test_preflight_rejects_an_insecure_client(tmp_path):
    executable = tmp_path / "old.exe"
    executable.write_bytes(b"MZ")
    manager = LocalRdpManager(
        RdpConfig(executable=str(executable)),
        capabilities=_capabilities(INSECURE_HELP, str(executable)),
    )

    with pytest.raises(RdpUnavailableError):
        manager.preflight()


# ---------------------------------------------------------------------------
# stdin payloads
# ---------------------------------------------------------------------------
def test_args_from_stdin_payload_appends_the_password_last(tmp_path, credential):
    manager = _manager(tmp_path)
    args = manager.build_arguments(credential)

    payload = manager._args_from_stdin_payload(args, credential)
    text = payload.reveal_str()

    assert text.rstrip().endswith(f"/p:{PASSWORD}")
    assert text.count("\n") == len(args) + 1
    payload.clear()


def test_password_only_payload_for_freerdp2(tmp_path, credential):
    manager = _manager(tmp_path, help_text=FREERDP2_HELP)
    payload = manager._password_payload(credential)

    assert payload.reveal_bytes() == PASSWORD.encode() + b"\n"
    payload.clear()


# ---------------------------------------------------------------------------
# Failure classification
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("ERRCONNECT_LOGON_FAILURE [0x00020014]", RdpAuthenticationError),
        ("STATUS_LOGON_FAILURE", RdpAuthenticationError),
        ("ERRCONNECT_ACCOUNT_LOCKED_OUT", RdpAuthenticationError),
        ("ERRCONNECT_PASSWORD_EXPIRED", RdpAuthenticationError),
        ("ERRINFO_LICENSE_INTERNAL", RdpLicensingError),
        ("The remote desktop services licensing is not configured",
         RdpLicensingError),
        ("ERRCONNECT_INSUFFICIENT_PRIVILEGES", RdpLicensingError),
        ("certificate verification failed", RdpCertificateError),
        ("ERRCONNECT_TLS_CONNECT_FAILED", RdpCertificateError),
        ("ERRCONNECT_CONNECT_TRANSPORT_FAILED", RdpUnavailableError),
        ("unable to connect to localhost:3389", RdpUnavailableError),
        ("ERRCONNECT_DNS_NAME_NOT_FOUND", RdpUnavailableError),
    ],
)
def test_output_is_classified(output, expected):
    error = classify_freerdp_output(output, exit_code=1, endpoint="localhost:3389")

    assert isinstance(error, expected)
    assert error.details["endpoint"] == "localhost:3389"


def test_authentication_wins_over_transport_when_both_appear():
    """A logon failure is the actionable cause; report that, not the disconnect."""
    output = "ERRCONNECT_LOGON_FAILURE\nERRCONNECT_CONNECT_TRANSPORT_FAILED"
    assert isinstance(classify_freerdp_output(output), RdpAuthenticationError)


def test_unrecognised_output_is_not_classified():
    assert classify_freerdp_output("everything is fine") is None
    assert classify_freerdp_output("") is None


def test_classified_error_never_echoes_a_password():
    output = f"connecting with /p:{PASSWORD}\nERRCONNECT_LOGON_FAILURE"
    error = classify_freerdp_output(output)

    assert PASSWORD not in str(error)
