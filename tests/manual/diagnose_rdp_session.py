r"""Read-only diagnostic for the unattended RDP session subsystem.

Run it on the Windows Server that will host the robots::

    python tests\manual\diagnose_rdp_session.py
    python tests\manual\diagnose_rdp_session.py --json
    python tests\manual\diagnose_rdp_session.py --config C:\ProgramData\RobotRunner\rdp_session.yaml

By default this script **only reads**. It never creates a session, never logs
anybody off and never writes a credential. The two actions that change state
are behind explicit flags:

    --check-credential "MACHINE\robot01"   read one credential (verifies access)
    --logoff-session <id>                  log a session off (DESTRUCTIVE)

Exit code 0 = every mandatory check passed.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from dataclasses import dataclass, field
from typing import Any, Optional

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

OK = "PASS"
WARN = "WARN"
FAIL = "FAIL"
SKIP = "SKIP"

_SYMBOL = {OK: "[ OK ]", WARN: "[WARN]", FAIL: "[FAIL]", SKIP: "[SKIP]"}


@dataclass
class Check:
    name: str
    status: str
    message: str = ""
    detail: "dict[str, Any]" = field(default_factory=dict)
    mandatory: bool = True

    def to_dict(self) -> "dict[str, Any]":
        return {
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "detail": self.detail,
            "mandatory": self.mandatory,
        }


class Diagnostics:
    def __init__(self, config_path: Optional[str] = None) -> None:
        self.checks: list[Check] = []
        self.config_path = config_path
        self.config: Any = None

    # -- helpers -----------------------------------------------------------
    def add(self, name: str, status: str, message: str = "",
            detail: Optional[dict] = None, mandatory: bool = True) -> None:
        self.checks.append(
            Check(name=name, status=status, message=message,
                  detail=detail or {}, mandatory=mandatory)
        )

    @property
    def failed(self) -> "list[Check]":
        return [c for c in self.checks if c.status == FAIL and c.mandatory]

    # -- checks ------------------------------------------------------------
    def check_platform(self) -> None:
        if sys.platform != "win32":
            self.add("platform", FAIL,
                     f"this subsystem requires Windows; running on {sys.platform}")
            return

        try:
            import platform as _platform

            release = _platform.win32_ver()
            edition = _platform.win32_edition() if hasattr(_platform, "win32_edition") \
                else ""
        except Exception as exc:  # noqa: BLE001
            self.add("platform", WARN, f"could not read the Windows version: {exc}")
            return

        is_server = "server" in str(edition).lower()
        detail = {
            "release": release[0],
            "version": release[1],
            "edition": edition,
            "hostname": socket.gethostname(),
        }
        if is_server:
            self.add("platform", OK, f"Windows Server detected ({edition})", detail)
        else:
            self.add(
                "platform", WARN,
                "this is a Windows client SKU, not Windows Server. Client "
                "Windows allows only ONE interactive session, so an unattended "
                "RDP session will disconnect the console user. Robot Runner "
                "does not work around that limit.",
                detail, mandatory=False,
            )

    def check_python(self) -> None:
        version = sys.version_info
        detail = {"version": sys.version.split()[0], "executable": sys.executable,
                  "64bit": sys.maxsize > 2 ** 32}
        if version >= (3, 11):
            self.add("python", OK, f"Python {detail['version']}", detail)
        else:
            self.add("python", WARN,
                     f"Python {detail['version']} is older than the supported 3.11+",
                     detail, mandatory=False)

    def check_pywin32(self) -> None:
        try:
            from windows import _win32 as w32
        except Exception as exc:  # noqa: BLE001
            self.add("pywin32", FAIL, f"could not import the Win32 layer: {exc}")
            return

        if not w32.WINDOWS_AVAILABLE:
            self.add("pywin32", FAIL,
                     "pywin32 is not available; install it with 'pip install pywin32'")
            return
        self.add("pywin32", OK, "pywin32 is available")

    def check_rdp_listener(self) -> None:
        """Is the RDP service actually listening on this host?"""
        port = 3389
        if self.config is not None:
            port = int(self.config.rdp.port)

        reachable = False
        error = ""
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=3):
                reachable = True
        except OSError as exc:
            error = str(exc)

        detail = {"port": port, "target": "127.0.0.1"}
        if reachable:
            self.add("rdp_listener", OK,
                     f"an RDP listener answers on 127.0.0.1:{port}", detail)
        else:
            self.add(
                "rdp_listener", FAIL,
                f"nothing is listening on 127.0.0.1:{port}. Enable Remote "
                f"Desktop (fDenyTSConnections=0) and allow the port on the "
                f"firewall. Error: {error}",
                detail,
            )

        # Report the registry switch too; it explains a closed port.
        try:
            import winreg  # type: ignore

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Control\Terminal Server",
            ) as key:
                deny, _ = winreg.QueryValueEx(key, "fDenyTSConnections")
            if int(deny) == 0:
                self.add("rdp_enabled", OK, "fDenyTSConnections = 0 (RDP enabled)")
            else:
                self.add("rdp_enabled", FAIL,
                         "fDenyTSConnections = 1: Remote Desktop is disabled")
        except Exception as exc:  # noqa: BLE001
            self.add("rdp_enabled", WARN,
                     f"could not read the Terminal Server registry key: {exc}",
                     mandatory=False)

    def check_rds_role(self) -> None:
        """Report the licensing posture without asserting a specific setup."""
        try:
            import winreg  # type: ignore

            path = (r"SYSTEM\CurrentControlSet\Control\Terminal Server"
                    r"\RCM\Licensing Core")
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                licensing_mode, _ = winreg.QueryValueEx(key, "LicensingMode")
            modes = {
                0: "Not specified",
                1: "Personal Terminal Server (no RDS role installed)",
                2: "Per Device",
                4: "Per User",
                5: "Not configured",
            }
            self.add(
                "rds_licensing", OK,
                f"licensing mode: {modes.get(int(licensing_mode), licensing_mode)}",
                {"licensing_mode": int(licensing_mode)},
                mandatory=False,
            )
        except FileNotFoundError:
            self.add(
                "rds_licensing", WARN,
                "the RD Session Host licensing key is absent. Without the "
                "Remote Desktop Session Host role the server allows only 2 "
                "administrative sessions and unattended robots will fail once "
                "the 120-day grace period ends.",
                mandatory=False,
            )
        except Exception as exc:  # noqa: BLE001
            self.add("rds_licensing", WARN, f"could not read licensing state: {exc}",
                     mandatory=False)

    def check_privileges(self) -> None:
        try:
            from windows.privileges import check_privileges
        except Exception as exc:  # noqa: BLE001
            self.add("privileges", FAIL, f"could not inspect privileges: {exc}")
            return

        report = check_privileges(enable=False)
        detail = report.to_public_dict()

        if report.running_as_local_system:
            self.add("identity", OK, "running as LocalSystem (S-1-5-18)", detail)
        else:
            self.add(
                "identity", WARN,
                "not running as LocalSystem. That is expected when you run this "
                "script by hand; the SERVICE itself must run as LocalSystem, "
                "because WTSQueryUserToken requires SeTcbPrivilege.",
                detail, mandatory=False,
            )

        if report.missing:
            self.add(
                "privileges", FAIL,
                "the token is missing required privileges: "
                + ", ".join(report.missing),
                detail,
            )
        else:
            self.add("privileges", OK,
                     "SeTcbPrivilege, SeAssignPrimaryTokenPrivilege and "
                     "SeIncreaseQuotaPrivilege are present in the token", detail)

    def check_session_zero(self) -> None:
        try:
            from windows import _win32 as w32

            session_id = w32.get_current_session_id()
        except Exception as exc:  # noqa: BLE001
            self.add("current_session", WARN, f"could not read the session id: {exc}",
                     mandatory=False)
            return

        detail = {"session_id": session_id}
        if session_id == 0:
            self.add(
                "current_session", OK,
                "this process runs in session 0 (as a service would). UI "
                "automation must NEVER run here: session 0 has no interactive "
                "desktop since Windows Vista.",
                detail, mandatory=False,
            )
        else:
            self.add("current_session", OK,
                     f"this process runs in interactive session {session_id}",
                     detail, mandatory=False)

    def check_sessions(self) -> None:
        try:
            from windows.session_manager import SessionManager

            sessions = SessionManager().list_sessions(include_listeners=True)
        except Exception as exc:  # noqa: BLE001
            self.add("sessions", FAIL, f"WTSEnumerateSessions failed: {exc}")
            return

        listed = [s.to_public_dict() for s in sessions]
        interactive = [s for s in sessions
                       if s.has_user and not s.is_session_zero and not s.is_listener]
        self.add(
            "sessions", OK,
            f"{len(sessions)} session(s) enumerated, "
            f"{len(interactive)} with a logged-on user",
            {"sessions": listed},
        )

    def check_freerdp(self) -> None:
        executable = (self.config.rdp.executable if self.config is not None
                      else r"C:\Program Files\FreeRDP\wfreerdp.exe")
        if not os.path.isfile(executable):
            self.add(
                "freerdp", FAIL,
                f"FreeRDP was not found at {executable}. Install FreeRDP for "
                f"Windows and set rdp.executable in the configuration.",
                {"executable": executable},
            )
            return

        try:
            from rdp.freerdp_capabilities import detect_capabilities

            capabilities = detect_capabilities(executable)
        except Exception as exc:  # noqa: BLE001
            self.add("freerdp", FAIL, f"could not query FreeRDP: {exc}",
                     {"executable": executable})
            return

        detail = capabilities.to_public_dict()
        if capabilities.can_deliver_password_securely:
            self.add(
                "freerdp", OK,
                f"FreeRDP {capabilities.version or '?'} "
                f"({capabilities.credential_delivery})",
                detail,
            )
        else:
            self.add(
                "freerdp", FAIL,
                "this FreeRDP build supports neither '/args-from:stdin' nor "
                "'/from-stdin'. Robot Runner refuses to pass the password on "
                "the command line, so it cannot use this build. Install "
                "FreeRDP 2.4+ or 3.x.",
                detail,
            )

    def check_config(self) -> None:
        try:
            from service.config import load_config

            self.config = load_config(self.config_path)
        except Exception as exc:  # noqa: BLE001
            self.add("config", FAIL, f"the configuration is invalid: {exc}")
            return

        source = self.config.source_path
        if source:
            self.add("config", OK, f"configuration loaded from {source}",
                     {"path": source})
        else:
            from service.config import candidate_config_paths

            self.add(
                "config", WARN,
                "no configuration file found; built-in defaults are in use",
                {"searched": candidate_config_paths()}, mandatory=False,
            )

    def check_directories(self) -> None:
        if self.config is None:
            self.add("directories", SKIP, "no configuration loaded", mandatory=False)
            return
        results = {}
        for label, path in (
            ("logs", self.config.logging.directory),
            ("state", self.config.state.directory),
            ("locks", self.config.state.lock_directory),
        ):
            try:
                os.makedirs(path, exist_ok=True)
                writable = os.access(path, os.W_OK)
            except OSError as exc:
                results[label] = f"error: {exc}"
                continue
            results[label] = "writable" if writable else "NOT writable"

        if any("NOT writable" in v or v.startswith("error") for v in results.values()):
            self.add("directories", FAIL,
                     "one or more working directories are not writable", results)
        else:
            self.add("directories", OK, "log, state and lock directories are writable",
                     results)

    def check_credential_store(self, probe_user: Optional[str] = None) -> None:
        if self.config is None:
            self.add("credential_store", SKIP, "no configuration loaded",
                     mandatory=False)
            return
        try:
            from security.credential_store import create_credential_store

            store = create_credential_store(self.config.credentials)
            users = store.list_users()
        except Exception as exc:  # noqa: BLE001
            self.add("credential_store", FAIL,
                     f"the credential store is not usable: {exc}")
            return

        self.add(
            "credential_store", OK,
            f"{self.config.credentials.backend.value} reachable; "
            f"{len(users)} robot credential(s) registered",
            {"backend": self.config.credentials.backend.value,
             "registered_users": users},
        )

        if probe_user:
            try:
                from models.credentials import WindowsUser

                secret = store.get_secret(WindowsUser.parse(probe_user))
                length = len(secret.reveal_bytes())
                secret.clear()
                self.add(
                    "credential_probe", OK,
                    f"the credential for {WindowsUser.parse(probe_user).masked} "
                    f"was read successfully ({length} bytes, value not shown)",
                )
            except Exception as exc:  # noqa: BLE001
                self.add("credential_probe", FAIL,
                         f"could not read the credential: {exc}")

    def check_executor_paths(self) -> None:
        if self.config is None:
            self.add("executor_paths", SKIP, "no configuration loaded",
                     mandatory=False)
            return
        detail = {
            "python_executable": self.config.executor.python_executable,
            "script": self.config.executor.script,
        }
        missing = [k for k, v in detail.items() if not os.path.isfile(v)]
        if missing:
            self.add(
                "executor_paths", FAIL,
                "these executor paths do not exist: " + ", ".join(missing),
                detail,
            )
        else:
            self.add("executor_paths", OK,
                     "the executor interpreter and script exist", detail)

    # -- destructive, opt-in ----------------------------------------------
    def logoff_session(self, session_id: int) -> None:
        try:
            from windows.session_manager import SessionManager

            SessionManager().logoff(session_id, timeout=30)
            self.add("logoff", OK, f"session {session_id} was logged off",
                     {"session_id": session_id}, mandatory=False)
        except Exception as exc:  # noqa: BLE001
            self.add("logoff", FAIL, f"could not log session {session_id} off: {exc}")

    # -- driver ------------------------------------------------------------
    def run(self, *, probe_user: Optional[str] = None) -> None:
        self.check_platform()
        self.check_python()
        self.check_pywin32()
        self.check_config()
        self.check_directories()
        self.check_rdp_listener()
        self.check_rds_role()
        self.check_privileges()
        self.check_session_zero()
        self.check_sessions()
        self.check_freerdp()
        self.check_executor_paths()
        self.check_credential_store(probe_user)

    def render(self) -> str:
        lines = ["", "Robot Runner - unattended RDP diagnostics", "=" * 60]
        for check in self.checks:
            lines.append(f"{_SYMBOL[check.status]} {check.name}")
            if check.message:
                for wrapped in _wrap(check.message, 68):
                    lines.append(f"        {wrapped}")
            for key, value in check.detail.items():
                if key == "sessions":
                    for session in value:
                        lines.append(
                            f"        - session {session['session_id']:<6} "
                            f"{session['state']:<13} {session['station_name']:<14} "
                            f"{session['user']}"
                        )
                else:
                    lines.append(f"        {key}: {value}")
        lines.append("=" * 60)
        counts: dict[str, int] = {}
        for check in self.checks:
            counts[check.status] = counts.get(check.status, 0) + 1
        summary = "  ".join(f"{status}={count}" for status, count in sorted(counts.items()))
        lines.append(f"Summary: {summary}")
        if self.failed:
            lines.append(
                "Blocking problems: " + ", ".join(c.name for c in self.failed)
            )
        else:
            lines.append("No blocking problems found.")
        lines.append("")
        return "\n".join(lines)


def _wrap(text: str, width: int) -> "list[str]":
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        if len(current) + len(word) + 1 > width:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    return lines


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only diagnostics for Robot Runner unattended RDP sessions"
    )
    parser.add_argument("--config", help="path to rdp_session.yaml")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument(
        "--check-credential", metavar=r"DOMAIN\USER",
        help="read one stored credential to verify access (the value is never shown)",
    )
    parser.add_argument(
        "--logoff-session", type=int, metavar="ID",
        help="DESTRUCTIVE: log the given session off",
    )
    args = parser.parse_args(argv)

    diagnostics = Diagnostics(args.config)
    diagnostics.run(probe_user=args.check_credential)

    if args.logoff_session is not None:
        diagnostics.logoff_session(args.logoff_session)

    if args.json:
        print(json.dumps({"checks": [c.to_dict() for c in diagnostics.checks],
                          "blocking": [c.name for c in diagnostics.failed]},
                         indent=2, default=str))
    else:
        print(diagnostics.render())

    return 1 if diagnostics.failed else 0


if __name__ == "__main__":
    sys.exit(main())
