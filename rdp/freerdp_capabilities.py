"""Runtime capability detection for the installed FreeRDP client.

FreeRDP 2 and FreeRDP 3 differ in ways that matter to us:

======================  ==================  ==========================
Capability              FreeRDP 2           FreeRDP 3
======================  ==================  ==========================
Certificate bypass      ``/cert-ignore``    ``/cert:ignore``
Password from stdin     ``/from-stdin``     ``/args-from:stdin``
Resolution              ``/size:WxH``       ``/size:WxH``
======================  ==================  ==========================

Rather than hard-coding a version matrix we parse ``wfreerdp.exe /help`` and
record what the binary actually advertises.  If neither secure
credential-delivery mechanism is present we refuse to run instead of falling
back to ``/p:<password>`` on the command line, where any local user could read
it from the process list.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Optional

from models.errors import RdpUnavailableError

__all__ = ["FreeRdpCapabilities", "detect_capabilities", "clear_capability_cache"]

logger = logging.getLogger("robot_runner.rdp.freerdp")

_VERSION_RE = re.compile(r"version\s+(\d+)\.(\d+)(?:\.(\d+))?", re.IGNORECASE)

#: ``/help`` exits non-zero on some builds; that is not an error for us.
_HELP_TIMEOUT_SECONDS = 20.0

_CACHE: "dict[tuple[str, int, int], FreeRdpCapabilities]" = {}


@dataclass(frozen=True)
class FreeRdpCapabilities:
    """What the installed FreeRDP binary supports."""

    executable: str
    version: Optional[str] = None
    major_version: Optional[int] = None
    #: ``/args-from:stdin`` -- the whole argument vector arrives on stdin.
    supports_args_from_stdin: bool = False
    #: ``/from-stdin`` -- FreeRDP 2 reads the password from stdin.
    supports_password_from_stdin: bool = False
    supports_cert_colon_syntax: bool = False   # /cert:ignore
    supports_cert_ignore_flag: bool = False    # /cert-ignore
    supports_size: bool = True
    supports_bpp: bool = True
    supports_dynamic_resolution: bool = False
    supports_timeout: bool = False
    supports_sec_nla: bool = True
    help_available: bool = False
    raw_help_lines: int = 0
    notes: "tuple[str, ...]" = field(default_factory=tuple)

    # -- derived -----------------------------------------------------------
    @property
    def can_deliver_password_securely(self) -> bool:
        """True when the password can be kept off the command line."""
        return self.supports_args_from_stdin or self.supports_password_from_stdin

    @property
    def credential_delivery(self) -> str:
        if self.supports_args_from_stdin:
            return "args-from-stdin"
        if self.supports_password_from_stdin:
            return "password-from-stdin"
        return "unsupported"

    def certificate_ignore_argument(self) -> Optional[str]:
        """Return the switch that disables certificate validation, if any."""
        if self.supports_cert_colon_syntax:
            return "/cert:ignore"
        if self.supports_cert_ignore_flag:
            return "/cert-ignore"
        return None

    def require_secure_credentials(self) -> None:
        """Raise unless the password can be delivered off the command line."""
        if self.can_deliver_password_securely:
            return
        raise RdpUnavailableError(
            "the installed FreeRDP build supports neither '/args-from:stdin' "
            "nor '/from-stdin', so the password could only be passed as "
            "'/p:<password>' on the command line, where any local user can "
            "read it. Refusing to connect. Install FreeRDP 2.4+ or 3.x.",
            details={
                "executable": self.executable,
                "version": self.version,
                "help_available": self.help_available,
            },
        )

    def to_public_dict(self) -> "dict[str, object]":
        return {
            "executable": self.executable,
            "version": self.version,
            "major_version": self.major_version,
            "credential_delivery": self.credential_delivery,
            "supports_args_from_stdin": self.supports_args_from_stdin,
            "supports_password_from_stdin": self.supports_password_from_stdin,
            "certificate_ignore_argument": self.certificate_ignore_argument(),
            "supports_dynamic_resolution": self.supports_dynamic_resolution,
            "help_available": self.help_available,
            "notes": list(self.notes),
        }


def _run(executable: str, args: "list[str]", timeout: float) -> str:
    """Run FreeRDP and return stdout+stderr; never raises on a non-zero exit."""
    try:
        completed = subprocess.run(
            [executable, *args],
            capture_output=True,
            timeout=timeout,
            check=False,
            # FreeRDP writes help to stdout on 3.x and stderr on some 2.x builds.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError as exc:
        raise RdpUnavailableError(
            "the FreeRDP executable was not found",
            details={"executable": executable},
            cause=exc,
        ) from exc
    except PermissionError as exc:
        raise RdpUnavailableError(
            "the FreeRDP executable is not runnable by this account",
            details={"executable": executable},
            cause=exc,
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RdpUnavailableError(
            "FreeRDP did not answer '/help' within the timeout",
            details={"executable": executable, "timeout_seconds": timeout},
            cause=exc,
        ) from exc

    def decode(data: Optional[bytes]) -> str:
        if not data:
            return ""
        for encoding in ("utf-8", "cp1252", "latin-1"):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        return data.decode("utf-8", errors="replace")

    return decode(completed.stdout) + "\n" + decode(completed.stderr)


def detect_capabilities(
    executable: str,
    *,
    timeout: float = _HELP_TIMEOUT_SECONDS,
    use_cache: bool = True,
) -> FreeRdpCapabilities:
    """Inspect the FreeRDP binary at *executable*.

    Raises :class:`~models.errors.RdpUnavailableError` when the file is missing
    or cannot be executed.
    """
    if not executable or not str(executable).strip():
        raise RdpUnavailableError("rdp.executable is not configured")

    executable = os.path.abspath(str(executable))
    if not os.path.isfile(executable):
        raise RdpUnavailableError(
            "the FreeRDP executable does not exist",
            details={
                "executable": executable,
                "hint": "install FreeRDP for Windows and set rdp.executable",
            },
        )

    try:
        stat = os.stat(executable)
        cache_key = (executable, int(stat.st_mtime), int(stat.st_size))
    except OSError:
        cache_key = (executable, 0, 0)

    if use_cache and cache_key in _CACHE:
        return _CACHE[cache_key]

    help_text = _run(executable, ["/help"], timeout)
    version_text = ""
    try:
        version_text = _run(executable, ["/version"], min(timeout, 10.0))
    except RdpUnavailableError:
        pass

    capabilities = _parse(executable, help_text, version_text)
    if use_cache:
        _CACHE[cache_key] = capabilities

    logger.info(
        "FreeRDP capabilities detected",
        extra={"event": "rdp.capabilities", "detail": capabilities.to_public_dict()},
    )
    return capabilities


def _parse(executable: str, help_text: str, version_text: str) -> FreeRdpCapabilities:
    lowered = help_text.lower()
    notes: list[str] = []

    version: Optional[str] = None
    major: Optional[int] = None
    match = _VERSION_RE.search(version_text) or _VERSION_RE.search(help_text)
    if match:
        major = int(match.group(1))
        version = ".".join(part for part in match.groups() if part)

    help_available = bool(lowered.strip())
    if not help_available:
        notes.append("'/help' produced no output; capabilities were inferred")

    supports_args_from_stdin = "/args-from:" in lowered or "args-from" in lowered
    supports_password_from_stdin = "/from-stdin" in lowered

    # FreeRDP 3 documents "/cert:[deny,ignore,...]"; FreeRDP 2 has "/cert-ignore".
    supports_cert_colon = "/cert:" in lowered
    supports_cert_flag = "/cert-ignore" in lowered

    capabilities = FreeRdpCapabilities(
        executable=executable,
        version=version,
        major_version=major,
        supports_args_from_stdin=supports_args_from_stdin,
        supports_password_from_stdin=supports_password_from_stdin,
        supports_cert_colon_syntax=supports_cert_colon,
        supports_cert_ignore_flag=supports_cert_flag,
        supports_size="/size:" in lowered or not help_available,
        supports_bpp="/bpp:" in lowered or not help_available,
        supports_dynamic_resolution="/dynamic-resolution" in lowered,
        supports_timeout="/timeout:" in lowered,
        supports_sec_nla="/sec:nla" in lowered or "nla" in lowered,
        help_available=help_available,
        raw_help_lines=help_text.count("\n"),
        notes=tuple(notes),
    )
    return capabilities


def clear_capability_cache() -> None:
    """Forget cached detection results (used by tests and after upgrades)."""
    _CACHE.clear()
