"""Especialista de scraping por recetas: aprende selectores con LLM y extrae sin LLM."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from threading import RLock

from langchain.agents import create_agent
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langchain_openrouter import ChatOpenRouter

from agents.utils.base import registry
from agents.utils.model_config import (AgentModelConfigMiddleware, default_openrouter_model,
                                       resolve_agent_model_settings)
from prompts.scraper_prompts import SYSTEM_PROMPT
from toolset.scraper import ScraperExecutor

ROOT = Path(__file__).resolve().parents[1]
DATASET_KEY = "__rpa_dataset__"


def reviewer_model(config: RunnableConfig | None = None) -> ChatOpenRouter:
    """Modelo del revisor final; configurable con configurable.models.scraper_reviewer."""
    settings = resolve_agent_model_settings(config, "scraper_reviewer")
    return ChatOpenRouter(model=settings["model"], temperature=settings["temperature"],
                          timeout=round(settings["timeout_seconds"] * 1000), model_kwargs={"retries": None})


def build_scraper_agent(*, model=None, executor: ScraperExecutor | None = None, response_schema=None):
    """Construye el grafo sin invocar el modelo; admite inyección para pruebas offline."""
    selected = executor if executor is not None else ScraperExecutor(base_dir=ROOT, reviewer_factory=reviewer_model)
    model = default_openrouter_model("scraper") if model is None else model
    return create_agent(model=model, tools=selected.tools, system_prompt=SYSTEM_PROMPT,
                        name="ScraperAgent", response_format=response_schema,
                        middleware=[AgentModelConfigMiddleware("scraper")])


executor = ScraperExecutor(base_dir=ROOT, reviewer_factory=reviewer_model)
tools = executor.tools
_runtimes = {}
_runtime_lock = RLock()


def _runtime(config):
    settings = (config or {}).get("configurable", {}).get("scraper", {})
    if not isinstance(settings, dict):
        raise ValueError("configurable.scraper debe ser un objeto")
    key = json.dumps(settings, sort_keys=True)
    with _runtime_lock:
        if key not in _runtimes:
            selected = (executor if not settings and not executor._closed else
                        ScraperExecutor(base_dir=ROOT, settings=settings, reviewer_factory=reviewer_model))
            _runtimes[key] = (selected, build_scraper_agent(executor=selected), RLock())
        return _runtimes[key]


def resolve_dataset_refs(value, selected: ScraperExecutor):
    """Sustituye {"__rpa_dataset__": {...}} por las filas reales guardadas en disco."""
    if isinstance(value, dict):
        if set(value) == {DATASET_KEY}:
            reference = value[DATASET_KEY]
            if not isinstance(reference, dict) or not isinstance(reference.get("dataset_id"), str):
                raise ValueError("Referencia de dataset inválida")
            dataset = selected.datasets.get(reference["dataset_id"])
            fields = reference.get("fields") or None
            return dataset.public_rows(fields)
        return {key: resolve_dataset_refs(item, selected) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_dataset_refs(item, selected) for item in value]
    return value


def _final_value(result, selected):
    if result.get("structured_response") is not None:
        value = result["structured_response"]
        value = value.model_dump(mode="json") if hasattr(value, "model_dump") else value
        return resolve_dataset_refs(value, selected)
    content = result["messages"][-1].content
    if isinstance(content, list):
        content = "\n".join(block.get("text", "") if isinstance(block, dict) else str(block) for block in content)
    text = content.strip()
    if text.startswith("```"):
        text = "\n".join(text.splitlines()[1:-1]).strip()
    if DATASET_KEY not in text:
        return content
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return content
    # El adaptador del motor vuelve a interpretar el texto JSON y valida el contrato.
    return json.dumps(resolve_dataset_refs(parsed, selected), ensure_ascii=False, default=str)


@tool("ScraperAgent")
def scraper_task(task: str, config: RunnableConfig):
    """Agente de scraping masivo: extrae datos estructurados de muchas páginas con la misma
    plantilla (listados paginados, fichas de detalle, catálogos) en webs públicas. Aprende con
    un LLM una receta de selectores CSS/XPath a partir de una muestra, la valida en páginas no
    vistas, extrae todas las páginas por código sin LLM, revisa la calidad (vacíos, tipos,
    duplicados, atípicos y un LLM revisor) y guarda en Excel, CSV o JSON. Reutiliza recetas ya
    validadas del sitio. No interactúa con la web (cookies, formularios, login, clics): para eso
    usa browser antes y pásale las URLs resultantes. Admite búsquedas reflejadas en la URL.
    """
    selected, agent, invocation_lock = _runtime(config)
    with invocation_lock:
        result = agent.invoke({"messages": [{"role": "user", "content": task}]}, config=config)
    return _final_value(result, selected)


registry.register(agent_id="scraper", agent=scraper_task, description=scraper_task.description,
                  capabilities=[f"{item.name}: {item.description}" for item in tools])


def close_scraper_runtimes():
    with _runtime_lock:
        for selected, _agent, lock in list(_runtimes.values()):
            with lock:
                selected.close()
        _runtimes.clear()
        executor.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ScraperAgent RPA specialist")
    parser.add_argument("task", nargs="?")
    args = parser.parse_args()
    try:
        if args.task:
            from dotenv import load_dotenv
            from services.logger import AgentLogger
            load_dotenv()
            logger = AgentLogger(console=True)
            try:
                print(scraper_task.invoke({"task": args.task}, config={
                    "run_name": "scraper_agent", "tags": ["scraper"], "callbacks": [logger],
                    "recursion_limit": 80}))
            finally:
                print(logger.format_summary())
                logger.close()
        else:
            parser.print_help()
    finally:
        close_scraper_runtimes()
