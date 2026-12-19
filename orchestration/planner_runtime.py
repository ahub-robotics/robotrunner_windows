"""Planificación con diagnóstico y presupuesto de correcciones por petición."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelResponse
from langchain.agents.structured_output import StructuredOutputValidationError, ToolStrategy
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel

from agents.utils.model_config import AgentModelConfigMiddleware, validate_agent_models
from agents.utils.planner_model import PlannerChatOpenRouter
from services.plan_repair import PlanPatch
from services.planner_validation import PlanningValidationSession


def resolve_planner_settings(config: RunnableConfig | None = None) -> dict[str, Any]:
    """Validar las opciones sin alterar el config compartido con la contabilidad."""
    configurable = (config or {}).get("configurable", {})
    if not isinstance(configurable, Mapping):
        raise ValueError("config.configurable debe ser un objeto.")
    options = configurable.get("planner", {})
    if not isinstance(options, Mapping):
        raise ValueError("config.configurable.planner debe ser un objeto.")
    unknown = set(options) - {"max_validation_retries", "diagnostics_path", "max_fresh_attempts"}
    if unknown:
        raise ValueError(f"Opciones de planner desconocidas: {', '.join(sorted(map(str, unknown)))}.")
    retries = options.get("max_validation_retries", 2)
    if type(retries) is not int or retries < 0:
        raise ValueError("planner.max_validation_retries debe ser un entero mayor o igual que cero.")
    path = options.get("diagnostics_path")
    if path is not None and (
        not isinstance(path, (str, Path)) or isinstance(path, str) and not path.strip()
    ):
        raise ValueError("planner.diagnostics_path debe ser una ruta no vacía o null.")
    fresh = options.get("max_fresh_attempts", 1)
    if type(fresh) is not int or fresh < 1:
        raise ValueError("planner.max_fresh_attempts debe ser un entero mayor o igual que 1.")
    return {
        "max_validation_retries": retries,
        "diagnostics_path": Path(path).expanduser() if path is not None else None,
        "max_fresh_attempts": fresh,
    }


class _PlanningRepair(AgentMiddleware):
    """Keep the first draft and request local edits on subsequent model calls."""

    def __init__(self, session: PlanningValidationSession):
        self.session = session

    def _request(self, request):
        repairing = self.session.repair_draft is not None
        schema = PlanPatch if repairing else self.session.plan_model
        strategy = ToolStrategy(schema=schema, handle_errors=self.session.handle_error,
                                tool_message_content="Propuesta recibida para validación.")
        return request.override(response_format=strategy), repairing

    def _response(self, response, repairing):
        parsed = response.structured_response
        if parsed is None:
            return response  # ToolStrategy already recorded a schema rejection.
        if not repairing and isinstance(parsed, self.session.plan_model):
            return response
        message = next(item for item in reversed(response.result) if isinstance(item, AIMessage))
        call = next(call for call in message.tool_calls
                    if call.get("name") in {PlanPatch.__name__, self.session.plan_model.__name__})
        candidate = None
        try:
            if not repairing or not isinstance(parsed, PlanPatch):
                raise ValueError("La primera propuesta debe ser Plan; las correcciones deben ser PlanPatch.")
            candidate = self.session.apply_repair(parsed)
            plan = self.session.plan_model.model_validate(candidate)
        except Exception as exc:
            error = StructuredOutputValidationError(call["name"], exc, message)
            if candidate is None:
                feedback = self.session.handle_error(error)
            else:
                feedback = self.session.handle_error(error, candidate=candidate)
            return ModelResponse(result=[message, ToolMessage(
                content=feedback, tool_call_id=call["id"], name=call["name"], status="error")])
        return ModelResponse(result=[message, ToolMessage(
            content="Corrección aplicada; Plan completo validado.",
            tool_call_id=call["id"], name=call["name"])], structured_response=plan)

    def wrap_model_call(self, request, handler):
        narrowed, repairing = self._request(request)
        return self._response(handler(narrowed), repairing)

    async def awrap_model_call(self, request, handler):
        narrowed, repairing = self._request(request)
        return self._response(await handler(narrowed), repairing)


class _PlanningResponseGuard(AgentMiddleware):
    """Detener respuestas sin Plan antes de que LangChain las repita sin límite."""

    def __init__(self, session: PlanningValidationSession):
        self.session = session

    def after_model(self, state, runtime):
        if state.get("structured_response") is not None:
            return None
        message = next((item for item in reversed(state.get("messages", []))
                        if isinstance(item, AIMessage)), None)
        if message is not None and any(
            call.get("name") in {self.session.plan_model.__name__, PlanPatch.__name__}
            for call in message.tool_calls
        ):
            # ToolStrategy ya registró el error y añadió el feedback de reparación.
            return None
        self.session.finish(state)  # Registra y lanza missing_response.
        return None

    async def aafter_model(self, state, runtime):
        return self.after_model(state, runtime)


def _with_lessons(input: Any, lessons: list[str]) -> Any:
    """Añade al intento nuevo los rechazos del intento atascado, para que no repita el planteamiento."""
    if not lessons or not isinstance(input, Mapping) or not isinstance(input.get("messages"), list):
        return input
    text = ("Un intento anterior de planificar esta petición se rechazó por estas reglas del motor. "
            "Diseña el plan desde el principio cumpliéndolas (no basta con retocar el planteamiento "
            "anterior):\n- " + "\n- ".join(lessons[-6:]))
    return {**input, "messages": [*input["messages"], HumanMessage(content=text)]}


class ValidatedPlanner:
    """Reutiliza el modelo y el contrato; cada invocación tiene su propio estado.

    El límite de correcciones solo cuenta propuestas estructuradas rechazadas.
    recursion_limit conserva su significado como límite de pasos de LangGraph.
    """

    def __init__(self, model: Any, plan_model: type[BaseModel], system_prompt: str):
        self.model = model
        self.plan_model = plan_model
        self.system_prompt = system_prompt

    def _prepare(self, input: Any, config: RunnableConfig | None):
        settings = resolve_planner_settings(config)
        validate_agent_models(config)
        # Los callbacks se conservan por identidad, nunca se copian sus contadores.
        invocation_config = dict(config or {})
        invocation_config["configurable"] = dict(invocation_config.get("configurable", {}))
        # El presupuesto de correcciones manda: un límite de pasos menor cortaría
        # la planificación antes de agotar las correcciones permitidas. Cada
        # propuesta y su reparación consumen como mucho 3 pasos del grafo.
        needed = 3 * (settings["max_validation_retries"] + 1) + 4
        invocation_config["recursion_limit"] = max(int(invocation_config.get("recursion_limit") or 0), needed)
        metadata = dict(invocation_config.get("metadata") or {})
        invocation_config["metadata"] = metadata
        workflow_run_id = str(metadata.get("run_id") or uuid4().hex)
        metadata["run_id"] = workflow_run_id
        metadata.setdefault("agent_id", "planner")
        metadata.setdefault("task_id", "planner")
        metadata.setdefault("task_path", "planner")
        diagnostics_path = settings["diagnostics_path"]
        if diagnostics_path is None:
            # Sin carpeta explícita, crear un directorio propio sin interpretar
            # el identificador arbitrario de metadata como una ruta de archivos.
            diagnostics_path = Path("runs") / uuid4().hex / "planner_attempts.jsonl"
        session = PlanningValidationSession(
            plan_model=self.plan_model,
            diagnostics_path=diagnostics_path,
            workflow_run_id=workflow_run_id,
            max_validation_retries=settings["max_validation_retries"],
            enable_repairs=True,
        )
        model = self.model
        if isinstance(model, PlannerChatOpenRouter):
            model = model.with_response_schemas(self.plan_model, PlanPatch)
        graph = create_agent(
            model=model,
            tools=[],
            system_prompt=self.system_prompt,
            response_format=ToolStrategy(schema=self.plan_model | PlanPatch,
                                         handle_errors=session.handle_error),
            middleware=[_PlanningRepair(session), AgentModelConfigMiddleware("planner"),
                        _PlanningResponseGuard(session)],
        )
        # LangGraph puede asignar IDs a mensajes; los ejemplos compartidos y los
        # mensajes del llamador deben conservarse entre peticiones concurrentes.
        return graph, session, deepcopy(input), invocation_config

    # Una planificación que se atasca (correcciones agotadas, sin respuesta
    # estructurada, límite de pasos) no tumba el proceso: se planifica de nuevo
    # desde cero, porque la siguiente propuesta es independiente de la atascada.
    def invoke(self, input: Any, config: RunnableConfig | None = None, **kwargs: Any):
        attempts = resolve_planner_settings(config)["max_fresh_attempts"]
        lessons: list[str] = []
        for attempt in range(1, attempts + 1):
            graph, session, payload, invocation_config = self._prepare(_with_lessons(input, lessons), config)
            try:
                try:
                    result = graph.invoke(payload, config=invocation_config, **kwargs)
                except Exception as exc:
                    session.register_runtime_error(exc)
                    raise
                return session.finish(result)
            except Exception:
                if attempt >= attempts:
                    raise
                lessons += [item for item in getattr(session, "design_rejections", []) if item not in lessons]

    async def ainvoke(self, input: Any, config: RunnableConfig | None = None, **kwargs: Any):
        attempts = resolve_planner_settings(config)["max_fresh_attempts"]
        lessons: list[str] = []
        for attempt in range(1, attempts + 1):
            graph, session, payload, invocation_config = self._prepare(_with_lessons(input, lessons), config)
            try:
                try:
                    result = await graph.ainvoke(payload, config=invocation_config, **kwargs)
                except Exception as exc:
                    session.register_runtime_error(exc)
                    raise
                return session.finish(result)
            except Exception:
                if attempt >= attempts:
                    raise
                lessons += [item for item in getattr(session, "design_rejections", []) if item not in lessons]
