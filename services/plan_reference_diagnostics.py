"""Read-only hints for inaccessible references in incomplete plan drafts.

Pydantic still decides whether a plan is valid. This pass can report an active
container reference even when a missing field prevents semantic validation.
It never repairs a proposal or resolves application data.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from models.Plan import DataRef


def active_task_reference_diagnostics(proposal: Any) -> list[dict[str, Any]]:
    """Report only active-container mistakes, preserving the original API."""
    return _reference_diagnostics(proposal, include_unavailable=False)


def plan_reference_diagnostics(proposal: Any) -> list[dict[str, Any]]:
    """Also report unavailable task outputs and inactive loop-item aliases.

    This does not replace Plan validation or infer a repair. It exposes scope
    errors that an unrelated malformed field can hide from Pydantic validators.
    """
    return _reference_diagnostics(proposal, include_unavailable=True)


def _reference_diagnostics(proposal: Any, *, include_unavailable: bool) -> list[dict[str, Any]]:
    if not isinstance(proposal, Mapping):
        return []
    # Budget the entire raw draft before claiming an ID is unique. An incomplete
    # scan supplies no hints; formal validation remains responsible for rejection.
    stack = [(iter([proposal]), 0)]
    nodes = 0
    while stack:
        iterator, depth = stack[-1]
        try:
            value = next(iterator)
        except StopIteration:
            stack.pop()
            continue
        nodes += 1
        if nodes > 50000 or depth > 100:
            return []
        if isinstance(value, Mapping):
            stack.append((iter(value.values()), depth + 1))
        elif isinstance(value, list):
            stack.append((iter(value), depth + 1))
    issues: list[dict[str, Any]] = []
    task_counts: Counter = Counter()

    def sequence(value):
        return value if isinstance(value, list) else []

    def child_sequences(task):
        if task.get("kind") == "loop":
            yield "get_transactions", sequence(task.get("get_transactions"))
            yield "body", sequence(task.get("body"))
        elif task.get("kind") == "conditional":
            for branch in sequence(task.get("cases")):
                if isinstance(branch, Mapping):
                    yield "branch", sequence(branch.get("tasks"))
            branch = task.get("default_case")
            if isinstance(branch, Mapping):
                yield "branch", sequence(branch.get("tasks"))

    def count(tasks):
        for task in sequence(tasks):
            if not isinstance(task, Mapping):
                continue
            if isinstance(task.get("id"), str):
                task_counts[task["id"]] += 1
            for _, children in child_sequences(task):
                count(children)

    count(proposal.get("tasks"))

    def parsed(value):
        try:
            return DataRef.model_validate(value)
        except (ValidationError, TypeError, ValueError):
            return None

    def scope_hint(available, aliases):
        tasks = sorted(available)
        items = sorted(key for key, count in aliases.items() if count > 0)
        return {"available_task_ids": tasks[:12], "active_item_aliases": items[:12],
                "scope_hint_truncated": len(tasks) > 12 or len(items) > 12}

    def check(value, location, available, aliases, active):
        if len(issues) >= 50:
            return
        ref = parsed(value)
        if ref is None:
            return
        if ref.source == "item":
            if include_unavailable and aliases[ref.key] == 0:
                issues.append({
                    "loc": location, "type": "inactive_item_reference",
                    "msg": f"El alias de elemento {ref.key!r} no está activo en este ámbito. "
                           "Sólo está disponible dentro del body de su bucle, no en su "
                           "adquisición ni fuera de él.",
                    "reference": ref.model_dump(mode="json"),
                    **scope_hint(available, aliases),
                })
            return
        matches = [entry for entry in active if entry[0].get("id") == ref.key]
        if len(matches) != 1 or task_counts[ref.key] != 1:
            if include_unavailable and ref.key not in available:
                issues.append({
                    "loc": location, "type": "unavailable_task_reference",
                    "msg": f"La tarea {ref.key!r} todavía no está disponible o pertenece a otro ámbito. "
                           "No se pueden leer salidas de tareas futuras, de otra rama, del body de "
                           "un bucle desde fuera de él ni de IDs no declarados. Usa un productor "
                           "anterior accesible o una salida exportada por el control correspondiente.",
                    "reference": ref.model_dump(mode="json"),
                    **scope_hint(available, aliases),
                })
            return
        parent, parent_available, parent_aliases = matches[0]
        issue = {
            "loc": location, "type": "active_task_reference",
            "msg": f"La salida de {ref.key!r} no existe mientras esa tarea está activa. "
                   "Sus inputs son enlaces locales, no propiedades de su resultado. "
                   "Referencia directamente al productor anterior del dato.",
            "reference": ref.model_dump(mode="json"),
        }
        # A declared, unique input on the active ancestor gives a concrete hint.
        # Preserve escaped JSON Pointer tokens when appending the relative path.
        if ref.path:
            token, separator, rest = ref.path[1:].partition("/")
            name = token.replace("~1", "/").replace("~0", "~")
            bindings = [binding for binding in sequence(parent.get("inputs"))
                        if isinstance(binding, Mapping) and binding.get("name") == name]
            if len(bindings) == 1:
                origin = parsed(bindings[0].get("source"))
                active_ids = {task.get("id") for task, _, _ in active
                              if isinstance(task.get("id"), str)}
                accessible = origin is not None and (
                    origin.source == "task" and origin.key in available and origin.key in parent_available
                    and origin.key not in active_ids and task_counts[origin.key] == 1
                    or origin.source == "item" and aliases[origin.key] == parent_aliases[origin.key] == 1
                )
                if accessible:
                    suggested = origin.model_dump(mode="json")
                    suggested["path"] += "/" + rest if separator else ""
                    issue["suggested_reference"] = suggested
        issues.append(issue)

    def walk(tasks, inherited, aliases, active, location):
        available = set(inherited)
        for index, task in enumerate(sequence(tasks)):
            if not isinstance(task, Mapping):
                continue
            current = [*location, index]
            active_here = [*active, (task, frozenset(available), aliases.copy())]
            for i, binding in enumerate(sequence(task.get("inputs"))):
                if isinstance(binding, Mapping):
                    check(binding.get("source"), [*current, "inputs", i, "source"],
                          available, aliases, active_here)
            kind = task.get("kind")
            if kind == "loop":
                acquired = walk(task.get("get_transactions"), available, aliases, active_here,
                                [*current, "get_transactions"])
                check(task.get("collection"), [*current, "collection"], acquired, aliases, active_here)
                child_aliases = aliases.copy()
                if isinstance(task.get("item_name"), str):
                    child_aliases[task["item_name"]] += 1
                walk(task.get("body"), acquired, child_aliases, active_here,
                     [*current, "body"])
                available = acquired
            elif kind == "conditional":
                condition = task.get("condition")
                if isinstance(condition, Mapping):
                    for i, predicate in enumerate(sequence(condition.get("predicates"))):
                        if isinstance(predicate, Mapping):
                            for side in ("left", "right"):
                                check(predicate.get(side), [*current, "condition", "predicates", i, side],
                                      available, aliases, active_here)
                check(task.get("selector"), [*current, "selector"], available, aliases, active_here)
                branches = [(branch, [*current, "cases", i])
                            for i, branch in enumerate(sequence(task.get("cases")))]
                branches.append((task.get("default_case"), [*current, "default_case"]))
                for branch, branch_location in branches:
                    if isinstance(branch, Mapping):
                        branch_available = walk(branch.get("tasks"), available, aliases, active_here,
                                                [*branch_location, "tasks"])
                        check(branch.get("result"), [*branch_location, "result"],
                              branch_available, aliases, active_here)
            elif kind == "event_wait":
                for i, correlation in enumerate(sequence(task.get("correlation"))):
                    if isinstance(correlation, Mapping):
                        check(correlation.get("value"), [*current, "correlation", i, "value"],
                              available, aliases, active_here)
            if isinstance(task.get("id"), str):
                available.add(task["id"])
        return available

    walk(proposal.get("tasks"), set(), Counter(), [], ["tasks"])
    return issues


__all__ = ["active_task_reference_diagnostics", "plan_reference_diagnostics"]
