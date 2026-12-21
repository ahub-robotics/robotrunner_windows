"""Reusable document specialist with local tools and lazy model creation."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from threading import RLock

from langchain.agents import create_agent
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from agents.utils.base import registry
from agents.utils.model_config import AgentModelConfigMiddleware, default_openrouter_model
from prompts.document_prompts import SYSTEM_PROMPT
from toolset.document import DocumentExecutor


def build_document_agent(*, model=None, executor: DocumentExecutor | None = None,
                         response_schema=None):
    """Build the graph without invoking a model; supports offline test injection."""
    selected = executor if executor is not None else DocumentExecutor(base_dir=Path(__file__).resolve().parents[1])
    model = default_openrouter_model("document") if model is None else model
    return create_agent(model=model, tools=selected.tools, system_prompt=SYSTEM_PROMPT,
                        name="DocumentAgent", response_format=response_schema,
                        middleware=[AgentModelConfigMiddleware("document")])


# Registry construction is metadata-only, including when optional native/Python
# dependencies are absent. Capability probing is an explicit tool operation.
executor = DocumentExecutor(base_dir=Path(__file__).resolve().parents[1])
tools = executor.tools
_runtimes = {}
_runtime_lock = RLock()


def _runtime(config):
    settings = (config or {}).get("configurable", {}).get("document", {})
    if not isinstance(settings, dict):
        raise ValueError("configurable.document must be an object")
    unknown = set(settings) - {"base_dir", "groups", "limits", "tesseract", "pdftoppm", "pdfinfo"}
    if unknown:
        raise ValueError(f"Unknown configurable.document settings: {sorted(unknown)}")
    key = json.dumps(settings, sort_keys=True)
    with _runtime_lock:
        if key not in _runtimes:
            selected = executor if not settings and not executor._closed else DocumentExecutor(
                **{"base_dir": Path(__file__).resolve().parents[1], **settings})
            _runtimes[key] = (selected, build_document_agent(executor=selected), RLock())
        return _runtimes[key]


@tool("DocumentAgent")
def document_task(task: str, config: RunnableConfig):
    """Agente documental de SOLO LECTURA: inspecciona imágenes/PDF, realiza OCR local, revisa
    imágenes y extrae campos conforme a un esquema con evidencia de origen, página y región.
    Valida campos obligatorios, fechas e importes y comunica ausencias o ambigüedades.
    No crea ni modifica archivos: para generar un Word, PDF o HTML usa transform con op render_document.
    """
    _selected, agent, invocation_lock = _runtime(config)
    with invocation_lock:
        result = agent.invoke({"messages": [{"role": "user", "content": task}]}, config=config)
    if result.get("structured_response") is not None:
        return result["structured_response"]
    return result["messages"][-1].content


registry.register(agent_id="document", agent=document_task, description=document_task.description,
                  capabilities=[f"{item.name}: {item.description}" for item in tools])


def close_document_runtimes():
    """Release cached OCR evidence from document runtimes owned by this module."""
    with _runtime_lock:
        for selected, _agent, lock in list(_runtimes.values()):
            with lock:
                selected.close()
        _runtimes.clear()
        executor.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="DocumentAgent RPA specialist")
    parser.add_argument("task", nargs="?")
    parser.add_argument("--capabilities", action="store_true")
    args = parser.parse_args()
    try:
        if args.capabilities:
            print(executor.run("document_capabilities"))
        elif args.task:
            from dotenv import load_dotenv
            load_dotenv()
            print(document_task.invoke({"task": args.task}))
        else:
            parser.print_help()
    finally:
        close_document_runtimes()
