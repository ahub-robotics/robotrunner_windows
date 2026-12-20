"""Typed models describing Windows / Remote Desktop Services sessions."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Optional

from .credentials import WindowsUser, mask_account

__all__ = ["WtsConnectState", "SessionInfo", "SESSION_ID_NONE", "CONSOLE_STATION_NAMES"]

SESSION_ID_NONE = -1

#: Station names that identify the physical console rather than an RDP session.
CONSOLE_STATION_NAMES = frozenset({"console", "services"})


class WtsConnectState(IntEnum):
    """``WTS_CONNECTSTATE_CLASS`` -- see ``wtsapi32.h``."""

    ACTIVE = 0        # WTSActive       - user logged on and interacting
    CONNECTED = 1     # WTSConnected    - client connected, not logged on yet
    CONNECT_QUERY = 2  # WTSConnectQuery - in the process of connecting
    SHADOW = 3        # WTSShadow
    DISCONNECTED = 4  # WTSDisconnected - logged on but no client attached
    IDLE = 5          # WTSIdle         - waiting for a client
    LISTEN = 6        # WTSListen       - listener session
    RESET = 7         # WTSReset
    DOWN = 8          # WTSDown
    INIT = 9          # WTSInit

    @classmethod
    def from_value(cls, value: Any) -> "WtsConnectState":
        """Coerce an arbitrary integer into a state, defaulting to ``DOWN``."""
        try:
            return cls(int(value))
        except (TypeError, ValueError):
            return cls.DOWN

    @property
    def is_usable(self) -> bool:
        """States in which a logged-on user session exists."""
        return self in (WtsConnectState.ACTIVE, WtsConnectState.DISCONNECTED)


@dataclass(frozen=True)
class SessionInfo:
    """A snapshot of one Remote Desktop Services session.

    Populated exclusively from ``WTSEnumerateSessions`` /
    ``WTSQuerySessionInformation`` -- never from parsing localised ``quser``
    output.
    """

    session_id: int
    state: WtsConnectState
    station_name: str = ""
    username: str = ""
    domain: str = ""
    client_name: str = ""
    client_address: str = ""
    #: Extra, non-sensitive attributes captured by the session manager.
    attributes: "dict[str, Any]" = field(default_factory=dict, compare=False)

    # -- classification ----------------------------------------------------
    @property
    def is_active(self) -> bool:
        return self.state is WtsConnectState.ACTIVE

    @property
    def is_connected(self) -> bool:
        return self.state is WtsConnectState.CONNECTED

    @property
    def is_disconnected(self) -> bool:
        return self.state is WtsConnectState.DISCONNECTED

    @property
    def is_listener(self) -> bool:
        """The ``RDP-Tcp`` listener pseudo-session, which is never usable."""
        return (
            self.state is WtsConnectState.LISTEN
            or self.station_name.strip().lower() == "rdp-tcp"
        )

    @property
    def is_console(self) -> bool:
        return self.station_name.strip().lower() in CONSOLE_STATION_NAMES

    @property
    def is_session_zero(self) -> bool:
        return self.session_id == 0

    @property
    def has_user(self) -> bool:
        return bool(self.username.strip())

    @property
    def qualified_user(self) -> str:
        if not self.has_user:
            return ""
        return f"{self.domain or '.'}\\{self.username}"

    @property
    def user_key(self) -> str:
        """Lower-cased identity key; empty when no user is logged on."""
        if not self.has_user:
            return ""
        return f"{(self.domain or '.').lower()}\\{self.username.lower()}"

    @property
    def masked_user(self) -> str:
        if not self.has_user:
            return "<none>"
        return f"{self.domain or '.'}\\{mask_account(self.username)}"

    def belongs_to(self, user: WindowsUser, *, machine_name: Optional[str] = None) -> bool:
        """Return ``True`` when this session is logged on as *user*."""
        if not self.has_user:
            return False
        return user.matches(self.domain, self.username, machine_name=machine_name)

    # -- rendering ---------------------------------------------------------
    def to_public_dict(self) -> "dict[str, Any]":
        """Secret-free representation suitable for API responses and logs."""
        return {
            "session_id": self.session_id,
            "state": self.state.name,
            "state_value": int(self.state),
            "station_name": self.station_name,
            "user": self.masked_user,
            "domain": self.domain,
            "client_name": self.client_name,
            "is_console": self.is_console,
            "is_active": self.is_active,
        }

    def __str__(self) -> str:  # noqa: D105
        return (
            f"Session(id={self.session_id}, state={self.state.name}, "
            f"station={self.station_name!r}, user={self.masked_user})"
        )
