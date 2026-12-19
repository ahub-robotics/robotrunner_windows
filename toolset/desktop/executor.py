"""Toolset LangChain para agent-desktop. Fuente: https://agent-browser.dev/desktop/commands

Mismo modelo que toolset/browser/executor.py: un adaptador de CLI solo con argv (sin
shell), herramientas con esquema documentado y get_toolset()/get_toolsets() por grupos.

Reglas deterministas del motor (no dependen del modelo):
- Modo headless siempre salvo configuración explícita (allow_headed): nunca mueve el
  ratón ni roba el foco. Las herramientas que exigen entrada física no se exponen.
- Texto de type/set_value por stdin, nunca en los argumentos del proceso.
- Una acción con efecto cuya entrega quedó incierta no se repite idéntica sin una
  observación intermedia (OBSERVE_FIRST).
- Registro de acciones con efecto entregadas en la tarea actual; el agente lo usa para
  marcar external_effect y que el motor no reintente la tarea a ciegas.
- Salida compacta (output.py) y acotada por max_output.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool

if __name__ == "__main__":  # permitir `python toolset/desktop/executor.py`
    _root = Path(__file__).resolve().parents[2]
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from toolset import secret_refs
from toolset.desktop.catalog import CATALOG, Spec
from toolset.desktop import tools as _tools  # noqa: F401  registra el catálogo
from toolset.desktop.output import (delivery_of, limit_text, parse_envelope, render_error,
                                    render_success)
from toolset.toolUtils import build_toolsets, create_args_schema, flatten_toolsets, render_argv

DEFAULT_GROUPS = ["System", "Apps & windows", "Observation", "Interaction", "Keyboard", "Mouse", "Wait"]
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STATE_DIR = ROOT / ".rpa" / "agent-desktop"
_STDIN_FIELDS = {"desktop_type": "text", "desktop_set_value": "value", "desktop_clipboard_set": "text"}
_TIMEOUT_FIELDS = ("timeout_ms", "wait_timeout_ms")
_FIND_DEFAULT_LIMIT = 20
# Un único escritorio: serializa los comandos de todos los executors de este proceso.
_DESKTOP_LOCK = threading.RLock()
# Entregas que pueden haber cambiado la app (todo salvo not_delivered conocido).
_UNCERTAIN = {"delivery_uncertain", "delivered_unverified", "unknown", None}


def _private_state_dir(path: Path) -> Path:
    """agent-desktop exige un directorio de estado propio, privado y que no sea enlace."""
    path = path.expanduser().absolute()
    if path.is_symlink():
        raise ValueError(f"El directorio de estado de agent-desktop no puede ser un enlace: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        path.chmod(0o700)
    return path


class DesktopExecutor:
    """Adaptador de agent-desktop por argv; no ejecuta nada al construirse."""

    def __init__(self, executable: str = "agent-desktop", timeout: float = 60,
                 allow_headed: bool = False, state_dir: str | Path | None = None,
                 max_output: int = 12000, groups: list[str] | None = None):
        if type(max_output) is not int or max_output < 500:
            raise ValueError("max_output debe ser un entero >= 500")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("timeout debe ser un número positivo")
        self.executable = executable
        self.timeout = float(timeout)
        self.allow_headed = bool(allow_headed)
        self.state_dir = Path(state_dir) if state_dir is not None else DEFAULT_STATE_DIR
        self.max_output = max_output
        self.groups = list(DEFAULT_GROUPS if groups is None else groups)
        self._effects: list[dict[str, Any]] = []
        self._uncertain_key: str | None = None
        self._closed = False
        self.tools = get_toolset(self, groups=self.groups)

    # -- registro de efectos por tarea ---------------------------------------------------
    def begin_task(self) -> None:
        with _DESKTOP_LOCK:
            self._effects = []
            self._uncertain_key = None

    def delivered_effects(self) -> list[dict[str, Any]]:
        with _DESKTOP_LOCK:
            return list(self._effects)

    def close(self) -> None:
        self._closed = True

    # -- ejecución -------------------------------------------------------------------------
    def _resolve_executable(self) -> str | None:
        if os.path.sep in self.executable:
            return self.executable if os.access(self.executable, os.X_OK) else None
        return shutil.which(self.executable)

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["AGENT_DESKTOP_HOME"] = str(_private_state_dir(self.state_dir))
        # La sesión/agente de otro proceso no debe mezclarse con la del robot.
        env.pop("AGENT_DESKTOP_SESSION", None)
        env.pop("AGENT_DESKTOP_AGENT_ID", None)
        return env

    def run_argv(self, argv: list[str], *, stdin: str | None = None, timeout: float | None = None) -> dict:
        """Ejecuta un comando y devuelve el sobre JSON (o uno sintético si falla el transporte)."""
        executable = self._resolve_executable()
        if executable is None:
            return {"ok": False, "command": argv[0] if argv else "", "error": {
                "code": "NOT_INSTALLED", "message": f"No se encuentra {self.executable!r} en PATH",
                "suggestion": "Instalar con: brew install agent-desktop",
                "disposition": {"delivery": "not_delivered", "retry": "safe"}}}
        command = [executable, *(["--headed"] if self.allow_headed else []), *argv]
        try:
            completed = subprocess.run(command, input=stdin, capture_output=True, text=True,
                                       timeout=timeout or self.timeout, check=False, env=self._env())
        except subprocess.TimeoutExpired:
            return {"ok": False, "command": argv[0], "error": {
                "code": "TIMEOUT", "message": f"Sin respuesta del CLI en {timeout or self.timeout:g}s",
                "disposition": {"delivery": "delivery_uncertain", "retry": "unknown"}}}
        except OSError as exc:
            return {"ok": False, "command": argv[0], "error": {
                "code": "NOT_INSTALLED", "message": f"No se pudo ejecutar agent-desktop: {exc}",
                "disposition": {"delivery": "not_delivered", "retry": "safe"}}}
        envelope = parse_envelope(completed.stdout)
        if envelope is None:
            tail = (completed.stderr or completed.stdout or "").strip()[-400:]
            return {"ok": False, "command": argv[0], "error": {
                "code": "CLI_OUTPUT", "message": f"Salida no JSON (código {completed.returncode}): {tail}",
                "disposition": {"delivery": "delivery_uncertain", "retry": "unknown"}}}
        return envelope

    def invoke(self, spec: Spec, values: dict[str, Any]) -> str:
        """Punto de entrada de cada herramienta: reglas deterministas + salida compacta."""
        with _DESKTOP_LOCK:
            try:
                argv, stdin = render(spec, secret_refs.resolve_refs(values))
            except KeyError as exc:
                return render_error({"ok": False, "error": {"code": "SECRET_REF", "message": str(exc),
                                     "disposition": {"delivery": "not_delivered", "retry": "unsafe"}}})
            key = json.dumps([spec.name, values], sort_keys=True, ensure_ascii=False, default=str)
            if spec.effect == "effect" and key == self._uncertain_key:
                return render_error({"ok": False, "error": {
                    "code": "OBSERVE_FIRST",
                    "message": "La misma acción acaba de terminar con entrega incierta; repetirla "
                               "podría duplicar su efecto.",
                    "disposition": {"delivery": "not_delivered", "retry": "safe"}}})
            envelope = self.run_argv(argv, stdin=stdin, timeout=_timeout_for(self.timeout, values))
            self._track(spec, values, key, envelope)
            if envelope.get("ok"):
                text = render_success(envelope.get("command") or argv[0], envelope.get("data"),
                                      keep_bounds=bool(values.get("include_bounds"))
                                      or values.get("property") == "bounds")
            else:
                text = render_error(envelope)
            return secret_refs.redact(limit_text(text, self.max_output))

    def _track(self, spec: Spec, values: dict, key: str, envelope: dict) -> None:
        if spec.effect == "observe":
            self._uncertain_key = None  # observar habilita volver a actuar
            return
        delivery = delivery_of(envelope)
        if spec.effect == "effect" and delivery != "not_delivered":
            target = values.get("ref") or values.get("combo") or values.get("app") or values.get("window_id")
            self._effects.append({"tool": spec.name, "target": target,
                                  "delivery": delivery or "unknown", "ok": bool(envelope.get("ok"))})
        self._uncertain_key = (key if spec.effect == "effect" and not envelope.get("ok")
                               and delivery in _UNCERTAIN else None)


def _timeout_for(default: float, values: dict) -> float:
    budget = max((values.get(field) or 0) for field in _TIMEOUT_FIELDS) / 1000
    return max(default, budget + 15)


def render(spec: Spec, values: dict[str, Any]) -> tuple[list[str], str | None]:
    """Argv del comando a partir de la plantilla, con los casos que la plantilla no expresa."""
    argv = render_argv(spec.command, values)
    stdin = None
    name = spec.name
    if name in _STDIN_FIELDS:
        stdin = str(values[_STDIN_FIELDS[name]])
    if name == "desktop_snapshot":
        argv.append("--compact")
        if not values.get("text_nodes"):
            argv.append("-i")
    elif name == "desktop_find":
        for state in values.get("states") or []:
            argv.extend(["--state", str(state)])
        if values.get("limit") is not None:
            argv.extend(["--limit", str(values["limit"])])
        elif not values.get("first"):
            argv.extend(["--limit", str(_FIND_DEFAULT_LIMIT)])
    elif name == "desktop_launch":
        # Formato --arg=VALOR para admitir valores que empiezan por guion.
        argv.extend(f"--arg={value}" for value in values.get("open_args") or [])
    elif name == "desktop_move_window":
        argv.extend([f"--x={values['x']}", f"--y={values['y']}"])
    elif name == "desktop_click_window_point":
        argv.extend(["--window-xy", f"{values['x']},{values['y']}"])
    return argv, stdin


def _schema(spec: Spec):
    return create_args_schema(spec.name, spec.arguments)


def get_toolsets(executor: DesktopExecutor | None = None,
                 groups: list[str] | None = None) -> dict[str, list[StructuredTool]]:
    """Grupo -> herramientas. Las que exigen entrada física solo con allow_headed=True."""
    executor = executor or DesktopExecutor()
    return build_toolsets(CATALOG, executor.invoke, groups=groups,
                          include=lambda spec: executor.allow_headed or not spec.headed,
                          schema_for=_schema)


def get_toolset(executor: DesktopExecutor | None = None,
                groups: list[str] | None = None) -> list[StructuredTool]:
    """Lista plana para create_agent(tools=...)."""
    return flatten_toolsets(get_toolsets(executor, groups))


if __name__ == "__main__":
    for group, specs in CATALOG.items():
        print(f"{group} ({len(specs)}): {', '.join(s.name for s in specs)}")
