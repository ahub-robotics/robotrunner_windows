r"""Single Windows service for the API, worker and RDP session manager."""
from __future__ import annotations

import os
import sys
import threading
import traceback
from datetime import datetime
from typing import Any, Optional

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def _service_log(message: str) -> None:
    """Last-resort service log that works before normal logging is ready."""
    path = os.path.join(
        os.environ.get("ProgramData", r"C:\ProgramData"),
        "RobotRunner", "logs", "application-service.log",
    )
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(f"[{datetime.now().isoformat()}] {message}\n")
    except Exception:
        pass

try:  # pragma: no cover - Windows only
    # Load pywin32's shared runtime first. Some portable/venv installations
    # release the DLL directory handle too early if an extension imports it
    # indirectly, causing a misleading "pywin32 is required" error.
    import pywintypes  # type: ignore  # noqa: F401
    import servicemanager  # type: ignore
    import win32event  # type: ignore
    import win32service  # type: ignore
    import win32serviceutil  # type: ignore

    _SERVICE_BASE: Any = win32serviceutil.ServiceFramework
    PYWIN32_SERVICE_AVAILABLE = True
except ImportError:  # pragma: no cover
    servicemanager = win32event = win32service = win32serviceutil = None  # type: ignore
    _SERVICE_BASE = object
    PYWIN32_SERVICE_AVAILABLE = False


class ApplicationRuntime:
    """HTTP API, Celery worker and RDP manager in one Windows service."""

    def __init__(self) -> None:
        self._server: Any = None
        self._http_server: Any = None
        self._http_thread: Optional[threading.Thread] = None
        self._worker: Any = None
        self._rdp_runtime: Any = None
        self._rdp_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        from api.app import create_app
        from shared.celery_app.worker import start_celery_worker_thread
        from shared.config.loader import get_config_data
        from shared.ssl_server import create_https_server, find_ssl_files
        from service.robot_runner_service import ServiceRuntime
        from waitress import create_server

        config = get_config_data()
        self._rdp_runtime = ServiceRuntime()
        self._rdp_runtime.start()
        self._rdp_thread = threading.Thread(
            target=self._rdp_runtime.run_forever,
            name="robot-runner-rdp-manager",
            daemon=True,
        )
        self._rdp_thread.start()
        os.environ["ROBOT_RUNNER_USE_RDP_SESSION"] = "1"
        rdp_user = str(config.get("rdp_windows_user", "")).strip()
        if rdp_user:
            os.environ["ROBOT_RUNNER_RDP_USER"] = rdp_user
        self._worker = start_celery_worker_thread()
        from shared.celery_app.worker import start_celery_watchdog

        start_celery_watchdog()
        application = create_app()
        port = int(config.get("port", 5055))
        http_port = int(config.get("http_port", port + 1))
        if find_ssl_files() is not None:
            self._server, _, _ = create_https_server(
                application, host="0.0.0.0", port=port, threads=4
            )
            self._http_server = create_server(
                application,
                host="0.0.0.0",
                port=http_port,
                threads=4,
                channel_timeout=300,
                ident="RobotRunner-HTTP/1.0",
            )
        else:
            self._server = create_server(
                application,
                host="0.0.0.0",
                port=port,
                threads=4,
                channel_timeout=300,
                ident="RobotRunner-Waitress/1.0",
            )

    def run_forever(self) -> None:
        if self._server is None:
            raise RuntimeError("application runtime has not been started")
        if self._http_server is not None:
            self._http_thread = threading.Thread(
                target=self._http_server.run,
                name="robot-runner-http-plain",
                daemon=True,
            )
            self._http_thread.start()
        if hasattr(self._server, "serve_forever"):
            self._server.serve_forever()
        else:
            self._server.run()

    def stop(self) -> None:
        if self._http_server is not None:
            self._http_server.close()
        if self._server is not None:
            if hasattr(self._server, "shutdown"):
                self._server.shutdown()
            else:
                self._server.close()
        try:
            from shared.celery_app.worker import stop_celery_watchdog, stop_celery_worker_thread

            stop_celery_watchdog()
            stop_celery_worker_thread()
        finally:
            self._server = None
            self._http_server = None
            self._worker = None
        if self._http_thread is not None:
            self._http_thread.join(timeout=10.0)
            self._http_thread = None
        if self._rdp_runtime is not None:
            self._rdp_runtime.stop()
            if self._rdp_thread is not None:
                self._rdp_thread.join(timeout=10.0)
            self._rdp_runtime.shutdown()
            self._rdp_runtime = None
            self._rdp_thread = None


class RobotRunnerApplicationService(_SERVICE_BASE):  # pragma: no cover
    _svc_name_ = "RobotRunner"
    _svc_display_name_ = "Robot Runner Application"
    _svc_description_ = (
        "Hosts the Robot Runner HTTP API and dispatches robot executions to "
        "interactive RDP sessions."
    )

    def __init__(self, args: Any) -> None:
        if not PYWIN32_SERVICE_AVAILABLE:
            raise RuntimeError("pywin32 is required to run as a Windows service")
        win32serviceutil.ServiceFramework.__init__(self, args)
        self._stop_event = win32event.CreateEvent(None, 0, 0, None)
        self._runtime: Optional[ApplicationRuntime] = None
        self._thread: Optional[threading.Thread] = None

    def SvcStop(self) -> None:
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        if self._runtime is not None:
            self._runtime.stop()
        win32event.SetEvent(self._stop_event)

    SvcShutdown = SvcStop

    def SvcDoRun(self) -> None:
        _service_log("SvcDoRun entered")
        try:
            self._runtime = ApplicationRuntime()
            self._runtime.start()
            _service_log("ApplicationRuntime started")
            self._thread = threading.Thread(
                target=self._runtime.run_forever,
                name="robot-runner-http",
                daemon=True,
            )
            self._thread.start()
            win32event.WaitForSingleObject(self._stop_event, win32event.INFINITE)
        except Exception as exc:
            _service_log(f"fatal: {exc}\n{traceback.format_exc()}")
            servicemanager.LogErrorMsg(f"Robot Runner service failed: {exc}")
            raise
        finally:
            if self._runtime is not None:
                self._runtime.stop()
            if self._thread is not None:
                self._thread.join(timeout=10.0)


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    if not PYWIN32_SERVICE_AVAILABLE:
        sys.stderr.write("pywin32 is required to install the Windows service.\n")
        return 1
    if len(argv) == 1:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(RobotRunnerApplicationService)
        servicemanager.StartServiceCtrlDispatcher()
        return 0
    win32serviceutil.HandleCommandLine(RobotRunnerApplicationService, argv=argv)
    if len(argv) > 1 and argv[1] == "install":
        win32serviceutil.ChangeServiceConfig(
            RobotRunnerApplicationService,
            RobotRunnerApplicationService._svc_name_,
            userName=None,
            password=None,
            description=RobotRunnerApplicationService._svc_description_,
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
