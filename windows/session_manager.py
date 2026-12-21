"""Remote Desktop Services session enumeration and lifecycle.

Everything here is built on ``WTSEnumerateSessions`` /
``WTSQuerySessionInformation``.  We never shell out to ``query user`` or
``quser``: their output is localised, column-truncated, and differs between
Windows Server releases.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from models.credentials import WindowsUser
from models.errors import (
    SessionDisconnectedError,
    SessionLookupError,
    SessionNotCreatedError,
    WindowsApiError,
)
from models.session import SessionInfo, WtsConnectState

from . import _win32 as w32
from . import win32_defs as defs

__all__ = ["SessionSnapshot", "SessionManager"]

logger = logging.getLogger("robot_runner.rdp.sessions")

#: Processes that indicate a usable interactive desktop is up.
_DEFAULT_SHELL = "explorer.exe"

#: Processes that always exist in a logged-on session; used as a weaker
#: readiness signal when the shell is intentionally disabled.
_SESSION_CORE_PROCESSES = frozenset({"csrss.exe", "winlogon.exe", "userinit.exe"})


@dataclass(frozen=True)
class SessionSnapshot:
    """An immutable point-in-time view of every session on the machine.

    Used to detect *new* sessions.  Comparing raw session-id sets is not
    enough: Windows recycles session ids, so a returning id may belong to a
    different user.  We therefore key on ``session_id -> user_key``.
    """

    taken_at: float
    sessions: "tuple[SessionInfo, ...]"

    @property
    def ids(self) -> "frozenset[int]":
        return frozenset(session.session_id for session in self.sessions)

    @property
    def user_by_id(self) -> "dict[int, str]":
        return {session.session_id: session.user_key for session in self.sessions}

    def get(self, session_id: int) -> Optional[SessionInfo]:
        for session in self.sessions:
            if session.session_id == session_id:
                return session
        return None


class SessionManager:
    """Enumerates, inspects and controls RDS sessions.

    All Win32 access goes through :mod:`windows._win32`, so the whole class is
    unit-testable by monkeypatching that module.
    """

    def __init__(
        self,
        *,
        machine_name: Optional[str] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        command_runner: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._run_command = command_runner
        self._machine_name = machine_name

    # -- machine identity --------------------------------------------------
    @property
    def machine_name(self) -> str:
        if self._machine_name is None:
            try:
                self._machine_name = w32.get_machine_name()
            except Exception:  # pragma: no cover - defensive
                self._machine_name = ""
        return self._machine_name

    # -- enumeration -------------------------------------------------------
    def list_sessions(self, *, include_listeners: bool = False) -> "list[SessionInfo]":
        """Return every session known to Remote Desktop Services."""
        try:
            raw_sessions = w32.enumerate_sessions()
        except WindowsApiError as exc:
            raise SessionLookupError(
                "could not enumerate Remote Desktop sessions",
                win32_code=exc.win32_code,
                win32_message=exc.win32_message,
                details=exc.details,
                cause=exc,
            ) from exc

        sessions: list[SessionInfo] = []
        for entry in raw_sessions:
            session = self._build_session_info(entry)
            if session.is_listener and not include_listeners:
                continue
            sessions.append(session)
        return sorted(sessions, key=lambda item: item.session_id)

    def _build_session_info(self, entry: Mapping[str, Any]) -> SessionInfo:
        session_id = int(entry["session_id"])
        state = WtsConnectState.from_value(entry.get("state"))
        station = str(entry.get("station_name") or "")

        username = self._safe_string(session_id, defs.WTSUserName)
        domain = self._safe_string(session_id, defs.WTSDomainName)
        client_name = self._safe_string(session_id, defs.WTSClientName)

        return SessionInfo(
            session_id=session_id,
            state=state,
            station_name=station,
            username=username,
            domain=domain,
            client_name=client_name,
        )

    @staticmethod
    def _safe_string(session_id: int, info_class: int) -> str:
        """Query one attribute, degrading to ``""`` rather than failing."""
        try:
            return w32.query_session_string(session_id, info_class).strip()
        except WindowsApiError:
            logger.debug(
                "session attribute unavailable",
                extra={"session_id": session_id, "info_class": info_class},
            )
            return ""

    def snapshot(self) -> SessionSnapshot:
        """Capture the current session table for later new-session detection."""
        return SessionSnapshot(taken_at=self._clock(), sessions=tuple(self.list_sessions()))

    def get_session(self, session_id: int) -> Optional[SessionInfo]:
        """Return a single session, or ``None`` when it no longer exists."""
        for session in self.list_sessions(include_listeners=True):
            if session.session_id == int(session_id):
                return session
        return None

    def refresh(self, session: SessionInfo) -> Optional[SessionInfo]:
        """Re-read a session, returning ``None`` if it disappeared."""
        return self.get_session(session.session_id)

    # -- user lookups ------------------------------------------------------
    def find_user_sessions(
        self,
        user: WindowsUser,
        *,
        states: Optional[Iterable[WtsConnectState]] = None,
    ) -> "list[SessionInfo]":
        """Return the sessions belonging to *user*, most usable first."""
        wanted = set(states) if states is not None else None
        matches = [
            session
            for session in self.list_sessions()
            if session.belongs_to(user, machine_name=self.machine_name)
            and (wanted is None or session.state in wanted)
        ]
        # Active sessions first, then disconnected, then the rest.

        def rank(session: SessionInfo) -> "tuple[int, int]":
            if session.is_active:
                return (0, session.session_id)
            if session.is_disconnected:
                return (1, session.session_id)
            return (2, session.session_id)

        return sorted(matches, key=rank)

    def find_reusable_session(self, user: WindowsUser) -> Optional[SessionInfo]:
        """Return an ``Active``/``Disconnected`` session for *user*, if any."""
        for session in self.find_user_sessions(user):
            if session.state.is_usable and not session.is_session_zero:
                return session
        return None

    # -- new session detection --------------------------------------------
    def detect_new_session(
        self,
        user: WindowsUser,
        previous: SessionSnapshot,
        current: Optional[SessionSnapshot] = None,
    ) -> Optional[SessionInfo]:
        """Return the session created for *user* since ``previous``.

        A session counts as *new* when either

        * its id was absent from the previous snapshot, or
        * its id existed but belonged to a different user (Windows recycles
          session ids aggressively, so this case is common on busy servers).
        """
        current = current or self.snapshot()
        before = previous.user_by_id
        candidates: list[SessionInfo] = []

        for session in current.sessions:
            if session.is_session_zero or session.is_listener:
                continue
            if not session.belongs_to(user, machine_name=self.machine_name):
                continue
            previous_user = before.get(session.session_id)
            if previous_user is None or previous_user != session.user_key:
                candidates.append(session)

        if not candidates:
            return None
        # Prefer an Active session over one that is still Connected/Init.
        candidates.sort(key=lambda s: (0 if s.is_active else 1, s.session_id))
        return candidates[0]

    def wait_for_new_session(
        self,
        user: WindowsUser,
        previous: SessionSnapshot,
        *,
        timeout: float,
        poll_interval: float = 1.0,
        on_poll: Optional[Callable[[], None]] = None,
    ) -> SessionInfo:
        """Block until a new session for *user* appears.

        ``on_poll`` is invoked before every poll and may raise to abort early --
        the orchestrator uses it to fail fast when FreeRDP dies during logon.
        """
        deadline = self._clock() + float(timeout)
        attempts = 0
        while True:
            if on_poll is not None:
                on_poll()
            attempts += 1
            found = self.detect_new_session(user, previous)
            if found is not None:
                logger.info(
                    "new session detected",
                    extra={
                        "event": "session.created",
                        "session_id": found.session_id,
                        "user": found.masked_user,
                        "state": found.state.name,
                        "attempts": attempts,
                    },
                )
                return found
            if self._clock() >= deadline:
                raise SessionNotCreatedError(
                    "no new Windows session appeared for the robot user "
                    "within the configured timeout",
                    details={
                        "user": user.masked,
                        "timeout_seconds": timeout,
                        "attempts": attempts,
                        "known_sessions": [
                            s.to_public_dict() for s in self.list_sessions()
                        ],
                    },
                )
            self._sleep(min(poll_interval, max(0.0, deadline - self._clock())))

    # -- readiness ---------------------------------------------------------
    def wait_until_active(
        self,
        session_id: int,
        *,
        timeout: float,
        poll_interval: float = 1.0,
        on_poll: Optional[Callable[[], None]] = None,
    ) -> SessionInfo:
        """Block until the session reports ``WTSActive``."""
        deadline = self._clock() + float(timeout)
        last_state: Optional[WtsConnectState] = None
        while True:
            if on_poll is not None:
                on_poll()
            session = self.get_session(session_id)
            if session is None:
                raise SessionDisconnectedError(
                    "the session disappeared while waiting for it to become active",
                    details={"session_id": session_id, "last_state":
                             last_state.name if last_state else None},
                )
            last_state = session.state
            if session.is_active:
                return session
            if session.state in (WtsConnectState.DOWN, WtsConnectState.RESET):
                raise SessionDisconnectedError(
                    "the session entered a terminal state while connecting",
                    details={"session_id": session_id, "state": session.state.name},
                )
            if self._clock() >= deadline:
                raise SessionNotCreatedError(
                    "the session did not become active within the timeout",
                    details={
                        "session_id": session_id,
                        "state": session.state.name,
                        "timeout_seconds": timeout,
                    },
                )
            self._sleep(min(poll_interval, max(0.0, deadline - self._clock())))

    def session_processes(self, session_id: int) -> "list[dict[str, object]]":
        """Return the processes running inside a session."""
        try:
            return w32.enumerate_session_processes(int(session_id))
        except WindowsApiError as exc:
            logger.debug("could not enumerate session processes: %s", exc)
            return []

    def has_process(self, session_id: int, process_name: str) -> bool:
        """Return ``True`` when *process_name* runs inside the session."""
        wanted = process_name.strip().lower()
        return any(
            str(process.get("name", "")).lower() == wanted
            for process in self.session_processes(session_id)
        )

    def user_token_available(self, session_id: int) -> bool:
        """Return ``True`` when ``WTSQueryUserToken`` succeeds for the session.

        This is the strongest signal that the user's logon is complete: the
        token only exists once ``winlogon`` has finished creating the session's
        security context.
        """
        token = None
        try:
            token = w32.query_user_token(int(session_id))
            return token is not None
        except WindowsApiError:
            return False
        finally:
            w32.close_handle(token)

    def wait_for_session_ready(
        self,
        session_id: int,
        *,
        timeout: float,
        poll_interval: float = 1.0,
        require_shell: bool = True,
        shell_process_name: str = _DEFAULT_SHELL,
        on_poll: Optional[Callable[[], None]] = None,
    ) -> SessionInfo:
        """Block until the session has a token and (optionally) a running shell.

        Launching the executor before the profile is loaded is the classic
        cause of a black desktop, missing ``%APPDATA%`` and Chrome's
        ``DevToolsActivePort file doesn't exist`` failure.
        """
        deadline = self._clock() + float(timeout)
        session = self.wait_until_active(
            session_id,
            timeout=max(0.0, deadline - self._clock()),
            poll_interval=poll_interval,
            on_poll=on_poll,
        )

        token_ready = False
        shell_ready = not require_shell
        while True:
            if on_poll is not None:
                on_poll()

            if not token_ready:
                token_ready = self.user_token_available(session_id)
            if token_ready and not shell_ready:
                shell_ready = self.has_process(session_id, shell_process_name)

            if token_ready and shell_ready:
                logger.info(
                    "session ready",
                    extra={
                        "event": "session.ready",
                        "session_id": session_id,
                        "shell_checked": require_shell,
                    },
                )
                return session

            refreshed = self.get_session(session_id)
            if refreshed is None:
                raise SessionDisconnectedError(
                    "the session disappeared while waiting for the user profile",
                    details={"session_id": session_id},
                )
            session = refreshed
            if not session.state.is_usable:
                raise SessionDisconnectedError(
                    "the session left a usable state while waiting for the profile",
                    details={"session_id": session_id, "state": session.state.name},
                )

            if self._clock() >= deadline:
                raise SessionNotCreatedError(
                    "the session did not finish loading the user profile in time",
                    details={
                        "session_id": session_id,
                        "user_token_available": token_ready,
                        "shell_running": shell_ready,
                        "shell_process_name": shell_process_name,
                        "timeout_seconds": timeout,
                        "hint": (
                            "check that the account may log on via Remote Desktop "
                            "and that its profile is not corrupt"
                        ),
                    },
                )
            self._sleep(min(poll_interval, max(0.0, deadline - self._clock())))

    # -- lifecycle ---------------------------------------------------------
    def disconnect(self, session_id: int, *, wait: bool = True,
                   timeout: Optional[float] = None) -> bool:
        """Disconnect a session, keeping the user logged on.

        Returns ``True`` when the session reached a disconnected state (or
        disappeared).
        """
        logger.info(
            "disconnecting session",
            extra={"event": "session.disconnect", "session_id": session_id},
        )
        try:
            w32.disconnect_session(int(session_id), wait)
        except WindowsApiError as exc:
            raise SessionLookupError(
                "could not disconnect the session",
                win32_code=exc.win32_code,
                win32_message=exc.win32_message,
                details={"session_id": session_id},
                cause=exc,
            ) from exc
        if timeout is None:
            return True
        return self._wait_for_state(
            session_id,
            timeout=timeout,
            accept=lambda s: s is None or s.is_disconnected or not s.has_user,
        )

    def attach_to_console(self, session_id: int, *, timeout: float,
                          poll_interval: float = 0.5,
                          on_poll: Optional[Callable[[], None]] = None) -> SessionInfo:
        """Move a session to the physical console (``tscon <id> /dest:console``).

        Must run as LocalSystem, which needs no password. The RDP client that
        held the session is disconnected. Returns the session once it is
        attached to the console and active.
        """
        import os
        import subprocess

        self.assert_not_session_zero(session_id)
        tscon = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                             "System32", "tscon.exe")
        runner = self._run_command or subprocess.run
        logger.info(
            "attaching session to the console",
            extra={"event": "session.attach_console", "session_id": session_id},
        )
        result = runner([tscon, str(int(session_id)), "/dest:console"],
                        capture_output=True, text=True, timeout=30, check=False)
        if getattr(result, "returncode", 1) != 0:
            raise SessionLookupError(
                "tscon could not move the session to the console",
                details={
                    "session_id": session_id,
                    "exit_code": getattr(result, "returncode", None),
                    "output": ((getattr(result, "stdout", "") or "")
                               + (getattr(result, "stderr", "") or "")).strip()[:500],
                },
            )
        deadline = self._clock() + float(timeout)
        while True:
            if on_poll is not None:
                on_poll()
            session = self.get_session(session_id)
            if session is not None and session.is_console and session.is_active:
                return session
            if self._clock() >= deadline:
                raise SessionLookupError(
                    "the session did not become active on the console in time",
                    details={
                        "session_id": session_id,
                        "timeout_seconds": timeout,
                        "station": session.station_name if session else None,
                        "state": session.state.name if session else None,
                    },
                )
            self._sleep(min(poll_interval, max(0.0, deadline - self._clock())))

    def logoff(self, session_id: int, *, wait: bool = True,
               timeout: Optional[float] = None) -> bool:
        """Log the session off. Returns ``True`` once it is gone."""
        logger.info(
            "logging off session",
            extra={"event": "session.logoff", "session_id": session_id},
        )
        try:
            w32.logoff_session(int(session_id), wait)
        except WindowsApiError as exc:
            raise SessionLookupError(
                "could not log off the session",
                win32_code=exc.win32_code,
                win32_message=exc.win32_message,
                details={"session_id": session_id},
                cause=exc,
            ) from exc
        if timeout is None:
            return True
        return self._wait_for_state(
            session_id,
            timeout=timeout,
            accept=lambda s: s is None or not s.has_user,
        )

    def _wait_for_state(
        self,
        session_id: int,
        *,
        timeout: float,
        accept: Callable[[Optional[SessionInfo]], bool],
        poll_interval: float = 0.5,
    ) -> bool:
        deadline = self._clock() + float(timeout)
        while True:
            if accept(self.get_session(session_id)):
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(min(poll_interval, max(0.0, deadline - self._clock())))

    # -- guards ------------------------------------------------------------
    def assert_not_session_zero(self, session_id: int) -> None:
        """Refuse to run UI automation in session 0."""
        if int(session_id) == 0:
            raise SessionLookupError(
                "refusing to run UI automation in session 0; "
                "session 0 is non-interactive on Windows Vista and later",
                details={"session_id": session_id},
            )

    def sessions_running_ui_jobs(
        self, session_ids: Sequence[int], marker_process: str
    ) -> "list[int]":
        """Return the subset of *session_ids* already running *marker_process*."""
        return [
            session_id
            for session_id in session_ids
            if self.has_process(session_id, marker_process)
        ]
