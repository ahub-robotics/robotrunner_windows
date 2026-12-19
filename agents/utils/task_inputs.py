"""Agent-side support for task inputs passed by reference.

The engine (orchestration.executor.input_refs) shows large inputs to the model as
summaries and stores the real values in the run config. Here, every agent:

* resolves {"$input": ...} references inside tool arguments before the tool runs,
  so bulk data reaches the tool without the model retyping it;
* gets a read_task_input tool to page through a referenced input when it needs to
  look at the data itself.
"""
from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langgraph.config import get_config


def _refs():
    # Imported lazily: orchestration.executor imports the engine, which must not be
    # loaded while the agents package is being imported.
    from orchestration.executor import input_refs
    return input_refs


def _inputs(config: RunnableConfig | None = None) -> dict[str, Any] | None:
    try:
        config = config or get_config()
    except RuntimeError:
        return None
    value = (config or {}).get("configurable", {}).get(_refs().CONFIG_KEY)
    return value if isinstance(value, dict) else None


def resolve_tool_request(request: Any) -> tuple[Any, ToolMessage | None]:
    """Return (request with resolved args, None) or (request, error message for the model)."""
    refs = _refs()
    args = request.tool_call.get("args")
    if not refs.contains_reference(args):
        return request, None
    inputs = _inputs()
    if inputs is None:
        error = "Esta tarea no tiene entradas por referencia; escribe los valores directamente."
    else:
        try:
            resolved = refs.resolve(args, inputs)
        except refs.InputReferenceError as exc:
            error = f"Referencia de entrada no válida: {exc}"
        else:
            return request.override(tool_call={**request.tool_call, "args": resolved}), None
    return request, ToolMessage(content=json.dumps({"ok": False, "error": error}, ensure_ascii=False),
                                tool_call_id=request.tool_call["id"],
                                name=request.tool_call.get("name"), status="error")


@tool("read_task_input")
def read_task_input(name: str, offset: int = 0, limit: int = 20,
                    config: RunnableConfig = None) -> str:
    """Read part of a task input passed by reference (name or name/json/pointer), up to 100
    items per call starting at offset. Use it only to inspect data; to pass the data to
    another tool, write {"$input": "name"} as that argument's value instead of copying it."""
    inputs = _inputs(config)
    if inputs is None:
        return json.dumps({"ok": False, "error": "Esta tarea no tiene entradas por referencia."},
                          ensure_ascii=False)
    try:
        data = _refs().read_slice(inputs, name, offset, limit)
    except _refs().InputReferenceError as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
    return json.dumps({"ok": True, "data": data}, ensure_ascii=False)
