"""Ruta real del CLI agent-browser, también en Windows.

En Windows, ``subprocess.run(["agent-browser", ...])`` falla con WinError 2:
CreateProcess solo prueba ``.exe`` y npm instala ``agent-browser.cmd``. Además,
lanzar el ``.cmd`` pasa por ``cmd.exe``, que reinterpreta ``&``, ``|`` o ``^``
de las URL. Por eso se busca primero el binario nativo que trae el paquete npm
(``node_modules/agent-browser/bin/agent-browser-win32-<arch>.exe``), al lado del
``.cmd`` que haya en el PATH, y solo si no está se usa lo que encuentre
``shutil.which`` (que sí respeta PATHEXT). ``RPA_AGENT_BROWSER_BIN`` lo fuerza.
En macOS y Linux no cambia nada.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
from typing import Mapping

OVERRIDE_ENV = "RPA_AGENT_BROWSER_BIN"
DEFAULT_NAME = "agent-browser"


def _native_binary(shim_dir: Path) -> str | None:
    bin_dir = shim_dir / "node_modules" / "agent-browser" / "bin"
    try:
        candidates = sorted(bin_dir.glob("agent-browser-win32-*.exe"))
    except OSError:
        return None
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return str(candidate)
        except OSError:
            continue
    return None


def resolve_agent_browser(executable: str = DEFAULT_NAME, *, environ: Mapping[str, str] | None = None,
                          windows: bool | None = None, which=shutil.which) -> str:
    """Ejecutable que hay que pasar a ``subprocess`` para ``executable``."""
    env = os.environ if environ is None else environ
    on_windows = (os.name == "nt") if windows is None else windows
    if executable != DEFAULT_NAME:
        return executable  # explícito: se respeta tal cual
    override = (env.get(OVERRIDE_ENV) or "").strip()
    if override:
        return override
    if not on_windows:
        return executable
    path = env.get("PATH")
    found = which(DEFAULT_NAME, path=path) if path is not None else which(DEFAULT_NAME)
    search_dirs = [Path(found).parent] if found else []
    # Instalación global de npm aunque el PATH del usuario no la incluya.
    if env.get("ProgramFiles"):
        search_dirs.append(Path(env["ProgramFiles"]) / "nodejs")
    if env.get("APPDATA"):
        search_dirs.append(Path(env["APPDATA"]) / "npm")
    for directory in search_dirs:
        native = _native_binary(directory)
        if native:
            return native
    return found or executable
