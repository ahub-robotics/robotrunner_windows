"""Ejecutor del Plan existente, con un punto de control por tarea.

El grafo tiene dos nodos: preparar y ejecutar. La pila serializable conserva
las secuencias, ramas y transacciones activas. Las llamadas externas ocurren
solamente en ejecutar; preparar organiza datos y nunca invoca agentes.
"""

from __future__ import annotations

import hashlib
import json
import time
import traceback
from collections.abc import Mapping
from copy import deepcopy
from inspect import isawaitable
from pathlib import Path
from typing import Any, Callable, TypedDict
from uuid import uuid4

from langchain_core.callbacks import BaseCallbackHandler
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel

from .agents import AgentCall, AgentRegistry, DeterministicSupervisor, UnsupportedAgentInterrupt
from .data import resolve_inputs, resolve_ref, scalar_equal, select_branch, validate_output
from .events import EventInbox
from .logging import RunLogger
from .outcome import FAILURE_KEY, TaskExecutionError, ensure_task_completed, reported_external_effect


class ExecutionState(TypedDict, total=False):
    run_id: str
    plan_hash: str
    status: str
    stack: list[dict[str, Any]]
    current: dict[str, Any] | None
    wait: dict[str, Any] | None
    response: dict[str, Any] | None
    attempts: dict[str, int]
    history: list[dict[str, Any]]
    results: dict[str, Any]
    error: dict[str, Any] | None
    retry_requested: bool


def _children(task: dict[str, Any]) -> list[dict[str, Any]]:
    if task["kind"] == "loop":
        return task["get_transactions"] + task["body"]
    if task["kind"] == "conditional":
        result = [t for case in task["cases"] for t in case["tasks"]]
        if task["default_case"]:
            result.extend(task["default_case"]["tasks"])
        return result
    return []


def _sequence(
    tasks: list[dict[str, Any]], outputs: dict[str, Any], items: dict[str, Any],
    path: str, completion: dict[str, Any],
) -> dict[str, Any]:
    return {
        "kind": "sequence", "ids": [task["id"] for task in tasks],
        "position": 0, "outputs": deepcopy(outputs), "items": deepcopy(items),
        "owned": [], "path": path, "completion": completion,
    }


# Fallos consecutivos al inicio de un bucle, sin ninguna transacción buena,
# a partir de los cuales se considera un fallo del proceso y no de un elemento.
SYSTEMIC_FAILURE_THRESHOLD = 3


class WorkflowExecutor:
    """Motor síncrono, adecuado para consola y breakpoints de un IDE.

    directory identifica una ejecución persistente. Volver a abrir esa carpeta
    con el mismo plan recupera su run_id y sus checkpoints. Un plan distinto
    necesita otra carpeta. Una instancia se conduce desde un único hilo.
    """

    def __init__(
        self,
        plan: BaseModel,
        agents: AgentRegistry | Mapping[str, Any],
        *,
        directory: str | Path | None = None,
        run_id: str | None = None,
        logger: RunLogger | None = None,
        callbacks: list[BaseCallbackHandler] | None = None,
        validators: Mapping[str, Callable[[AgentCall, Any], None]] | None = None,
        max_attempts: int = 3,
        transaction_max_retries: int | None = None,
        task_max_retries: int = 0,
        agent_recursion_limit: int = 200,
        supervisor_factory: Callable[..., Any] = DeterministicSupervisor,
        user_request: str | None = None,
    ):
        if not isinstance(plan, BaseModel) or not hasattr(plan, "get_supervision_specs"):
            raise TypeError("Pasa un Plan validado por build_plan_model(registry).")
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError("max_attempts debe ser un entero positivo.")
        if transaction_max_retries is not None and (
            type(transaction_max_retries) is not int or transaction_max_retries < 0
        ):
            raise ValueError("transaction_max_retries debe ser un entero >= 0 o None.")
        if type(task_max_retries) is not int or task_max_retries < 0:
            raise ValueError("task_max_retries debe ser un entero >= 0.")
        # Revalidar también detecta modificaciones realizadas después del planner.
        if user_request is not None and not isinstance(user_request, str):
            raise TypeError("user_request debe ser texto o None.")
        # Petición original: los agentes la reciben como referencia de datos
        # literales (URLs, valores de prueba) que el plan pudo no copiar.
        self.user_request = (user_request or "").strip() or None
        self.plan = type(plan).model_validate(plan.model_dump(mode="json"))
        self.plan_data = self.plan.model_dump(mode="json")
        self.agents = agents.as_mapping() if isinstance(agents, AgentRegistry) else dict(agents)
        self.validators = dict(validators or {})
        # Compartir observadores entre tareas sin registrar dos veces la misma
        # instancia ni modificar la lista recibida por el llamador.
        self.callbacks = list({id(callback): callback for callback in (callbacks or [])}.values())
        self.max_attempts = max_attempts
        # None conserva la parada/manual. N permite N reintentos adicionales
        # de la tarea fallida antes de descartar la transacción más interna.
        self.transaction_max_retries = transaction_max_retries
        # Fuera de un bucle, un fallo puntual de una tarea simple (error de una
        # herramienta, salida con forma inesperada) no tumba el proceso: se
        # reintenta con el diagnóstico, salvo si pudo haber un efecto externo.
        self.task_max_retries = min(task_max_retries, max_attempts - 1)
        self.agent_recursion_limit = agent_recursion_limit
        self.last_exception: Exception | None = None
        self.debug_next = False
        self._closed = False
        self.tasks: dict[str, dict[str, Any]] = {}

        def index(sequence: list[dict[str, Any]]) -> None:
            for task in sequence:
                # Un campo opcional nuevo no debe alterar el hash de planes
                # anteriores ni impedir reabrir sus checkpoints.
                if task.get("output_schema") is None:
                    task.pop("output_schema", None)
                self.tasks[task["id"]] = task
                index(_children(task))
        index(self.plan_data["tasks"])
        missing = sorted({
            task["agent"] for task in self.tasks.values()
            if task["kind"] == "simple" and task["agent"] not in self.agents
        })
        if missing:
            raise ValueError(f"Faltan adaptadores de ejecución para: {missing}.")
        unknown_validators = set(self.validators) - set(self.tasks)
        if unknown_validators:
            raise ValueError(f"Validadores para tareas inexistentes: {unknown_validators}.")

        self.specifications = self.plan.get_supervision_specs()
        self.supervisors = {
            spec["scope_id"]: supervisor_factory(spec)
            for spec in self.specifications if spec["requires_supervisor"]
        }
        self._scopes = {key: "root" for key in self.tasks}
        self._supervisor_scopes: dict[str, str] = {}
        for spec in self.specifications:
            def visit(key: str) -> None:
                self._scopes[key] = spec["scope_id"]
                if spec["requires_supervisor"]:
                    self._supervisor_scopes[key] = spec["scope_id"]
                for child in _children(self.tasks[key]):
                    visit(child["id"])
            for key in spec["task_ids"]:
                visit(key)

        encoded = json.dumps(self.plan_data, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False)
        self.plan_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        self.directory = Path(directory or Path("runs") / (run_id or str(uuid4())))
        self.directory.mkdir(parents=True, exist_ok=True)
        manifest_path = self.directory / "run.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest["plan_hash"] != self.plan_hash:
                raise ValueError("Esta carpeta pertenece a otro plan. Usa otra directory.")
            if run_id is not None and run_id != manifest["run_id"]:
                raise ValueError("run_id no coincide con la ejecución de esta carpeta.")
            self.run_id = manifest["run_id"]
        else:
            self.run_id = run_id or str(uuid4())
            manifest_path.write_text(
                json.dumps({"run_id": self.run_id, "plan_hash": self.plan_hash,
                            "format_version": 1}, indent=2), encoding="utf-8",
            )
            (self.directory / "plan.json").write_text(
                json.dumps(self.plan_data, ensure_ascii=False, indent=2, allow_nan=False),
                encoding="utf-8",
            )

        self.log = logger or RunLogger(self.directory)
        self._owns_logger = logger is None
        self.inbox = EventInbox(self.directory / "events.sqlite")
        self._checkpoint_context = SqliteSaver.from_conn_string(
            str(self.directory / "checkpoints.sqlite")
        )
        self.checkpointer = self._checkpoint_context.__enter__()
        builder = StateGraph(ExecutionState)
        builder.add_node("prepare", self._prepare)
        builder.add_node("execute", self._execute)
        builder.add_edge(START, "prepare")
        builder.add_conditional_edges(
            "prepare", lambda state: "execute" if state["status"] == "ready" else END
        )
        builder.add_conditional_edges(
            "execute", lambda state: "prepare" if state["status"] == "running" else END
        )
        self.graph = builder.compile(checkpointer=self.checkpointer)
        self.config = {"configurable": {"thread_id": self.run_id}, "recursion_limit": 50}
        self.log.event("EXECUTOR_READY", "Ejecutor preparado", run_id=self.run_id,
                       tasks=len(self.tasks), directory=str(self.directory),
                       transaction_max_retries=self.transaction_max_retries)

    def __enter__(self) -> WorkflowExecutor:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._checkpoint_context.__exit__(None, None, None)
            self.inbox.close()
            if self._owns_logger:
                self.log.close()
            self._closed = True

    def _initial(self) -> ExecutionState:
        blocked = bool(self.plan_data["blockers"])
        return {
            "run_id": self.run_id, "plan_hash": self.plan_hash,
            "status": "blocked" if blocked else "running",
            "stack": [_sequence(self.plan_data["tasks"], {}, {}, "root", {"kind": "root"})],
            "current": None, "wait": None, "response": None, "attempts": {},
            "history": [], "results": {}, "retry_requested": False,
            "error": {"type": "PlanBlocked", "message": "; ".join(self.plan_data["blockers"])}
            if blocked else None,
        }

    def _snapshot(self) -> Any:
        if self._closed:
            raise RuntimeError("El ejecutor está cerrado.")
        return self.graph.get_state(self.config)

    @staticmethod
    def _has_interrupt(snapshot: Any) -> bool:
        return any(task.interrupts for task in snapshot.tasks)

    def _state(self) -> ExecutionState:
        values = self._snapshot().values
        return deepcopy(values) if values else self._initial()

    def _context(self, current: dict[str, Any] | None) -> dict[str, Any]:
        current = current or {}
        return {
            "run_id": self.run_id, "task_id": current.get("task_id", ""),
            "task_path": current.get("task_path", ""),
            "agent_id": current.get("agent_id", ""),
            "attempt": current.get("attempt", 0),
            "scope_id": current.get("scope_id", "root"),
        }

    def _loop_context(self, stack: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Real position of every enclosing loop iteration, outermost first.

        Agents must not infer "first" or "last" from identifiers in the data
        (such as a spreadsheet row number); the engine knows the position.
        """
        context = []
        for position in range(1, len(stack)):
            if stack[position].get("completion", {}).get("kind") != "iteration":
                continue
            loop = stack[position - 1]
            if loop.get("kind") != "loop":
                continue
            index, total = loop["index"], len(loop["collection"])
            context.append({
                "loop_id": loop["task_id"], "item_name": self.tasks[loop["task_id"]]["item_name"],
                "iteration": index + 1, "total": total,
                "is_first": index == 0, "is_last": index + 1 == total,
                # The element itself: a task of the iteration may need one of its
                # fields that the plan forgot to bind as an input.
                "item": deepcopy(loop["collection"][index]) if index < total else None,
            })
        return context

    def _incomplete_loop_notices(self, state: ExecutionState) -> list[dict[str, Any]]:
        """Bucles ya terminados en los que alguna transacción se descartó.

        Sus resultados están incompletos. Las tareas posteriores lo reciben del
        motor para no publicar ni enviar como completo un resultado parcial.
        """
        notices = []
        for frame in state.get("stack") or []:
            outputs = frame.get("outputs") if isinstance(frame, dict) else None
            if not isinstance(outputs, dict):
                continue
            for key, value in outputs.items():
                task = self.tasks.get(key)
                if (task and task.get("kind") == "loop" and isinstance(value, dict)
                        and isinstance(value.get("failed_count"), int) and value["failed_count"] > 0):
                    failed = [item for item in value.get("items") or []
                              if isinstance(item, dict) and item.get("status") == "failed"]
                    notices.append({
                        "loop_id": key, "failed_count": value["failed_count"],
                        "processed_count": value.get("processed_count"),
                        "failed_items": [
                            {"iteration": item.get("index", 0) + 1, "item": item.get("item"),
                             "error": (item.get("error") or {}).get("message")}
                            for item in failed[:20]
                        ],
                    })
        return notices

    def _call(self, task: dict[str, Any], current: dict[str, Any]) -> AgentCall:
        return AgentCall(
            run_id=self.run_id, task_id=task["id"], task_path=current["task_path"],
            agent_id=task.get("agent", task["kind"]),
            instructions=task["instructions"], expected_results=task["expected_results"],
            inputs=deepcopy(current["inputs"]), output_type=task.get("output_type", "object"),
            attempt=current["attempt"], scope_id=self._scopes[task["id"]],
            output_schema=deepcopy(task.get("output_schema")),
            previous_error=deepcopy(current.get("previous_error")),
            loop_context=deepcopy(current.get("loop_context")),
            user_request=self.user_request,
            engine_notices=deepcopy(current.get("engine_notices")),
        )

    def _validate(self, value: Any, task: dict[str, Any], current: dict[str, Any]) -> Any:
        if task["kind"] == "simple":
            ensure_task_completed(value, task.get("output_schema"))
        value = validate_output(value, task.get("output_type", "object"), task.get("output_schema"))
        validator = self.validators.get(task["id"])
        if validator is not None:
            checked = validator(self._call(task, current), deepcopy(value))
            if isawaitable(checked):
                if hasattr(checked, "close"):
                    checked.close()
                raise TypeError("Este ejecutor síncrono necesita un validador síncrono.")
            if checked is False:
                raise ValueError("El validador de negocio devolvió False.")
            if checked is not None and checked is not True:
                raise TypeError("El validador debe devolver None/True o fallar con una excepción.")
        return value

    def _record(
        self, state: ExecutionState, task: dict[str, Any], current: dict[str, Any],
        value: Any, *, emit: bool,
    ) -> None:
        record = {
            **self._context(current), "kind": task["kind"], "status": "completed",
            "output": deepcopy(value), "finished_at": time.time(),
            "validation": (
                "business" if task["id"] in self.validators
                else "schema" if task.get("output_schema") is not None
                else "type_only"
            ),
        }
        state["history"].append(record)
        if emit:
            duration = round(time.time() - current["started_at"], 3)
            self.log.event(
                "TASK_END", f"{task['title']}: fin en {duration:.2f} s; "
                f"{self.log.preview(value)}",
                **self._context(current), result=value,
                validation=record["validation"],
                duration_s=duration,
            )

    @staticmethod
    def _put(frame: dict[str, Any], task_id: str, value: Any) -> None:
        frame["outputs"][task_id] = deepcopy(value)
        if task_id not in frame["owned"]:
            frame["owned"].append(task_id)
        frame["position"] += 1

    def _normalize(self, state: ExecutionState, *, emit: bool) -> None:
        """Cierra ámbitos terminados y prepara la siguiente iteración.

        Solo modifica el estado recibido. Con emit=False sirve para inspección:
        no invoca validadores de usuario, agentes, callbacks ni integraciones.
        """
        stack = state["stack"]
        while stack:
            frame = stack[-1]
            if frame["kind"] == "loop":
                task = self.tasks[frame["task_id"]]
                if frame["index"] < len(frame["collection"]):
                    index = frame["index"]
                    items = deepcopy(frame["items"])
                    items[task["item_name"]] = deepcopy(frame["collection"][index])
                    stack.append(_sequence(
                        task["body"], frame["baseline"], items,
                        f"{frame['task_path']}[{index}]",
                        {"kind": "iteration"},
                    ))
                    if emit:
                        self.log.event(
                            "ITERATION_START",
                            f"Inicio de transacción {index + 1}/{len(frame['collection'])}; "
                            f"{task['item_name']}={self.log.preview(frame['collection'][index])}",
                                       **self._context(frame["current"]),
                                       index=index, total=len(frame["collection"]))
                    continue
                value = {
                    "items": frame["results"], "processed_count": len(frame["results"]),
                    "failed_count": sum(item["status"] == "failed" for item in frame["results"]),
                }
                state["current"] = frame["current"]
                if emit:
                    value = self._validate(value, task, frame["current"])
                parent = stack[-2]
                self._put(parent, task["id"], value)
                self._record(state, task, frame["current"], value, emit=emit)
                stack.pop()
                continue

            if frame["position"] < len(frame["ids"]):
                return
            completion = frame["completion"]
            if completion["kind"] == "root":
                state["results"] = deepcopy(frame["outputs"])
                stack.pop()
                state["status"] = "completed"
                state["current"] = None
                if emit:
                    self.log.event("WORKFLOW_END", "Proceso completado", run_id=self.run_id)
                return
            if completion["kind"] == "conditional":
                task = self.tasks[completion["task_id"]]
                state["current"] = completion["current"]
                value = {
                    "case": completion["case"], "is_default": completion["is_default"],
                    "value": resolve_ref(completion["result"], frame["outputs"], frame["items"])
                    if completion["result"] is not None else None,
                }
                if emit:
                    value = self._validate(value, task, completion["current"])
                parent = stack[-2]
                self._put(parent, task["id"], value)
                # Las salidas de la rama siguen siendo privadas para el ámbito,
                # pero el resumen de la transacción las conserva por su ID para
                # que una tarea posterior al bucle pueda consolidarlas.
                branch = parent.setdefault("branch_outputs", {})
                branch.update(deepcopy(frame.get("branch_outputs", {})))
                branch.update({key: deepcopy(frame["outputs"][key]) for key in frame["owned"]})
                self._record(state, task, completion["current"], value, emit=emit)
                stack.pop()
                continue
            if completion["kind"] == "acquisition":
                loop = stack[-2]
                task = self.tasks[loop["task_id"]]
                state["current"] = loop["current"]
                collection = resolve_ref(task["collection"], frame["outputs"], frame["items"])
                if type(collection) is not list:
                    raise ValueError(
                        f"{task['id']}.collection debe producir una lista; "
                        f"se recibió {type(collection).__name__}."
                    )
                if task["max_items"] is not None:
                    collection = collection[:task["max_items"]]
                parent = stack[-3]
                parent["outputs"] = deepcopy(frame["outputs"])
                parent["owned"].extend(key for key in frame["owned"] if key not in parent["owned"])
                loop["baseline"] = deepcopy(frame["outputs"])
                loop["collection"] = collection
                stack.pop()
                continue
            if completion["kind"] == "iteration":
                loop = stack[-2]
                index = loop["index"]
                loop["results"].append({
                    "index": index, "item": deepcopy(loop["collection"][index]),
                    "status": "completed",
                    "outputs": {**deepcopy(frame.get("branch_outputs", {})),
                                **{key: deepcopy(frame["outputs"][key]) for key in frame["owned"]}},
                })
                loop["index"] += 1
                if emit:
                    self.log.event("ITERATION_END", f"Transacción {index + 1} completada",
                                   **self._context(loop["current"]), index=index)
                stack.pop()
                continue
            raise RuntimeError(f"Tipo de ámbito desconocido: {completion['kind']}.")

    def _describe_next(
        self, state: ExecutionState, *, resolve: bool = True
    ) -> dict[str, Any] | None:
        self._normalize(state, emit=False)
        if not state["stack"]:
            return None
        frame = state["stack"][-1]
        task = self.tasks[frame["ids"][frame["position"]]]
        return {
            "task_id": task["id"], "task_path": f"{frame['path']}/{task['id']}",
            "kind": task["kind"], "title": task["title"], "agent_id": task.get("agent", ""),
            "instructions": task["instructions"], "expected_results": task["expected_results"],
            "inputs": resolve_inputs(task, frame["outputs"], frame["items"]) if resolve else {},
            "output_schema": deepcopy(task.get("output_schema")),
            "scope_id": self._scopes[task["id"]],
        }

    def _prepare(self, source: ExecutionState) -> ExecutionState:
        state = deepcopy(source)
        if state["status"] in {"completed", "aborted", "failed", "blocked"}:
            return state
        try:
            retrying = bool(state.get("retry_requested"))
            # Los errores de cierre de un control también consumen intentos.
            # El cierre se valida antes de seleccionar la siguiente tarea.
            if state.get("retry_requested") and state.get("current"):
                current = state["current"]
                path = current["task_path"]
                attempt = state["attempts"].get(path, current["attempt"]) + 1
                # Solo una decisión automática puede ampliar su presupuesto.
                # Los fallos excluidos siguen teniendo el límite manual original.
                limit = current.pop("retry_limit", self.max_attempts)
                if attempt > limit:
                    raise RuntimeError(f"Se agotaron los {limit} intentos.")
                current.update(attempt=attempt, started_at=time.time())
                state["attempts"][path] = attempt
                for saved_frame in state["stack"]:
                    candidates = [
                        saved_frame.get("current"),
                        saved_frame.get("completion", {}).get("current"),
                    ]
                    for saved in candidates:
                        if saved and saved["task_path"] == path:
                            saved.update(attempt=attempt, started_at=current["started_at"])
                state["retry_requested"] = False
            self._normalize(state, emit=True)
            if state["status"] == "completed":
                return state
            current = self._describe_next(deepcopy(state), resolve=False)
            assert current is not None
            previous = state.get("current") or {}
            same = previous.get("task_path") == current["task_path"]
            fresh = not same or state.get("retry_requested", False)
            if fresh:
                attempt = state["attempts"].get(current["task_path"], 0) + 1
                if attempt > self.max_attempts:
                    raise RuntimeError(f"Se agotaron los {self.max_attempts} intentos.")
                state["attempts"][current["task_path"]] = attempt
                current.update(attempt=attempt, started_at=time.time())
                state["wait"] = None
            else:
                current.update(attempt=previous["attempt"], started_at=previous["started_at"])
                if previous.get("previous_error"):
                    current["previous_error"] = deepcopy(previous["previous_error"])
            state["current"] = current
            state["retry_requested"] = False
            task = self.tasks[current["task_id"]]
            frame = state["stack"][-1]
            current["inputs"] = resolve_inputs(task, frame["outputs"], frame["items"])
            loop_context = self._loop_context(state["stack"])
            if loop_context:
                current["loop_context"] = loop_context
            new_wait = False
            if task["kind"] in {"human", "event_wait"} and state["wait"] is None:
                state["wait"] = self._make_wait(state, task, current)
                new_wait = True
            state["status"] = "ready"
            if fresh or (retrying and same):
                self.log.event(
                    "TASK_START", task["title"], **self._context(current),
                    kind=task["kind"], instructions=task["instructions"],
                    inputs=current["inputs"], expected_results=task["expected_results"],
                    output_schema=task.get("output_schema"),
                )
            if new_wait:
                wait = state["wait"]
                if task["kind"] == "human":
                    detail = (
                        f"Respuesta de {wait['assignee']} preparada; "
                        f"se requiere JSON de tipo {wait['output_type']}"
                    )
                else:
                    detail = (
                        f"Espera preparada: {wait['event_source']}.{wait['event_name']}; "
                        f"correlación={self.log.preview(wait['correlation'])}"
                    )
                self.log.event("WAIT_PREPARED", detail, **self._context(current),
                               wait=wait)
            return state
        except Exception as exc:
            return self._failure(state, exc, "prepare")

    def _make_wait(
        self, state: ExecutionState, task: dict[str, Any], current: dict[str, Any]
    ) -> dict[str, Any]:
        timeout = task["timeout_seconds"]
        wait = {
            "kind": task["kind"], "run_id": self.run_id,
            "task_id": task["id"], "task_path": current["task_path"],
            "instructions": task["instructions"], "expected_results": task["expected_results"],
            "inputs": deepcopy(current["inputs"]), "output_type": task["output_type"],
            "output_schema": deepcopy(task.get("output_schema")),
            "started_at": current["started_at"],
            "deadline": current["started_at"] + timeout if timeout is not None else None,
            "on_timeout": task["on_timeout"], "timed_out": False,
        }
        if task["kind"] == "human":
            wait["assignee"] = task["assignee"]
            wait["title"] = task.get("title")
            wait["channel"] = task.get("channel", "auto")
            wait["timeout_default_json"] = task.get("timeout_default_json")
        else:
            frame = state["stack"][-1]
            wait.update(
                event_source=task["event_source"], event_name=task["event_name"],
                correlation={
                    item["field"]: resolve_ref(item["value"], frame["outputs"], frame["items"])
                    for item in task["correlation"]
                },
            )
        return wait

    def _failure(self, state: ExecutionState, exc: Exception, stage: str) -> ExecutionState:
        self.last_exception = exc
        state["status"] = "failed"
        state["response"] = None
        state["error"] = {
            "type": type(exc).__name__, "message": str(exc), "stage": stage,
            **self._context(state.get("current")),
        }
        failure_details = {}
        if isinstance(exc, TaskExecutionError):
            failure_details["failed_output"] = deepcopy(exc.failed_output)
            state["error"].update(failure_details)
        self.log.event("TASK_ERROR", str(exc), level="ERROR",
                       **self._context(state.get("current")), error_type=type(exc).__name__,
                       **failure_details)
        self.log.event("TRACEBACK", traceback.format_exc(), level="DEBUG",
                       **self._context(state.get("current")))
        return state

    def _transaction_iteration(
        self, state: ExecutionState, current: dict[str, Any] | None,
    ) -> int | None:
        """Ámbito descartable: un body activo, nunca una adquisición ni un control."""
        if self.transaction_max_retries is None or not current or current.get("kind") != "simple":
            return None
        stack = state["stack"]
        if any(frame.get("completion", {}).get("kind") == "acquisition" for frame in stack):
            return None
        for position in range(len(stack) - 1, 0, -1):
            if stack[position].get("completion", {}).get("kind") == "iteration":
                return position
        return None

    def _retry_task(self, state: ExecutionState) -> ExecutionState:
        """Reintento con diagnóstico de una tarea simple fuera de una transacción."""
        current = state.get("current")
        if not current or current.get("kind") != "simple" or self.task_max_retries < 1:
            return state
        error = deepcopy(state["error"] or {})
        limit = self.task_max_retries + 1
        if reported_external_effect(error.get("failed_output")):
            self.log.event("TASK_RETRY_SKIPPED",
                           f"{current['task_id']}: no se reintenta porque el intento fallido pudo "
                           "producir un efecto externo irreversible",
                           level="WARNING", **self._context(current), error=error)
            return state
        if current["attempt"] >= limit:
            return state
        current["previous_error"] = {key: error[key] for key in ("type", "message") if key in error}
        failure = (error.get("failed_output") or {}).get(FAILURE_KEY) if isinstance(
            error.get("failed_output"), dict) else None
        if isinstance(failure, dict) and failure.get("evidence"):
            # Progreso reutilizable (dataset_id, archivos) para que el reintento no rehaga todo.
            current["previous_error"]["evidence"] = json.dumps(failure["evidence"], ensure_ascii=False,
                                                               default=str)[:3000]
        current["retry_limit"] = limit
        state["retry_requested"] = True
        self.log.event("TASK_RETRY",
                       f"Reintento de {current['task_id']}: intento {current['attempt'] + 1}/{limit}",
                       level="WARNING", **self._context(current),
                       next_attempt=current["attempt"] + 1, max_attempts=limit, error=error)
        state["status"] = "running"
        state["error"] = None
        state["wait"] = None
        state["response"] = None
        self.last_exception = None
        return state

    def _recover_transaction(self, state: ExecutionState) -> ExecutionState:
        """Persiste una decisión por intento; no reinicia pasos completados."""
        current = state["current"]
        position = self._transaction_iteration(state, current)
        if position is None:
            return self._retry_task(state)
        assert current is not None
        error = deepcopy(state["error"])
        assert self.transaction_max_retries is not None
        limit = self.transaction_max_retries + 1
        external_effect = reported_external_effect(error.get("failed_output"))
        if external_effect:
            # The failed attempt may already have sent, paid or uploaded something.
            # Repeating it blindly can duplicate that effect (for example submit the
            # same record twice), so the transaction is not retried automatically.
            self.log.event(
                "TASK_RETRY_SKIPPED",
                f"{current['task_id']}: no se reintenta porque el intento fallido pudo "
                "producir un efecto externo irreversible",
                level="WARNING", **self._context(current), error=error,
            )
        if current["attempt"] < limit and not external_effect:
            current["previous_error"] = {
                key: error[key] for key in ("type", "message")
            }
            current["retry_limit"] = limit
            state["retry_requested"] = True
            self.log.event(
                "TASK_RETRY",
                f"Reintento de {current['task_id']}: intento {current['attempt'] + 1}/{limit}",
                level="WARNING", **self._context(current),
                next_attempt=current["attempt"] + 1, max_attempts=limit, error=error,
            )
        else:
            stack = state["stack"]
            loop = stack[position - 1]
            index = loop["index"]
            previous = loop["results"]
            if (len(previous) + 1 >= SYSTEMIC_FAILURE_THRESHOLD
                    and all(result.get("status") == "failed" for result in previous)):
                # Ninguna transacción ha salido bien y ya fallan varias seguidas:
                # el problema no es de un elemento sino del proceso (datos de
                # entrada, página, plan). Seguir solo repetiría el fallo.
                self.log.event(
                    "LOOP_ABORTED",
                    f"Bucle {loop['task_id']} detenido: las {len(previous) + 1} primeras "
                    "transacciones fallaron; es un fallo sistemático, no de un elemento",
                    level="ERROR", **self._context(current), error=error,
                )
                return state
            item = deepcopy(loop["collection"][index])
            # Conserva también pasos completados dentro de condicionales abiertos.
            outputs = {
                key: deepcopy(frame["outputs"][key])
                for frame in stack[position:] if frame["kind"] == "sequence"
                for key in frame["owned"]
            }
            loop["results"].append({
                "index": index, "item": item, "status": "failed", "outputs": outputs,
                "error": error, "attempt": current["attempt"],
            })
            loop["index"] += 1
            # No cerrar condicionales pendientes: sus resultados pueden no existir.
            del stack[position:]
            state["retry_requested"] = False
            self.log.event(
                "ITERATION_SKIPPED",
                f"Transacción {index + 1}/{len(loop['collection'])} descartada "
                f"tras {current['attempt']} intentos; continúa la siguiente",
                level="WARNING", **self._context(current),
                index=index, total=len(loop["collection"]), item=item, error=error,
            )
            state["current"] = None
        state["status"] = "running"
        state["error"] = None
        state["wait"] = None
        state["response"] = None
        self.last_exception = None
        return state

    def _execute(self, source: ExecutionState) -> ExecutionState:
        state = deepcopy(source)
        current = state["current"]
        assert current is not None
        task = self.tasks[current["task_id"]]
        frame = state["stack"][-1]
        published = False
        try:
            if self.debug_next:
                self.debug_next = False
                breakpoint()  # Inspecciona task, current, frame y state aquí.
            if task["kind"] == "simple":
                notices = self._incomplete_loop_notices(state)
                if notices:
                    current["engine_notices"] = notices
                else:
                    current.pop("engine_notices", None)
                value = self._execute_simple(task, current)
            elif task["kind"] == "conditional":
                branch, case, default = select_branch(task, frame["outputs"], frame["items"])
                self.log.event(
                    "BRANCH_SELECTED",
                    "Rama seleccionada: default" if default
                    else f"Rama seleccionada: case={json.dumps(case, ensure_ascii=False)}",
                               **self._context(current), case=case, is_default=default)
                assert branch is not None
                branch_label = "default" if default else str(next(
                    i for i, candidate in enumerate(task["cases"])
                    if scalar_equal(candidate["value"], case)
                ))
                state["stack"].append(_sequence(
                    branch["tasks"], frame["outputs"], frame["items"],
                    f"{current['task_path']}/case_{branch_label}",
                    {"kind": "conditional", "task_id": task["id"], "case": case,
                     "is_default": default, "result": branch.get("result"),
                     "current": deepcopy(current)},
                ))
                state["status"] = "running"
                return state
            elif task["kind"] == "loop":
                state["stack"].append({
                    "kind": "loop", "task_id": task["id"], "task_path": current["task_path"],
                    "current": deepcopy(current), "collection": [], "results": [],
                    "baseline": {}, "items": deepcopy(frame["items"]), "index": 0,
                })
                state["stack"].append(_sequence(
                    task["get_transactions"], frame["outputs"], frame["items"],
                    f"{current['task_path']}/get_transactions", {"kind": "acquisition"},
                ))
                state["status"] = "running"
                return state
            else:
                value, blocked = self._execute_wait(state, task)
                if blocked:
                    return state
            value = self._validate(value, task, current)
            self._put(frame, task["id"], value)
            published = True
            self._record(state, task, current, value, emit=True)
            state["wait"] = None
            state["response"] = None
            state["error"] = None
            state["status"] = "running"
            return state
        except GraphInterrupt:
            raise  # Una pausa no es un fallo y no debe ser absorbida.
        except Exception as exc:
            state = self._failure(state, exc, "execute")
            if task["kind"] == "simple" and not published and not isinstance(exc, UnsupportedAgentInterrupt):
                return self._recover_transaction(state)
            return state

    def _execute_simple(self, task: dict[str, Any], current: dict[str, Any]) -> Any:
        """Punto recomendado para un breakpoint del IDE antes de invocar."""
        call = self._call(task, current)
        config = {
            "callbacks": [self.log.callback(**self._context(current)), *self.callbacks],
            "metadata": self._context(current),
            "run_name": f"{call.agent_id}:{call.task_id}",
            "configurable": {
                "thread_id": f"{self.run_id}:{call.task_path}:attempt{call.attempt}",
                "rpa_artifact_directory": str((self.directory / "artifacts").resolve()),
            },
            "recursion_limit": self.agent_recursion_limit,
        }
        adapter = self.agents[call.agent_id]
        supervisor_id = self._supervisor_scopes.get(task["id"])
        try:
            if supervisor_id:
                return self.supervisors[supervisor_id].dispatch(adapter, call, config)
            return adapter.invoke(call, config)
        except GraphInterrupt as exc:
            raise UnsupportedAgentInterrupt(
                "El agente intentó una interrupción interna. Declara la espera "
                "como human/event_wait en el Plan para poder responder y reanudar "
                "desde la consola."
            ) from exc

    def _execute_wait(
        self, state: ExecutionState, task: dict[str, Any]
    ) -> tuple[Any, bool]:
        wait = state["wait"]
        assert wait is not None
        deadline = wait["deadline"]
        response = state.get("response")
        if task["kind"] == "event_wait":
            limit = deadline if wait["on_timeout"] == "fail" else None
            event = self.inbox.find(wait, claim=True, received_before=limit)
            if event:
                self.log.event("EVENT_MATCHED", "Evento correlacionado",
                               **self._context(state["current"]), event_id=event["event_id"])
                return event["payload"], False
        if response is None:
            # La fecha y correlación ya se persistieron en el nodo prepare.
            # poll()/respond() deciden los plazos. No sustituir aquí una
            # respuesta de Command por un timeout antes de llegar al interrupt.
            response = interrupt(deepcopy(wait))
        if response.get("action") == "timeout":
            wait["timed_out"] = True
            if wait["on_timeout"] == "default" and wait.get("timeout_default_json"):
                # Respuesta por defecto declarada en el plan (p. ej. aprobación denegada).
                self.log.event("WAIT_TIMEOUT_DEFAULT", "Plazo vencido; se usa la respuesta por defecto",
                               level="WARNING", **self._context(state["current"]))
                return json.loads(wait["timeout_default_json"]), False
            if wait["on_timeout"] == "fail":
                raise TimeoutError(f"Venció el plazo de {task['id']}.")
            state["status"] = "blocked"
            state["response"] = None
            self.log.event("WAIT_BLOCKED", "Plazo vencido; la tarea sigue pendiente",
                           level="WARNING", **self._context(state["current"]))
            return None, True
        if task["kind"] == "human":
            if response.get("action") != "respond" or "value" not in response:
                raise ValueError("La respuesta humana necesita action='respond' y value.")
            return response["value"], False
        # El evento se persiste antes de enviar la señal de reanudación.
        event = self.inbox.find(
            wait, claim=True, received_before=deadline if wait["on_timeout"] == "fail" else None
        )
        if event is None:
            raise ValueError("No hay un evento que coincida con esta espera.")
        return event["payload"], False

    def inspect(self) -> dict[str, Any]:
        """Devuelve copias: observar el estado no cambia el flujo."""
        snapshot = self._snapshot()
        state = deepcopy(snapshot.values) if snapshot.values else self._initial()
        status = "waiting" if self._has_interrupt(snapshot) else state["status"]
        root_outputs = state["stack"][0]["outputs"] if state["stack"] else state["results"]
        frames = [frame for frame in state["stack"] if frame["kind"] == "sequence"]
        visible = frames[-1] if frames else {"outputs": state["results"], "items": {}}
        try:
            next_task = self._describe_next(deepcopy(state)) if status not in {
                "completed", "aborted"
            } else None
        except Exception as exc:
            next_task = {"inspection_error": str(exc)}
        return {
            **state, "status": status, "outputs": deepcopy(root_outputs),
            "visible_outputs": deepcopy(visible["outputs"]),
            "items": deepcopy(visible["items"]), "next_task": next_task,
        }

    @property
    def status(self) -> str:
        return self.inspect()["status"]

    def _invoke(self, value: Any) -> dict[str, Any]:
        self.graph.invoke(
            value, config=self.config, interrupt_after=["execute"], durability="sync"
        )
        return self.inspect()

    def step(self) -> dict[str, Any]:
        """Ejecuta una tarea, o entra en un control, y devuelve el control."""
        snapshot = self._snapshot()
        view = self.inspect()
        if view["status"] in {"completed", "aborted", "failed", "blocked", "waiting"}:
            return view
        return self._invoke(None if snapshot.values else self._initial())

    def run(
        self, *, breakpoints: set[str] | None = None,
        skip_breakpoint_path: str | None = None,
    ) -> dict[str, Any]:
        """Continúa hasta fin, error, espera o un ID de tarea con breakpoint."""
        points = breakpoints or set()
        first = True
        while True:
            view = self.inspect()
            if view["status"] in {"completed", "aborted", "failed", "blocked", "waiting"}:
                return view
            next_task = view["next_task"] or {}
            if next_task.get("task_id") in points:
                if not (first and next_task.get("task_path") == skip_breakpoint_path):
                    self.log.event("BREAKPOINT", "Punto de parada",
                                   **self._context(next_task))
                    return {**view, "status": "paused"}
            first = False
            self.step()

    def _resume(self, response: dict[str, Any]) -> dict[str, Any]:
        snapshot = self._snapshot()
        if self._has_interrupt(snapshot):
            return self._invoke(Command(resume=response))
        return self._invoke({"status": "running", "response": response, "error": None})

    def respond(self, value: Any) -> dict[str, Any]:
        """Completa la espera humana actual; no envía mensajes a personas."""
        view = self.inspect()
        wait = view["wait"]
        if view["status"] not in {"waiting", "blocked"} or not wait or wait["kind"] != "human":
            raise ValueError("No existe una tarea humana esperando respuesta.")
        value = validate_output(value, wait["output_type"], wait.get("output_schema"))
        if wait["on_timeout"] in {"fail", "default"} and wait["deadline"] is not None:
            if time.time() >= wait["deadline"]:
                return self._resume({"action": "timeout"})
        return self._resume({"action": "respond", "value": value})

    def publish_event(
        self, source: str, name: str, payload: Any, event_id: str | None = None,
        run_id: str | None = None,
    ) -> str:
        if run_id is not None and run_id != self.run_id:
            raise ValueError("El evento pertenece a otra ejecución.")
        identifier = self.inbox.publish(self.run_id, source, name, payload, event_id)
        self.log.event("EVENT_RECEIVED", "Evento guardado en el buzón",
                       run_id=self.run_id, source=source, name=name, event_id=identifier)
        return identifier

    def poll(self) -> dict[str, Any]:
        """Comprueba eventos y plazos sin sleeps ni sondeo en segundo plano."""
        view = self.inspect()
        wait = view["wait"]
        if view["status"] not in {"waiting", "blocked"} or not wait:
            return view
        if wait["kind"] == "event_wait":
            limit = wait["deadline"] if wait["on_timeout"] == "fail" else None
            if self.inbox.find(wait, received_before=limit):
                return self._resume({"action": "event"})
        if not wait["timed_out"] and wait["deadline"] is not None:
            if time.time() >= wait["deadline"]:
                return self._resume({"action": "timeout"})
        return view

    def retry(self, *, discard_event: bool = False, fresh_budget: bool = False) -> dict[str, Any]:
        """Reintento explícito. Una acción externa pudo tener efectos antes del fallo.

        fresh_budget: una persona decide reintentar tras ver el fallo (p. ej. tras corregir la
        causa); la tarea recibe de nuevo su presupuesto completo de intentos."""
        view = self.inspect()
        if view["status"] != "failed":
            raise ValueError("Solo se puede reintentar una tarea fallida.")
        current = view["current"] or {}
        extra: dict[str, Any] = {}
        if fresh_budget and current.get("task_path"):
            attempts = dict((self._snapshot().values or {}).get("attempts") or {})
            attempts[current["task_path"]] = 0
            current = {**current, "attempt": 0}
            extra["attempts"] = attempts
        if current.get("attempt", 0) >= self.max_attempts:
            raise ValueError(f"Límite de {self.max_attempts} intentos alcanzado.")
        if discard_event:
            wait = view.get("wait")
            if not wait or wait["kind"] != "event_wait":
                raise ValueError("discard_event solo se aplica a una espera de evento fallida.")
            rejected = self.inbox.reject_claim(wait)
            self.log.event("EVENT_REJECTED", "Evento descartado explícitamente por el operador",
                           level="WARNING", **self._context(current), event_ids=rejected)
        self.log.event("RETRY_REQUESTED", "Reintento solicitado por el operador",
                       level="WARNING", **self._context(current))
        self.last_exception = None
        previous_error = view.get("error") or {}
        return self._invoke({
            **extra, "status": "running", "error": None, "retry_requested": True,
            "wait": None, "response": None,
            "current": {**current, "previous_error": {
                key: previous_error[key] for key in ("type", "message") if key in previous_error
            }},
        })

    def abort(self) -> dict[str, Any]:
        """Detiene esta ejecución entre tareas; no deshace efectos externos."""
        snapshot = self._snapshot()
        state = deepcopy(snapshot.values) if snapshot.values else self._initial()
        state["status"] = "aborted"
        state["wait"] = None
        self.graph.update_state(self.config, state, as_node="execute")
        self.log.event("WORKFLOW_ABORTED", "Ejecución detenida por el operador",
                       level="WARNING", run_id=self.run_id)
        return self.inspect()
