"""One source of per-agent OpenRouter defaults and invocation-time overrides."""
from __future__ import annotations

from collections.abc import Mapping
import math
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ModelRequest
from langchain_core.runnables import RunnableConfig
from langchain_core.messages import SystemMessage
from langchain_openrouter import ChatOpenRouter
from langgraph.config import get_config

from agents.utils.task_inputs import read_task_input, resolve_tool_request
from agents.utils.final_answer import awith_final_answer_repair, with_final_answer_repair
from agents.utils.model_retry import ainvoke_with_retry, invoke_with_retry
from agents.utils.planner_model import PlannerChatOpenRouter
from agents.utils.visual_history import limit_screenshot_history
from agents.utils.link_history import compact_link_samples
from agents.utils.browser_progress import guard_browser_progress, resolve_browser_progress_settings
from agents.utils.collection_progress import guard_collection_progress, resolve_collection_progress_settings


_TRANSPORT_DEFAULTS = {
    "timeout_seconds": 120.0,
    "max_retries": 2,
    "retry_backoff_seconds": 1.0,
}
DEFAULT_AGENT_MODELS = {
    "planner": {"model": "openai/gpt-6-luna", "temperature": 0.0, **_TRANSPORT_DEFAULTS},
    "browser": {"model": "openai/gpt-6-luna", "temperature": 0.0,
                "parallel_tool_calls": False, "max_screenshots": 2, **_TRANSPORT_DEFAULTS},
    "captcha_solver": {"model": "openai/gpt-6-sol", "temperature": 0.0,
                       "parallel_tool_calls": False, "max_screenshots": 2, **_TRANSPORT_DEFAULTS},
    "excel": {"model": "openai/gpt-6-luna", "temperature": 0.8, **_TRANSPORT_DEFAULTS},
    "system": {"model": "openai/gpt-6-luna", "temperature": 0.0,
               "parallel_tool_calls": False, **_TRANSPORT_DEFAULTS},
    "document": {"model": "openai/gpt-6-luna", "temperature": 0.0,
                 "parallel_tool_calls": False, **_TRANSPORT_DEFAULTS},
    # Scraping por recetas: el agente aprende selectores; el revisor juzga el dataset final.
    "scraper": {"model": "openai/gpt-6-sol", "temperature": 0.0,
                "parallel_tool_calls": False, **_TRANSPORT_DEFAULTS},
    "scraper_reviewer": {"model": "openai/gpt-6-luna", "temperature": 0.0, **_TRANSPORT_DEFAULTS},
    # Escritorio por accesibilidad (agent-desktop): texto, sin visión.
    "desktop": {"model": "openai/gpt-6-luna", "temperature": 0.0,
                "parallel_tool_calls": False, **_TRANSPORT_DEFAULTS},
    # Robot Console (colas, items, assets, logs): solo herramientas HTTP, sin visión.
    "console": {"model": "openai/gpt-6-luna", "temperature": 0.0,
                "parallel_tool_calls": False, **_TRANSPORT_DEFAULTS},
    # Correo IMAP/SMTP: solo herramientas, sin visión.
    "mail": {"model": "openai/gpt-6-luna", "temperature": 0.0,
             "parallel_tool_calls": False, **_TRANSPORT_DEFAULTS},
    # Archivos remotos (Drive, OneDrive/SharePoint, SFTP/FTP): solo herramientas, sin visión.
    "cloud": {"model": "openai/gpt-6-luna", "temperature": 0.0,
              "parallel_tool_calls": False, **_TRANSPORT_DEFAULTS},
    # Mensajería (Telegram, Slack, Teams, WhatsApp): solo herramientas, sin visión.
    "messaging": {"model": "openai/gpt-6-luna", "temperature": 0.0,
                  "parallel_tool_calls": False, **_TRANSPORT_DEFAULTS},
    # Bases de datos SQL: explora el esquema y escribe consultas; solo herramientas.
    "database": {"model": "openai/gpt-6-luna", "temperature": 0.0,
                 "parallel_tool_calls": False, **_TRANSPORT_DEFAULTS},
    # Reconocimiento previo al planner: necesita visión para interpretar capturas.
    "recon": {"model": "openai/gpt-6-luna", "temperature": 0.0,
              "parallel_tool_calls": False, "max_screenshots": 2, **_TRANSPORT_DEFAULTS},
}
_NO_TASK_INPUT_AGENTS = {"planner", "recon"}
_SCREENSHOT_AGENTS = {"browser", "captcha_solver", "recon"}
_OPTIONS = {"model", "temperature", "parallel_tool_calls", *_TRANSPORT_DEFAULTS}


def _mapping(value, path: str) -> Mapping:
    if not isinstance(value, Mapping):
        raise ValueError(f"{path} debe ser un objeto.")
    return value


def _configurable(config: RunnableConfig | None) -> Mapping:
    root = {} if config is None else _mapping(config, "config")
    return _mapping(root.get("configurable", {}), "config.configurable")


def _options(value, path: str, *, allowed: set[str] = _OPTIONS) -> dict[str, Any]:
    options = _mapping(value, path)
    unknown = set(options) - allowed
    if unknown:
        raise ValueError(f"Opciones desconocidas en {path}: {', '.join(sorted(map(str, unknown)))}.")
    result = dict(options)
    if "model" in result:
        model = result["model"]
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"{path}.model debe ser un identificador de modelo no vacío.")
        result["model"] = model.strip()
    if "temperature" in result:
        temperature = result["temperature"]
        if type(temperature) not in (int, float) or not 0 <= temperature <= 2 or not math.isfinite(temperature):
            raise ValueError(f"{path}.temperature debe ser un número finito entre 0 y 2.")
        result["temperature"] = float(temperature)
    if "parallel_tool_calls" in result and type(result["parallel_tool_calls"]) is not bool:
        raise ValueError(f"{path}.parallel_tool_calls debe ser true o false.")
    for key, minimum, maximum in (("timeout_seconds", 0.001, 3600),
                                  ("retry_backoff_seconds", 0, 60)):
        if key in result:
            value = result[key]
            if type(value) not in (int, float) or not minimum <= value <= maximum or not math.isfinite(value):
                raise ValueError(f"{path}.{key} debe ser un número finito entre {minimum} y {maximum}.")
            result[key] = float(value)
    for key, maximum in (("max_retries", 5), ("max_screenshots", 100)):
        if key in result and (type(result[key]) is not int or not 0 <= result[key] <= maximum):
            raise ValueError(f"{path}.{key} debe ser un entero entre 0 y {maximum}.")
    return result


def validate_agent_models(config: RunnableConfig | None = None) -> dict[str, dict[str, Any]]:
    """Validate all roles and return independent, fully resolved settings.

    Only the model-related sections are interpreted. Runtime configuration such
    as callbacks, thread IDs, planner retry limits and browser tools is preserved.
    The legacy browser_model block may coexist with models.browser only when
    their explicitly shared fields agree.
    """
    configurable = _configurable(config)
    models = _mapping(configurable.get("models", {}), "config.configurable.models")
    unknown = set(models) - set(DEFAULT_AGENT_MODELS)
    if unknown:
        raise ValueError(f"Agentes desconocidos en configurable.models: {', '.join(sorted(map(str, unknown)))}.")
    resolved = {agent_id: dict(defaults) for agent_id, defaults in DEFAULT_AGENT_MODELS.items()}
    overrides = {}
    for agent_id, value in models.items():
        allowed = _OPTIONS | {"max_screenshots"} if agent_id in _SCREENSHOT_AGENTS else _OPTIONS
        overrides[agent_id] = _options(value, f"configurable.models.{agent_id}", allowed=allowed)
    legacy = _options(configurable.get("browser_model", {}), "configurable.browser_model",
                      allowed={"temperature", "parallel_tool_calls"})
    browser = overrides.get("browser", {})
    conflicts = {key for key in legacy.keys() & browser.keys() if legacy[key] != browser[key]}
    if conflicts:
        raise ValueError("Conflicto entre configurable.browser_model y configurable.models.browser "
                         f"en: {', '.join(sorted(conflicts))}.")
    resolved["browser"].update(legacy)
    for agent_id, settings in overrides.items():
        resolved[agent_id].update(settings)
    return resolved


def resolve_agent_model_settings(config: RunnableConfig | None, agent_id: str) -> dict[str, Any]:
    """Resolve one known agent, rejecting invalid settings elsewhere as well."""
    if not isinstance(agent_id, str) or agent_id not in DEFAULT_AGENT_MODELS:
        raise ValueError(f"Agente de modelo desconocido: {agent_id!r}.")
    return validate_agent_models(config)[agent_id]


def default_openrouter_model(agent_id: str) -> ChatOpenRouter:
    """Construct an agent's default model using the existing OpenRouter setup."""
    settings = resolve_agent_model_settings(None, agent_id)
    # OpenRouter's timeout is in milliseconds. Explicit retries=None is needed:
    # max_retries=0 alone leaves this SDK's own default retry policy active.
    kwargs = {"model": settings["model"], "temperature": settings["temperature"],
              "timeout": round(settings["timeout_seconds"] * 1000),
              "model_kwargs": {"retries": None}}
    if "parallel_tool_calls" in settings:
        kwargs["model_kwargs"]["parallel_tool_calls"] = settings["parallel_tool_calls"]
    model_class = PlannerChatOpenRouter if agent_id == "planner" else ChatOpenRouter
    return model_class(**kwargs)


def _selected_model(model, model_name: str):
    if not isinstance(model, ChatOpenRouter):
        raise ValueError("Cambiar el modelo mediante configurable.models requiere una instancia "
                         "ChatOpenRouter; omite model para conservar el modelo inyectado.")
    if model.model_name == model_name:
        return model
    cloned = model.model_copy(update={"model_name": model_name})
    # model_copy preserves clients, but also cached metadata for the old model.
    # Refresh only the clone so structured-output selection and callbacks agree
    # with the provider request. Profile resolution is local SDK metadata.
    cloned.profile = cloned._resolve_model_profile()
    cloned.__dict__.pop("_serialized", None)
    return cloned


class AgentModelConfigMiddleware(AgentMiddleware):
    """Apply one role's settings without mutating its shared model or client."""

    def __init__(self, agent_id: str):
        if not isinstance(agent_id, str) or agent_id not in DEFAULT_AGENT_MODELS:
            raise ValueError(f"Agente de modelo desconocido: {agent_id!r}.")
        self.agent_id = agent_id
        # Task agents can page through inputs passed by reference; the planner and
        # the pre-planning recon run outside any task and receive no task inputs.
        self.tools = [] if agent_id in _NO_TASK_INPUT_AGENTS else [read_task_input]

    def _configured(self, request: ModelRequest) -> ModelRequest:
        config = get_config()
        settings = resolve_agent_model_settings(config, self.agent_id)
        model_name = settings.pop("model")
        timeout_seconds = settings.pop("timeout_seconds")
        settings.pop("max_retries")
        settings.pop("retry_backoff_seconds")
        max_screenshots = settings.pop("max_screenshots", None)
        model = request.model
        model_settings = {**request.model_settings, **settings}
        explicit = _configurable(config).get("models", {}).get(self.agent_id, {})
        if "model" in explicit:
            model = _selected_model(model, model_name)
            # A stale provider keyword must not override the selected real model.
            model_settings.pop("model", None)
            model_settings.pop("model_name", None)
        if isinstance(model, ChatOpenRouter):
            # These are SDK send options, not completion-body parameters. Bind
            # them per call to preserve the shared client's configuration.
            model_settings.update(timeout_ms=round(timeout_seconds * 1000), retries=None)
        messages = request.messages
        if self.agent_id == "browser":
            progress_warning = guard_browser_progress(
                messages, **resolve_browser_progress_settings(config),
            )
            if progress_warning:
                messages = [*messages, SystemMessage(content=progress_warning)]
            collection_warning = guard_collection_progress(
                request.messages, **resolve_collection_progress_settings(config),
            )
            if collection_warning:
                messages = [*messages, SystemMessage(content=collection_warning)]
        if max_screenshots is not None:
            messages = limit_screenshot_history(messages, max_screenshots)
        if self.agent_id == "browser":
            messages = compact_link_samples(messages)
        return request.override(model=model, model_settings=model_settings, messages=messages)

    def wrap_model_call(self, request, handler):
        configured = self._configured(request)
        if not isinstance(configured.model, ChatOpenRouter):
            return with_final_answer_repair(configured, handler)
        config = get_config()
        settings = resolve_agent_model_settings(config, self.agent_id)
        # A final answer that is not valid JSON gets one in-conversation repair turn.
        return with_final_answer_repair(configured, lambda req: invoke_with_retry(
            req, handler, agent_id=self.agent_id, settings=settings, config=config))

    async def awrap_model_call(self, request, handler):
        configured = self._configured(request)
        if not isinstance(configured.model, ChatOpenRouter):
            return await awith_final_answer_repair(configured, handler)
        config = get_config()
        settings = resolve_agent_model_settings(config, self.agent_id)
        return await awith_final_answer_repair(configured, lambda req: ainvoke_with_retry(
            req, handler, agent_id=self.agent_id, settings=settings, config=config))

    def _guard_tool(self, request):
        if self.agent_id == "browser":
            guard_browser_progress(
                request.state.get("messages", []), pending_tool=request.tool_call,
                **resolve_browser_progress_settings(get_config()),
            )
            guard_collection_progress(
                request.state.get("messages", []), pending_tool=request.tool_call,
                **resolve_collection_progress_settings(get_config()),
            )

    def wrap_tool_call(self, request, handler):
        self._guard_tool(request)
        request, error = resolve_tool_request(request)
        if error is not None:
            return error
        return handler(request)

    async def awrap_tool_call(self, request, handler):
        self._guard_tool(request)
        request, error = resolve_tool_request(request)
        if error is not None:
            return error
        return await handler(request)
