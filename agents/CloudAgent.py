"""Especialista de archivos remotos: Google Drive, OneDrive/SharePoint, SFTP, FTP y carpetas locales."""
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
from prompts.cloud_prompts import SYSTEM_PROMPT
from toolset.cloud import CloudExecutor, CloudSettings

INPUTS_KEY = "rpa_task_inputs"  # orchestration.executor.input_refs.CONFIG_KEY


def build_cloud_agent(*, model=None, executor: CloudExecutor | None = None, response_schema=None):
    """Construye el grafo sin invocar el modelo; admite inyección para pruebas offline."""
    selected = executor if executor is not None else CloudExecutor()
    model = default_openrouter_model("cloud") if model is None else model
    return create_agent(model=model, tools=selected.tools, system_prompt=SYSTEM_PROMPT,
                        name="CloudAgent", response_format=response_schema,
                        middleware=[AgentModelConfigMiddleware("cloud")])


# Construcción solo de metadatos: no conecta con el servidor ni crea el cliente del modelo.
executor = CloudExecutor()
tools = executor.tools
_runtimes = {}
_runtime_lock = RLock()


def _runtime(config):
    settings = (config or {}).get("configurable", {}).get("cloud", {})
    if not isinstance(settings, dict):
        raise ValueError("configurable.cloud debe ser un objeto")
    CloudSettings(**settings)  # valida opciones desconocidas antes de crear nada
    key = json.dumps(settings, sort_keys=True, default=str)
    with _runtime_lock:
        if key not in _runtimes:
            selected = executor if not settings and not executor._closed else CloudExecutor(settings=settings)
            _runtimes[key] = (selected, build_cloud_agent(executor=selected), RLock())
        return _runtimes[key]


def _content(result):
    if result.get("structured_response") is not None:
        value = result["structured_response"]
        return value.model_dump(mode="json") if hasattr(value, "model_dump") else value
    content = result["messages"][-1].content
    if isinstance(content, list):
        content = "\n".join(block.get("text", "") if isinstance(block, dict) else str(block) for block in content)
    return content


@tool("CloudAgent")
def cloud_task(task: str, config: RunnableConfig):
    """Agente de archivos remotos: Google Drive, OneDrive, SharePoint, servidores SFTP y FTP/FTPS y
    carpetas locales sincronizadas (rutas 'remoto:/carpeta/archivo'). Lista y busca archivos por nombre,
    comodín y fecha; descarga archivos o carpetas a disco (rutas y sha256; los documentos de Google se
    exportan a Office); sube archivos locales sin duplicar los que ya están iguales; crea carpetas, mueve,
    renombra y borra (a la papelera) solo lo que el encargo nombra. No lee el contenido de los archivos
    (eso es de excel, document o system) ni navega webs.
    """
    selected, agent, invocation_lock = _runtime(config)
    with invocation_lock:
        selected.begin_task(task, (config or {}).get("configurable", {}).get(INPUTS_KEY))
        result = agent.invoke({"messages": [{"role": "user", "content": task}]}, config=config)
        return mark_external_effects(_content(result), selected.delivered_effects())


registry.register(agent_id="cloud", agent=cloud_task, description=cloud_task.description,
                  capabilities=[f"{item.name}: {item.description}" for item in tools])


def close_cloud_runtimes():
    with _runtime_lock:
        for selected, _agent, lock in list(_runtimes.values()):
            with lock:
                selected.close()
        _runtimes.clear()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="CloudAgent RPA specialist")
    parser.add_argument("task", nargs="?")
    parser.add_argument("--status", action="store_true", help="Comprobar los remotos configurados")
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    try:
        if args.status:
            print(json.dumps(executor.invoke("cloud_status"), ensure_ascii=False, indent=1))
        elif args.task:
            from services.logger import AgentLogger
            logger = AgentLogger(console=True)
            try:
                print(cloud_task.invoke({"task": args.task}, config={
                    "run_name": "cloud_agent", "tags": ["cloud"], "callbacks": [logger],
                    "recursion_limit": 60}))
            finally:
                print(logger.format_summary())
                logger.close()
        else:
            parser.print_help()
    finally:
        close_cloud_runtimes()
