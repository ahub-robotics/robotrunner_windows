"""Arranque automático de Chrome con CDP clásico para el agente Browser.

Se activa solo cuando la aplicación lo pide (``RPA_CHROME_AUTOLAUNCH=1``; lo
fijan ``main.py`` y ``agents/BrowserAgent.py``), de modo que los tests y otros
usos no abren navegadores. La primera vez que un executor necesita el puerto
CDP configurado se comprueba ``/json/version``; si nadie escucha, se lanza
Chrome con ``--remote-debugging-port`` y un perfil propio y se espera a que
responda. Nunca cierra ni reinicia un Chrome que ya esté abierto.

Variables opcionales:
  RPA_CHROME_PROFILE   carpeta del perfil (por defecto ~/.chrome-rpa)
  RPA_CHROME_PATH      ejecutable de Chrome si no está en la ruta estándar
  RPA_CHROME_HEADLESS  "1" para lanzar sin ventana
  RPA_CHROME_TIMEOUT   segundos de espera al arrancar (por defecto 30)
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

AUTOLAUNCH_ENV = "RPA_CHROME_AUTOLAUNCH"
_LOCK = threading.Lock()
_READY_PORTS: set[int] = set()


class ChromeLaunchError(RuntimeError):
    """Chrome no pudo dejarse disponible en el puerto CDP pedido."""


def autolaunch_enabled(environment=None) -> bool:
    env = os.environ if environment is None else environment
    return str(env.get(AUTOLAUNCH_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}


def _local_port(target) -> int | None:
    """Puerto si el destino es local (``9222`` o ``http://127.0.0.1:9222``)."""
    if not isinstance(target, str) or not target.strip():
        return None
    target = target.strip()
    if target.isdigit():
        return int(target)
    try:
        parsed = urlsplit(target)
    except ValueError:
        return None
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"} and parsed.port:
        return parsed.port
    return None  # ws://, remotos, etc.: no se gestionan aquí


def _cdp_status(port: int) -> str:
    """'ready' | 'busy' (puerto ocupado sin CDP clásico) | 'free'."""
    try:
        # Con páginas pesadas Chrome puede tardar unos segundos en contestar: no es un puerto ajeno.
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=8) as response:
            data = json.loads(response.read().decode("utf-8", "replace") or "{}")
            return "ready" if isinstance(data, dict) and data.get("webSocketDebuggerUrl") else "busy"
    except urllib.error.HTTPError:
        return "busy"
    except (urllib.error.URLError, OSError, ValueError):
        pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return "busy" if sock.connect_ex(("127.0.0.1", port)) == 0 else "free"


def _chrome_executable() -> str | None:
    configured = os.environ.get("RPA_CHROME_PATH")
    if configured:
        return configured
    if sys.platform == "darwin":
        candidates = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                      str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                      "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    elif sys.platform == "win32":
        roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        candidates = [str(Path(r) / "Google/Chrome/Application/chrome.exe") for r in roots if r]
    else:
        candidates = [shutil.which(n) for n in ("google-chrome", "google-chrome-stable",
                                                "chromium", "chromium-browser")]
    return next((c for c in candidates if c and Path(c).exists()), None)


# Preferencias del perfil de automatización. La comprobación de contraseñas
# filtradas de Chrome abre, tras enviar un formulario de login, un diálogo modal
# del propio navegador ("Cambia tu contraseña"). Mientras está abierto Chrome
# descarta toda entrada a la pestaña (clics, teclas, scroll), también la de CDP,
# y la CLI sigue respondiendo "ok": el robot cree que ha pulsado y no pasa nada.
# Se desactiva junto con el guardado de contraseñas, que en un robot solo deja
# credenciales en el perfil.
AUTOMATION_PREFS = {
    "credentials_enable_service": False,
    "profile": {"password_manager_enabled": False, "password_manager_leak_detection": False},
}


def _profile_dir() -> Path:
    return Path(os.environ.get("RPA_CHROME_PROFILE") or Path.home() / ".chrome-rpa").expanduser()


def _merge(target: dict, updates: dict) -> bool:
    changed = False
    for key, value in updates.items():
        if isinstance(value, dict):
            current = target.get(key)
            if not isinstance(current, dict):
                current = target[key] = {}
                changed = True
            changed = _merge(current, value) or changed
        elif target.get(key) != value:
            target[key] = value
            changed = True
    return changed


def _preferences_file(profile: Path) -> Path:
    return profile / "Default" / "Preferences"


def profile_hardened(profile: Path) -> bool:
    """True si el perfil ya tiene las preferencias de automatización."""
    try:
        prefs = json.loads(_preferences_file(profile).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(prefs, dict) and not _merge(json.loads(json.dumps(prefs)), AUTOMATION_PREFS)


def prepare_profile(profile: Path) -> None:
    """Aplica AUTOMATION_PREFS al perfil. Solo con Chrome cerrado: al salir lo reescribe."""
    path = _preferences_file(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        prefs = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(prefs, dict):
            prefs = {}
    except FileNotFoundError:
        prefs = {}
    except (OSError, ValueError) as exc:
        raise ChromeLaunchError(f"No se pudieron leer las preferencias del perfil {profile}: {exc}") from exc
    if not _merge(prefs, AUTOMATION_PREFS):
        return
    temporary = path.with_name(path.name + ".rpa-tmp")
    temporary.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def _launch(port: int) -> None:
    _wait_profile_released()
    profile = _profile_dir()
    profile.mkdir(parents=True, exist_ok=True)
    prepare_profile(profile)
    args = [f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check", "--profile-directory=Default",
            # El robot trabaja aunque su ventana quede tapada (otra app a pantalla completa, escritorio
            # remoto): sin esto Chrome congela las pestañas ocultas y CDP deja de responder.
            "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling"]
    if os.environ.get("RPA_CHROME_HEADLESS", "").strip().lower() in {"1", "true", "yes", "on"}:
        args.append("--headless=new")
    if sys.platform == "darwin" and not os.environ.get("RPA_CHROME_PATH"):
        # open -n crea una instancia nueva aunque el Chrome habitual esté abierto.
        command = ["open", "-na", "Google Chrome", "--args", *args]
    else:
        executable = _chrome_executable()
        if executable is None:
            raise ChromeLaunchError("No se encontró Google Chrome; define RPA_CHROME_PATH")
        command = [executable, *args]
    kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True  # Chrome sobrevive al proceso de Python
    try:
        subprocess.Popen(command, **kwargs)
    except OSError as exc:
        raise ChromeLaunchError(f"No se pudo lanzar Chrome: {exc}") from exc


def _profile_processes() -> list[int]:
    """PIDs de cualquier proceso de Chrome que use el perfil del robot."""
    if sys.platform == "win32":
        return []
    try:
        listing = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True,
                                 text=True, timeout=10).stdout
    except Exception:  # sin ps disponible no se espera: se lanza como antes
        return []
    marker = f"--user-data-dir={_profile_dir()}"
    return [int(line.split(None, 1)[0]) for line in listing.splitlines()
            if marker in line and line.strip().split(None, 1)[0].isdigit()]


def _wait_profile_released(timeout: float = 30.0) -> None:
    """Un Chrome que se cierra sigue escribiendo el perfil unos segundos aunque el puerto ya esté libre.
    Abrir otro encima provoca el diálogo modal «error al abrir tu perfil» y deja Chrome colgado."""
    deadline = time.monotonic() + timeout
    while _profile_processes() and time.monotonic() < deadline:
        time.sleep(0.5)


def _own_hung_chrome(port: int) -> list[int]:
    """PIDs del Chrome del robot (su perfil y su puerto) que tiene el puerto sin responder a CDP."""
    if sys.platform == "win32":
        return []
    try:
        listing = subprocess.run(["ps", "-ax", "-o", "pid=,ppid=,command="], capture_output=True,
                                 text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    profile = str(_profile_dir())
    pids = []
    for line in listing.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and f"--remote-debugging-port={port}" in parts[2] and profile in parts[2]:
            pids.append(int(parts[0]))
    return pids


def _restart_hung_chrome(port: int) -> bool:
    """Si el puerto lo tiene el Chrome del propio robot colgado, lo espera y, si sigue igual, lo cierra."""
    pids = _own_hung_chrome(port)
    if not pids:
        return False
    deadline = time.monotonic() + float(os.environ.get("RPA_CHROME_HUNG_GRACE") or 60)
    while time.monotonic() < deadline:
        if _cdp_status(port) != "busy":
            return True
        time.sleep(1)
    print(f"[chrome_launcher] AVISO: el Chrome del robot en el puerto {port} no responde a CDP; "
          "se cierra y se relanza.", file=sys.stderr)
    import signal
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        for _ in range(20):
            if not _profile_processes() and _cdp_status(port) == "free":
                return True
            time.sleep(0.5)
        pids = _profile_processes() or pids
    return _cdp_status(port) != "busy"


def ensure_chrome_cdp(target) -> None:
    """Deja Chrome escuchando con CDP clásico en el puerto local de ``target``."""
    port = _local_port(target)
    if port is None:
        return
    with _LOCK:
        if port in _READY_PORTS and _cdp_status(port) == "ready":
            return
        status = _cdp_status(port)
        if status == "busy" and _restart_hung_chrome(port):
            status = _cdp_status(port)
        if status == "ready" and not profile_hardened(_profile_dir()):
            # Un Chrome abierto antes de este cambio: sus preferencias no pueden
            # tocarse en caliente. Se avisa para que se cierre y se relance.
            print(f"[chrome_launcher] AVISO: el Chrome del puerto {port} usa un perfil sin "
                  "AUTOMATION_PREFS; ciérralo para que se relance con ellas (un aviso de "
                  "contraseña filtrada bloquearía los clics tras un login).", file=sys.stderr)
        if status == "busy":
            raise ChromeLaunchError(
                f"El puerto {port} está ocupado pero no ofrece CDP clásico (/json/version). "
                "Suele ser el Chrome habitual con la depuración remota activada desde "
                "chrome://inspect. Desactívala o cierra ese Chrome y vuelve a ejecutar.")
        if status == "free":
            _launch(port)
            deadline = time.monotonic() + float(os.environ.get("RPA_CHROME_TIMEOUT") or 30)
            while _cdp_status(port) != "ready":
                if time.monotonic() > deadline:
                    raise ChromeLaunchError(f"Chrome no respondió en el puerto {port} a tiempo")
                time.sleep(0.5)
        _READY_PORTS.add(port)
