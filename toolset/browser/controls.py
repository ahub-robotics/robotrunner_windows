"""Bounded, verified control interactions using the existing agent-browser CLI.

These tools verify DOM control state, never that an application's filters were
applied. Their transaction deadline bounds every CLI command. Only fixed read
and guarded focus scripts are used; no arbitrary JavaScript is accepted.
"""
from __future__ import annotations

import json
import math
import re
import time
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from typing import Annotated, Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, field_validator


_INSPECTION_SCRIPT = Path(__file__).with_name("control_inspection.js").read_text()
_REF = re.compile(r"@e\d+\Z")
_REF_ATTRIBUTES = ("type", "min", "max", "step", "role", "aria-label", "aria-valuemin",
                   "aria-valuemax", "aria-valuenow", "aria-valuetext")


class InspectControlArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selector: Annotated[str, Field(strict=True, min_length=1, max_length=8192,
        description="Observed CSS selector or current @e reference; must identify one control.")]
    timeout_seconds: Annotated[float, Field(strict=True, gt=0, le=60, allow_inf_nan=False)] = 30

    @field_validator("selector")
    @classmethod
    def nonblank_selector(cls, value):
        if not value.strip():
            raise ValueError("El selector no puede estar vacío.")
        return value.strip()


class AdjustRangeArgs(InspectControlArgs):
    target_value: Annotated[float, Field(strict=True, allow_inf_nan=False,
        description="Native range's internal value, not a price, distance or inferred business unit.")]
    max_steps: Annotated[int, Field(strict=True, ge=1, le=100)] = 40


class ControlError(Exception):
    def __init__(self, kind: str, message: str, evidence: Any = None):
        super().__init__(message)
        self.kind = kind
        self.evidence = evidence


def _response(ok: bool, data: dict | None = None, error: ControlError | None = None) -> str:
    result = {"ok": ok, "application_verified": False, "data": data or {}}
    if error is not None:
        result.update(error_type=error.kind, error=str(error))
        if error.evidence is not None:
            result["evidence"] = error.evidence
    return json.dumps(result, ensure_ascii=False, allow_nan=False)


class _Commands:
    def __init__(self, executor, seconds):
        self.executor = executor
        self.deadline = time.monotonic() + seconds

    def check_deadline(self):
        if time.monotonic() >= self.deadline:
            raise ControlError("ControlTimeout", "Se agotó el tiempo de la operación; no se enviarán más comandos.")

    def run(self, argv):
        self.check_deadline()
        try:
            outer = json.loads(self.executor.run(argv))
        except (ValueError, TypeError) as exc:
            raise ControlError("ToolProtocolError", "El ejecutor no devolvió JSON válido.") from exc
        self.check_deadline()
        if not isinstance(outer, dict) or not isinstance(outer.get("ok"), bool):
            raise ControlError("ToolProtocolError", "Falta el estado del transporte del ejecutor.")
        if outer.get("truncated") is True or outer.get("output_complete") is False:
            raise ControlError("ToolProtocolError", "La observación del control está incompleta o truncada.")
        if not outer["ok"] or outer.get("exit_code", 0) != 0:
            cli_error = None
            try:
                cli_error = json.loads(outer.get("stdout", "")).get("error")
            except (ValueError, TypeError, AttributeError):
                pass
            raise ControlError("BrowserCommandError", str(outer.get("error") or cli_error or outer.get("stderr") or
                "El comando de navegador falló."), {"command": argv[0]})
        try:
            inner = json.loads(outer["stdout"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ControlError("ToolProtocolError", "La respuesta del CLI está incompleta o truncada.") from exc
        if not isinstance(inner, dict) or inner.get("success") is not True or inner.get("error"):
            raise ControlError("BrowserCommandError", str(inner.get("error") if isinstance(inner, dict)
                else "Respuesta de herramienta inválida."))
        if isinstance(inner.get("_rpa_output"), dict) and inner["_rpa_output"].get("complete") is False:
            raise ControlError("ToolProtocolError", "La observación del control está incompleta o truncada.")
        if not isinstance(inner.get("data"), dict):
            raise ControlError("ToolProtocolError", "La herramienta no devolvió un objeto data.")
        return inner["data"]


def _required(data, key, kind):
    value = data.get(key)
    if not isinstance(value, kind) or (kind is str and not value):
        raise ControlError("ToolProtocolError", f"El campo {key!r} de la herramienta es inválido.")
    return value


def _inspect_css(commands, *, selector=None, element_id=None, locator=None, reference=None, focus=False):
    query = {"locator": locator} if locator is not None else (
        {"selector": selector} if selector is not None else {"id": element_id})
    if reference is not None:
        query["reference"] = reference
    if focus:
        query["action"] = "focus_native_range"
    script = _INSPECTION_SCRIPT.replace("__CONTROL_QUERY__", json.dumps(query, ensure_ascii=True))
    result = commands.run(["eval", script]).get("result")
    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        raise ControlError("ToolProtocolError", "La inspección no devolvió un resultado estructurado.")
    if not result["ok"]:
        raise ControlError(result.get("error_type", "ControlInspectionError"),
            result.get("error", "No se pudo inspeccionar el control."), result)
    for key in ("inspection_complete", "visible", "in_viewport", "enabled", "focused", "covered",
                "keyboard_adjustable_when_covered", "keyboard_only_native_range"):
        _required(result, key, bool)
    _required(result, "selector", str)
    _required(result, "kind", str)
    _required(result, "context", dict)
    _required(result["context"], "blocking_modal", bool)
    locator = _required(result, "locator", dict)
    _required(locator, "document_url", str)
    document_identity = _required(locator, "document_identity", dict)
    _required(document_identity, "origin", str)
    _required(document_identity, "pathname", str)
    time_origin = document_identity.get("time_origin")
    if type(time_origin) not in (int, float) or not math.isfinite(time_origin) or time_origin <= 0:
        raise ControlError("ToolProtocolError", "Falta la identidad estable del documento inspeccionado.")
    path = _required(locator, "path", list)
    if not path or len(path) > 512:
        raise ControlError("ToolProtocolError", "Falta una ruta acotada del componente inspeccionado.")
    for part in path:
        if not isinstance(part, dict):
            raise ControlError("ToolProtocolError", "La ruta del componente es inválida.")
        _required(part, "selector", str)
        _required(part, "identity", dict)
    if not result["inspection_complete"] or result.get("count") != 1:
        raise ControlError("ToolProtocolError", "La inspección no confirmó un control único.")
    return result


def _attribute(commands, selector, name):
    data = commands.run(["get", "attr", selector, name])
    if "value" not in data or data["value"] is not None and not isinstance(data["value"], str):
        raise ControlError("ToolProtocolError", "El atributo no tiene un valor válido.")
    return data["value"]


def _inspect(commands, selector):
    if not selector.startswith("@"):
        return _inspect_css(commands, selector=selector)
    if not _REF.fullmatch(selector):
        raise ControlError("InvalidReference", "Usa una referencia @e actual o un selector CSS observado.")
    element_id = _attribute(commands, selector, "id")
    resolution_error = None
    attributes = None
    value = None
    if element_id:
        try:
            inspected = _inspect_css(commands, element_id=element_id)
        except ControlError as exc:
            if exc.kind not in ("ControlNotFound", "AmbiguousControl"):
                raise
            resolution_error = {"error_type": exc.kind, "evidence": exc.evidence}
            if exc.kind == "AmbiguousControl":
                # IDs are local to each shadow root. Match the current Vercel
                # reference's live state before selecting a scoped component.
                attributes = {"id": element_id}
                for name in _REF_ATTRIBUTES:
                    attributes[name] = _attribute(commands, selector, name)
                value = commands.run(["get", "value", selector]).get("value")
                if not isinstance(value, str):
                    raise ControlError("ToolProtocolError", "La referencia no devolvió un valor legible.")
                ref_box = commands.run(["get", "box", selector])
                try:
                    inspected = _inspect_css(commands, element_id=element_id,
                        reference={"box": ref_box, "value": value, "attributes": attributes})
                except ControlError as unresolved:
                    if unresolved.kind not in ("ControlNotFound", "AmbiguousControl"):
                        raise
                    resolution_error = {"error_type": unresolved.kind, "evidence": unresolved.evidence}
                else:
                    inspected.update(requested_selector=selector,
                        reference_resolution="scoped_identity_and_observed_state")
                    return inspected
        else:
            # A reference can point into another frame; matching values alone
            # are insufficient. A current unique ID plus bounds are required.
            ref_box = commands.run(["get", "box", selector])
            if not isinstance(ref_box, dict) or not isinstance(inspected.get("box"), dict):
                raise ControlError("ToolProtocolError", "Falta la geometría para contrastar la referencia.")
            if any(type(ref_box.get(k)) not in (int, float) or not math.isfinite(ref_box[k]) or
                   type(inspected["box"].get(k)) not in (int, float) or not math.isfinite(inspected["box"][k]) or
                   abs(ref_box[k] - inspected["box"][k]) > 1 for k in ("x", "y", "width", "height")):
                raise ControlError("ReferenceMismatch", "La referencia y el ID observado no coinciden.")
            if inspected.get("value") is not None:
                if commands.run(["get", "value", selector]).get("value") != inspected["value"]:
                    raise ControlError("ReferenceMismatch", "El valor de la referencia cambió durante la inspección.")
            inspected.update(requested_selector=selector, reference_resolution="unique_id_and_observed_state")
            return inspected
    if attributes is None:
        attributes = {"id": element_id}
        for name in _REF_ATTRIBUTES:
            attributes[name] = _attribute(commands, selector, name)
    if value is None:
        value = commands.run(["get", "value", selector]).get("value")
    if not isinstance(value, str):
        raise ControlError("ToolProtocolError", "La referencia no devolvió un valor legible.")
    return {"selector": selector, "inspection_complete": False, "kind": "unresolved_ref",
        "tag_name": None, "input_type": None, "attributes": attributes, "value": value,
        "visible": _required(commands.run(["is", "visible", selector]), "visible", bool),
        "enabled": _required(commands.run(["is", "enabled", selector]), "enabled", bool),
        "context": None, "application_verified": False,
        "reference_resolution": resolution_error,
        "warning": "Inspección parcial: no se pudo comprobar un único control dentro de su componente. No autoriza ajustes; obtén una referencia actual o un selector CSS único observado."}


def _decimal(value, name):
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            raise InvalidOperation
        return number
    except (InvalidOperation, ValueError):
        raise ControlError("InvalidRange", f"El valor {name} del rango no es numérico y finito.") from None


def _range_state(state):
    if not state.get("inspection_complete"):
        raise ControlError("UnsupportedReference", "No se puede ajustar esta referencia sin un selector CSS único observado.")
    if state.get("kind") != "native_range" or state.get("tag_name") != "input" or state.get("input_type") != "range":
        raise ControlError("UnsupportedControl", "Solo se admiten input[type=range] nativos; los sliders ARIA o personalizados requieren otra mecánica verificada.")
    if state["context"].get("blocking_modal"):
        raise ControlError("ControlNotInteractable", "Hay un modal activo ajeno al control. Comprueba context.blocking_modals y resuélvelo antes de ajustar el rango.",
                           state["context"].get("blocking_modals", []))
    if state.get("in_viewport") is False and state["visible"]:
        raise ControlError("ControlOutsideViewport", "El rango está fuera de la zona visible. Usa browser_scrollintoview con su referencia actual y vuelve a inspeccionarlo antes de ajustar; no se han enviado teclas.")
    if (not state["visible"] or not state["enabled"] or
            state["covered"] and not state.get("keyboard_adjustable_when_covered", False) or
            state["context"].get("blocking_modal")):
        raise ControlError("ControlNotInteractable", "El rango está oculto, deshabilitado, cubierto o fuera del modal activo.")
    params = state.get("range")
    if not isinstance(params, dict) or params.get("step") == "any":
        raise ControlError("UnsupportedRangeStep", "No se conoce un paso nativo estable para este rango.")
    low, high, step, base, current = (_decimal(value, name) for name, value in (
        ("min", params.get("min")), ("max", params.get("max")), ("step", params.get("step")),
        ("step_base", params.get("step_base")), ("value", state.get("value"))))
    if high < low or step <= 0 or not low <= current <= high:
        raise ControlError("InvalidRange", "Los límites, el paso o el valor del rango son inconsistentes.")
    return low, high, step, base, current


def _identity(state):
    # Accessible names may legitimately include the changing value. Use the
    # observed ID/form name and native scale, then require focus after each key.
    locator = state["locator"]
    return (state["tag_name"], state["input_type"], state.get("id"),
            state.get("attributes", {}).get("name"), state["range"],
            locator["document_identity"], locator["path"])


def get_control_tools(executor) -> list[StructuredTool]:
    """Expose trusted control operations without enabling arbitrary browser_eval."""
    def inspect_control(selector: str, timeout_seconds: float = 30):
        args = InspectControlArgs(selector=selector, timeout_seconds=timeout_seconds)
        try:
            with executor.transaction(timeout_seconds=args.timeout_seconds):
                return _response(True, _inspect(_Commands(executor, args.timeout_seconds), args.selector))
        except ControlError as exc:
            return _response(False, error=exc)
        except TimeoutError as exc:
            return _response(False, error=ControlError("ControlTimeout", str(exc)))

    def adjust_range(selector: str, target_value: float, max_steps: int = 40, timeout_seconds: float = 30):
        args = AdjustRangeArgs(selector=selector, target_value=target_value,
            max_steps=max_steps, timeout_seconds=timeout_seconds)
        evidence = {"target_value": args.target_value, "steps_taken": 0,
            "control_verified": False, "application_verified": False}
        try:
            with executor.transaction(timeout_seconds=args.timeout_seconds):
                commands = _Commands(executor, args.timeout_seconds)
                state = _inspect(commands, args.selector)
                evidence.update(before=state, after=state)
                low, high, step, base, current = _range_state(state)
                target = _decimal(args.target_value, "target_value")
                tolerance = min(step / 1000000, Decimal("0.000000001"))
                if not low <= target <= high:
                    raise ControlError("TargetOutOfRange", "El objetivo queda fuera del rango interno observado.")
                position = (target - base) / step
                if abs(position - position.to_integral_value()) * step > tolerance:
                    raise ControlError("TargetStepMismatch", "El objetivo no es alcanzable con el paso interno observado.")
                if abs(current - target) <= tolerance:
                    evidence["control_verified"] = True
                    return _response(True, evidence)
                first = base + ((low - base) / step).to_integral_value(rounding=ROUND_CEILING) * step
                last = base + ((high - base) / step).to_integral_value(rounding=ROUND_FLOOR) * step
                options = [(abs(target-current)/step, None),
                           (1+abs(target-first)/step, "Home"),
                           (1+abs(target-last)/step, "End")]
                estimate, jump = min(options, key=lambda option: option[0])
                if estimate > args.max_steps:
                    raise ControlError("RangeStepBudgetExceeded", "El ajuste supera el presupuesto de teclas; no se ha modificado el control.")
                css_selector = state["selector"]
                lookup = {"locator": state["locator"]}
                fingerprint = _identity(state)
                if _REF.fullmatch(args.selector):
                    commands.run(["focus", args.selector])
                elif state["context"].get("in_shadow_root"):
                    _inspect_css(commands, **lookup, focus=True)
                else:
                    commands.run(["focus", css_selector])
                state = _inspect_css(commands, **lookup)
                evidence["after"] = state
                _range_state(state)
                if not state["focused"]:
                    raise ControlError("FocusMismatch", "No se confirmó el foco en el rango; no se enviarán teclas.")
                if fingerprint != _identity(state):
                    raise ControlError("ControlChanged", "La identidad o la escala del rango cambió al enfocarlo.")
                current = _decimal(state["value"], "value")
                while abs(current - target) > tolerance:
                    if evidence["steps_taken"] >= args.max_steps:
                        raise ControlError("RangeStepBudgetExceeded", "Se agotó el presupuesto sin alcanzar el valor interno solicitado.")
                    key = jump or ("ArrowUp" if current < target else "ArrowDown")
                    jump = None
                    evidence["steps_taken"] += 1
                    commands.run(["press", key])
                    observed = _inspect_css(commands, **lookup)
                    evidence["after"] = observed
                    _range_state(observed)
                    if not observed["focused"]:
                        raise ControlError("FocusMismatch", "El rango perdió el foco después de la tecla; se detiene el ajuste.")
                    if fingerprint != _identity(observed):
                        raise ControlError("ControlChanged", "La identidad o la escala del rango cambió durante el ajuste.")
                    next_value = _decimal(observed["value"], "value")
                    if abs(next_value - current) <= tolerance:
                        raise ControlError("RangeNoProgress", "La tecla no produjo un cambio observable; se detiene el ajuste.")
                    if key not in ("Home", "End") and (abs(abs(next_value-current)-step) > tolerance or
                            abs(next_value-target) >= abs(current-target) or
                            (target-current)*(target-next_value) < -tolerance*tolerance):
                        raise ControlError("RangeValueMismatch", "El control no respondió según su paso observado; se detiene el ajuste.")
                    current = next_value
                evidence["control_verified"] = True
                return _response(True, evidence)
        except ControlError as exc:
            return _response(False, evidence, exc)
        except TimeoutError as exc:
            return _response(False, evidence, ControlError("ControlTimeout", str(exc)))

    return [
        StructuredTool.from_function(inspect_control, name="browser_inspect_control",
            description="Read-only inspection of one observed CSS control in the main document/open shadow roots, or a current @e ref: native type, live value, range, ARIA, viewport visibility and blocking-modal evidence. Resolves repeated component IDs against the exact reference's geometry and attributes. An outside-viewport control needs browser_scrollintoview then reinspection, not bypassing an overlay. Does not switch into iframes. Ambiguous CSS targets fail; unresolved refs return partial metadata, never permission to adjust. Does not verify application filters.",
            args_schema=InspectControlArgs, infer_schema=False),
        StructuredTool.from_function(adjust_range, name="browser_adjust_range",
            description="Adjust one visible, enabled native input[type=range], including open shadow roots, using bounded focus/key/read steps. target_value is the internal control value, never an inferred price or distance. Rejects ARIA/custom sliders, ambiguity and unverified refs. Stops on no progress, changed state or transaction deadline. Verify application chips/URL/results separately.",
            args_schema=AdjustRangeArgs, infer_schema=False),
    ]
