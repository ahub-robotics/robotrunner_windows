r"""Robot Runner RDP session service (pywin32 ``ServiceFramework``).

Install / manage::

    python -m service.robot_runner_service install --startup auto
    python -m service.robot_runner_service start
    python -m service.robot_runner_service stop
    python -m service.robot_runner_service remove

Run it in the foreground for troubleshooting (still needs LocalSystem
privileges to launch into a session)::

    python -m service.robot_runner_service debug

The service **must** run as ``LocalSystem``: ``WTSQueryUserToken`` requires
``SeTcbPrivilege``, which no ordinary service account holds.  ``install``
therefore configures ``LocalSystem`` explicitly and the service refuses to
accept work if it finds itself running as anything else.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from typing import Any, Optional

# Allow `python service\robot_runner_service.py` from a clean checkout.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:  # pragma: no cover - script bootstrap
    sys.path.insert(0, _REPO_ROOT)

from models.config import RunnerConfig  # noqa: E402
from models.errors import RobotRunnerError  # noqa: E402

from .config import load_config  # noqa: E402
from .control_channel import ControlServer  # noqa: E402
from .logging_setup import configure_logging, get_logger, log_event  # noqa: E402
from .session_orchestrator import RobotSessionManager  # noqa: E402

__all__ = ["RobotRunnerRdpService", "ServiceRuntime", "main"]

logger = get_logger("service")

#: How often the maintenance loop runs (purge, lock recovery reporting).
_MAINTENANCE_INTERVAL_SECONDS = 300.0


class ServiceRuntime:
    """The service body, independent of the pywin32 plumbing.

    Keeping it separate makes it testable and lets ``debug`` mode run exactly
    the same code path as the real service.
    """

    def __init__(self, config: Optional[RunnerConfig] = None,
                 *, config_path: Optional[str] = None) -> None:
        self.config = config or load_config(config_path)
        configure_logging(self.config.logging,
                          service_name=self.config.service.name)
        self.manager: Optional[RobotSessionManager] = None
        self.control: Optional[ControlServer] = None
        self._stop = threading.Event()

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        """Bring the service up: recover state, then start the control channel."""
        log_event(
            logger, "service.starting", "Robot Runner RDP service starting",
            detail={
                "config_path": self.config.source_path,
                "pid": os.getpid(),
                "python": sys.version.split()[0],
            },
        )

        self._warn_if_not_local_system()

        self.manager = RobotSessionManager(self.config)
        summary = self.manager.recover_after_restart()
        log_event(logger, "service.recovery", "startup recovery finished",
                  detail=summary)

        self.control = ControlServer(
            self.manager,
            pipe_name=self.config.service.control_pipe_name,
            allowed_sddl_sids=self.config.service.control_allowed_sids,
        )
        self.control.start()

        log_event(
            logger, "service.started", "Robot Runner RDP service started",
            detail={"control_pipe": self.control.pipe_path,
                    "max_concurrent": self.config.service.max_concurrent_executions},
        )

    def run_forever(self) -> None:
        """Block until :meth:`stop` is called, running periodic maintenance."""
        last_maintenance = time.monotonic()
        while not self._stop.is_set():
            self._stop.wait(timeout=5.0)
            if self._stop.is_set():
                break
            if (time.monotonic() - last_maintenance) >= _MAINTENANCE_INTERVAL_SECONDS:
                last_maintenance = time.monotonic()
                self._maintenance()

    def stop(self) -> None:
        """Ask the service to stop; safe to call from another thread."""
        self._stop.set()

    def shutdown(self) -> None:
        """Stop the control channel and cancel every running execution."""
        log_event(logger, "service.stopping", "Robot Runner RDP service stopping")
        if self.control is not None:
            try:
                self.control.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("control channel did not stop cleanly: %s", exc)
            self.control = None
        if self.manager is not None:
            try:
                clean = self.manager.shutdown(
                    timeout=self.config.service.shutdown_timeout_seconds
                )
                log_event(
                    logger, "service.stopped",
                    "Robot Runner RDP service stopped",
                    detail={"graceful": clean},
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("error during shutdown: %s", exc, exc_info=True)
            self.manager = None

    # -- helpers -----------------------------------------------------------
    def _maintenance(self) -> None:
        if self.manager is None:
            return
        try:
            purged = self.manager._state_store.purge_expired()
            if purged:
                log_event(logger, "service.maintenance",
                          "old execution records purged",
                          detail={"purged": purged})
        except Exception as exc:  # noqa: BLE001 - maintenance must never crash
            logger.warning("maintenance pass failed: %s", exc)

    @staticmethod
    def _warn_if_not_local_system() -> None:
        try:
            from windows.privileges import check_privileges

            report = check_privileges(enable=True)
        except Exception as exc:  # noqa: BLE001
            log_event(
                logger, "service.privilege_check_failed",
                "could not inspect the process token",
                level=logging.WARNING, detail={"error": str(exc)},
            )
            return

        if report.ok:
            log_event(
                logger, "service.privileges_ok",
                "running as LocalSystem with the required privileges enabled",
                detail=report.to_public_dict(),
            )
            return

        log_event(
            logger, "service.privileges_missing",
            "the service does NOT have what it needs to launch processes into "
            "RDP sessions; executions will fail until this is fixed",
            level=logging.ERROR,
            detail=report.to_public_dict(),
        )


# ---------------------------------------------------------------------------
# pywin32 service wrapper
# ---------------------------------------------------------------------------
try:  # pragma: no cover - Windows only
    import pywintypes  # type: ignore  # noqa: F401
    import servicemanager  # type: ignore
    import win32event  # type: ignore
    import win32service  # type: ignore
    import win32serviceutil  # type: ignore

    _SERVICE_BASE: Any = win32serviceutil.ServiceFramework
    PYWIN32_SERVICE_AVAILABLE = True
except ImportError:  # pragma: no cover - non-Windows / no pywin32
    servicemanager = win32event = win32service = win32serviceutil = None  # type: ignore
    _SERVICE_BASE = object
    PYWIN32_SERVICE_AVAILABLE = False


class RobotRunnerRdpService(_SERVICE_BASE):  # pragma: no cover - Windows service
    """Windows service wrapper around :class:`ServiceRuntime`."""

    _svc_name_ = "RobotRunnerRdp"
    _svc_display_name_ = "Robot Runner - Unattended RDP Sessions"
    _svc_description_ = (
        "Creates and supervises local Remote Desktop sessions so Robot Runner "
        "can run UI automation unattended. Runs as LocalSystem in session 0 and "
        "never executes UI automation there."
    )

    def __init__(self, args: Any) -> None:
        if not PYWIN32_SERVICE_AVAILABLE:
            raise RuntimeError("pywin32 is required to run as a Windows service")
        win32serviceutil.ServiceFramework.__init__(self, args)
        self._stop_event = win32event.CreateEvent(None, 0, 0, None)
        self._runtime: Optional[ServiceRuntime] = None
        self._runner_thread: Optional[threading.Thread] = None

    # -- SCM callbacks -----------------------------------------------------
    def SvcStop(self) -> None:
        """Handle a stop request: report pending, then shut down in order."""
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        try:
            if self._runtime is not None:
                self._runtime.stop()
        finally:
            win32event.SetEvent(self._stop_event)

    SvcShutdown = SvcStop

    def SvcDoRun(self) -> None:
        servicemanager.LogMsg(
            servicemanager.EVENTLOG_INFORMATION_TYPE,
            servicemanager.PYS_SERVICE_STARTED,
            (self._svc_name_, ""),
        )
        try:
            self._runtime = ServiceRuntime()
            self._runtime.start()
        except Exception as exc:  # noqa: BLE001
            self._report_fatal(exc)
            self.ReportServiceStatus(win32service.SERVICE_STOPPED)
            return

        self._runner_thread = threading.Thread(
            target=self._runtime.run_forever, name="rdp-service-main", daemon=True
        )
        self._runner_thread.start()

        win32event.WaitForSingleObject(self._stop_event, win32event.INFINITE)

        try:
            if self._runner_thread is not None:
                self._runner_thread.join(timeout=10.0)
            if self._runtime is not None:
                self._runtime.shutdown()
        except Exception as exc:  # noqa: BLE001
            self._report_fatal(exc)

        servicemanager.LogMsg(
            servicemanager.EVENTLOG_INFORMATION_TYPE,
            servicemanager.PYS_SERVICE_STOPPED,
            (self._svc_name_, ""),
        )

    @staticmethod
    def _report_fatal(exc: BaseException) -> None:
        message = f"Robot Runner RDP service failed: {exc}"
        try:
            logger.critical(message, exc_info=True)
        except Exception:  # noqa: BLE001
            pass
        try:
            servicemanager.LogErrorMsg(message)
        except Exception:  # noqa: BLE001
            pass


def run_in_console(config_path: Optional[str] = None) -> int:
    """Run the service body in the foreground (Ctrl+C to stop)."""
    runtime = ServiceRuntime(config_path=config_path)
    try:
        runtime.start()
    except RobotRunnerError as exc:
        sys.stderr.write(f"failed to start: {exc}\n")
        return 1

    stop_thread = threading.Thread(target=runtime.run_forever,
                                   name="rdp-console-main", daemon=True)
    stop_thread.start()
    try:
        while stop_thread.is_alive():
            stop_thread.join(timeout=0.5)
    except KeyboardInterrupt:
        sys.stderr.write("\nstopping...\n")
        runtime.stop()
        stop_thread.join(timeout=10.0)
    finally:
        runtime.shutdown()
    return 0


def main(argv: Optional[list] = None) -> int:
    """Entry point: ``console`` runs in the foreground, everything else is SCM."""
    argv = list(sys.argv if argv is None else argv)

    if len(argv) > 1 and argv[1] in ("console", "run"):
        config_path = argv[2] if len(argv) > 2 else None
        return run_in_console(config_path)

    if not PYWIN32_SERVICE_AVAILABLE:
        sys.stderr.write(
            "pywin32 is required to install or run the Windows service.\n"
            "Install it with: pip install pywin32\n"
        )
        return 1

    if len(argv) == 1:
        # Started by the Service Control Manager.
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(RobotRunnerRdpService)
        servicemanager.StartServiceCtrlDispatcher()
        return 0

    # install / start / stop / remove / debug -- handled by pywin32, and we
    # force LocalSystem so nobody accidentally installs it under a user account.
    if argv[1] == "install" and not any(
        arg.startswith("--username") for arg in argv
    ):
        argv = [argv[0], *argv[1:]]
        win32serviceutil.HandleCommandLine(
            RobotRunnerRdpService,
            argv=argv,
            customInstallOptions="",
        )
        try:
            win32serviceutil.ChangeServiceConfig(
                RobotRunnerRdpService,
                RobotRunnerRdpService._svc_name_,
                userName=None,  # None == LocalSystem
                password=None,
                description=RobotRunnerRdpService._svc_description_,
            )
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"warning: could not force LocalSystem: {exc}\n")
        return 0

    win32serviceutil.HandleCommandLine(RobotRunnerRdpService, argv=argv)
    return 0


if __name__ == "__main__":  # pragma: no cover - process entry point
    sys.exit(main())
