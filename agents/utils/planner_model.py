"""Keep recursive planner contracts intact at the OpenRouter transport boundary.

LangChain's normal StructuredTool conversion dereferences recursive schemas and
replaces recursive occurrences with empty objects. ToolStrategy must retain the
Pydantic model for validation, so only its explicitly registered transport tools
are wrapped in the provider's native strict function format here. The model
must emit defaults explicitly; local Pydantic validation remains unchanged.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from langchain_core.tools import BaseTool
from langchain_openrouter import ChatOpenRouter
from pydantic import BaseModel, PrivateAttr


def _strict_response_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Make defaults explicit on the wire without widening any field's values.

    Visit schema positions, not arbitrary dictionaries: a property literally
    named ``default`` must survive. Keep recursive references and all value
    constraints. Our registered contracts already forbid extra object keys;
    reject open dictionaries instead of silently narrowing their data domain.
    """
    result = deepcopy(schema)

    def visit(node):
        if not isinstance(node, dict):
            return
        node.pop("default", None)
        if node.get("type") == "object" or "properties" in node:
            properties = node.get("properties")
            if not isinstance(properties, dict) or node.get("additionalProperties") is not False:
                raise ValueError("Strict planner contracts require closed objects with declared properties")
            if set(node.get("required", [])) - set(properties):
                raise ValueError("Strict planner contract requires an undeclared property")
            node["required"] = list(properties)
            node["additionalProperties"] = False
        for key in ("$defs", "definitions", "properties"):
            children = node.get(key)
            if isinstance(children, dict):
                for child in children.values():
                    visit(child)
        for key in ("items", "additionalProperties"):
            visit(node.get(key))
        for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
            for child in node.get(key, []):
                visit(child)

    visit(result)
    return result


class PlannerChatOpenRouter(ChatOpenRouter):
    """OpenRouter model with registered, strict recursive planner contracts."""

    _response_schemas: dict[str, dict[str, Any]] = PrivateAttr(default_factory=dict)

    def with_response_schemas(self, *schemas: type[BaseModel]) -> PlannerChatOpenRouter:
        """Clone this model and register exact Plan/PlanPatch transport schemas.

        The clone retains its SDK clients and configuration. Registration never
        changes the shared model or replaces ToolStrategy's Pydantic parser.
        """
        registered = {}
        for schema in schemas:
            if not isinstance(schema, type) or not issubclass(schema, BaseModel):
                raise TypeError("Planner response schemas must be Pydantic models")
            name = schema.__name__
            if name not in {"Plan", "PlanPatch"}:
                raise ValueError("Only Plan and PlanPatch response schemas can be registered")
            if name in registered:
                raise ValueError(f"Duplicate planner response schema: {name}")
            registered[name] = deepcopy(schema.model_json_schema())
        cloned = self.model_copy()
        cloned._response_schemas = registered
        return cloned

    def bind_tools(
        self,
        tools,
        *,
        tool_choice: dict | str | bool | None = None,
        strict: bool | None = None,
        parallel_tool_calls: bool | None = None,
        **kwargs: Any,
    ):
        preserved = []
        has_response_tool = False
        for tool in tools:
            schema = self._response_schemas.get(tool.name) if isinstance(tool, BaseTool) else None
            if schema is None or not isinstance(tool.args_schema, dict) or tool.args_schema != schema:
                preserved.append(tool)
                continue
            has_response_tool = True
            if strict is False:
                raise ValueError("Strict mode cannot be disabled for registered planner response tools")
            if parallel_tool_calls is True or (
                    parallel_tool_calls is None and self.model_kwargs.get("parallel_tool_calls") is True):
                raise ValueError("Registered planner response tools require parallel_tool_calls=False")
            function = {"name": tool.name, "description": tool.description,
                        "parameters": _strict_response_schema(schema), "strict": True}
            preserved.append({"type": "function", "function": function})
        if has_response_tool:
            # A planner response is exactly one Plan or one PlanPatch. Keep
            # parallel generation from weakening strict function constraints.
            parallel_tool_calls = False
        return super().bind_tools(
            preserved, tool_choice=tool_choice, strict=strict,
            parallel_tool_calls=parallel_tool_calls, **kwargs,
        )
