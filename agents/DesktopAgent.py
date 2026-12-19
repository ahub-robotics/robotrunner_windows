"""Especialista de escritorio: maneja apps nativas por accesibilidad con agent-desktop."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from threading import RLock

from langchain.agents import create_agent
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from agents.utils.base import registry
from agents.utils.final_answer import FAILURE_KEY
from agents.utils.model_config import AgentModelConfigMiddleware, default_openrouter_model
from prompts.desktop_prompts import SYSTEM_PROMPT
from toolset.desktop import DesktopExecutor
from toolset.desktop.catalog import CATALOG
from toolset.desktop.scripting import DOCUMENT_TOOLS

ROOT = Path(__file__).resolve().parents[1]
_SETTINGS = {"executable", "timeout", "allow_headed", "state_dir", "max_output", "groups"}


def build_desktop_agent(*, model=None, executor: DesktopExecutor | None = None, response_schema=None):
    """Construye el grafo sin invocar el modelo; admite inyección para pruebas offline."""
    selected = executor if executor is not None else DesktopExecutor()
    model = default_openrouter_model("desktop") if model is None else model
    return create_agent(model=model, tools=[*selected.tools, *DOCUMENT_TOOLS], system_prompt=SYSTEM_PROMPT,
                        name="DesktopAgent", response_format=response_schema,
                        middleware=[AgentModelConfigMiddleware("desktop")])


# Construcción solo de metadatos: no lanza agent-desktop ni crea el cliente del modelo.
executor = DesktopExecutor()
tools = executor.tools
_runtimes = {}
_runtime_lock = RLock()


def _runtime(config):
    settings = (config or {}).get("configurable", {}).get("desktop", {})
    if not isinstance(settings, dict):
        raise ValueError("configurable.desktop debe ser un objeto")
    unknown = set(settings) - _SETTINGS
    if unknown:
        raise ValueError(f"Opciones desconocidas en configurable.desktop: {sorted(unknown)}")
    key = json.dumps(settings, sort_keys=True)
    with _runtime_lock:
        if key not in _runtimes:
            selected = executor if not settings and not executor._closed else DesktopExecutor(**settings)
            _runtimes[key] = (selected, build_desktop_agent(executor=selected), RLock())
        return _runtimes[key]


def _content(result):
    if result.get("structured_response") is not None:
        value = result["structured_response"]
        return value.model_dump(mode="json") if hasattr(value, "model_dump") else value
    content = result["messages"][-1].content
    if isinstance(content, list):
        content = "\n".join(block.get("text", "") if isinstance(block, dict) else str(block)
                            for block in content)
    return content


def mark_external_effects(value, effects: list[dict]):
    """Regla determinista: si la tarea falla tras entregar acciones con efecto en la app,
    la señal de fallo lleva external_effect=true para que el motor no la repita a ciegas."""
    if not effects:
        return value
    parsed, as_text = value, isinstance(value, str)
    if as_text:
        text = value.strip()
        if text.startswith("```"):
            text = "\n".join(text.splitlines()[1:-1]).strip()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return value
    if not isinstance(parsed, dict) or not isinstance(parsed.get(FAILURE_KEY), dict):
        return value
    failure = dict(parsed[FAILURE_KEY])
    failure["external_effect"] = True
    evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
    failure["evidence"] = {**evidence, "desktop_actions": effects[-10:]}
    marked = {**parsed, FAILURE_KEY: failure}
    return json.dumps(marked, ensure_ascii=False) if as_text else marked


@tool("DesktopAgent")
def desktop_task(task: str, config: RunnableConfig):
    """Agente de aplicaciones nativas de escritorio (macOS, Windows, Linux) mediante el árbol
    de accesibilidad del sistema, sin capturas ni coordenadas y sin quitar el foco al usuario.
    Abre apps, lee ventanas, tablas, campos y mensajes, rellena campos, marca casillas, elige
    opciones, pulsa botones y elementos de menú, y atiende diálogos nativos (guardar/abrir
    archivo, permisos, alertas, avisos propios del navegador que no forman parte de la página).
    Úsalo para programas de escritorio (ERP, app de Excel, utilidades del sistema) y diálogos
    del SO. No navega webs (browser), no lee ni escribe archivos Excel/CSV por contenido
    (excel, system) y no extrae datos masivos de webs (scraper). Devuelve los datos leídos y el
    resultado verificado de cada acción, o el bloqueo concreto.
    """
    selected, agent, invocation_lock = _runtime(config)
    with invocation_lock:
        selected.begin_task()
        result = agent.invoke({"messages": [{"role": "user", "content": task}]}, config=config)
        return mark_external_effects(_content(result), selected.delivered_effects())


registry.register(agent_id="desktop", agent=desktop_task, description=desktop_task.description,
                  capabilities=[f"{item.name}: {item.description}" for item in tools])


def close_desktop_runtimes():
    with _runtime_lock:
        for selected, _agent, lock in list(_runtimes.values()):
            with lock:
                selected.close()
        _runtimes.clear()
        executor.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="DesktopAgent RPA specialist")
    parser.add_argument("task", nargs="?")
    parser.add_argument("--status", action="store_true", help="Comprobar agent-desktop y permisos")
    args = parser.parse_args()
    try:
        if args.status:
            print(executor.invoke(CATALOG["System"][0], {}))
        elif args.task:
            from dotenv import load_dotenv
            from services.logger import AgentLogger
            load_dotenv()
            logger = AgentLogger(console=True)
            try:
                print(desktop_task.invoke({"task": args.task}, config={
                    "run_name": "desktop_agent", "tags": ["desktop"], "callbacks": [logger],
                    "recursion_limit": 80}))
            finally:
                print(logger.format_summary())
                logger.close()
        else:
            parser.print_help()
    finally:
        close_desktop_runtimes()
