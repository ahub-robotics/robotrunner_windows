# interactive_launcher.py

import os
import argparse
import subprocess
import tempfile
import time
import tkinter as tk
import uuid
from tkinter import simpledialog

# Load pywin32's shared runtime before importing extension modules.  On some
# portable/virtual environments its DLL directory handle is released too soon.
import pywintypes
import win32api
import win32con
import win32cred
import win32process
import win32profile
import win32security
import win32ts


def ask_password(account: str) -> str:
    """Solicita una contraseña en una ventana modal visible desde PyCharm."""
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        password = simpledialog.askstring(
            "Conexión RDP",
            f"Contraseña de {account}:",
            show="*",
            parent=root,
        )
    finally:
        root.destroy()

    if not password:
        raise RuntimeError("Se canceló la introducción de la contraseña.")
    return password


def parse_resolution(value: str | tuple[int, int]) -> tuple[int, int]:
    """Validate a WIDTHxHEIGHT resolution or a ``(width, height)`` tuple."""
    try:
        if isinstance(value, tuple):
            width, height = value
        else:
            width_text, height_text = value.lower().replace(" ", "").split("x", 1)
            width, height = int(width_text), int(height_text)
        width, height = int(width), int(height)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Resoluci\u00f3n inv\u00e1lida: {value!r}. Usa, por ejemplo, 1920x1080."
        ) from exc
    if not (640 <= width <= 7680 and 480 <= height <= 4320):
        raise ValueError(f"Resoluci\u00f3n fuera de rango: {width}x{height}")
    return width, height


def create_rdp_session(
    target: str,
    username: str,
    password:str,
    domain: str | None = None,
    timeout: int = 90,
    resolution: str | tuple[int, int] = "1920x1080",
) -> int:
    """Abre una conexión RDP y espera a que aparezca la sesión del usuario."""
    width, height = parse_resolution(resolution)
    try:
        # A disconnected session has no visible RDP desktop. Reconnect it
        # instead of launching the robot invisibly in that session.
        return find_user_session(username, active_only=True)
    except RuntimeError:
        pass

    account = f"{domain}\\{username}" if domain else username
    credential_target = f"TERMSRV/{target}"


    win32cred.CredWrite(
        {
            "Type": win32cred.CRED_TYPE_DOMAIN_PASSWORD,
            "TargetName": credential_target,
            "UserName": account,
            "CredentialBlob": password,
            "Persist": win32cred.CRED_PERSIST_SESSION,
        },
        0,
    )
    password = None
    rdp_path = None

    try:
        rdp_settings = "\n".join(
            (
                f"full address:s:{target}",
                f"username:s:{account}",
                "authentication level:i:0",
                "prompt for credentials:i:0",
                "promptcredentialonce:i:0",
                "enablecredsspsupport:i:1",
                "screen mode id:i:1",
                f"desktopwidth:i:{width}",
                f"desktopheight:i:{height}",
                "smart sizing:i:0",
            )
        )
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-16",
            suffix=".rdp",
            delete=False,
        ) as rdp_file:
            rdp_file.write(rdp_settings)
            rdp_path = rdp_file.name

        subprocess.Popen(["mstsc.exe", rdp_path], close_fds=True)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                return find_user_session(username, active_only=True)
            except RuntimeError:
                time.sleep(1)

        raise TimeoutError(
            f"No apareció una sesión RDP de {account} en {timeout} segundos."
        )
    finally:
        if rdp_path:
            try:
                os.remove(rdp_path)
            except FileNotFoundError:
                pass
        try:
            win32cred.CredDelete(
                credential_target,
                win32cred.CRED_TYPE_DOMAIN_PASSWORD,
                0,
            )
        except pywintypes.error as exc:
            if exc.winerror != 1168:  # La credencial ya no existe.
                raise


def find_user_session(
    username: str | None = None,
    *,
    active_only: bool = False,
) -> int:
    """
    Busca una sesión gráfica activa o desconectada.
    Prioriza la sesión activa.
    """
    sessions = win32ts.WTSEnumerateSessions(
        win32ts.WTS_CURRENT_SERVER_HANDLE,
        1,
        0,
    )

    candidates = []

    for session in sessions:
        session_id = session["SessionId"]
        state = session["State"]

        allowed_states = (win32ts.WTSActive,) if active_only else (
            win32ts.WTSActive,
            win32ts.WTSDisconnected,
        )
        if state not in allowed_states:
            continue

        try:
            session_user = win32ts.WTSQuerySessionInformation(
                win32ts.WTS_CURRENT_SERVER_HANDLE,
                session_id,
                win32ts.WTSUserName,
            )
        except Exception:
            continue

        if not session_user:
            continue

        if username and session_user.lower() != username.lower():
            continue

        priority = 0 if state == win32ts.WTSActive else 1
        candidates.append((priority, session_id, session_user))

    if not candidates:
        raise RuntimeError(
            "No existe una sesión gráfica activa o desconectada "
            "para el usuario solicitado."
        )

    candidates.sort()
    _, session_id, session_user = candidates[0]

    print(f"Usando sesión {session_id} del usuario {session_user}")
    return session_id


def launch_with_scheduled_task(
    executable: str,
    arguments: list[str] | None,
    username: str,
    working_directory: str,
) -> int:
    import win32com.client

    """Inicia un proceso en la sesión interactiva sin requerir LocalSystem."""
    account = (
        username
        if "\\" in username
        else f"{os.environ['COMPUTERNAME']}\\{username}"
    )
    task_name = f"RDPLauncher_{uuid.uuid4().hex}"
    service = win32com.client.Dispatch("Schedule.Service")
    service.Connect()
    root_folder = service.GetFolder("\\")
    definition = service.NewTask(0)

    definition.Principal.UserId = account
    definition.Principal.LogonType = 3  # TASK_LOGON_INTERACTIVE_TOKEN
    definition.Principal.RunLevel = 1  # TASK_RUNLEVEL_HIGHEST
    definition.Settings.Enabled = True
    definition.Settings.AllowDemandStart = True
    definition.Settings.ExecutionTimeLimit = "PT0S"
    definition.Settings.DisallowStartIfOnBatteries = False
    definition.Settings.StopIfGoingOnBatteries = False

    action = definition.Actions.Create(0)  # TASK_ACTION_EXEC
    action.Path = executable
    action.Arguments = subprocess.list2cmdline(arguments or [])
    action.WorkingDirectory = working_directory

    registered = root_folder.RegisterTaskDefinition(
        task_name,
        definition,
        6,  # TASK_CREATE_OR_UPDATE
        account,
        None,
        3,  # TASK_LOGON_INTERACTIVE_TOKEN
    )

    try:
        running = registered.Run("")
        deadline = time.monotonic() + 10
        process_id = 0
        while time.monotonic() < deadline:
            process_id = running.EnginePID
            if process_id:
                break
            time.sleep(0.2)

        if not process_id:
            raise RuntimeError("El Programador de tareas no inició el proceso.")

        print(f"Proceso iniciado mediante tarea interactiva. PID={process_id}")
        return process_id
    finally:
        root_folder.DeleteTask(task_name, 0)


def launch_in_session(
    executable: str,
    arguments: list[str] | None = None,
    username: str | None = None,
    working_directory: str | None = None,
) -> int:
    session_id = find_user_session(username)

    working_directory = (
        working_directory
        or os.path.dirname(executable)
        or os.getcwd()
    )

    # Requiere que el proceso se ejecute como LocalSystem.
    try:
        impersonation_token = win32ts.WTSQueryUserToken(session_id)
    except pywintypes.error as exc:
        if exc.winerror != 1314 or not username:
            raise
        print(
            "Sin privilegio LocalSystem; usando una tarea programada "
            "interactiva."
        )
        return launch_with_scheduled_task(
            executable,
            arguments,
            username,
            working_directory,
        )

    primary_token = win32security.DuplicateTokenEx(
        impersonation_token,
        win32con.MAXIMUM_ALLOWED,
        None,
        win32security.SecurityImpersonation,
        win32security.TokenPrimary,
    )

    environment = win32profile.CreateEnvironmentBlock(
        primary_token,
        False,
    )

    startup_info = win32process.STARTUPINFO()
    startup_info.lpDesktop = r"winsta0\default"
    startup_info.dwFlags = win32process.STARTF_USESHOWWINDOW
    startup_info.wShowWindow = win32con.SW_SHOW

    command = subprocess.list2cmdline(
        [executable, *(arguments or [])]
    )

    flags = (
        win32con.CREATE_NEW_CONSOLE
        | win32con.CREATE_UNICODE_ENVIRONMENT
    )

    process_handle = None
    thread_handle = None

    try:
        (
            process_handle,
            thread_handle,
            process_id,
            thread_id,
        ) = win32process.CreateProcessAsUser(
            primary_token,
            executable,
            command,
            None,
            None,
            False,
            flags,
            environment,
            working_directory,
            startup_info,
        )

        print(
            f"Proceso iniciado. PID={process_id}, "
            f"sesión={session_id}"
        )
        return process_id

    finally:
        if thread_handle:
            win32api.CloseHandle(thread_handle)

        if process_handle:
            win32api.CloseHandle(process_handle)

        win32api.CloseHandle(primary_token)
        win32api.CloseHandle(impersonation_token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Inicia un proceso en una sesi\u00f3n RDP")
    parser.add_argument(
        "--resolution",
        default="1920x1080",
        help="Resoluci\u00f3n RDP, por ejemplo 1280x720 o 1920x1080",
    )
    args = parser.parse_args()
    rdp_user = os.environ.get("RDP_TEST_USER")
    create_rdp_session(
        target="AUTOMATEHUB",
        username=rdp_user,
        domain="AUTOMATEHUB",
        password=os.environ["RDP_TEST_PASSWORD"],
        resolution=args.resolution,
    )

    python_executable = (
        r"C:\Users\Administrator\Robot\Robots\94UOIMCB0GD4\venv\Scripts\python.exe"
    )
    executor_script = (
        r"C:\Users\Administrator\Robot\Robots\94UOIMCB0GD4\main.py"
    )

    launch_in_session(
        executable=python_executable,
        arguments=[executor_script],
        username=rdp_user,
        working_directory=os.path.dirname(executor_script),
    )
