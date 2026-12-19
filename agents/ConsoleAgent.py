"""Especialista de Robot Console: colas, items, assets, logs y ejecuciones (robot-manager)."""
from __future__ import annotations

import argparse
import json
from threading import RLock

from langchain.agents import create_agent
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from agents.DesktopAgent import mark_external_effects
from agents.utils.base import registry
from agents.utils.model_config import AgentModelConfigMiddleware, default_openrouter_model
from prompts.console_prompts import SYSTEM_PROMPT
from toolset.console import ConsoleExecutor, ConsoleSettings


def build_console_agent(*, model=None, executor: ConsoleExecutor | None = None, response_schema=None):
    """Construye el grafo sin invocar el modelo; admite inyección para pruebas offline."""
    selected = executor if executor is not None else ConsoleExecutor()
    model = default_openrouter_model("console") if model is None else model
    return create_agent(model=model, tools=selected.tools, system_prompt=SYSTEM_PROMPT,
                        name="ConsoleAgent", response_format=response_schema,
                        middleware=[AgentModelConfigMiddleware("console")])


# Construcción solo de metadatos: no conecta con la consola ni crea el cliente del modelo.
executor = ConsoleExecutor()
tools = executor.tools
_runtimes = {}
_runtime_lock = RLock()


def _runtime(config):
    settings = (config or {}).get("configurable", {}).get("console", {})
    if not isinstance(settings, dict):
        raise ValueError("configurable.console debe ser un objeto")
    ConsoleSettings(**settings)  # valida opciones desconocidas antes de crear nada
    key = json.dumps(settings, sort_keys=True, default=str)
    with _runtime_lock:
        if key not in _runtimes:
            selected = executor if not settings and not executor._closed else ConsoleExecutor(settings=settings)
            _runtimes[key] = (selected, build_console_agent(executor=selected), RLock())
        return _runtimes[key]


def _content(result):
    if result.get("structured_response") is not None:
        value = result["structured_response"]
        return value.model_dump(mode="json") if hasattr(value, "model_dump") else value
    content = result["messages"][-1].content
    if isinstance(content, list):
        content = "\n".join(block.get("text", "") if isinstance(block, dict) else str(block) for block in content)
    return content


@tool("ConsoleAgent")
def console_task(task: str, config: RunnableConfig):
    """Agente de Robot Console, el orquestador de robots. Gestiona colas de trabajo: crear colas,
    añadir items (con control de duplicados), listar, reservar los siguientes pendientes y marcar
    cada item como ok, fail o pending. Lee assets de la consola (variables y credenciales; las
    contraseñas se entregan como referencia secret:... que browser, desktop y system usan sin
    verla). Envía logs y excepciones de negocio o de sistema a la ejecución, lee los parámetros y
    archivos con los que la consola lanzó el robot, cambia el estado de la ejecución y consulta
    robots y su formulario de parámetros. No navega webs ni maneja archivos por contenido.
    """
    selected, agent, invocation_lock = _runtime(config)
    with invocation_lock:
        selected.begin_task()
        result = agent.invoke({"messages": [{"role": "user", "content": task}]}, config=config)
        return mark_external_effects(_content(result), selected.delivered_effects())


registry.register(agent_id="console", agent=console_task, description=console_task.description,
                  capabilities=[f"{item.name}: {item.description}" for item in tools])


def close_console_runtimes():
    with _runtime_lock:
        for selected, _agent, lock in list(_runtimes.values()):
            with lock:
                selected.close()
        _runtimes.clear()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ConsoleAgent RPA specialist")
    parser.add_argument("task", nargs="?")
    parser.add_argument("--status", action="store_true", help="Comprobar la conexión con Robot Console")
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    try:
        if args.status:
            print(json.dumps(executor.invoke("console_status"), ensure_ascii=False, indent=1))
        elif args.task:
            from services.logger import AgentLogger
            logger = AgentLogger(console=True)
            try:
                print(console_task.invoke({"task": args.task}, config={
                    "run_name": "console_agent", "tags": ["console"], "callbacks": [logger],
                    "recursion_limit": 60}))
            finally:
                print(logger.format_summary())
                logger.close()
        else:
            parser.print_help()
    finally:
        close_console_runtimes()
