"""Especialista de mensajería: Telegram, Slack, Microsoft Teams y WhatsApp."""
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
from prompts.messaging_prompts import SYSTEM_PROMPT
from toolset.messaging import MessagingExecutor, MessagingSettings

INPUTS_KEY = "rpa_task_inputs"  # orchestration.executor.input_refs.CONFIG_KEY


def build_messaging_agent(*, model=None, executor: MessagingExecutor | None = None, response_schema=None):
    """Construye el grafo sin invocar el modelo; admite inyección para pruebas offline."""
    selected = executor if executor is not None else MessagingExecutor()
    model = default_openrouter_model("messaging") if model is None else model
    return create_agent(model=model, tools=selected.tools, system_prompt=SYSTEM_PROMPT,
                        name="MessagingAgent", response_format=response_schema,
                        middleware=[AgentModelConfigMiddleware("messaging")])


# Construcción solo de metadatos: no conecta con el servidor ni crea el cliente del modelo.
executor = MessagingExecutor()
tools = executor.tools
_runtimes = {}
_runtime_lock = RLock()


def _runtime(config):
    settings = (config or {}).get("configurable", {}).get("messaging", {})
    if not isinstance(settings, dict):
        raise ValueError("configurable.messaging debe ser un objeto")
    MessagingSettings(**settings)  # valida opciones desconocidas antes de crear nada
    key = json.dumps(settings, sort_keys=True, default=str)
    with _runtime_lock:
        if key not in _runtimes:
            selected = executor if not settings and not executor._closed else MessagingExecutor(settings=settings)
            _runtimes[key] = (selected, build_messaging_agent(executor=selected), RLock())
        return _runtimes[key]


def _content(result):
    if result.get("structured_response") is not None:
        value = result["structured_response"]
        return value.model_dump(mode="json") if hasattr(value, "model_dump") else value
    content = result["messages"][-1].content
    if isinstance(content, list):
        content = "\n".join(block.get("text", "") if isinstance(block, dict) else str(block) for block in content)
    return content


@tool("MessagingAgent")
def messaging_task(task: str, config: RunnableConfig):
    """Agente de mensajería: envía avisos, informes y archivos a chats y canales de Telegram, Slack,
    Microsoft Teams (webhook del canal) y WhatsApp (Cloud API), y lee los mensajes recientes o las
    respuestas a un mensaje en Telegram y Slack. Destinos 'proveedor' (el destino por defecto que configuró
    el usuario) o 'proveedor:destino'. Solo escribe al destino por defecto o a los indicados en el encargo y
    no repite un envío ya hecho. No envía correos (eso es de mail) ni navega webs.
    """
    selected, agent, invocation_lock = _runtime(config)
    with invocation_lock:
        selected.begin_task(task, (config or {}).get("configurable", {}).get(INPUTS_KEY))
        result = agent.invoke({"messages": [{"role": "user", "content": task}]}, config=config)
        return mark_external_effects(_content(result), selected.delivered_effects())


registry.register(agent_id="messaging", agent=messaging_task, description=messaging_task.description,
                  capabilities=[f"{item.name}: {item.description}" for item in tools])


def close_messaging_runtimes():
    with _runtime_lock:
        for selected, _agent, lock in list(_runtimes.values()):
            with lock:
                selected.close()
        _runtimes.clear()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="MessagingAgent RPA specialist")
    parser.add_argument("task", nargs="?")
    parser.add_argument("--status", action="store_true", help="Comprobar las cuentas de mensajería")
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    try:
        if args.status:
            print(json.dumps(executor.invoke("msg_status"), ensure_ascii=False, indent=1))
        elif args.task:
            from services.logger import AgentLogger
            logger = AgentLogger(console=True)
            try:
                print(messaging_task.invoke({"task": args.task}, config={
                    "run_name": "messaging_agent", "tags": ["messaging"], "callbacks": [logger],
                    "recursion_limit": 60}))
            finally:
                print(logger.format_summary())
                logger.close()
        else:
            parser.print_help()
    finally:
        close_messaging_runtimes()
