"""Especialista de correo electrónico: IMAP/SMTP (leer, buscar, adjuntos, enviar, responder)."""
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
from prompts.mail_prompts import SYSTEM_PROMPT
from toolset.mail import MailExecutor, MailSettings

INPUTS_KEY = "rpa_task_inputs"  # orchestration.executor.input_refs.CONFIG_KEY


def build_mail_agent(*, model=None, executor: MailExecutor | None = None, response_schema=None):
    """Construye el grafo sin invocar el modelo; admite inyección para pruebas offline."""
    selected = executor if executor is not None else MailExecutor()
    model = default_openrouter_model("mail") if model is None else model
    return create_agent(model=model, tools=selected.tools, system_prompt=SYSTEM_PROMPT,
                        name="MailAgent", response_format=response_schema,
                        middleware=[AgentModelConfigMiddleware("mail")])


# Construcción solo de metadatos: no conecta con el servidor ni crea el cliente del modelo.
executor = MailExecutor()
tools = executor.tools
_runtimes = {}
_runtime_lock = RLock()


def _runtime(config):
    settings = (config or {}).get("configurable", {}).get("mail", {})
    if not isinstance(settings, dict):
        raise ValueError("configurable.mail debe ser un objeto")
    MailSettings(**settings)  # valida opciones desconocidas antes de crear nada
    key = json.dumps(settings, sort_keys=True, default=str)
    with _runtime_lock:
        if key not in _runtimes:
            selected = executor if not settings and not executor._closed else MailExecutor(settings=settings)
            _runtimes[key] = (selected, build_mail_agent(executor=selected), RLock())
        return _runtimes[key]


def _content(result):
    if result.get("structured_response") is not None:
        value = result["structured_response"]
        return value.model_dump(mode="json") if hasattr(value, "model_dump") else value
    content = result["messages"][-1].content
    if isinstance(content, list):
        content = "\n".join(block.get("text", "") if isinstance(block, dict) else str(block) for block in content)
    return content


@tool("MailAgent")
def mail_task(task: str, config: RunnableConfig):
    """Agente de correo electrónico (IMAP/SMTP) sobre la cuenta configurada del robot. Lee la bandeja
    y otras carpetas; busca y filtra mensajes por remitente, destinatario, asunto, texto, fechas, no
    leídos y adjuntos; lee el contenido de un mensaje; descarga sus adjuntos a disco (rutas y sha256);
    marca mensajes como leídos o destacados y los mueve de carpeta; envía correos nuevos con adjuntos
    locales y responde a un mensaje en su mismo hilo. Solo envía a direcciones indicadas en el encargo
    o sus entradas, o al remitente del correo respondido, y no repite un envío ya hecho. No navega webs
    ni interpreta el contenido de los adjuntos (eso es de document, excel o system).
    """
    selected, agent, invocation_lock = _runtime(config)
    with invocation_lock:
        selected.begin_task(task, (config or {}).get("configurable", {}).get(INPUTS_KEY))
        result = agent.invoke({"messages": [{"role": "user", "content": task}]}, config=config)
        return mark_external_effects(_content(result), selected.delivered_effects())


registry.register(agent_id="mail", agent=mail_task, description=mail_task.description,
                  capabilities=[f"{item.name}: {item.description}" for item in tools])


def close_mail_runtimes():
    with _runtime_lock:
        for selected, _agent, lock in list(_runtimes.values()):
            with lock:
                selected.close()
        _runtimes.clear()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="MailAgent RPA specialist")
    parser.add_argument("task", nargs="?")
    parser.add_argument("--status", action="store_true", help="Comprobar la conexión con la cuenta de correo")
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv()
    try:
        if args.status:
            print(json.dumps(executor.invoke("mail_status"), ensure_ascii=False, indent=1))
        elif args.task:
            from services.logger import AgentLogger
            logger = AgentLogger(console=True)
            try:
                print(mail_task.invoke({"task": args.task}, config={
                    "run_name": "mail_agent", "tags": ["mail"], "callbacks": [logger],
                    "recursion_limit": 60}))
            finally:
                print(logger.format_summary())
                logger.close()
        else:
            parser.print_help()
    finally:
        close_mail_runtimes()
