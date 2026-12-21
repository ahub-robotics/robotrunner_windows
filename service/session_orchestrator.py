"""``RobotSessionManager`` -- the public API of the RDP session subsystem.

Implements the execution flow end to end::

    validate -> lock user -> resolve session (reuse|fail|recreate)
             -> FreeRDP connect -> wait for a NEW session -> wait until Active
             -> wait for profile/shell -> CreateProcessAsUser(executor)
             -> named pipe handshake -> supervise -> completion policy
             -> cleanup (processes, handles, pipes, secrets)

Usage::

    manager = RobotSessionManager(config)
    execution = manager.start_execution(
        windows_user=r"MACHINE\\robot01",
        command=[r"C:\\RobotRunner\\.venv\\Scripts\\python.exe",
                 r"C:\\Robots\\invoice_robot\\main.py"],
        arguments={"execution_id": "abc-123"},
    )
    result = execution.wait(timeout=3600)
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any, Callable, Mapping, Optional, Sequence

from models.config import (
    CompletionPolicy,
    ExistingSessionPolicy,
    RunnerConfig,
)
from models.credentials import WindowsUser
from models.errors import (
    ConfigurationError,
    ExecutionCancelledError,
    ExecutionTimeoutError,
    ExecutorHeartbeatTimeoutError,
    ExecutorStartError,
    IpcError,
    RdpError,
    RdpUnavailableError,
    RobotRunnerError,
    SessionAlreadyInUseError,
    SessionDisconnectedError,
    SessionNotCreatedError,
)
from models.execution import (
    ExecutionRequest,
    ExecutionResult,
    ExecutionState,
    ExecutionStatus,
    SerializedException,
)
from models.session import SessionInfo
from security.credential_store import CredentialStore, create_credential_store

from .locks import LockManager
from .logging_setup import get_logger, log_event
from .state_store import ExecutionStateStore

__all__ = ["Execution", "RobotSessionManager"]

logger = get_logger("orchestrator")


class _Cancelled(Exception):
    """Internal signal: the operator cancelled this execution."""


class Execution:
    """Handle for one in-flight execution."""

    def __init__(self, manager: "RobotSessionManager", request: ExecutionRequest,
                 state: ExecutionState) -> None:
        self._manager = manager
        self._request = request
        self._state = state
        self._result: Optional[ExecutionResult] = None
        self._done = threading.Event()
        self._cancel_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    # -- identity ----------------------------------------------------------
    @property
    def execution_id(self) -> str:
        return self._request.execution_id

    @property
    def request(self) -> ExecutionRequest:
        return self._request

    @property
    def state(self) -> ExecutionState:
        return self._state

    @property
    def status(self) -> ExecutionStatus:
        return self._state.status

    @property
    def session_id(self) -> Optional[int]:
        return self._state.session_id

    @property
    def cancel_requested(self) -> bool:
        return self._cancel_event.is_set()

    # -- control -----------------------------------------------------------
    def wait(self, timeout: Optional[float] = None) -> ExecutionResult:
        """Block until the execution finishes and return its result.

        Raises :class:`~models.errors.ExecutionTimeoutError` if *timeout*
        elapses first; the execution keeps running.
        """
        if not self._done.wait(timeout=timeout):
            raise ExecutionTimeoutError(
                "timed out waiting for the execution to finish",
                details={
                    "execution_id": self.execution_id,
                    "timeout_seconds": timeout,
                    "status": self._state.status.value,
                },
            )
        with self._lock:
            assert self._result is not None  # set before _done is signalled
            return self._result

    def cancel(self, *, reason: str = "cancelled by operator",
               timeout: Optional[float] = None) -> bool:
        """Request cancellation. Returns ``True`` once the execution stopped."""
        self._cancel_event.set()
        self._manager._request_cancel(self.execution_id, reason)
        if timeout is None:
            return self._done.is_set()
        return self._done.wait(timeout=timeout)

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def result_or_none(self) -> Optional[ExecutionResult]:
        with self._lock:
            return self._result

    # -- internal ----------------------------------------------------------
    def _finish(self, result: ExecutionResult) -> None:
        with self._lock:
            self._result = result
        self._done.set()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<Execution {self.execution_id} status={self._state.status.value} "
            f"session={self._state.session_id}>"
        )


class RobotSessionManager:
    """Creates, supervises and tears down unattended RDP sessions."""

    def __init__(
        self,
        config: RunnerConfig,
        *,
        credential_store: Optional[CredentialStore] = None,
        session_manager: Optional[Any] = None,
        rdp_manager_factory: Optional[Callable[..., Any]] = None,
        process_launcher: Optional[Any] = None,
        pipe_server_factory: Optional[Callable[..., Any]] = None,
        state_store: Optional[ExecutionStateStore] = None,
        lock_manager: Optional[LockManager] = None,
        allow_development_certificate_bypass: bool = False,
    ) -> None:
        self.config = config
        self._allow_dev_bypass = allow_development_certificate_bypass

        self._credential_store = credential_store
        self._session_manager = session_manager
        self._process_launcher = process_launcher
        self._rdp_manager_factory = rdp_manager_factory
        self._pipe_server_factory = pipe_server_factory

        self._state_store = state_store or ExecutionStateStore(
            config.state.directory, retention_seconds=config.state.retention_seconds
        )
        self._locks = lock_manager or LockManager(
            config.state.lock_directory,
            stale_lock_seconds=config.state.stale_lock_seconds,
        )

        self._executions: dict[str, Execution] = {}
        self._cancel_flags: dict[str, str] = {}
        self._registry_lock = threading.Lock()
        #: Serialises "close every user session + open the robot's" across all
        #: robot accounts, so one execution cannot log off a session another
        #: one is still setting up (sessions.close_all_user_sessions).
        self._session_setup_lock = threading.Lock()
        #: There is a single physical console: one attached robot at a time.
        self._console_lock = threading.Lock()
        self._shutdown = threading.Event()
        self._concurrency = threading.Semaphore(
            config.service.max_concurrent_executions
        )

    # -- lazily created collaborators -------------------------------------
    @property
    def credential_store(self) -> CredentialStore:
        if self._credential_store is None:
            self._credential_store = create_credential_store(self.config.credentials)
        return self._credential_store

    @property
    def sessions(self) -> Any:
        if self._session_manager is None:
            from windows.session_manager import SessionManager

            self._session_manager = SessionManager()
        return self._session_manager

    @property
    def launcher(self) -> Any:
        if self._process_launcher is None:
            from windows.process_launcher import ProcessLauncher

            self._process_launcher = ProcessLauncher()
        return self._process_launcher

    def _new_rdp_manager(self) -> Any:
        if self._rdp_manager_factory is not None:
            return self._rdp_manager_factory()
        from rdp.local_rdp_manager import LocalRdpManager

        return LocalRdpManager(
            self.config.rdp,
            allow_development_certificate_bypass=self._allow_dev_bypass,
        )

    def _new_pipe_server(self, pipe_name: str, allowed_sids: Sequence[str]) -> Any:
        if self._pipe_server_factory is not None:
            return self._pipe_server_factory(pipe_name, allowed_sids)
        from ipc.named_pipe import NamedPipeServer

        return NamedPipeServer(pipe_name, allowed_sids=list(allowed_sids))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def start_execution(
        self,
        windows_user: "str | WindowsUser",
        command: Sequence[str],
        arguments: Optional[Mapping[str, Any]] = None,
        *,
        execution_id: Optional[str] = None,
        working_directory: Optional[str] = None,
        environment: Optional[Mapping[str, str]] = None,
        timeout_seconds: Optional[float] = None,
        existing_session_policy: Optional[str] = None,
        completion_policy: Optional[str] = None,
        ui_job: bool = True,
        labels: Optional[Mapping[str, str]] = None,
    ) -> Execution:
        """Start a job in an unattended RDP session and return its handle."""
        if self._shutdown.is_set():
            raise RobotRunnerError("the session manager is shutting down")

        request = ExecutionRequest(
            windows_user=WindowsUser.parse(windows_user),
            command=tuple(command),
            execution_id=execution_id or (arguments or {}).get("execution_id")
            or str(uuid.uuid4()),
            arguments=dict(arguments or {}),
            working_directory=working_directory,
            environment=dict(environment or {}),
            timeout_seconds=timeout_seconds,
            existing_session_policy=existing_session_policy,
            completion_policy=completion_policy,
            ui_job=ui_job,
            labels=dict(labels or {}),
        )

        state = ExecutionState(
            execution_id=request.execution_id,
            user_key=request.windows_user.key,
            masked_user=request.windows_user.masked,
        )
        execution = Execution(self, request, state)

        with self._registry_lock:
            if request.execution_id in self._executions:
                raise SessionAlreadyInUseError(
                    "an execution with this id is already running",
                    details={"execution_id": request.execution_id},
                )
            self._executions[request.execution_id] = execution

        self._state_store.save(state)
        log_event(
            logger, "execution.accepted",
            "execution accepted",
            execution_id=request.execution_id,
            user=request.windows_user.masked,
            status=state.status.value,
            detail=request.to_public_dict(),
        )

        thread = threading.Thread(
            target=self._run_execution,
            args=(execution,),
            name=f"rdp-exec-{request.execution_id[:12]}",
            daemon=True,
        )
        execution._thread = thread
        thread.start()
        return execution

    def get_execution_status(self, execution_id: str) -> Optional[dict]:
        """Return the public state of an execution (live or persisted)."""
        with self._registry_lock:
            execution = self._executions.get(execution_id)
        if execution is not None:
            return execution.state.to_public_dict()
        state = self._state_store.load(execution_id)
        return state.to_public_dict() if state else None

    def get_execution(self, execution_id: str) -> Optional[Execution]:
        with self._registry_lock:
            return self._executions.get(execution_id)

    def list_executions(self) -> "list[dict]":
        with self._registry_lock:
            live = [item.state.to_public_dict() for item in self._executions.values()]
        seen = {item["execution_id"] for item in live}
        for state in self._state_store.load_all():
            if state.execution_id not in seen:
                live.append(state.to_public_dict())
        return live

    def list_sessions(self) -> "list[dict]":
        """Enumerate every Windows session (public, secret-free view)."""
        return [session.to_public_dict() for session in self.sessions.list_sessions()]

    def disconnect(self, session_id: int) -> bool:
        """Disconnect a session, keeping the user logged on."""
        self._assert_may_manage(session_id, "disconnect")
        return self.sessions.disconnect(
            session_id,
            timeout=self.config.sessions.session_teardown_timeout_seconds,
        )

    def logoff(self, session_id: int) -> bool:
        """Log a session off."""
        self._assert_may_manage(session_id, "logoff")
        return self.sessions.logoff(
            session_id,
            timeout=self.config.sessions.session_teardown_timeout_seconds,
        )

    def shutdown(self, timeout: Optional[float] = None) -> bool:
        """Cancel every running execution and wait for the workers to finish."""
        self._shutdown.set()
        timeout = timeout if timeout is not None \
            else self.config.service.shutdown_timeout_seconds
        with self._registry_lock:
            executions = list(self._executions.values())

        for execution in executions:
            execution.cancel(reason="service shutting down")

        deadline = time.monotonic() + float(timeout)
        for execution in executions:
            remaining = max(0.0, deadline - time.monotonic())
            execution._done.wait(timeout=remaining)

        still_running = [e.execution_id for e in executions if not e.done]
        if still_running:
            log_event(
                logger, "service.shutdown_incomplete",
                "some executions did not stop in time",
                level=logging.WARNING,
                detail={"executions": still_running},
            )
        return not still_running

    def recover_after_restart(self) -> "dict[str, Any]":
        """Reclaim abandoned locks and flag interrupted executions."""
        reclaimed = self._locks.recover_stale_locks()
        interrupted = self._state_store.mark_interrupted()
        purged = self._state_store.purge_expired()
        summary = {
            "reclaimed_locks": reclaimed,
            "interrupted_executions": [s.execution_id for s in interrupted],
            "purged_records": purged,
        }
        log_event(
            logger, "service.recovered", "recovery completed after restart",
            detail=summary,
        )
        return summary

    # ------------------------------------------------------------------
    # Guards
    # ------------------------------------------------------------------
    def _assert_may_manage(self, session_id: int, operation: str) -> None:
        """Refuse to touch a session Robot Runner did not create or adopt."""
        if not self.config.sessions.manage_only_owned_sessions:
            return
        owned = {
            state.session_id
            for state in self._state_store.load_all()
            if state.session_created_by_runner and state.session_id is not None
        }
        with self._registry_lock:
            owned |= {
                execution.state.session_id
                for execution in self._executions.values()
                if execution.state.session_created_by_runner
                and execution.state.session_id is not None
            }
        if int(session_id) not in owned:
            raise SessionAlreadyInUseError(
                f"refusing to {operation} a session Robot Runner did not create; "
                f"set sessions.manage_only_owned_sessions=false to override",
                details={"session_id": session_id, "owned_sessions": sorted(owned)},
            )

    def _request_cancel(self, execution_id: str, reason: str) -> None:
        with self._registry_lock:
            self._cancel_flags[execution_id] = reason

    def _cancel_reason(self, execution_id: str) -> Optional[str]:
        with self._registry_lock:
            return self._cancel_flags.get(execution_id)

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------
    def _run_execution(self, execution: Execution) -> None:
        request = execution.request
        state = execution.state
        started = time.monotonic()
        result: Optional[ExecutionResult] = None

        acquired = self._concurrency.acquire(timeout=5.0)
        if not acquired:
            result = self._failure_result(
                execution,
                RobotRunnerError(
                    "the service is at its concurrency limit",
                    details={"limit": self.config.service.max_concurrent_executions},
                ),
                ExecutionStatus.FAILED,
            )
            self._complete(execution, result)
            return

        try:
            user_lock = self._locks.user_key(request.windows_user.key)
            state.touch(ExecutionStatus.ACQUIRING_LOCK)
            self._state_store.save(state)
            with self._locks.acquire(
                user_lock,
                execution_id=request.execution_id,
                timeout=0.0,
                description=(
                    "another execution is already using this robot account; "
                    "each robot user may run one unattended session at a time"
                ),
            ):
                result = self._execute_locked(execution)
        except SessionAlreadyInUseError as exc:
            result = self._failure_result(execution, exc, ExecutionStatus.FAILED)
        except _Cancelled:
            result = self._cancelled_result(execution)
        except RobotRunnerError as exc:
            result = self._failure_result(execution, exc, ExecutionStatus.FAILED)
        except Exception as exc:  # noqa: BLE001 - never let a worker die silently
            result = self._failure_result(execution, exc, ExecutionStatus.FAILED)
        finally:
            self._concurrency.release()
            if result is None:  # pragma: no cover - defensive
                result = self._failure_result(
                    execution,
                    RobotRunnerError("the execution ended without a result"),
                    ExecutionStatus.FAILED,
                )
            result.duration_seconds = result.duration_seconds or (
                time.monotonic() - started
            )
            self._complete(execution, result)

    # -- the flow ----------------------------------------------------------
    def _execute_locked(self, execution: Execution) -> ExecutionResult:
        request = execution.request
        state = execution.state
        sessions_config = self.config.sessions

        rdp_manager: Optional[Any] = None
        connection: Optional[Any] = None
        pipe_server: Optional[Any] = None
        endpoint: Optional[Any] = None
        launched: Optional[Any] = None
        session_lock_context: Optional[Any] = None
        console_held = False
        settle_after_robot = 0

        # Step 2: validate.
        state.touch(ExecutionStatus.VALIDATING)
        self._state_store.save(state)
        self._validate_request(request)
        self._check_cancel(execution)

        try:
            if sessions_config.attach_to_console:
                # Reject up front rather than queueing behind a job that may
                # run for an hour; the console can show only one desktop.
                if not self._console_lock.acquire(blocking=False):
                    raise SessionAlreadyInUseError(
                        "another robot is already running on the console "
                        "(sessions.attach_to_console allows one at a time)",
                        details={"execution_id": request.execution_id},
                    )
                console_held = True

            # Steps 4-5: enumerate and apply the existing-session policy.
            state.touch(ExecutionStatus.RESOLVING_SESSION)
            self._state_store.save(state)
            session, created = self._resolve_session(execution)
            state.session_id = session.session_id
            state.session_created_by_runner = created
            self._state_store.save(state)

            if created:
                # `_resolve_session` returns the live FreeRDP connection through
                # the execution's scratch attribute when it created one.
                connection = getattr(execution, "_rdp_connection", None)
                rdp_manager = getattr(execution, "_rdp_manager", None)
                state.freerdp_pid = connection.pid if connection else None
                state.freerdp_owned = connection is not None
                self._state_store.save(state)

            # Step 3: one UI job per session.
            session_lock_context = self._acquire_session_lock(execution, session)

            # Steps 8-9: active + profile/shell ready.
            self._check_cancel(execution)
            state.touch(ExecutionStatus.WAITING_FOR_PROFILE)
            self._state_store.save(state)
            self.sessions.assert_not_session_zero(session.session_id)
            self.sessions.wait_for_session_ready(
                session.session_id,
                timeout=sessions_config.session_ready_timeout_seconds,
                poll_interval=sessions_config.poll_interval_seconds,
                require_shell=sessions_config.require_shell,
                shell_process_name=sessions_config.shell_process_name,
                on_poll=lambda: self._poll_guard(execution, rdp_manager, connection),
            )

            if sessions_config.attach_to_console:
                connection = self._attach_to_console(
                    execution, session, rdp_manager, connection)
                self._settle_on_console(execution, session.session_id,
                                        "before_robot")

            # Steps 10-11: launch the executor and shake hands over the pipe.
            self._check_cancel(execution)
            state.touch(ExecutionStatus.STARTING_EXECUTOR)
            self._state_store.save(state)
            pipe_server, endpoint, launched = self._start_executor(execution, session)
            state.executor_pid = launched.pid
            state.pipe_name = pipe_server.name
            self._state_store.save(state)
            if sessions_config.attach_to_console:
                # The robot is on screen: let it be seen before the logoff.
                settle_after_robot = sessions_config.console_settle_seconds

            # Step 12: supervise.
            state.touch(ExecutionStatus.RUNNING)
            self._state_store.save(state)
            return self._supervise(execution, endpoint, launched, connection,
                                   rdp_manager, session)
        finally:
            # Step 15: clean up processes, handles, pipes and secrets.
            self._teardown(execution, endpoint, pipe_server, launched,
                           connection, rdp_manager, session_lock_context,
                           settle_seconds=settle_after_robot)
            if console_held:
                self._console_lock.release()

    def _attach_to_console(self, execution: Execution, session: SessionInfo,
                           rdp_manager: Optional[Any],
                           connection: Optional[Any]) -> Optional[Any]:
        """Move the ready session to the physical console.

        Returns the FreeRDP connection to keep supervising, which is ``None``
        afterwards: tscon disconnects the client, so from here on the session
        is watched by id only and a closed FreeRDP is not a failure.
        """
        request = execution.request
        sessions_config = self.config.sessions
        self._check_cancel(execution)
        attached = self.sessions.attach_to_console(
            session.session_id,
            timeout=sessions_config.session_appear_timeout_seconds,
            poll_interval=sessions_config.poll_interval_seconds,
            on_poll=lambda: self._check_cancel(execution),
        )
        log_event(
            logger, "session.attached_to_console",
            "the robot session is now on the physical console",
            execution_id=request.execution_id,
            session_id=session.session_id,
            user=attached.masked_user,
            detail={"station": attached.station_name, "state": attached.state.name},
        )
        if connection is not None:
            try:
                connection.terminate(
                    grace_seconds=self.config.rdp.terminate_grace_seconds)
            except Exception:  # noqa: BLE001 - it is expected to be gone already
                pass
            finally:
                self._safely(connection.close)
        for attribute in ("_rdp_connection",):
            if hasattr(execution, attribute):
                setattr(execution, attribute, None)
        return None

    def _settle_on_console(self, execution: Execution, session_id: int,
                           phase: str, seconds: Optional[int] = None) -> None:
        """Pause so a remote viewer can follow the console session switch.

        Raises ``_Cancelled`` as soon as the execution is cancelled or the
        service stops; ``seconds`` defaults to ``sessions.console_settle_seconds``.
        """
        if seconds is None:
            seconds = self.config.sessions.console_settle_seconds
        if seconds <= 0:
            return
        log_event(
            logger, "session.console_settle",
            "pausing on the console so a remote viewer can follow",
            execution_id=execution.execution_id, session_id=session_id,
            detail={"phase": phase, "seconds": seconds},
        )
        deadline = time.monotonic() + seconds
        while True:
            self._check_cancel(execution)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._shutdown.wait(min(remaining, 0.5))
        log_event(
            logger, "session.console_settle_done", "console pause finished",
            execution_id=execution.execution_id, session_id=session_id,
            detail={"phase": phase},
        )

    # -- step 2 ------------------------------------------------------------
    def _validate_request(self, request: ExecutionRequest) -> None:
        request.validate()
        executor_config = self.config.executor
        if not request.command:
            raise ConfigurationError("the command is empty",
                                     details={"execution_id": request.execution_id})
        if not executor_config.script.strip():
            raise ConfigurationError("executor.script is not configured")
        if not executor_config.python_executable.strip():
            raise ConfigurationError("executor.python_executable is not configured")
        # The arguments travel to the executor as JSON and are logged there, so
        # reject anything that smells like a secret before it leaves the service.
        from security.redaction import is_secret_key

        for key in request.arguments:
            if is_secret_key(key):
                raise ConfigurationError(
                    "execution arguments must not carry secrets; use the "
                    "credential store instead",
                    details={"execution_id": request.execution_id, "argument": key},
                )

    # -- steps 4-7 ---------------------------------------------------------
    def _resolve_session(self, execution: Execution) -> "tuple[SessionInfo, bool]":
        """Return ``(session, created_by_us)`` applying the configured policy."""
        if not self.config.sessions.close_all_user_sessions:
            return self._resolve_session_unlocked(execution)
        with self._session_setup_lock:
            request = execution.request
            policy = ExistingSessionPolicy(
                request.existing_session_policy
                or self.config.sessions.existing_session_policy
            )
            existing = self.sessions.find_reusable_session(request.windows_user)
            if existing is not None and policy is ExistingSessionPolicy.FAIL:
                # 'fail' wins over the bulk logoff: refuse before touching anything.
                self._resolve_session_unlocked(execution, existing=existing)
            # With close_all the robot's own old session is closed as well, so
            # 'reuse' and 'recreate' both end up with a fresh session.
            self._close_all_user_sessions(execution)
            session, created = self._resolve_session_unlocked(execution)
            # Publish the id before releasing the lock so a concurrent
            # close-all sees this session as busy.
            execution.state.session_id = session.session_id
            return session, created

    def _resolve_session_unlocked(
        self, execution: Execution, *, existing: Optional[SessionInfo] = None
    ) -> "tuple[SessionInfo, bool]":
        request = execution.request
        policy = ExistingSessionPolicy(
            request.existing_session_policy
            or self.config.sessions.existing_session_policy
        )
        if existing is None:
            existing = self.sessions.find_reusable_session(request.windows_user)

        if existing is not None:
            log_event(
                logger, "session.existing_found",
                "an existing session was found for the robot user",
                execution_id=request.execution_id,
                session_id=existing.session_id,
                user=request.windows_user.masked,
                detail={"policy": policy.value, "state": existing.state.name},
            )
            if policy is ExistingSessionPolicy.FAIL:
                raise SessionAlreadyInUseError(
                    "the robot user already has a Windows session and the "
                    "existing_session_policy is 'fail'",
                    details={
                        "user": request.windows_user.masked,
                        "session_id": existing.session_id,
                        "state": existing.state.name,
                    },
                )
            if policy is ExistingSessionPolicy.REUSE:
                if existing.is_disconnected:
                    # A disconnected session has no RDP client attached; the
                    # desktop still exists but is not being rendered. Reconnect
                    # so UI automation has a live console.
                    log_event(
                        logger, "session.reconnecting",
                        "reconnecting to a disconnected session",
                        execution_id=request.execution_id,
                        session_id=existing.session_id,
                    )
                    return self._create_session(execution, reconnect_to=existing)
                return existing, False
            if policy is ExistingSessionPolicy.RECREATE:
                log_event(
                    logger, "session.recreating",
                    "logging off the existing session before recreating it",
                    execution_id=request.execution_id,
                    session_id=existing.session_id,
                )
                self.sessions.logoff(
                    existing.session_id,
                    timeout=self.config.sessions.session_teardown_timeout_seconds,
                )

        return self._create_session(execution)

    def _close_all_user_sessions(self, execution: Execution) -> None:
        """Log off every interactive user session before opening the robot's.

        Enabled by ``sessions.close_all_user_sessions``. Without the RDS role
        Windows Server allows only two concurrent sessions, so whoever is
        logged on (any account, active or disconnected, the physical console
        included) is logged off and the robot gets a fresh session. Never
        touched: session 0, RDP listeners, sessions without a user, and
        sessions of executions of this runner that are still in flight.
        Blocks until the sessions are gone, checking for cancellation while it
        waits; raises :class:`SessionAlreadyInUseError` if one refuses to go,
        rather than starting a session that cannot fit.
        """
        request = execution.request
        teardown = self.config.sessions.session_teardown_timeout_seconds
        poll = self.config.sessions.poll_interval_seconds
        with self._registry_lock:
            busy = {
                other.state.session_id
                for other in self._executions.values()
                if other.execution_id != execution.execution_id
                and other.state.session_id is not None
                and not other.state.status.is_terminal
            }

        targets = [
            session for session in self.sessions.list_sessions()
            if not session.is_session_zero
            and not session.is_listener
            and session.has_user
            and session.session_id not in busy
        ]
        log_event(
            logger, "session.close_all.start",
            "closing every interactive user session before opening the robot session",
            execution_id=request.execution_id,
            detail={
                "count": len(targets),
                "sessions": [
                    {"session_id": s.session_id, "user": s.masked_user,
                     "state": s.state.name}
                    for s in targets
                ],
                "skipped_in_use_by_other_executions": sorted(busy),
            },
        )

        def identity(item: SessionInfo) -> "tuple[int, str]":
            return item.session_id, item.user_key

        pending: dict[int, SessionInfo] = {}
        for session in targets:
            self._check_cancel(execution)
            # Session ids are recycled: confirm the id still belongs to the
            # user we listed before logging it off.
            current = {s.session_id: s for s in self.sessions.list_sessions()}
            live = current.get(session.session_id)
            if live is None or not live.has_user or identity(live) != identity(session):
                log_event(
                    logger, "session.close_all.skipped",
                    "the session ended or changed owner before its logoff",
                    execution_id=request.execution_id,
                    session_id=session.session_id,
                )
                continue
            log_event(
                logger, "session.close_all.logoff",
                "logging off an existing user session",
                execution_id=request.execution_id,
                session_id=session.session_id,
                user=session.masked_user,
                detail={"state": session.state.name},
            )
            try:
                # Asynchronous request; the wait below can be cancelled.
                self.sessions.logoff(session.session_id, wait=False, timeout=None)
            except RobotRunnerError as exc:
                # It may have ended on its own meanwhile; the wait decides.
                log_event(
                    logger, "session.close_all.logoff_error",
                    "logoff of an existing user session reported an error",
                    level=logging.WARNING,
                    execution_id=request.execution_id,
                    session_id=session.session_id,
                    detail={"error": str(exc)},
                )
            pending[session.session_id] = session

        deadline = time.monotonic() + teardown
        stuck: list[int] = []
        while pending:
            self._check_cancel(execution)
            current = {s.session_id: s for s in self.sessions.list_sessions()}
            for sid, session in list(pending.items()):
                live = current.get(sid)
                if live is None or not live.has_user or identity(live) != identity(session):
                    del pending[sid]
            if not pending:
                break
            if time.monotonic() >= deadline:
                stuck = sorted(pending)
                break
            time.sleep(poll)

        if stuck:
            raise SessionAlreadyInUseError(
                "close_all_user_sessions is enabled but some user sessions did "
                "not log off in time",
                details={"session_ids": stuck, "timeout_seconds": teardown},
            )
        log_event(
            logger, "session.close_all.done",
            "all interactive user sessions are closed",
            execution_id=request.execution_id,
            detail={"closed": [s.session_id for s in targets]},
        )

    def _create_session(
        self, execution: Execution, *, reconnect_to: Optional[SessionInfo] = None
    ) -> "tuple[SessionInfo, bool]":
        """Start FreeRDP locally and wait for the resulting session."""
        request = execution.request
        state = execution.state
        sessions_config = self.config.sessions

        state.touch(ExecutionStatus.CONNECTING_RDP)
        self._state_store.save(state)

        rdp_manager = self._new_rdp_manager()
        before = self.sessions.snapshot()

        attempts = int(self.config.rdp.reconnect_attempts) + 1 \
            if self.config.rdp.auto_reconnect else 1
        last_error: Optional[Exception] = None

        for attempt in range(1, attempts + 1):
            state.attempts = attempt
            self._check_cancel(execution)
            credential = self.credential_store.get_credential(request.windows_user)
            connection = None
            try:
                # The secret is zeroed as soon as FreeRDP has consumed it.
                with credential:
                    connection = rdp_manager.connect(credential)
                log_event(
                    logger, "rdp.started", "FreeRDP started",
                    execution_id=request.execution_id,
                    user=request.windows_user.masked,
                    freerdp_pid=connection.pid,
                    detail={"attempt": attempt, "endpoint": connection.endpoint},
                )

                state.freerdp_pid = connection.pid
                state.touch(ExecutionStatus.WAITING_FOR_SESSION)
                self._state_store.save(state)

                if reconnect_to is not None:
                    session = self.sessions.wait_until_active(
                        reconnect_to.session_id,
                        timeout=sessions_config.session_appear_timeout_seconds,
                        poll_interval=sessions_config.poll_interval_seconds,
                        on_poll=lambda: self._poll_guard(
                            execution, rdp_manager, connection
                        ),
                    )
                else:
                    session = self.sessions.wait_for_new_session(
                        request.windows_user,
                        before,
                        timeout=sessions_config.session_appear_timeout_seconds,
                        poll_interval=sessions_config.poll_interval_seconds,
                        on_poll=lambda: self._poll_guard(
                            execution, rdp_manager, connection
                        ),
                    )

                execution._rdp_connection = connection  # type: ignore[attr-defined]
                execution._rdp_manager = rdp_manager  # type: ignore[attr-defined]
                return session, True

            except (RdpError, SessionNotCreatedError, SessionDisconnectedError) as exc:
                last_error = exc
                if connection is not None:
                    connection.close()
                log_event(
                    logger, "rdp.attempt_failed",
                    "the RDP connection attempt failed",
                    level=logging.WARNING,
                    execution_id=request.execution_id,
                    user=request.windows_user.masked,
                    error_code=getattr(exc, "code", None),
                    detail={"attempt": attempt, "attempts": attempts,
                            "error": str(exc)},
                )
                # Authentication and licensing failures never fix themselves.
                from models.errors import (
                    RdpAuthenticationError,
                    RdpCertificateError,
                    RdpLicensingError,
                )

                if isinstance(exc, (RdpAuthenticationError, RdpCertificateError,
                                    RdpLicensingError)):
                    raise
                if attempt >= attempts:
                    raise
                time.sleep(self.config.rdp.reconnect_backoff_seconds)

        raise last_error or RdpUnavailableError(  # pragma: no cover - defensive
            "the RDP session could not be created"
        )

    # -- step 3 ------------------------------------------------------------
    def _acquire_session_lock(self, execution: Execution,
                              session: SessionInfo) -> Optional[Any]:
        """Serialise UI jobs inside one session."""
        if not (self.config.sessions.one_ui_job_per_session
                and execution.request.ui_job):
            return None
        context = self._locks.acquire(
            self._locks.session_key(session.session_id),
            execution_id=execution.execution_id,
            timeout=0.0,
            description=(
                "another UI automation job is already running in this Windows "
                "session; two robots cannot share one desktop"
            ),
        )
        context.__enter__()
        return context

    # -- steps 10-11 -------------------------------------------------------
    def _start_executor(
        self, execution: Execution, session: SessionInfo
    ) -> "tuple[Any, Any, Any]":
        request = execution.request
        executor_config = self.config.executor
        from ipc.messages import MessageType, EXECUTOR_MESSAGES, start_message
        from ipc.pipe_security import executor_pipe_name, resolve_user_sid

        pipe_name = executor_pipe_name(request.execution_id)
        try:
            robot_sid = resolve_user_sid(
                request.windows_user.domain, request.windows_user.username
            )
        except Exception as exc:  # noqa: BLE001
            raise ExecutorStartError(
                "could not resolve the robot account to a SID for the pipe ACL",
                details={"user": request.windows_user.masked},
                cause=exc,
            ) from exc

        pipe_server = self._new_pipe_server(pipe_name, [robot_sid])
        pipe_server.create()

        command = [
            executor_config.python_executable,
            executor_config.script,
            "--pipe", pipe_name,
            "--execution-id", request.execution_id,
        ]

        launched = self.launcher.launch(
            session.session_id,
            command,
            working_directory=(
                request.working_directory or executor_config.working_directory
            ),
            environment_overrides=request.environment or None,
            load_profile=executor_config.load_user_profile,
            username=request.windows_user.username,
        )

        log_event(
            logger, "executor.started", "executor process created",
            execution_id=request.execution_id,
            session_id=session.session_id,
            user=request.windows_user.masked,
            executor_pid=launched.pid,
            detail={"pipe": pipe_name},
        )

        # Wait for the executor to connect and identify itself.
        try:
            endpoint = pipe_server.wait_for_client(
                timeout=self.config.rdp.executor_start_timeout_seconds,
                expected_sids=[robot_sid],
                on_poll=lambda: self._executor_alive_guard(execution, launched),
            )
        except IpcError as exc:
            raise ExecutorStartError(
                "the executor did not connect to the named pipe in time",
                details={
                    "execution_id": request.execution_id,
                    "session_id": session.session_id,
                    "executor_pid": launched.pid,
                    "executor_exit_code": launched.exit_code(),
                    "pipe": pipe_name,
                    "hint": (
                        "check that executor.python_executable exists for the "
                        "robot user and that the account can read the script"
                    ),
                },
                cause=exc,
            ) from exc

        hello = endpoint.receive(
            timeout=self.config.rdp.executor_start_timeout_seconds,
            expected_execution_id=request.execution_id,
            allowed_types=EXECUTOR_MESSAGES,
        )
        if hello is None or hello.type is not MessageType.STARTED:
            raise ExecutorStartError(
                "the executor did not send a 'started' message",
                details={
                    "execution_id": request.execution_id,
                    "received": hello.type.value if hello else None,
                },
            )
        reported_session = int(hello.payload.get("session_id", -1))
        if reported_session != session.session_id:
            raise ExecutorStartError(
                "the executor reported a different session than expected",
                details={
                    "expected_session_id": session.session_id,
                    "reported_session_id": reported_session,
                },
            )
        if reported_session == 0:
            raise ExecutorStartError(
                "the executor started in session 0; UI automation is impossible",
                details={"execution_id": request.execution_id},
            )

        endpoint.send(
            start_message(
                request.execution_id,
                command=list(request.command),
                arguments=dict(request.arguments),
                working_directory=request.working_directory,
                timeout_seconds=(
                    request.timeout_seconds
                    or executor_config.default_job_timeout_seconds
                ),
                heartbeat_seconds=executor_config.heartbeat_seconds,
                max_output_chars=executor_config.max_output_chars,
            )
        )
        return pipe_server, endpoint, launched

    # -- step 12 -----------------------------------------------------------
    def _supervise(
        self,
        execution: Execution,
        endpoint: Any,
        launched: Any,
        connection: Optional[Any],
        rdp_manager: Optional[Any],
        session: SessionInfo,
    ) -> ExecutionResult:
        from ipc.messages import EXECUTOR_MESSAGES, MessageType, cancel_message

        request = execution.request
        state = execution.state
        executor_config = self.config.executor

        job_timeout = (
            request.timeout_seconds or executor_config.default_job_timeout_seconds
        )
        deadline = time.monotonic() + float(job_timeout)
        last_heartbeat = time.monotonic()
        state.last_heartbeat_at = time.time()
        cancel_sent = False
        collected_logs: list[str] = []

        while True:
            # -- cancellation ---------------------------------------------
            reason = self._cancel_reason(request.execution_id)
            if reason and not cancel_sent:
                cancel_sent = True
                state.touch(ExecutionStatus.CANCELLING, reason)
                self._state_store.save(state)
                log_event(
                    logger, "execution.cancelling", "cancellation requested",
                    execution_id=request.execution_id,
                    session_id=session.session_id,
                    executor_pid=launched.pid,
                    detail={"reason": reason},
                )
                try:
                    endpoint.send(
                        cancel_message(
                            request.execution_id,
                            reason=reason,
                            grace_seconds=executor_config.cancel_grace_seconds,
                        )
                    )
                except IpcError:
                    launched.terminate()

            # -- job timeout ----------------------------------------------
            if time.monotonic() > deadline:
                self._safe_cancel(endpoint, request.execution_id, "job timeout")
                launched.wait(timeout=executor_config.cancel_grace_seconds)
                launched.terminate()
                raise ExecutionTimeoutError(
                    "the job exceeded its wall-clock timeout",
                    details={
                        "execution_id": request.execution_id,
                        "timeout_seconds": job_timeout,
                        "session_id": session.session_id,
                    },
                )

            # -- FreeRDP health -------------------------------------------
            if connection is not None and not connection.is_alive():
                if self.config.rdp.auto_reconnect:
                    log_event(
                        logger, "rdp.dropped",
                        "FreeRDP exited while the job was running",
                        level=logging.WARNING,
                        execution_id=request.execution_id,
                        session_id=session.session_id,
                        freerdp_pid=connection.pid,
                        detail={"output": connection.output_tail(10)},
                    )
                    # The Windows session survives a dropped client; only fail
                    # if the session itself went away.
                    live = self.sessions.get_session(session.session_id)
                    if live is None or not live.state.is_usable:
                        raise SessionDisconnectedError(
                            "FreeRDP exited and the Windows session is gone",
                            details={
                                "session_id": session.session_id,
                                "freerdp_output": connection.output_tail(10),
                            },
                        )
                else:
                    self._safe_cancel(endpoint, request.execution_id,
                                      "the RDP client disconnected")
                    if rdp_manager is not None:
                        rdp_manager.raise_for_failure(
                            connection,
                            context="FreeRDP exited during the execution",
                        )
                    raise SessionDisconnectedError(
                        "the RDP client exited during the execution",
                        details={"session_id": session.session_id},
                    )

            # -- Windows session health -----------------------------------
            live = self.sessions.get_session(session.session_id)
            if live is None:
                raise SessionDisconnectedError(
                    "the Windows session disappeared during the execution",
                    details={"session_id": session.session_id,
                             "execution_id": request.execution_id},
                )

            # -- executor health ------------------------------------------
            executor_exit = launched.exit_code()

            # -- messages --------------------------------------------------
            try:
                message = endpoint.receive(
                    timeout=1.0,
                    expected_execution_id=request.execution_id,
                    allowed_types=EXECUTOR_MESSAGES,
                )
            except IpcError as exc:
                if executor_exit is not None:
                    raise ExecutorStartError(
                        "the executor exited without reporting a result",
                        details={
                            "execution_id": request.execution_id,
                            "executor_exit_code": executor_exit,
                        },
                        cause=exc,
                    ) from exc
                raise

            if message is not None:
                if message.type is MessageType.HEARTBEAT:
                    last_heartbeat = time.monotonic()
                    state.last_heartbeat_at = time.time()
                elif message.type is MessageType.LOG:
                    line = str(message.payload.get("line", ""))
                    collected_logs.append(line)
                    logger.debug(
                        "robot output",
                        extra={
                            "event": "robot.log",
                            "execution_id": request.execution_id,
                            "session_id": session.session_id,
                            "detail": {"line": line[:2000],
                                       "stream": message.payload.get("stream")},
                        },
                    )
                elif message.type in (MessageType.COMPLETED, MessageType.FAILED):
                    return self._result_from_message(execution, message, session)
                continue

            # -- heartbeat timeout ----------------------------------------
            if (time.monotonic() - last_heartbeat) > \
                    executor_config.heartbeat_timeout_seconds:
                launched.terminate()
                raise ExecutorHeartbeatTimeoutError(
                    "no heartbeat was received from the executor",
                    details={
                        "execution_id": request.execution_id,
                        "session_id": session.session_id,
                        "executor_pid": launched.pid,
                        "executor_exit_code": launched.exit_code(),
                        "heartbeat_timeout_seconds":
                            executor_config.heartbeat_timeout_seconds,
                    },
                )

            if executor_exit is not None:
                raise ExecutorStartError(
                    "the executor process exited without reporting a result",
                    details={
                        "execution_id": request.execution_id,
                        "executor_exit_code": executor_exit,
                        "session_id": session.session_id,
                    },
                )

    def _result_from_message(self, execution: Execution, message: Any,
                             session: SessionInfo) -> ExecutionResult:
        from ipc.messages import MessageType

        payload = message.payload
        succeeded = message.type is MessageType.COMPLETED
        status = ExecutionStatus.COMPLETED if succeeded else ExecutionStatus.FAILED
        if not succeeded and self._cancel_reason(execution.execution_id):
            status = ExecutionStatus.CANCELLED

        return ExecutionResult(
            execution_id=execution.execution_id,
            status=status,
            exit_code=payload.get("exit_code"),
            stdout=str(payload.get("stdout", "")),
            stderr=str(payload.get("stderr", "")),
            duration_seconds=float(payload.get("duration_seconds", 0.0) or 0.0),
            session_id=session.session_id,
            error=None if succeeded else str(payload.get("error", "")),
            error_code=None if succeeded else "robot_failed",
            exception=SerializedException.from_dict(payload.get("exception")),
        )

    # -- guards ------------------------------------------------------------
    def _poll_guard(self, execution: Execution, rdp_manager: Optional[Any],
                    connection: Optional[Any]) -> None:
        """Called on every poll while waiting: fail fast on cancel or a dead client."""
        self._check_cancel(execution)
        if connection is not None and rdp_manager is not None:
            rdp_manager.ensure_alive(connection)

    def _executor_alive_guard(self, execution: Execution, launched: Any) -> None:
        self._check_cancel(execution)
        exit_code = launched.exit_code()
        if exit_code is not None:
            raise ExecutorStartError(
                "the executor process exited before connecting to the pipe",
                details={
                    "execution_id": execution.execution_id,
                    "executor_exit_code": exit_code,
                    "hint": (
                        "run 'python executor\\executor.py --self-test' as the "
                        "robot user to check the interpreter and the session"
                    ),
                },
            )

    def _check_cancel(self, execution: Execution) -> None:
        if self._cancel_reason(execution.execution_id) or self._shutdown.is_set():
            raise _Cancelled()

    @staticmethod
    def _safe_cancel(endpoint: Any, execution_id: str, reason: str) -> None:
        from ipc.messages import cancel_message

        try:
            endpoint.send(cancel_message(execution_id, reason=reason))
        except Exception:  # noqa: BLE001 - best effort
            pass

    # -- steps 14-15 -------------------------------------------------------
    def _teardown(
        self,
        execution: Execution,
        endpoint: Optional[Any],
        pipe_server: Optional[Any],
        launched: Optional[Any],
        connection: Optional[Any],
        rdp_manager: Optional[Any],
        session_lock_context: Optional[Any],
        *,
        settle_seconds: int = 0,
    ) -> None:
        """Release everything. Each step is independent and never raises."""
        state = execution.state

        # 1. The executor process.
        if launched is not None:
            try:
                if launched.is_running():
                    launched.wait(timeout=self.config.executor.cancel_grace_seconds)
                if launched.is_running():
                    launched.terminate()
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._safely(launched.close)

        # 2. The pipe (endpoint first, then the listening handle).
        if endpoint is not None:
            self._safely(endpoint.close)
        if pipe_server is not None:
            self._safely(pipe_server.close)

        # 2b. sessions.console_settle_seconds: keep the finished robot on the
        #     console for a moment before the logoff. Cancel cuts it short.
        if settle_seconds > 0 and state.session_id is not None:
            try:
                self._settle_on_console(execution, state.session_id,
                                        "after_robot", seconds=settle_seconds)
            except _Cancelled:
                log_event(
                    logger, "session.console_settle_cancelled",
                    "console pause cut short by a cancellation",
                    execution_id=execution.execution_id,
                    session_id=state.session_id,
                )
            except Exception:  # noqa: BLE001 - teardown never raises
                pass

        # 3. The completion policy, applied before FreeRDP goes away so the
        #    logoff is delivered over a live connection.
        if state.session_id is not None:
            self._apply_completion_policy(execution)

        # 4. FreeRDP.
        if connection is not None:
            try:
                connection.terminate(
                    grace_seconds=self.config.rdp.terminate_grace_seconds
                )
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._safely(connection.close)

        # 5. The per-session lock.
        if session_lock_context is not None:
            try:
                session_lock_context.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass

        # 6. Scratch references (they may hold a connection).
        for attribute in ("_rdp_connection", "_rdp_manager"):
            if hasattr(execution, attribute):
                try:
                    delattr(execution, attribute)
                except Exception:  # noqa: BLE001
                    pass

    def _apply_completion_policy(self, execution: Execution) -> None:
        state = execution.state
        request = execution.request
        policy = CompletionPolicy(
            request.completion_policy or self.config.sessions.completion_policy
        )
        session_id = state.session_id
        if session_id is None:
            return

        if policy is CompletionPolicy.KEEP:
            log_event(
                logger, "session.kept", "leaving the session logged on",
                execution_id=execution.execution_id, session_id=session_id,
                detail={"policy": policy.value},
            )
            return

        if not state.session_created_by_runner and \
                self.config.sessions.manage_only_owned_sessions:
            log_event(
                logger, "session.not_owned",
                "not applying the completion policy to a session Robot Runner "
                "did not create",
                level=logging.WARNING,
                execution_id=execution.execution_id, session_id=session_id,
                detail={"policy": policy.value},
            )
            return

        timeout = self.config.sessions.session_teardown_timeout_seconds
        try:
            if policy is CompletionPolicy.DISCONNECT:
                self.sessions.disconnect(session_id, timeout=timeout)
            elif policy is CompletionPolicy.LOGOFF:
                self.sessions.logoff(session_id, timeout=timeout)
            log_event(
                logger, f"session.{policy.value}",
                f"completion policy '{policy.value}' applied",
                execution_id=execution.execution_id, session_id=session_id,
            )
        except Exception as exc:  # noqa: BLE001 - never fail the job on cleanup
            log_event(
                logger, "session.policy_failed",
                "the completion policy could not be applied",
                level=logging.WARNING,
                execution_id=execution.execution_id, session_id=session_id,
                detail={"policy": policy.value, "error": str(exc)},
            )

    @staticmethod
    def _safely(callable_object: Callable[[], Any]) -> None:
        try:
            callable_object()
        except Exception:  # noqa: BLE001
            pass

    # -- results -----------------------------------------------------------
    def _failure_result(self, execution: Execution, exc: BaseException,
                        status: ExecutionStatus) -> ExecutionResult:
        error_code = getattr(exc, "code", None) or type(exc).__name__
        if isinstance(exc, ExecutionTimeoutError):
            status = ExecutionStatus.TIMEOUT
        return ExecutionResult(
            execution_id=execution.execution_id,
            status=status,
            session_id=execution.state.session_id,
            error=str(exc),
            error_code=error_code,
            exception=SerializedException.from_exception(exc),
            details=dict(getattr(exc, "details", {}) or {}),
        )

    def _cancelled_result(self, execution: Execution) -> ExecutionResult:
        reason = self._cancel_reason(execution.execution_id) or "cancelled"
        return ExecutionResult(
            execution_id=execution.execution_id,
            status=ExecutionStatus.CANCELLED,
            session_id=execution.state.session_id,
            error=reason,
            error_code=ExecutionCancelledError.code,
        )

    def _complete(self, execution: Execution, result: ExecutionResult) -> None:
        state = execution.state
        state.touch(result.status, result.error or "")
        state.error_code = result.error_code
        self._state_store.save(state)

        log_event(
            logger,
            "execution.finished",
            "execution finished",
            level=logging.INFO if result.succeeded else logging.WARNING,
            execution_id=execution.execution_id,
            session_id=state.session_id,
            user=state.masked_user,
            status=result.status.value,
            duration_seconds=result.duration_seconds,
            freerdp_pid=state.freerdp_pid,
            executor_pid=state.executor_pid,
            error_code=result.error_code,
            detail={"exit_code": result.exit_code, "error": result.error},
        )

        with self._registry_lock:
            self._cancel_flags.pop(execution.execution_id, None)
        execution._finish(result)

        # Keep the handle available briefly for status queries, then drop it.
        def evict() -> None:
            time.sleep(300)
            with self._registry_lock:
                self._executions.pop(execution.execution_id, None)

        threading.Thread(target=evict, daemon=True,
                         name=f"evict-{execution.execution_id[:8]}").start()
