"""Reusable system specialist, lazily creating its model only on invocation."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from threading import RLock

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from agents.utils.base import registry
from agents.utils.model_config import AgentModelConfigMiddleware, default_openrouter_model
from prompts.system_prompts import SYSTEM_PROMPT
from toolset.system import SystemExecutor


class SystemToolSelectionMiddleware(AgentMiddleware):
    """Keep provider requests bounded while all available ToolNode handlers remain registered."""
    def __init__(self, executor):
        self.executor = executor

    def _tools(self, request):
        # Narrow only the executor's own tools; keep tools that other middleware
        # contributes (e.g. read_task_input for inputs passed by reference).
        own = {tool.name for tool in self.executor.tools}
        extra = [tool for tool in request.tools if getattr(tool, "name", None) not in own]
        return [*self.executor.model_tools(), *extra]

    def wrap_model_call(self, request, handler):
        return handler(request.override(tools=self._tools(request)))

    async def awrap_model_call(self, request, handler):
        return await handler(request.override(tools=self._tools(request)))


def build_system_agent(*, model=None, executor: SystemExecutor | None = None, response_schema=None):
    """Build without invoking; inject a model/executor for offline testing or custom sessions."""
    executor = executor if executor is not None else SystemExecutor(base_dir=Path(__file__).resolve().parents[1])
    model = default_openrouter_model("system") if model is None else model
    return create_agent(model=model, tools=executor.tools, system_prompt=SYSTEM_PROMPT,
                        name="SystemAgent", response_format=response_schema,
                        middleware=[SystemToolSelectionMiddleware(executor), AgentModelConfigMiddleware("system")])


# Metadata-only construction: no model/client creation, shell execution or host mutation.
executor = SystemExecutor(base_dir=Path(__file__).resolve().parents[1])
tools = executor.tools
_runtimes = {}
_runtime_lock = RLock()


def _runtime(config):
    settings = (config or {}).get("configurable", {}).get("system", {})
    if not isinstance(settings, dict):
        raise ValueError("configurable.system must be an object")
    unknown = set(settings) - {"base_dir", "groups", "limits", "state_dir", "environment"}
    if unknown:
        raise ValueError(f"Unknown configurable.system settings: {sorted(unknown)}")
    # Do not put environment credentials in the persistent registry key or logs.
    if "environment" in settings:
        raise ValueError("Inject a SystemExecutor for private environment overrides; use credential references in workflow config")
    key = json.dumps(settings, sort_keys=True)
    with _runtime_lock:
        if key not in _runtimes:
            selected = (executor if not settings and not executor._closed else
                        SystemExecutor(**{"base_dir": Path(__file__).resolve().parents[1], **settings}))
            _runtimes[key] = (selected, build_system_agent(executor=selected), RLock())
        return _runtimes[key]


@tool("SystemAgent")
def system_task(task: str, config: RunnableConfig):
    """Agente de sistema: archivos, carpetas, rutas, búsqueda, contenido, compresión,
    backups, validación, procesos, scripts, red y transferencias. Gestiona capacidades
    del equipo, esperas, lotes y recursos mediante adaptadores disponibles por SO.
    Verifica efectos y devuelve rutas reales, resultados observados y fallos explícitos.
    """
    selected, agent, invocation_lock = _runtime(config)
    with invocation_lock:
        selected.reset_active_groups()
        result = agent.invoke({"messages": [{"role": "user", "content": task}]}, config=config)
    if result.get("structured_response") is not None:
        return result["structured_response"]
    return result["messages"][-1].content


registry.register(agent_id="system", agent=system_task, description=system_task.description,
                  capabilities=[f"{item.name}: {item.description}" for item in tools])


def close_system_runtimes():
    """Release jobs/connections owned by explicitly created system runtimes."""
    with _runtime_lock:
        failures = []
        for key, (selected, _, invocation_lock) in list(_runtimes.items()):
            try:
                with invocation_lock:
                    selected.close()
            except Exception as exc:
                details = getattr(exc, "details", None)
                failures.append(f"{exc} {details}" if details else str(exc))
            else:
                del _runtimes[key]
        try:
            executor.close()
        except Exception as exc:
            details = getattr(exc, "details", None)
            failures.append(f"{exc} {details}" if details else str(exc))
        if failures:
            raise RuntimeError("System resource cleanup failed: " + "; ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="SystemAgent RPA specialist")
    parser.add_argument("task", nargs="?", help="Natural-language task to execute")
    parser.add_argument("--capabilities", action="store_true", help="List local capabilities without an LLM")
    args = parser.parse_args()
    try:
        if args.capabilities:
            print(executor.run("system_capabilities"))
        elif args.task:
            from dotenv import load_dotenv
            from services.logger import AgentLogger
            load_dotenv()
            logger = AgentLogger(console=True)
            try:
                print(system_task.invoke({"task": args.task}, config={
                    "run_name": "system_agent", "tags": ["system", "automation"], "callbacks": [logger],
                }))
            finally:
                print(logger.format_summary())
                logger.close()
        else:
            parser.print_help()
    finally:
        close_system_runtimes()
