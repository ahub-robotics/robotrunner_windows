"""Especialista de bases de datos SQL: explora el esquema, consulta y (si se pide) modifica datos.

Para consultas ya conocidas el planificador usa el paso transform (op sql_query), sin modelo;
este agente es para cuando hay que descubrir tablas y columnas o redactar la consulta.
"""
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
from prompts.database_prompts import SYSTEM_PROMPT
from toolset.database import DatabaseExecutor


def build_database_agent(*, model=None, executor: DatabaseExecutor | None = None, response_schema=None):
    """Construye el grafo sin invocar el modelo; admite inyección para pruebas offline."""
    selected = executor if executor is not None else DatabaseExecutor()
    model = default_openrouter_model("database") if model is None else model
    return create_agent(model=model, tools=selected.tools, system_prompt=SYSTEM_PROMPT,
                        name="DatabaseAgent", response_format=response_schema,
                        middleware=[AgentModelConfigMiddleware("database")])


executor = DatabaseExecutor()
tools = executor.tools
_runtimes = {}
_runtime_lock = RLock()


def _runtime(config):
    settings = (config or {}).get("configurable", {}).get("database", {}) or {}
    if not isinstance(settings, dict):
        raise ValueError("configurable.database debe ser un objeto")
    key = json.dumps(settings, sort_keys=True, default=str)
    with _runtime_lock:
        if key not in _runtimes:
            selected = executor if not settings else DatabaseExecutor(settings=dict(settings))
            _runtimes[key] = (selected, build_database_agent(executor=selected), RLock())
        return _runtimes[key]


def _content(result):
    if result.get("structured_response") is not None:
        value = result["structured_response"]
        return value.model_dump(mode="json") if hasattr(value, "model_dump") else value
    content = result["messages"][-1].content
    if isinstance(content, list):
        content = "\n".join(block.get("text", "") if isinstance(block, dict) else str(block) for block in content)
    return content


@tool("DatabaseAgent")
def database_task(task: str, config: RunnableConfig):
    """Agente de bases de datos SQL (PostgreSQL, MySQL/MariaDB, SQL Server, SQLite). Descubre tablas y
    columnas, redacta y ejecuta consultas de solo lectura con parámetros (filtros, uniones, agregados) y
    devuelve los registros o guarda el resultado completo en CSV/XLSX/JSON. Modifica datos (INSERT/UPDATE/
    DELETE) solo si el encargo lo pide y la configuración lo permite. Las conexiones van por referencia
    ('secret:env/DB_...', nombre configurado o sqlite:///archivo.db); nunca maneja contraseñas.
    """
    selected, agent, invocation_lock = _runtime(config)
    with invocation_lock:
        selected.begin_task(task)
        result = agent.invoke({"messages": [{"role": "user", "content": task}]}, config=config)
        return mark_external_effects(_content(result), selected.delivered_effects())


registry.register(agent_id="database", agent=database_task, description=database_task.description,
                  capabilities=[f"{item.name}: {item.description}" for item in tools])


def close_database_runtimes():
    from toolset.database.client import dispose_all

    with _runtime_lock:
        for selected, _agent, lock in list(_runtimes.values()):
            with lock:
                selected.close()
        _runtimes.clear()
    dispose_all()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="DatabaseAgent RPA specialist")
    parser.add_argument("task", nargs="?")
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    try:
        if args.task:
            from services.logger import AgentLogger
            logger = AgentLogger(console=True)
            try:
                print(database_task.invoke({"task": args.task}, config={
                    "run_name": "database_agent", "tags": ["database"], "callbacks": [logger],
                    "recursion_limit": 60}))
            finally:
                print(logger.format_summary())
                logger.close()
        else:
            parser.print_help()
    finally:
        close_database_runtimes()
