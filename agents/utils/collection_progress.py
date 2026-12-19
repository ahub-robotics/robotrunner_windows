"""Bound URL-collection recovery from public tool metadata, never URL arrays.

The guard does not decide that a site is exhausted or require a particular
observation tool. Exhausting recovery leaves one tool-free response to report
the outcome using the available evidence; it never implies success by itself.
All state is reconstructed from this invocation's unchanged message history.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import re
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage


DEFAULT_COLLECTION_PROGRESS = {
    "max_stagnant_rounds": 3,
    "max_actions_without_progress": 18,
    "max_recovery_actions": 6,
}
_MAXIMUMS = {"max_stagnant_rounds": 100, "max_actions_without_progress": 1000,
             "max_recovery_actions": 100}
_FINALIZATION_ROUNDS = 1
_COLLECTION_ID = re.compile(r"links-[0-9a-f]{32}\Z")
_SNAPSHOT_ID = re.compile(r"links-v1-[0-9a-f]{16}\Z")


class BrowserCollectionProgressError(RuntimeError):
    """Collection recovery attempted more actions or responses than permitted."""

    def __init__(self, kind: str, message: str, evidence: dict[str, Any]):
        super().__init__(message)
        self.kind = kind
        self.evidence = evidence


def _settings(options: Mapping[str, Any]) -> dict[str, int]:
    unknown = set(options) - set(DEFAULT_COLLECTION_PROGRESS)
    if unknown:
        raise ValueError("configurable.browser_collection contiene opciones desconocidas: "
                         + ", ".join(sorted(map(str, unknown))))
    result = {**DEFAULT_COLLECTION_PROGRESS, **options}
    for key, maximum in _MAXIMUMS.items():
        if type(result[key]) is not int or not 1 <= result[key] <= maximum:
            raise ValueError(f"configurable.browser_collection.{key} debe ser un entero entre 1 y {maximum}.")
    return result


def resolve_collection_progress_settings(config: Mapping | None = None) -> dict[str, int]:
    """Validate the independent collection budget without altering config."""
    if config is not None and not isinstance(config, Mapping):
        raise ValueError("config debe ser un objeto.")
    configurable = (config or {}).get("configurable", {})
    if not isinstance(configurable, Mapping):
        raise ValueError("config.configurable debe ser un objeto.")
    options = configurable.get("browser_collection", {})
    if not isinstance(options, Mapping):
        raise ValueError("configurable.browser_collection debe ser un objeto.")
    return _settings(options)


def _incomplete(payload: dict) -> bool:
    marker = payload.get("_rpa_output")
    return (payload.get("truncated") is True or payload.get("output_truncated") is True
            or payload.get("output_complete") is False
            or isinstance(marker, dict) and marker.get("complete") is False)


def _payload(content: Any) -> dict | None:
    if isinstance(content, list):
        texts = [part.get("text") for part in content if isinstance(part, dict)
                 and part.get("type") in {"text", "output_text"} and isinstance(part.get("text"), str)]
        content = "\n".join(texts)
    # Only parse the public text. Tool artifacts and image blocks are untouched.
    for _ in range(3):
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except (ValueError, TypeError):
                return None
        if not isinstance(content, dict) or _incomplete(content):
            return None
        if "stdout" not in content:
            return content
        if content.get("ok") is not True or content.get("exit_code", 0) != 0:
            return None
        content = content["stdout"]
    return None


def _data(message: ToolMessage) -> dict | None:
    payload = _payload(message.content)
    if (message.status == "error" or not isinstance(payload, dict)
            or not (payload.get("ok") is True or payload.get("success") is True)
            or payload.get("ok") is False or payload.get("success") is False or payload.get("error")):
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) and not _incomplete(data) else None


def _link_summary(data: dict | None) -> bool:
    if not isinstance(data, dict):
        return False
    if (data.get("inspection_complete") is not True
            or not isinstance(data.get("collection_id"), str)
            or not _COLLECTION_ID.fullmatch(data["collection_id"])
            or not isinstance(data.get("snapshot_id"), str)
            or not _SNAPSHOT_ID.fullmatch(data["snapshot_id"])
            or not isinstance(data.get("page_url"), str) or not data["page_url"]
            or not isinstance(data.get("base_uri"), str) or not data["base_uri"]
            or any(type(data.get(key)) is not int or data[key] < 0 for key in (
                "total_unique", "offset", "batch_count", "added_count", "collected_count", "snapshot_covered_count"))
            or type(data.get("snapshot_complete")) is not bool
            or type(data.get("collection_complete")) is not bool
            or "next_unread_offset" not in data):
        return False
    covered, total = data["snapshot_covered_count"], data["total_unique"]
    return (data["added_count"] <= data["batch_count"]
            and data["collected_count"] >= data["added_count"]
            and data["offset"] + data["batch_count"] <= covered <= total
            and data["snapshot_complete"] == (covered == total)
            and (data.get("next_unread_offset") is None if covered == total
                 else type(data.get("next_unread_offset")) is int and data["next_unread_offset"] == covered)
            and (not data["collection_complete"] or data["snapshot_complete"]))


def guard_collection_progress(
    messages: Sequence[BaseMessage], *, max_stagnant_rounds: int = 3,
    max_actions_without_progress: int = 18, max_recovery_actions: int = 6,
    pending_tool: dict | None = None,
) -> str | None:
    """Warn once recovery is needed and stop before another unbounded round.

    Call before both model and tools. A successful first batch activates the
    guard; ordinary browser tasks without collection observations are unaffected.
    Progress is a newly accumulated URL or advancement of previously pending
    coverage. Re-reading offset zero, rotating collection IDs, or changing only
    the snapshot ID cannot repeatedly reset the task-level action budget.
    Exhausting recovery permits one final model response, without further tools.
    Its result may use ordinary observations or an optional end-check tool; the
    guard neither certifies completeness nor requires a particular evidence tool.
    """
    limits = _settings({"max_stagnant_rounds": max_stagnant_rounds,
                        "max_actions_without_progress": max_actions_without_progress,
                        "max_recovery_actions": max_recovery_actions})
    calls: dict[str, tuple[str, dict]] = {}
    seen_results: set[str] = set()
    collections: dict[str, dict] = {}
    collection_stagnant: dict[str, int] = {}
    snapshots: dict[str, int] = {}
    coverage_highwater: dict[tuple, int] = {}
    active = recovering = False
    actions = stagnant = recovery_actions = finalization_rounds = 0
    last: dict = {}
    latest_ai: AIMessage | None = None

    for message in messages:
        if isinstance(message, AIMessage):
            latest_ai = message
            if recovering and recovery_actions >= limits["max_recovery_actions"]:
                finalization_rounds += 1
            for call in message.tool_calls:
                if isinstance(call, dict) and isinstance(call.get("id"), str):
                    args = call.get("args")
                    calls[call["id"]] = (call.get("name", ""), args if isinstance(args, dict) else {})
            continue
        if not isinstance(message, ToolMessage) or message.tool_call_id in seen_results:
            continue
        seen_results.add(message.tool_call_id)
        declared_name, args = calls.get(message.tool_call_id, ("", {}))
        name = message.name or declared_name
        if not isinstance(name, str) or not name.startswith("browser_"):
            continue
        # A mismatched name is not progress, but still consumes a recorded action.
        correlated = not declared_name or not message.name or declared_name == message.name
        was_active = active
        if active:
            actions += 1
            if recovering:
                recovery_actions += 1
        progressed = False
        if name == "browser_get_links":
            data = _data(message) if correlated else None
            observed_collection = last.get("collection_id")
            first_in_collection = False
            if _link_summary(data):
                previous = collections.get(data["collection_id"])
                consistent = previous is None or data["collected_count"] == previous["collected_count"] + data["added_count"]
                if consistent:
                    observed_collection = data["collection_id"]
                    first_in_collection = previous is None
                    context = (data["page_url"], data["base_uri"], args.get("selector"))
                    prior_coverage = snapshots.get(data["snapshot_id"])
                    highwater = coverage_highwater.get(context, 0)
                    coverage = data["snapshot_covered_count"]
                    # A fresh ID's first batch is never a task-level reset: it
                    # may contain the same URLs under a corrected selector.
                    new_urls = previous is not None and data["added_count"] > 0 and (
                        prior_coverage is None or coverage > prior_coverage)
                    covered_pending = (previous is not None and prior_coverage is not None
                                       and prior_coverage < data["total_unique"]
                                       and coverage > prior_coverage and coverage > highwater)
                    progressed = bool(new_urls or covered_pending)
                    # A stale/partial observation cannot reduce trusted coverage.
                    if prior_coverage is None or coverage >= prior_coverage:
                        collections[data["collection_id"]] = dict(data)
                        snapshots[data["snapshot_id"]] = coverage
                        coverage_highwater[context] = max(highwater, coverage)
                        last = {key: data[key] for key in (
                            "collection_id", "snapshot_id", "collected_count", "snapshot_complete",
                            "snapshot_covered_count", "next_unread_offset", "collection_complete")}
                        active = True
            if active and was_active:
                stagnant = (0 if progressed or first_in_collection else
                            collection_stagnant.get(observed_collection, 0) + 1)
                collection_stagnant[observed_collection] = stagnant
        if progressed:
            actions = stagnant = recovery_actions = finalization_rounds = 0
            recovering = False
        elif not was_active and active:
            actions = stagnant = 0
        if active and not recovering and (
                stagnant >= limits["max_stagnant_rounds"]
                or actions >= limits["max_actions_without_progress"]):
            recovering = True
            recovery_actions = 0

    if not active:
        return None
    evidence = {**last, "stagnant_rounds": stagnant, "actions_without_progress": actions,
                "recovery_actions": recovery_actions, "finalization_rounds": finalization_rounds,
                **limits, "max_finalization_rounds": _FINALIZATION_ROUNDS}
    if recovering and recovery_actions >= limits["max_recovery_actions"]:
        if pending_tool is not None:
            raise BrowserCollectionProgressError("CollectionNoProgress",
                f"Se agotaron las {limits['max_recovery_actions']} acciones de recuperación de la colección "
                f"{last.get('collection_id')}, con {last.get('collected_count', 0)} URLs conservadas. "
                "No se ejecutarán más herramientas: solo queda comunicar el resultado con la evidencia disponible.", evidence)
        if finalization_rounds >= _FINALIZATION_ROUNDS:
            raise BrowserCollectionProgressError("CollectionFinalizationBudgetExceeded",
                "Ya se consumió la única respuesta final permitida tras agotar la recuperación de la colección. "
                "No se invocará de nuevo el modelo.", evidence)
        return ("Se agotó el presupuesto de recuperación de la colección. Queda una única respuesta final, "
                "sin más llamadas a herramientas. Si las observaciones disponibles permiten confirmar el final "
                "y todos los lotes están cubiertos, devuelve la referencia __rpa_collection__ con su collection_id "
                "y evidencia concreta. Si no puedes confirmarlo, devuelve __rpa_failure__ con el bloqueo y el "
                "progreso conservado. No declares completa una colección parcial ni copies su array de URLs.")
    if recovering:
        remaining = limits["max_recovery_actions"] - recovery_actions
        # Multiple tools share their pre-execution history. Refuse a batch that
        # would overrun the remaining budget before any of its tools is dispatched.
        if pending_tool is not None and latest_ai is not None:
            outstanding = [call for call in latest_ai.tool_calls
                           if isinstance(call, dict) and str(call.get("name", "")).startswith("browser_")
                           and call.get("id") not in seen_results]
            if len(outstanding) > remaining:
                raise BrowserCollectionProgressError("CollectionRecoveryBatchExceeded",
                    "El lote de herramientas supera las acciones de recuperación restantes. "
                    "La recuperación de la colección debe realizarse con pasos acotados.", evidence)
        next_step = (f"Lee el lote pendiente desde next_unread_offset={last['next_unread_offset']} "
                     "con el snapshot_id actual. " if last.get("next_unread_offset") is not None else
                     "El snapshot actual ya está cubierto: no vuelvas a leer offset=0 sin observar un cambio. ")
        return (f"Recuperación de colección: {stagnant} lecturas y {actions} acciones sin progreso. "
                f"Quedan {remaining} acciones de recuperación. {next_step}"
                "Comprueba el contenedor de scroll y la carga mediante observaciones ordinarias; "
                "browser_check_collection_end es un apoyo opcional. La presencia de un footer "
                "o un recuento estable no demuestra el final. Si no puedes confirmarlo, devuelve "
                "__rpa_failure__ con el bloqueo y el progreso conservado, nunca una colección parcial como completa.")
    return None


__all__ = ["BrowserCollectionProgressError", "DEFAULT_COLLECTION_PROGRESS",
           "guard_collection_progress", "resolve_collection_progress_settings"]
