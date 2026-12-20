"""Typed models for Windows users and robot credentials."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from security.redaction import Secret

from .errors import ConfigurationError

__all__ = ["WindowsUser", "RobotCredential", "mask_account"]

_ACCOUNT_RE = re.compile(r"^[^\\/\[\]:;|=,+*?<>\"@\s]{1,256}$")


def mask_account(value: str, *, keep: int = 2) -> str:
    """Partially mask an account name for logs (``robot01`` -> ``ro***1``)."""
    if not value:
        return ""
    if len(value) <= keep:
        return f"{value[0]}***"
    return f"{value[:keep]}***{value[-1]}"


@dataclass(frozen=True)
class WindowsUser:
    """A Windows account, always stored as ``DOMAIN`` + ``username``.

    ``domain`` is ``"."`` for local accounts when no machine name is known.
    """

    username: str
    domain: str = "."

    def __post_init__(self) -> None:
        if not self.username or not self.username.strip():
            raise ConfigurationError("windows user name must not be empty")
        if not _ACCOUNT_RE.match(self.username):
            raise ConfigurationError(
                "invalid windows user name",
                details={"username": mask_account(self.username)},
            )
        if self.domain and self.domain not in {".", ""} and not _ACCOUNT_RE.match(self.domain):
            raise ConfigurationError("invalid windows domain", details={"domain": self.domain})

    # -- constructors ------------------------------------------------------
    @classmethod
    def parse(cls, value: "str | WindowsUser") -> "WindowsUser":
        """Parse ``DOMAIN\\user``, ``user@domain`` or a bare ``user``."""
        if isinstance(value, WindowsUser):
            return value
        if not isinstance(value, str) or not value.strip():
            raise ConfigurationError("windows_user must be a non-empty string")
        raw = value.strip()
        if "\\" in raw:
            domain, _, username = raw.partition("\\")
            return cls(username=username.strip(), domain=(domain.strip() or "."))
        if raw.count("@") == 1:
            username, _, domain = raw.partition("@")
            return cls(username=username.strip(), domain=domain.strip() or ".")
        return cls(username=raw, domain=".")

    # -- rendering ---------------------------------------------------------
    @property
    def qualified(self) -> str:
        """``DOMAIN\\user`` form used by Win32 logon APIs."""
        return f"{self.domain or '.'}\\{self.username}"

    @property
    def key(self) -> str:
        """Case-insensitive identity key used for locks and lookups."""
        return f"{(self.domain or '.').lower()}\\{self.username.lower()}"

    @property
    def masked(self) -> str:
        """Log-safe representation."""
        domain = self.domain or "."
        return f"{domain}\\{mask_account(self.username)}"

    def matches(self, domain: Optional[str], username: Optional[str], *,
                machine_name: Optional[str] = None) -> bool:
        """Return ``True`` if ``domain``/``username`` denote this account.

        A ``"."`` domain matches the local machine name as well, because WTS
        reports local accounts with the machine name as the domain.
        """
        if not username or username.lower() != self.username.lower():
            return False
        own = (self.domain or ".").lower()
        other = (domain or "").lower()
        if own in {".", ""}:
            return other in {"", ".", (machine_name or "").lower()}
        if other in {"", "."}:
            return own == (machine_name or "").lower() or own in {".", ""}
        return own == other

    def __str__(self) -> str:  # noqa: D105 - logs must stay masked
        return self.masked

    def __repr__(self) -> str:  # noqa: D105
        return f"WindowsUser({self.masked!r})"


@dataclass
class RobotCredential:
    """A robot account together with its (never-rendered) password.

    The password lives in a :class:`~security.redaction.Secret` so that it can
    be zeroed as soon as it has been handed to FreeRDP.  Use the credential as
    a context manager to guarantee that::

        with credential_store.get_credential(user) as credential:
            rdp.connect(credential)
        # password bytes are zeroed here
    """

    user: WindowsUser
    secret: Secret = field(repr=False)
    #: Free-form, non-sensitive metadata (e.g. store backend, target name).
    metadata: "dict[str, Any]" = field(default_factory=dict)

    def __enter__(self) -> "RobotCredential":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        """Zero the password buffer."""
        self.secret.clear()

    @property
    def masked_user(self) -> str:
        return self.user.masked

    def to_public_dict(self) -> "dict[str, Any]":
        """Secret-free description, safe for logs and IPC."""
        return {
            "user": self.user.masked,
            "domain": self.user.domain,
            "metadata": dict(self.metadata),
        }

    def __repr__(self) -> str:  # noqa: D105
        return f"RobotCredential(user={self.user.masked!r}, secret=<hidden>)"

    __str__ = __repr__
