"""Bound manual browser adjustments using the current invocation's history.

This guard never infers business success. A stable URL alone is not evidence
that a form is stalled: URL-based stagnation is enabled only after adjustments
have demonstrably changed that URL. Complete control observations can also
establish progress. Screenshots, arbitrary page text and artifact arrays do not.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage


DEFAULT_BROWSER_PROGRESS = {"max_manual_adjustments": 12, "max_stagnant_adjustments": 3}
_MAXIMUMS = {"max_manual_adjustments": 1000, "max_stagnant_adjustments": 100}
_FINALIZATION_ROUNDS = 3
_GESTURE_MOVES = 40
_NAVIGATION = {"browser_open", "browser_tab_new", "browser_tab_switch", "browser_back",
               "browser_forward", "browser_reload"}
_OTHER_INPUT = {"browser_fill", "browser_type", "browser_select", "browser_check", "browser_uncheck",
                "browser_click", "browser_focus"}
_RANGE_KEYS = {"ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "PageUp", "PageDown"}
_EXPLICIT_STALLS = {"RangeNoProgress", "RangeValueMismatch", "TargetStepMismatch",
                    "TargetOutOfRange", "RangeStepBudgetExceeded"}
_RELEVANT = _NAVIGATION | _OTHER_INPUT | {
    "browser_mouse_move", "browser_mouse_down", "browser_mouse_up", "browser_press",
    "browser_adjust_range", "browser_inspect_control", "browser_get_url", "browser_read", "browser_drag",
}


class BrowserProgressError(RuntimeError):
    """Manual adjustment exhausted its budget or repeatedly made no progress."""

    def __init__(self, kind: str, message: str, evidence: dict[str, Any]):
        super().__init__(message)
        self.kind = kind
        self.evidence = evidence


def _settings(value: Mapping[str, Any]) -> dict[str, int]:
    unknown = set(value) - set(DEFAULT_BROWSER_PROGRESS)
    if unknown:
        raise ValueError("configurable.browser_progress contiene opciones desconocidas: "
                         + ", ".join(sorted(str(key) for key in unknown)))
    result = {**DEFAULT_BROWSER_PROGRESS, **value}
    for key, maximum in _MAXIMUMS.items():
        if type(result[key]) is not int or not 1 <= result[key] <= maximum:
            raise ValueError(f"configurable.browser_progress.{key} debe ser un entero entre 1 y {maximum}.")
    return result


def resolve_browser_progress_settings(config: Mapping | None = None) -> dict[str, int]:
    """Validate invocation options without changing shared configuration."""
    if config is not None and not isinstance(config, Mapping):
        raise ValueError("config debe ser un objeto.")
    configurable = (config or {}).get("configurable", {})
    if not isinstance(configurable, Mapping):
        raise ValueError("config.configurable debe ser un objeto.")
    options = configurable.get("browser_progress", {})
    if not isinstance(options, Mapping):
        raise ValueError("configurable.browser_progress debe ser un objeto.")
    return _settings(options)


def _payload(content: Any) -> dict | None:
    if isinstance(content, list):
        texts = [part if isinstance(part, str) else part.get("text", "")
                 for part in content if isinstance(part, str) or isinstance(part, dict)
                 and part.get("type") in {"text", "output_text"}]
        content = "\n".join(text for text in texts if isinstance(text, str))
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (ValueError, TypeError):
            return None
    if not isinstance(content, dict):
        return None
    if (content.get("truncated") is True or content.get("output_complete") is False
            or isinstance(content.get("_rpa_output"), dict)
            and content["_rpa_output"].get("complete") is False):
        return None
    if isinstance(content.get("stdout"), str):
        if content.get("ok") is not True or content.get("exit_code", 0) != 0:
            return None
        return _payload(content["stdout"])
    return content


def _success(message: ToolMessage, payload: dict | None) -> bool:
    return message.status != "error" and isinstance(payload, dict) and (
        payload.get("ok") is True or payload.get("success") is True
    ) and not (payload.get("ok") is False or payload.get("success") is False or payload.get("error"))


def _point(args: dict) -> tuple | None:
    values = args.get("x"), args.get("y")
    return values if all(type(v) in (int, float) and math.isfinite(v) for v in values) else None


def _control(data: dict) -> tuple | None:
    if (not isinstance(data, dict) or data.get("inspection_complete") is not True
            or data.get("kind") not in {"native_range", "aria_slider"}):
        return None
    attributes = data.get("attributes") or {}
    context = data.get("context") or {}
    if not isinstance(attributes, dict) or not isinstance(context, dict):
        return None
    selector = data.get("selector") or data.get("requested_selector")
    value = data.get("value")
    if value is None and data.get("kind") == "aria_slider":
        value = attributes.get("aria-valuenow")
    if not isinstance(selector, str) or value is None:
        return None
    # Query/hash updates may be effects of the control itself. Keep the same
    # identity across those updates, while distinguishing an actual document
    # reload by its time origin and repeated IDs by their component path.
    locator = data.get("locator")
    document_identity = locator.get("document_identity") if isinstance(locator, dict) else None
    if (isinstance(document_identity, dict)
            and all(key in document_identity for key in ("origin", "pathname", "time_origin"))
            and isinstance(locator.get("path"), list) and locator["path"]):
        identity_parts = [document_identity, locator["path"]]
    else:
        identity_parts = [locator or selector, context.get("document_url")]
    identity = json.dumps(identity_parts, sort_keys=True)
    observed = json.dumps([value, attributes.get("aria-valuenow"), attributes.get("aria-valuetext")], sort_keys=True)
    return identity, observed


def guard_browser_progress(
    messages: Sequence[BaseMessage], *, max_manual_adjustments: int = 12,
    max_stagnant_adjustments: int = 3, pending_tool: dict | None = None,
) -> str | None:
    """Return an ephemeral warning or stop before another model/tool round.

    A drag counts at successful mouse-up, regardless of how many moves it used.
    Ordinary clicks, scrolling, navigation, collection batches and unrelated
    arrow-key use do not consume the manual-adjustment budget. All counters are
    reconstructed from this history; callers and concurrent runs share no state.
    Call before the model and before each tool. At the adjustment cap, only
    verification/finalization is allowed for three more model responses; the
    tool guard rejects another adjustment before it reaches the browser.
    """
    limits = _settings({"max_manual_adjustments": max_manual_adjustments,
                        "max_stagnant_adjustments": max_stagnant_adjustments})
    calls: dict[str, tuple[str, dict]] = {}
    seen_results: set[str] = set()
    adjustments = stagnant = pending = 0
    pressed = dragged = active_adjustment = False
    last_url = None
    url_tracks_adjustments = False
    control = None
    control_selectors: set[str] = set()
    last_stall = None
    progress_source = None
    finalization_rounds = gesture_moves = largest_gesture = release_rounds = 0
    latest_manual_batch_count = 0

    def manual_call(call: dict) -> bool:
        name, args = call.get("name"), call.get("args") or {}
        return (name in {"browser_adjust_range", "browser_drag", "browser_mouse_down",
                         "browser_mouse_move", "browser_mouse_up"}
                or name == "browser_press" and args.get("key") in _RANGE_KEYS
                or name in {"browser_click", "browser_focus"} and args.get("selector") in control_selectors)

    def remember_control(state: dict, args: dict):
        nonlocal control_selectors
        control_selectors = {selector for selector in (
            state.get("selector"), state.get("requested_selector"), args.get("selector"),
        ) if isinstance(selector, str) and selector}

    def observed(source: str, previous: Any, current: Any, *, comparable: bool):
        nonlocal stagnant, pending, progress_source, last_stall
        if not pending:
            return
        if comparable and previous == current:
            stagnant += 1
            progress_source = source
        elif previous is not None and previous != current:
            stagnant = 0
            progress_source = source
            last_stall = None
        else:
            # A stable URL on a form that does not update its address proves
            # nothing. Keep the pending gesture for a later control inspection.
            return
        pending = 0

    for message in messages:
        if isinstance(message, AIMessage):
            # ToolNode may dispatch one AIMessage's calls concurrently. Every
            # preflight sees the same confirmed history, so reject a batch of
            # manual actions before any of them can spend an unreserved budget.
            latest_manual_batch_count = sum(manual_call(call) for call in message.tool_calls)
            if adjustments >= limits["max_manual_adjustments"]:
                finalization_rounds += 1
            if pressed and gesture_moves >= _GESTURE_MOVES:
                release_rounds += 1
            for call in message.tool_calls:
                if isinstance(call, dict) and isinstance(call.get("id"), str):
                    calls[call["id"]] = (call.get("name", ""), call.get("args") or {})
            continue
        if not isinstance(message, ToolMessage) or message.tool_call_id in seen_results:
            continue
        seen_results.add(message.tool_call_id)
        declared_name, args = calls.get(message.tool_call_id, ("", {}))
        name = message.name or declared_name
        if name not in _RELEVANT or declared_name and message.name and declared_name != message.name:
            continue
        payload = _payload(message.content)
        ok = _success(message, payload)
        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        if not isinstance(data, dict):
            data = {}

        if name in _NAVIGATION and ok:
            pressed = dragged = active_adjustment = False
            last_url = control = last_stall = None
            control_selectors = set()
            gesture_moves = release_rounds = 0
            url_tracks_adjustments = False
            stagnant = pending = 0
        elif name in _OTHER_INPUT and ok:
            if name in {"browser_focus", "browser_click"} and args.get("selector") in control_selectors:
                active_adjustment = True
                if name == "browser_click":
                    adjustments += 1
                    pending += 1
            else:
                active_adjustment = False
                control = None
                control_selectors = set()
                url_tracks_adjustments = False
                stagnant = pending = 0
        elif name == "browser_mouse_move" and ok:
            point = _point(args)
            if point is not None:
                dragged = dragged or pressed
                if pressed:
                    gesture_moves += 1
                    largest_gesture = max(largest_gesture, gesture_moves)
        elif name == "browser_mouse_down" and ok and args.get("button", "left") == "left":
            if not pressed:
                dragged = False
                gesture_moves = release_rounds = 0
            pressed = True
        elif name == "browser_mouse_up" and ok and args.get("button", "left") == "left":
            if pressed and dragged:
                adjustments += 1
                pending += 1
                active_adjustment = True
            pressed = dragged = False
            gesture_moves = release_rounds = 0
        elif name == "browser_drag" and ok:
            adjustments += 1
            pending += 1
            active_adjustment = True
        elif name == "browser_press" and ok and active_adjustment and args.get("key") in _RANGE_KEYS:
            adjustments += 1
            pending += 1
        elif name == "browser_adjust_range":
            active_adjustment = True
            steps = data.get("steps_taken")
            before, after = _control(data.get("before") or {}), _control(data.get("after") or {})
            if after:
                remember_control(data["after"], args)
            if ok and data.get("control_verified") is True and steps == 0:
                control = after or before or control
                stagnant = pending = 0
                continue  # Already at target: no input occurred.
            adjustments += 1
            pending += 1
            if before and after and before[0] == after[0]:
                observed("control_value", before[1], after[1], comparable=True)
                control = after
            elif isinstance(payload, dict) and payload.get("error_type") in _EXPLICIT_STALLS:
                stall = (args.get("selector"), args.get("target_value"), payload["error_type"])
                stagnant = stagnant + 1 if stall == last_stall else 1
                last_stall = stall
                progress_source = "control_error"
                pending = 0
        elif name == "browser_inspect_control" and ok:
            state = _control(data)
            if state:
                active_adjustment = True
                if control and control[0] == state[0]:
                    observed("control_value", control[1], state[1], comparable=True)
                else:
                    stagnant = pending = 0
                control = state
                remember_control(data, args)
        elif name in {"browser_get_url", "browser_read"} and ok:
            # browser_read(url=...) may fetch another resource without changing
            # the active page, so it cannot establish a browser-state transition.
            if name == "browser_read" and args.get("url"):
                continue
            url = data.get("url") or data.get("finalUrl")
            if not isinstance(url, str) or not url:
                continue
            if pending and last_url is not None and url != last_url:
                url_tracks_adjustments = True
            observed("url_after_adjustment", last_url, url,
                     # When a control is available, its value is stronger
                     # evidence than an address waiting for form submission.
                     comparable=control is None and url_tracks_adjustments and last_url is not None)
            last_url = url

    evidence = {"manual_adjustments": adjustments, "max_manual_adjustments": limits["max_manual_adjustments"],
                "stagnant_observations": stagnant, "max_stagnant_adjustments": limits["max_stagnant_adjustments"],
                "progress_source": progress_source, "finalization_rounds": finalization_rounds,
                "max_finalization_rounds": _FINALIZATION_ROUNDS, "gesture_moves": gesture_moves,
                "largest_gesture_moves": largest_gesture,
                "max_gesture_moves": _GESTURE_MOVES}
    next_name = (pending_tool or {}).get("name")
    next_args = (pending_tool or {}).get("args") or {}
    if pressed and next_name == "browser_mouse_up" and next_args.get("button", "left") == "left":
        return None  # Release is always allowed, including after a legacy overrun.
    if pending_tool is not None and latest_manual_batch_count > 1:
        raise BrowserProgressError("BrowserParallelAdjustmentError",
            f"El modelo solicitó {latest_manual_batch_count} acciones manuales en el mismo lote. "
            "Los ajustes deben ejecutarse de uno en uno para verificar sus efectos y respetar el presupuesto.",
            {**evidence, "manual_actions_in_batch": latest_manual_batch_count})
    if (largest_gesture > _GESTURE_MOVES or pressed and gesture_moves >= _GESTURE_MOVES
            and (pending_tool is not None or release_rounds)):
        raise BrowserProgressError("BrowserGestureBudgetExceeded",
            f"El arrastre alcanzó {_GESTURE_MOVES} movimientos. Solo se permite soltar el botón "
            "con browser_mouse_up antes de comprobar el resultado.", evidence)
    if pressed and gesture_moves >= _GESTURE_MOVES - 1:
        return (f"El arrastre lleva {gesture_moves}/{_GESTURE_MOVES} movimientos: suelta ahora el botón "
                "con browser_mouse_up y verifica el resultado. No continúes moviendo el puntero.")
    if not pressed and stagnant >= limits["max_stagnant_adjustments"]:
        raise BrowserProgressError("BrowserNoProgress",
            f"Se detuvieron los ajustes: {stagnant} observaciones consecutivas sin progreso verificable "
            f"tras {adjustments} ajustes. Inspecciona el control o utiliza un filtro previo que conserve "
            "los candidatos; no continúes afinando coordenadas sin una nueva estrategia.", evidence)
    new_adjustment = (next_name in {"browser_adjust_range", "browser_mouse_down", "browser_drag"}
                      or next_name == "browser_mouse_move" and pressed
                      or next_name == "browser_press" and next_args.get("key") in _RANGE_KEYS
                      or next_name == "browser_click" and next_args.get("selector") in control_selectors)
    if (adjustments > limits["max_manual_adjustments"]
            or adjustments >= limits["max_manual_adjustments"] and new_adjustment):
        raise BrowserProgressError("BrowserAdjustmentBudgetExceeded",
            f"Se alcanzó el límite de {limits['max_manual_adjustments']} ajustes manuales en esta tarea. "
            "No se enviarán más ajustes; verifica los criterios de negocio y finaliza la tarea.", evidence)
    if adjustments >= limits["max_manual_adjustments"]:
        if finalization_rounds >= _FINALIZATION_ROUNDS + (pending_tool is not None):
            raise BrowserProgressError("BrowserFinalizationBudgetExceeded",
                f"Se agotaron las {_FINALIZATION_ROUNDS} rondas de verificación y finalización "
                "posteriores al límite de ajustes manuales.", evidence)
        return (f"Límite de {limits['max_manual_adjustments']} ajustes alcanzado. No hagas más ajustes. "
                f"Quedan {max(0, _FINALIZATION_ROUNDS - finalization_rounds)} respuestas del modelo "
                "para observar y verificar el resultado y devolver el JSON final, o __rpa_failure__ "
                "si no puedes confirmar la tarea. Las lecturas y verificaciones siguen disponibles.")
    if (adjustments and adjustments >= limits["max_manual_adjustments"] - 1
            or stagnant and stagnant >= limits["max_stagnant_adjustments"] - 1):
        return ("Presupuesto de ajustes del navegador próximo a agotarse: "
                f"{adjustments}/{limits['max_manual_adjustments']} ajustes y "
                f"{stagnant}/{limits['max_stagnant_adjustments']} observaciones sin progreso. "
                "Deja de repetir arrastres o teclas sin nueva evidencia. Inspecciona el control y cambia "
                "de estrategia, verifica el resultado si ya se alcanzó, o devuelve __rpa_failure__ "
                "con el bloqueo observado. No declares aplicados filtros que no hayas verificado.")
    return None


__all__ = ["BrowserProgressError", "DEFAULT_BROWSER_PROGRESS", "guard_browser_progress",
           "resolve_browser_progress_settings"]
