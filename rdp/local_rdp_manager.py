"""Create and supervise a *local* RDP connection with FreeRDP.

The server connects to itself (``localhost`` by default) so that Windows
creates a genuine, fully licensed Remote Desktop session for the robot
account.  Nothing here patches ``termsrv.dll``, installs RDP Wrapper, or works
around the session limits of the OS -- on a Windows Server this simply
consumes one RDS CAL exactly like a human logging in would.

Credential handling
-------------------
The password is **never** placed on the command line.  Depending on what the
installed FreeRDP advertises we use one of:

``/args-from:stdin`` (FreeRDP 3)
    The entire argument vector, including ``/p:...``, is written to stdin.
``/from-stdin`` (FreeRDP 2)
    The password alone is written to stdin.

If neither is available :meth:`LocalRdpManager.connect` aborts.  Data written
to stdin is never logged, and stdin is closed immediately after the write.
"""
from __future__ import annotations

import collections
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Deque, Optional, Sequence

from models.config import CertificateMode, RdpConfig
from models.credentials import RobotCredential
from models.errors import (
    RdpAuthenticationError,
    RdpCertificateError,
    RdpConnectionTimeoutError,
    RdpError,
    RdpLicensingError,
    RdpUnavailableError,
)
from security.redaction import Secret, redact_command, redact_text

from .freerdp_capabilities import FreeRdpCapabilities, detect_capabilities

__all__ = ["RdpConnection", "LocalRdpManager", "classify_freerdp_output"]

logger = logging.getLogger("robot_runner.rdp.client")


# ---------------------------------------------------------------------------
# Failure classification
# ---------------------------------------------------------------------------
#: Ordered ``(compiled pattern, exception class, human explanation)`` triples.
#: The first match wins, so more specific patterns come first.
_FAILURE_PATTERNS: "tuple[tuple[re.Pattern[str], type[RdpError], str], ...]" = (
    (
        re.compile(
            r"ERRCONNECT_LOGON_FAILURE|ERRCONNECT_ACCOUNT_LOCKED_OUT|"
            r"ERRCONNECT_ACCOUNT_DISABLED|ERRCONNECT_ACCOUNT_EXPIRED|"
            r"ERRCONNECT_PASSWORD_EXPIRED|ERRCONNECT_PASSWORD_MUST_CHANGE|"
            r"ERRCONNECT_AUTHENTICATION_FAILED|STATUS_LOGON_FAILURE|"
            r"LOGON_FAILED|0x0002000[cd]|failed to authenticate|"
            r"invalid (?:user ?name|credentials|password)",
            re.IGNORECASE,
        ),
        RdpAuthenticationError,
        "the robot account credentials were rejected by the RDP host",
    ),
    (
        re.compile(
            r"ERRCONNECT_INSUFFICIENT_PRIVILEGES|"
            r"ERRINFO_LICENSE_[A-Z_]+|LICENSE_ERROR|licensing protocol|"
            r"no permission to (?:log ?on|connect)|"
            r"remote desktop services (?:licens|cal)|grace period (?:has )?expired",
            re.IGNORECASE,
        ),
        RdpLicensingError,
        "Remote Desktop Services licensing refused the connection",
    ),
    (
        re.compile(
            r"ERRCONNECT_TLS_CONNECT_FAILED|certificate (?:verification|validation) "
            r"failed|untrusted certificate|the host key.*(?:changed|not known)|"
            r"certificate name mismatch|unable to verify certificate|"
            r"ERRCONNECT_SECURITY_NEGO_CONNECT_FAILED",
            re.IGNORECASE,
        ),
        RdpCertificateError,
        "the RDP host certificate could not be validated",
    ),
    (
        re.compile(
            r"ERRCONNECT_CONNECT_TRANSPORT_FAILED|ERRCONNECT_DNS_(?:NAME_)?NOT_FOUND|"
            r"ERRCONNECT_CONNECT_CANCELLED|ERRCONNECT_CONNECT_FAILED|"
            r"unable to connect|connection (?:refused|reset)|"
            r"could not connect to|no route to host|network is unreachable",
            re.IGNORECASE,
        ),
        RdpUnavailableError,
        "the RDP endpoint is unreachable or Remote Desktop is disabled",
    ),
)


def classify_freerdp_output(
    output: str,
    *,
    exit_code: Optional[int] = None,
    endpoint: str = "",
) -> Optional[RdpError]:
    """Map FreeRDP diagnostics onto a precise exception.

    Returns ``None`` when nothing recognisable is present -- the caller then
    raises a generic error carrying the (redacted) output tail.
    """
    if not output:
        return None
    for pattern, error_class, explanation in _FAILURE_PATTERNS:
        match = pattern.search(output)
        if match is None:
            continue
        return error_class(
            explanation,
            details={
                "endpoint": endpoint,
                "freerdp_exit_code": exit_code,
                "matched": redact_text(match.group(0))[:200],
            },
        )
    return None


# ---------------------------------------------------------------------------
# Connection handle
# ---------------------------------------------------------------------------
@dataclass
class RdpConnection:
    """A running ``wfreerdp.exe`` process holding one local RDP session open."""

    process: Any
    endpoint: str
    started_at: float = field(default_factory=time.monotonic)
    _output: Deque[str] = field(default_factory=lambda: collections.deque(maxlen=400),
                                repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _readers: "list[threading.Thread]" = field(default_factory=list, repr=False)
    _terminated: bool = field(default=False, repr=False)

    @property
    def pid(self) -> Optional[int]:
        return getattr(self.process, "pid", None)

    @property
    def uptime_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    # -- liveness ----------------------------------------------------------
    def poll(self) -> Optional[int]:
        """Return the exit code, or ``None`` while FreeRDP is running."""
        return self.process.poll()

    def is_alive(self) -> bool:
        return self.poll() is None

    def wait(self, timeout: Optional[float] = None) -> Optional[int]:
        try:
            return self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    # -- output ------------------------------------------------------------
    def _record(self, line: str) -> None:
        with self._lock:
            self._output.append(line)

    def output_tail(self, limit: int = 40) -> "list[str]":
        """Return the last *limit* output lines, redacted."""
        with self._lock:
            lines = list(self._output)[-int(limit):]
        return [redact_text(line) for line in lines]

    def output_text(self) -> str:
        with self._lock:
            return "\n".join(self._output)

    # -- teardown ----------------------------------------------------------
    def terminate(self, *, grace_seconds: float = 10.0) -> Optional[int]:
        """Stop FreeRDP: terminate, then kill if it ignores us."""
        if self._terminated:
            return self.poll()
        self._terminated = True
        if self.poll() is not None:
            self._join_readers()
            return self.poll()

        logger.info(
            "terminating FreeRDP",
            extra={"event": "rdp.terminate", "freerdp_pid": self.pid,
                   "detail": {"endpoint": self.endpoint}},
        )
        try:
            self.process.terminate()
        except Exception:  # noqa: BLE001 - already gone
            pass
        code = self.wait(timeout=grace_seconds)
        if code is None:
            try:
                self.process.kill()
            except Exception:  # noqa: BLE001
                pass
            code = self.wait(timeout=5)
        self._join_readers()
        return code

    def _join_readers(self) -> None:
        for thread in self._readers:
            thread.join(timeout=2.0)
        self._readers.clear()

    def close(self) -> None:
        """Terminate and release the pipes."""
        self.terminate()
        for stream_name in ("stdout", "stderr", "stdin"):
            stream = getattr(self.process, stream_name, None)
            if stream is not None:
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass

    def __enter__(self) -> "RdpConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------
class LocalRdpManager:
    """Builds FreeRDP command lines and launches local RDP connections."""

    def __init__(
        self,
        config: RdpConfig,
        *,
        capabilities: Optional[FreeRdpCapabilities] = None,
        allow_development_certificate_bypass: bool = False,
    ) -> None:
        self._config = config
        self._capabilities = capabilities
        self._allow_dev_bypass = bool(allow_development_certificate_bypass)

    # -- capabilities ------------------------------------------------------
    @property
    def capabilities(self) -> FreeRdpCapabilities:
        if self._capabilities is None:
            self._capabilities = detect_capabilities(self._config.executable)
        return self._capabilities

    def preflight(self) -> FreeRdpCapabilities:
        """Validate the FreeRDP install before the first connection attempt."""
        capabilities = self.capabilities
        capabilities.require_secure_credentials()

        if self._config.certificate_mode is CertificateMode.IGNORE_DEVELOPMENT:
            if not self._allow_dev_bypass:
                raise RdpCertificateError(
                    "certificate_mode 'ignore_development' requires the explicit "
                    "development opt-in; it disables RDP host verification and "
                    "must never be used in production",
                    details={"certificate_mode": self._config.certificate_mode.value},
                )
            if capabilities.certificate_ignore_argument() is None:
                raise RdpCertificateError(
                    "this FreeRDP build offers no certificate-ignore switch",
                    details={"executable": capabilities.executable},
                )
            logger.warning(
                "RDP certificate validation is DISABLED (development mode)",
                extra={"event": "rdp.certificate_bypass",
                       "detail": {"endpoint": self._config.endpoint}},
            )
        return capabilities

    # -- argument construction --------------------------------------------
    def build_arguments(self, credential: RobotCredential) -> "list[str]":
        """Build the FreeRDP argument vector **without** the password."""
        config = self._config
        capabilities = self.capabilities

        args: list[str] = [
            f"/v:{config.target}:{config.port}",
            f"/u:{credential.user.username}",
        ]
        domain = credential.user.domain
        if domain and domain not in (".", ""):
            args.append(f"/d:{domain}")

        if capabilities.supports_size:
            args.append(f"/size:{config.width}x{config.height}")
        if capabilities.supports_bpp:
            args.append(f"/bpp:{config.color_depth}")

        # -- certificate policy -------------------------------------------
        # VERIFY adds nothing on purpose: FreeRDP validates by default and
        # aborts on an untrusted certificate, which is exactly what we want.
        if config.certificate_mode is CertificateMode.IGNORE_DEVELOPMENT:
            ignore_argument = capabilities.certificate_ignore_argument()
            if ignore_argument:
                args.append(ignore_argument)
        elif config.certificate_mode is CertificateMode.TOFU:
            # FreeRDP pins the certificate in its own known_hosts2 file on the
            # first connection. There is no CLI switch for that file's
            # location; it follows the FreeRDP config directory of the account
            # running the service (see docs/rdp-sessions/security.md).
            if capabilities.supports_cert_colon_syntax:
                args.append("/cert:tofu")

        # -- session behaviour --------------------------------------------
        args.append("+auto-reconnect" if config.auto_reconnect else "-auto-reconnect")
        # Keep the remote desktop cheap on the wire but fully usable for UI
        # automation: no wallpaper/themes/animations, no audio, no clipboard
        # bridge (the robot must not leak data into the service session).
        args.extend(
            [
                "-wallpaper",
                "-themes",
                "-menu-anims",
                "-clipboard",
                "/audio-mode:2",
            ]
        )
        if capabilities.supports_timeout:
            args.append(f"/timeout:{int(float(config.connect_timeout_seconds) * 1000)}")

        args.extend(config.extra_args)
        return args

    # -- connecting --------------------------------------------------------
    def connect(
        self,
        credential: RobotCredential,
        *,
        env: Optional[dict] = None,
    ) -> RdpConnection:
        """Start FreeRDP against the local host and return the live process."""
        capabilities = self.preflight()
        args = self.build_arguments(credential)
        endpoint = self._config.endpoint

        if capabilities.supports_args_from_stdin:
            command = [self._config.executable, "/args-from:stdin"]
            stdin_payload = self._args_from_stdin_payload(args, credential)
        else:
            command = [self._config.executable, *args, "/from-stdin"]
            stdin_payload = self._password_payload(credential)

        logger.info(
            "starting FreeRDP",
            extra={
                "event": "rdp.connect",
                "detail": {
                    "endpoint": endpoint,
                    "user": credential.user.masked,
                    "credential_delivery": capabilities.credential_delivery,
                    # The password lives only in stdin_payload, never here.
                    "command": redact_command(command),
                    "arguments": redact_command(args),
                },
            },
        )

        try:
            process = subprocess.Popen(  # noqa: S603 - argv list, no shell
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=os.path.dirname(self._config.executable) or None,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                close_fds=True,
            )
        except FileNotFoundError as exc:
            raise RdpUnavailableError(
                "the FreeRDP executable disappeared between detection and launch",
                details={"executable": self._config.executable},
                cause=exc,
            ) from exc
        except OSError as exc:
            raise RdpUnavailableError(
                "could not start FreeRDP",
                details={"executable": self._config.executable, "error": str(exc)},
                cause=exc,
            ) from exc

        connection = RdpConnection(process=process, endpoint=endpoint)
        connection._output = collections.deque(maxlen=self._config.output_buffer_lines)

        # Hand the secret over and forget it immediately.
        self._write_stdin(process, stdin_payload, connection)
        stdin_payload.clear()

        self._start_readers(connection)
        return connection

    # -- stdin payloads ----------------------------------------------------
    @staticmethod
    def _password_payload(credential: RobotCredential) -> Secret:
        """FreeRDP 2 ``/from-stdin``: the password followed by a newline."""
        return Secret(credential.secret.reveal_bytes() + b"\n", label="freerdp-stdin")

    @staticmethod
    def _args_from_stdin_payload(args: Sequence[str], credential: RobotCredential) -> Secret:
        """FreeRDP 3 ``/args-from:stdin``: one argument per line.

        The password argument is appended last so that the buffer holding it is
        as short-lived as possible.
        """
        prefix = "\n".join(args).encode("utf-8")
        body = bytearray(prefix)
        body.extend(b"\n/p:")
        body.extend(credential.secret.reveal_bytes())
        body.extend(b"\n")
        return Secret(body, label="freerdp-stdin")

    @staticmethod
    def _write_stdin(process: Any, payload: Secret, connection: RdpConnection) -> None:
        """Write the credential payload to stdin and close it.

        The payload is never logged, and stdin is closed so FreeRDP stops
        waiting for more input.
        """
        stdin = getattr(process, "stdin", None)
        if stdin is None:
            raise RdpUnavailableError(
                "FreeRDP was started without a stdin pipe; cannot deliver the "
                "credential securely",
                details={"endpoint": connection.endpoint},
            )
        try:
            stdin.write(payload.reveal_bytes())
            stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            connection.terminate()
            raise RdpUnavailableError(
                "FreeRDP closed its stdin before the credential could be sent; "
                "the process most likely exited immediately",
                details={
                    "endpoint": connection.endpoint,
                    "output": connection.output_tail(10),
                },
                cause=exc,
            ) from exc
        finally:
            try:
                stdin.close()
            except Exception:  # noqa: BLE001
                pass

    # -- output pumps ------------------------------------------------------
    @staticmethod
    def _start_readers(connection: RdpConnection) -> None:
        """Drain stdout/stderr on background threads so the pipes never fill."""

        def pump(stream: Any, label: str) -> None:
            try:
                for raw in iter(stream.readline, b""):
                    if not raw:
                        break
                    try:
                        line = raw.decode("utf-8", errors="replace").rstrip()
                    except Exception:  # noqa: BLE001
                        continue
                    if line:
                        connection._record(f"[{label}] {line}")
            except Exception:  # noqa: BLE001 - the pipe closed with the process
                pass
            finally:
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass

        for name, label in (("stdout", "out"), ("stderr", "err")):
            stream = getattr(connection.process, name, None)
            if stream is None:
                continue
            thread = threading.Thread(
                target=pump, args=(stream, label),
                name=f"freerdp-{label}-{connection.pid}", daemon=True,
            )
            thread.start()
            connection._readers.append(thread)

    # -- supervision -------------------------------------------------------
    def raise_for_failure(
        self,
        connection: RdpConnection,
        *,
        context: str = "the RDP connection failed",
    ) -> None:
        """Raise the most specific exception explaining why FreeRDP exited."""
        exit_code = connection.poll()
        output = connection.output_text()
        error = classify_freerdp_output(
            output, exit_code=exit_code, endpoint=connection.endpoint
        )
        if error is not None:
            raise error
        raise RdpUnavailableError(
            context,
            details={
                "endpoint": connection.endpoint,
                "freerdp_exit_code": exit_code,
                "freerdp_pid": connection.pid,
                "output": connection.output_tail(20),
            },
        )

    def ensure_alive(self, connection: RdpConnection) -> None:
        """Raise immediately if FreeRDP died (used as a poll callback)."""
        if connection.is_alive():
            return
        self.raise_for_failure(
            connection,
            context="FreeRDP exited before the Windows session was ready",
        )

    def wait_for_connection_timeout(self, connection: RdpConnection) -> None:
        """Raise :class:`RdpConnectionTimeoutError` with useful diagnostics."""
        raise RdpConnectionTimeoutError(
            "FreeRDP did not establish a usable session within the timeout",
            details={
                "endpoint": connection.endpoint,
                "freerdp_pid": connection.pid,
                "timeout_seconds": self._config.connect_timeout_seconds,
                "still_running": connection.is_alive(),
                "output": connection.output_tail(20),
            },
        )
