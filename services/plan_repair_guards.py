"""Conserve declared work and data interfaces while repairing a rejected plan.

This guard does not validate references or interpret task instructions. It only
rejects the loss of unambiguous declarations in the previous draft. Full Plan
validation must still run after this check.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
import math
import re
from typing import Any

from models.Plan import IDENTIFIER_PATTERN
from services.plan_repair import PlanRepairError


_IDENTIFIER = re.compile(IDENTIFIER_PATTERN)


class PlanPreservationError(PlanRepairError):
    """A patch removed or made ambiguous a previously declared interface."""

    def __init__(self, errors: list[dict[str, Any]]):
        self.preservation_errors = errors
        super().__init__(
            "La reparación perdería trabajo o datos declarados; corrige sus referencias sin eliminarlos:\n"
            + "\n".join(f"- {_pointer(error['loc'])}: {error['msg']}" for error in errors)
        )


@dataclass(frozen=True)
class _Located:
    node: dict[str, Any]
    loc: list[str | int]


def _pointer(location: list[str | int]) -> str:
    return "/" + "/".join(str(part).replace("~", "~0").replace("/", "~1") for part in location)


def _identifier(value: Any) -> bool:
    return type(value) is str and _IDENTIFIER.fullmatch(value) is not None


def _tasks(draft: dict[str, Any]) -> dict[str, list[_Located]]:
    found: dict[str, list[_Located]] = defaultdict(list)

    def sequence(items: Any, location: list[str | int]) -> None:
        if type(items) is not list:
            return
        for index, task in enumerate(items):
            if type(task) is not dict:
                continue
            task_loc = [*location, index]
            if _identifier(task.get("id")):
                found[task["id"]].append(_Located(task, task_loc))
            # Follow structural containers even when kind is still malformed.
            # A misplaced case can appear in tasks and contain valid work that
            # must survive its relocation into a conditional's cases.
            for field in ("get_transactions", "body", "tasks"):
                sequence(task.get(field), [*task_loc, field])
            cases = task.get("cases")
            if type(cases) is list:
                for case_index, case in enumerate(cases):
                    if type(case) is dict:
                        sequence(case.get("tasks"), [*task_loc, "cases", case_index, "tasks"])
            default = task.get("default_case")
            if type(default) is dict:
                sequence(default.get("tasks"), [*task_loc, "default_case", "tasks"])

    sequence(draft.get("tasks"), ["tasks"])
    return found


def _inputs(task: _Located) -> dict[str, list[_Located]]:
    found: dict[str, list[_Located]] = defaultdict(list)
    items = task.node.get("inputs")
    if type(items) is list:
        for index, item in enumerate(items):
            if type(item) is dict and _identifier(item.get("name")):
                found[item["name"]].append(_Located(item, [*task.loc, "inputs", index]))
    return found


def _scalar_identity(value: Any) -> tuple[str, Any] | None:
    kind = type(value)
    if value is None:
        return ("null", None)
    if kind is bool:
        return ("boolean", value)
    if kind is str:
        return ("string", value)
    if kind is int or kind is float and math.isfinite(value):
        # JSON numeric values 1 and 1.0 are the same case; true and 1 are not.
        return ("number", value)
    return None


def _cases(task: _Located) -> dict[tuple[str, Any], list[_Located]]:
    found: dict[tuple[str, Any], list[_Located]] = defaultdict(list)
    items = task.node.get("cases")
    if type(items) is list:
        for index, item in enumerate(items):
            if type(item) is not dict or "value" not in item:
                continue
            identity = _scalar_identity(item["value"])
            if identity is not None:
                found[identity].append(_Located(item, [*task.loc, "cases", index]))
    return found


def assert_repair_preserves_data(before: dict[str, Any], candidate: dict[str, Any]) -> None:
    """Reject all losses of unique valid task IDs, input names and case results.

    Tasks and cases may move, and sources/results may change to valid references.
    Invalid or ambiguous declarations in the base draft are left to Plan's own
    validators. This function is read-only and does not accept the candidate.
    """
    if type(before) is not dict or type(candidate) is not dict:
        raise PlanRepairError("Both the previous draft and candidate must be JSON objects")
    original_tasks, new_tasks = _tasks(before), _tasks(candidate)
    errors: list[dict[str, Any]] = []

    def error(code: str, task_id: str, location: list[str | int], message: str) -> None:
        errors.append({"code": code, "task_id": task_id, "loc": location, "msg": message})

    for task_id, originals in original_tasks.items():
        if len(originals) != 1:
            continue
        original = originals[0]
        replacements = new_tasks.get(task_id, [])
        if not replacements:
            error("task_removed", task_id, original.loc,
                  f"La tarea {task_id!r} desapareció o cambió de ID. Conserva la tarea y corrige su estructura.")
            continue
        if len(replacements) != 1:
            error("task_duplicated", task_id, replacements[0].loc,
                  f"La tarea antes única {task_id!r} aparece {len(replacements)} veces. Conserva una sola declaración.")
            continue
        replacement = replacements[0]
        original_inputs, new_inputs = _inputs(original), _inputs(replacement)
        for name, declarations in original_inputs.items():
            if len(declarations) != 1:
                continue
            matches = new_inputs.get(name, [])
            if not matches:
                error("input_removed", task_id, [*replacement.loc, "inputs"],
                      f"La tarea {task_id!r} perdió el input {name!r}. Conserva su nombre y corrige su source o ámbito.")
            elif len(matches) != 1:
                error("input_duplicated", task_id, matches[0].loc,
                      f"El input antes único {name!r} de {task_id!r} quedó duplicado.")
        if original.node.get("kind") != "conditional":
            continue
        original_cases, new_cases = _cases(original), _cases(replacement)
        for identity, declarations in original_cases.items():
            if len(declarations) != 1 or declarations[0].node.get("result") is None:
                continue
            label = json.dumps(declarations[0].node["value"], ensure_ascii=True, allow_nan=False)
            matches = new_cases.get(identity, [])
            if not matches:
                error("case_removed", task_id, [*replacement.loc, "cases"],
                      f"El caso {label} de {task_id!r} exportaba result y desapareció o cambió de value.")
            elif len(matches) != 1:
                error("case_duplicated", task_id, matches[0].loc,
                      f"El caso antes único {label} de {task_id!r} exportaba result y quedó duplicado.")
            elif matches[0].node.get("result") is None:
                error("result_removed", task_id, [*matches[0].loc, "result"],
                      f"El caso {label} de {task_id!r} perdió su result. Conserva una DataRef no nula "
                      "a una salida accesible; no suprimas la exportación para eludir el error de ámbito.")
    if errors:
        raise PlanPreservationError(errors)


__all__ = ["PlanPreservationError", "assert_repair_preserves_data"]
