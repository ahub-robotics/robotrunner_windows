"""Diagnóstico de planes rechazados, aislado por invocación del planner."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

from pydantic import BaseModel, ValidationError

from services.plan_reference_diagnostics import plan_reference_diagnostics
from services.plan_repair import PlanPatch, apply_plan_patch, hash_draft
from services.plan_repair_guards import assert_repair_preserves_data


_NO_CANDIDATE = object()


_TASK_KINDS = {
    "SimpleTask": "simple", "ConditionalTask": "conditional", "LoopTask": "loop",
    "HumanTask": "human", "EventWaitTask": "event_wait",
}


def _public_json(value: Any) -> Any:
    """Copiar argumentos públicos completos; nunca serializar el mensaje del modelo."""
    if isinstance(value, BaseModel):
        return _public_json(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return {
            str(key): _public_json(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_public_json(item) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else {"invalid_json_number": str(value)}
    return {"unsupported_type": type(value).__name__}


def _exception_chain(exc: BaseException):
    """LangChain conserva el ValidationError en source y después en __cause__."""
    pending = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        for child in (getattr(current, "source", None), current.__cause__):
            if isinstance(child, BaseException):
                pending.append(child)


def _error_details(exc: BaseException) -> dict[str, Any]:
    details = []
    preservation = []
    for cause in _exception_chain(exc):
        if isinstance(getattr(cause, "preservation_errors", None), list):
            preservation = _public_json(cause.preservation_errors)
        if isinstance(cause, ValidationError):
            details = [
                {"loc": list(error["loc"]), "type": error["type"], "msg": error["msg"]}
                for error in cause.errors(include_input=False, include_context=False, include_url=False)
            ]
            break
    return {"type": type(exc).__name__, "message": str(exc), "validation_details": details,
            **({"preservation_errors": preservation} if preservation else {})}


def _proposals(exc: BaseException) -> list[dict[str, Any]]:
    message = getattr(exc, "ai_message", None)
    calls = getattr(message, "tool_calls", None) or []
    return [
        {
            "tool_name": call.get("name"), "tool_call_id": call.get("id"),
            "args": _public_json(call.get("args")),
        }
        for call in calls if isinstance(call, Mapping)
    ]


def _branch_kind(location: Any) -> str | None:
    if isinstance(location, str):
        for name, kind in _TASK_KINDS.items():
            if re.search(rf"\b{name}\b", location):
                return kind
    return None


def _relevant_error(error: Mapping[str, Any], proposal: Any) -> bool:
    """Omitir del feedback los errores de variantes ajenas al kind declarado."""
    current = proposal
    for part in error["loc"]:
        branch = _branch_kind(part)
        if branch is not None:
            if isinstance(current, Mapping) and current.get("kind") in _TASK_KINDS.values():
                if current["kind"] != branch:
                    return False
            continue
        if isinstance(current, Mapping):
            current = current.get(part)
        elif isinstance(current, list) and type(part) is int and 0 <= part < len(current):
            current = current[part]
        else:
            current = None
    return True


def _pointer(location: list[Any]) -> str:
    parts = [str(part).replace("~", "~0").replace("/", "~1")
             for part in location if _branch_kind(part) is None]
    return "/" + "/".join(parts) if parts else "/"


def _draft_at_location(proposal: Any, location: list[Any]) -> Any:
    """Read an observed Pydantic location without changing its draft."""
    current = proposal
    for part in location:
        if _branch_kind(part) is not None:
            continue
        if isinstance(current, Mapping):
            current = current.get(part)
        elif isinstance(current, list) and type(part) is int and 0 <= part < len(current):
            current = current[part]
        else:
            return None
    return current


def _structural_feedback(errors: list[dict[str, Any]], proposal: Any) -> list[str]:
    """Give bounded relocation hints only for errors visible in this proposal.

    These are instructions to the planner, not an automatic repair or a relaxed
    validation rule. In particular, preserve object fields and scoped references.
    """
    if not isinstance(proposal, Mapping):
        return []
    hints: list[str] = []
    root_keys = {"objective", "tasks", "responsibilities", "blockers"}
    if any(len(error.get("loc", [])) == 1 and (
            error.get("type") == "extra_forbidden" and error["loc"][0] not in root_keys
            or error.get("type") == "missing" and error["loc"][0] in root_keys)
           for error in errors):
        hints.append("La raíz de Plan contiene exactamente objective, tasks, responsibilities y blockers. "
                     "Incluye blockers como lista (vacía si no hay un bloqueo real). No añadas result ni value "
                     "en la raíz; value identifica un caso condicional y result sólo puede estar en el objeto "
                     "de un caso o de su default_case, nunca en Plan ni LoopTask.")
    for error in errors:
        location = error.get("loc", [])
        clean = [part for part in location if _branch_kind(part) is None]
        if not clean:
            continue
        parent = _draft_at_location(proposal, location[:-1])
        if (error.get("type") == "extra_forbidden" and clean[-1] == "result"
                and isinstance(parent, Mapping) and parent.get("kind") == "loop"):
            hints.append(f"En {_pointer(location[:-1])}, result no pertenece a LoopTask. "
                         "El bucle expone el resumen del ejecutor; si necesitas el resultado de una rama, "
                         "decláralo en ese caso/default_case, conservando el ámbito de sus referencias.")
        if (error.get("type") == "extra_forbidden" and clean[-2:] == ["output_schema", "agent"]
                and isinstance(parent, Mapping) and isinstance(parent.get("agent"), str)
                and parent["agent"].strip() and len(parent["agent"]) <= 128):
            task = _draft_at_location(proposal, location[:-2])
            if isinstance(task, Mapping) and task.get("kind") == "simple" and "agent" not in task:
                agent = json.dumps(parent["agent"], ensure_ascii=False)
                hints.append(f"En {_pointer(location[:-2])}, mueve agent={agent} fuera de output_schema: "
                             "agent y output_schema son campos hermanos de la tarea simple. "
                             "Conserva intacto el esquema de sus datos; no insertes agent dentro del esquema.")
        schema = _draft_at_location(proposal, location)
        if (error.get("type") == "value_error" and isinstance(schema, Mapping)
                and schema.get("type") in {"string", "integer", "number", "boolean", "null"}
                and (schema.get("properties") or schema.get("items") is not None)):
            hints.append(f"En {_pointer(location)}, type={schema['type']} declara un escalar: "
                         "un escalar requiere properties=[] e items=null. Revisa qué dato debe devolver "
                         "la tarea: si las propiedades o los elementos describen datos reales que hay que "
                         "conservar, corrige type a object o array según corresponda y completa su esquema; "
                         "no borres campos necesarios sólo para superar la validación.")
        if len(hints) >= 5:
            break
    if hints:
        hints.append("Conserva los inputs, referencias y condiciones ya válidos, incluidos guard_id y "
                     "los hashes esperados cuando existan. Estas correcciones de estructura no cambian "
                     "la lógica del proceso ni permiten mover referencias fuera de su ámbito. "
                     "Devuelve el Plan completo corregido; no se ha modificado ni aceptado tu borrador.")
    return hints


def _conditional_feedback(proposal: Any) -> list[str]:
    """Inspect control containers even when a child error masks their validator."""
    if not isinstance(proposal, Mapping) or not isinstance(proposal.get("tasks"), list):
        return []
    pending = [(proposal["tasks"], ["tasks"])]
    hints = []
    visited = 0
    while pending and visited < 10000 and len(hints) < 4:
        sequence, location = pending.pop()
        for index, task in enumerate(sequence):
            visited += 1
            if visited > 10000:
                break
            if not isinstance(task, Mapping):
                continue
            path = [*location, index]
            if task.get("kind") == "conditional":
                cases = task.get("cases", [])
                if isinstance(cases, list):
                    values = [case.get("value") for case in cases if isinstance(case, Mapping)]
                    if task.get("mode") == "if" and (
                        task.get("default_case") is not None
                        or len(values) != 2 or any(type(value) is not bool for value in values)
                        or set(values) != {True, False}
                    ):
                        observed = [value if type(value) is bool else f"tipo {type(value).__name__}"
                                    for value in values[:8]]
                        missing = [value for value in (True, False)
                                   if not any(type(current) is bool and current is value for current in values)]
                        hints.append(f"En {_pointer(path)}, un if requiere dos casos con value=true y "
                                     "value=false, y default_case=null. "
                                     f"Valores observados en cases: {json.dumps(observed)}. "
                                     f"Casos booleanos que faltan: {json.dumps(missing)}. "
                                     "Añade las ramas ausentes y corrige default_case en el MISMO parche; "
                                     "no basta quitar default_case si falta una rama. Conserva sus tareas "
                                     "y result dentro del caso correspondiente, nunca en el control ni "
                                     "en la secuencia tasks que contiene el if.")
                    for case_index, case in enumerate(cases):
                        if isinstance(case, Mapping) and isinstance(case.get("tasks"), list):
                            pending.append((case["tasks"], [*path, "cases", case_index, "tasks"]))
                default = task.get("default_case")
                if isinstance(default, Mapping) and isinstance(default.get("tasks"), list):
                    pending.append((default["tasks"], [*path, "default_case", "tasks"]))
            elif task.get("kind") == "loop":
                for field in ("get_transactions", "body"):
                    if isinstance(task.get(field), list):
                        pending.append((task[field], [*path, field]))
    return hints


def _repair_task_context(proposal: Any) -> list[str]:
    """Give exact task pointers for edits, including duplicates hidden by schemas."""
    if not isinstance(proposal, Mapping) or not isinstance(proposal.get("tasks"), list):
        return []
    pending = [(proposal["tasks"], ["tasks"])]
    entries = []
    locations: dict[str, list[str]] = {}
    while pending and len(entries) < 120:
        sequence, location = pending.pop()
        for index, task in enumerate(sequence):
            if len(entries) >= 120:
                break
            if not isinstance(task, Mapping):
                continue
            path = [*location, index]
            pointer = _pointer(path)
            identifier = task.get("id")
            label = identifier if isinstance(identifier, str) else "<sin id>"
            entries.append(f"{pointer} = {label[:128]}")
            if isinstance(identifier, str):
                locations.setdefault(identifier, []).append(pointer)
            for field in ("get_transactions", "body"):
                if isinstance(task.get(field), list):
                    pending.append((task[field], [*path, field]))
            cases = task.get("cases")
            if isinstance(cases, list):
                for case_index, case in enumerate(cases[:120]):
                    if isinstance(case, Mapping) and isinstance(case.get("tasks"), list):
                        pending.append((case["tasks"], [*path, "cases", case_index, "tasks"]))
            default = task.get("default_case")
            if isinstance(default, Mapping) and isinstance(default.get("tasks"), list):
                pending.append((default["tasks"], [*path, "default_case", "tasks"]))
    if not entries:
        return []
    lines = ["Rutas actuales de tareas (índices desde cero; usa estas rutas, no las inventes):",
             *entries]
    if pending or len(entries) == 120:
        lines.append("Índice de tareas truncado; el borrador conserva los demás elementos.")
    for identifier, pointers in locations.items():
        if len(pointers) > 1:
            lines.append(f"ID duplicado {json.dumps(identifier[:128])}: {', '.join(pointers)}. "
                         "Comprueba la ubicación y las referencias de cada tarea; no borres trabajo "
                         "requerido sólo para eliminar la duplicidad.")
    return lines


class PlannerValidationError(RuntimeError):
    """La planificación terminó sin un plan fiable; no es un bloqueo de negocio."""

    def __init__(
        self, message: str, *, reason: str, diagnostics_path: str | Path,
        validation_errors: int = 0, proposed_blockers: list[str] | None = None,
    ):
        super().__init__(message)
        self.reason = reason
        self.diagnostics_path = Path(diagnostics_path)
        self.validation_errors = validation_errors
        self.proposed_blockers = list(proposed_blockers or [])

    def to_error(self) -> dict[str, Any]:
        return {
            "type": type(self).__name__, "message": str(self), "stage": "planning",
            "diagnostics_path": str(self.diagnostics_path), "reason": self.reason,
            "validation_errors": self.validation_errors,
            "proposed_blockers": list(self.proposed_blockers),
        }


class PlanningValidationSession:
    """Una instancia por petición: presupuesto, borradores y resultado no se comparten."""

    def __init__(
        self, plan_model: type[BaseModel], diagnostics_path: str | Path,
        workflow_run_id: str | None = None, max_validation_retries: int = 2,
        enable_repairs: bool = False,
    ):
        if type(max_validation_retries) is not int or max_validation_retries < 0:
            raise ValueError("max_validation_retries debe ser un entero no negativo.")
        self.plan_model = plan_model
        self.diagnostics_path = Path(diagnostics_path)
        self.workflow_run_id = str(workflow_run_id) if workflow_run_id is not None else None
        self.max_validation_retries = max_validation_retries
        self.validation_errors = 0
        self._last_validation_summary = ""
        # Rechazos de diseño (reglas de instrucciones y estructura) que un intento nuevo debe
        # respetar desde el principio: un parche local no reorganiza un plan mal planteado.
        self.design_rejections: list[str] = []
        self._lock = RLock()
        self.enable_repairs = enable_repairs
        self._repair_draft = None

    @property
    def repair_draft(self):
        with self._lock:
            return _public_json(self._repair_draft)

    def apply_repair(self, patch: PlanPatch) -> dict[str, Any]:
        """Apply only the model's explicit edits; full Plan validation follows."""
        with self._lock:
            if not self.enable_repairs or self._repair_draft is None:
                raise ValueError("No hay un borrador rechazado que reparar.")
            candidate = apply_plan_patch(self._repair_draft, patch)
            assert_repair_preserves_data(self._repair_draft, candidate)
            self._write("repair_applied", attempt=self.validation_errors + 1,
                        repair=_public_json(patch), candidate_draft=candidate,
                        candidate_sha256=hash_draft(candidate), validation_pending=True)
            self._repair_draft = candidate
            return _public_json(candidate)

    def _write(self, status: str, *, attempt: int, **fields: Any) -> None:
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "workflow_run_id": self.workflow_run_id, "attempt": attempt,
            "status": status, "validation_errors": self.validation_errors, **fields,
        }
        self.diagnostics_path.parent.mkdir(parents=True, exist_ok=True)
        with self.diagnostics_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")

    def _failure(self, reason: str, message: str, blockers: list[str] | None = None) -> PlannerValidationError:
        return PlannerValidationError(
            message, reason=reason, diagnostics_path=self.diagnostics_path,
            validation_errors=self.validation_errors, proposed_blockers=blockers,
        )

    def handle_error(self, exc: Exception, *, candidate: Any = _NO_CANDIDATE) -> str:
        """Callback de ToolStrategy: registrar el rechazo y pedir una corrección acotada."""
        with self._lock:
            self.validation_errors += 1
            proposals = _proposals(exc)
            error = _error_details(exc)
            tool_name = getattr(exc, "tool_name", None)
            proposal = next((item["args"] for item in proposals if item["tool_name"] == tool_name),
                            proposals[0]["args"] if proposals else None)
            draft_error = candidate is not _NO_CANDIDATE or tool_name == self.plan_model.__name__
            if candidate is not _NO_CANDIDATE:
                proposal = candidate
            elif self.enable_repairs and self._repair_draft is not None and draft_error:
                # A model that ignores the narrowed tool must not replace the
                # baseline and silently restart a full-plan rewrite.
                draft_error = False
                error = {**error, "validation_details": [],
                         "message": "Ya existe un borrador: corrige con PlanPatch, no regeneres Plan."}
            if self.enable_repairs and draft_error and isinstance(proposal, Mapping) and len(proposals) == 1:
                self._repair_draft = _public_json(proposal)
            errors = [detail for detail in error["validation_details"] if _relevant_error(detail, proposal)]
            reference_errors = plan_reference_diagnostics(proposal) if draft_error else []
            self._last_validation_summary = "; ".join(
                f"{_pointer(detail['loc'])}: {detail['msg']} ({detail['type']})"
                for detail in errors[:3]
            ) or error["message"][:1200]
            message = str(error.get("message") or "")
            marker = next((m for m in ("Instructions no ejecutables:", "Value error, ") if m in message), None)
            if marker:
                lesson = message.split(marker, 1)[1].split(" [type=", 1)[0].strip()[:900]
                if lesson and lesson not in self.design_rejections:
                    self.design_rejections.append(lesson)
            exhausted = self.validation_errors > self.max_validation_retries
            self._write(
                "validation_error", attempt=self.validation_errors, proposals=proposals,
                error=error, primary_errors=errors, reference_errors=reference_errors, terminal=exhausted,
                reason="validation_exhausted" if exhausted else None,
                **({"candidate_draft": self._repair_draft,
                    "candidate_sha256": hash_draft(self._repair_draft),
                    "error_scope": "plan" if draft_error else "patch"}
                   if self.enable_repairs and self._repair_draft is not None else {}),
            )
            if exhausted:
                raise self._failure(
                    "validation_exhausted",
                    f"El planner agotó las {self.max_validation_retries} correcciones permitidas "
                    f"tras {self.validation_errors} propuestas rechazadas. "
                    f"Último rechazo: {self._last_validation_summary}. Consulta {self.diagnostics_path}.",
                ) from exc

            lines = [
                f"Corrección {self.validation_errors} de {self.max_validation_retries}: "
                "la propuesta no cumple el contrato. Corrige el borrador y vuelve a llamar a "
                f"{self.plan_model.__name__}.",
                "Respeta el kind declarado y sus campos. Un error de validación del borrador "
                "no demuestra una incompatibilidad del tipo de tarea ni justifica convertirlo en blockers.",
                "Conserva los LoopTask con get_transactions y body; no ocultes el recorrido "
                "de transacciones dentro de una SimpleTask.",
            ]
            if draft_error:
                lines.extend(_structural_feedback(errors, proposal))
                lines.extend(_conditional_feedback(proposal))
            for detail in errors[:6]:
                lines.append(f"- {_pointer(detail['loc'])}: {detail['msg']} ({detail['type']}).")
            if len(errors) > 6:
                lines.append(f"Hay {len(errors) - 6} errores adicionales; el diagnóstico conserva todos.")
            if not errors:
                lines.append(f"- {error['message'][:1200]}")
            if error.get("preservation_errors"):
                lines.append("El parche descartaba trabajo o datos requeridos. La base sigue intacta. "
                             "Corrige las fuentes o mueve las tareas al ámbito correcto conservando "
                             "sus entradas y exportaciones; no las suprimas para superar la validación:")
                for detail in error["preservation_errors"][:20]:
                    lines.append(f"- {_pointer(detail['loc'])}: {detail['msg']}")
            if reference_errors:
                lines.append("Corrige también estas referencias del borrador; no esperes a resolver "
                             "los campos obligatorios para revisarlas. No se ha modificado el plan:")
                for detail in reference_errors[:20]:
                    lines.append(f"- {_pointer(detail['loc'])}: {detail['msg']}")
                    if "available_task_ids" in detail:
                        lines.append("  Productores accesibles en ese ámbito: "
                                     + json.dumps(detail["available_task_ids"], ensure_ascii=False)
                                     + "; alias de elementos activos: "
                                     + json.dumps(detail.get("active_item_aliases", []), ensure_ascii=False)
                                     + (" (lista truncada)." if detail.get("scope_hint_truncated") else "."))
                    if "suggested_reference" in detail:
                        lines.append("  Origen declarado en los inputs del contenedor: "
                                     + json.dumps(detail["suggested_reference"], ensure_ascii=False)
                                     + ". Comprueba que es el dato requerido y úsalo directamente.")
                if len(reference_errors) > 20:
                    lines.append("Revisa las referencias no disponibles y los ámbitos de sus productores; "
                                 "el diagnóstico conserva todas las detectadas.")
            feedback = "\n".join(lines)
            if self.enable_repairs and self._repair_draft is not None:
                feedback = feedback.replace(
                    f"Corrige el borrador y vuelve a llamar a {self.plan_model.__name__}.",
                    "Corrige únicamente las partes necesarias llamando a PlanPatch.")
                feedback = feedback.replace("Devuelve el Plan completo corregido; ",
                                            "Envía operaciones locales de PlanPatch; ")
                feedback += (
                    "\nNo regeneres el Plan ni cambies IDs, tareas, instrucciones o referencias ajenas al error. "
                    "Usa rutas JSON Pointer sobre el borrador actual, sin segmentos internos de Pydantic. "
                    "Para strings/números/booleanos/null usa value nativo y value_json=null. "
                    "Para objetos/arrays usa value=null y value_json como texto JSON válido. "
                    "No pongas texto sin comillas JSON en value_json; un identificador va en value. "
                    "Para remove usa value=null y value_json=null. "
                    "Todas las operaciones se aplican juntas y después se valida el Plan completo. "
                    "Elimina sólo los campos espurios identificados; conserva los datos y ramas requeridos. "
                    f"\nbase_sha256 del borrador actual: {hash_draft(self._repair_draft)}"
                )
                feedback += "\n" + "\n".join(_repair_task_context(self._repair_draft))
            return feedback

    def finish(self, result: Any) -> Any:
        """Aceptar planes válidos y distinguir bloqueos iniciales de abandonos tras errores."""
        with self._lock:
            plan = result.get("structured_response") if isinstance(result, Mapping) else None
            if plan is None:
                error = self._failure("missing_response", "El planner no devolvió una respuesta estructurada.")
                self._write("failed", attempt=self.validation_errors + 1, reason=error.reason,
                            proposal=None, error=error.to_error())
                raise error
            proposal = _public_json(plan)
            if not isinstance(proposal, dict) or "blockers" not in proposal or "tasks" not in proposal:
                error = self._failure("missing_response", "La respuesta del planner no contiene un Plan estructurado.")
                self._write("failed", attempt=self.validation_errors + 1, reason=error.reason,
                            proposal=proposal, error=error.to_error())
                raise error
            blockers = proposal["blockers"]
            if self.validation_errors and blockers:
                error = self._failure(
                    "unresolved_blockers",
                    "El planner propuso bloqueos después de errores de validación. "
                    "La planificación requiere revisión; esos bloqueos no se han confirmado. "
                    f"Último rechazo: {self._last_validation_summary}.",
                    blockers,
                )
                self._write("failed", attempt=self.validation_errors + 1, reason=error.reason,
                            proposal=proposal, error=error.to_error())
                raise error
            self._write("blocked" if blockers else "accepted", attempt=self.validation_errors + 1,
                        proposal=proposal)
            return result

    def register_runtime_error(self, exc: Exception) -> None:
        """Registrar fallos de ejecución sin inventar un rechazo de esquema adicional."""
        if isinstance(exc, PlannerValidationError):
            return  # handle_error/finish ya conservaron el diagnóstico correspondiente.
        with self._lock:
            self._write("runtime_error", attempt=self.validation_errors + 1, error=_error_details(exc))


__all__ = ["PlannerValidationError", "PlanningValidationSession"]
