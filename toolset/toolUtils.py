"""Shared registration, argument and LangChain adapters for Python toolsets.

Each domain owns its catalog and execution logic. These helpers operate on
specifications with ``name``, ``description`` and ``arguments`` attributes;
``schema_for`` also supports tools with an explicit Pydantic argument model.
"""
from __future__ import annotations

import json
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field, create_model


ArgumentSpec = tuple[str, str, str, bool]
ARGUMENT_TYPES: dict[str, Any] = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "json": Any,
    "list": list[str],
}


def parse_arguments(args: str) -> tuple[ArgumentSpec, ...]:
    """Parse ``name:type:r_or_o:description`` declarations in their input order."""
    parameters = []
    if args:
        for item in args.split(";"):
            field, kind, requirement, help_text = item.strip().split(":", 3)
            parameters.append((field, kind, help_text, requirement == "r"))
    return tuple(parameters)


def create_args_schema(
    name: str,
    arguments: tuple[ArgumentSpec, ...],
    *,
    types: Mapping[str, Any] | None = None,
) -> type[BaseModel]:
    """Build a tool schema; optional fields remain nullable with a None default.

    Additional type names are scoped to this call. The legacy ``list`` kind
    means ``list[str]``; structured matrices can use an additional type name or
    an explicit Pydantic model passed to :func:`build_toolsets`.
    """
    argument_types = {**ARGUMENT_TYPES, **(types or {})}
    fields = {}
    for field_name, kind, description, required in arguments:
        field_type = argument_types[kind]
        fields[field_name] = (
            field_type if required else field_type | None,
            Field(... if required else None, description=description),
        )
    return create_model("Args_" + name, **fields)


def build_toolsets(
    catalog: Mapping[str, Sequence[Any]],
    invoke: Callable[[Any, dict[str, Any]], Any],
    *,
    groups: list[str] | None = None,
    include: Callable[[Any], bool] | None = None,
    schema_for: Callable[[Any], type[BaseModel]] | None = None,
    validation_error_handler: Callable[[Any], str] | bool = False,
) -> dict[str, list[StructuredTool]]:
    """Build grouped tools without importing or executing any domain adapter.

    Catalog order is retained, including empty selected groups. ``invoke``
    receives the selected specification and validated keyword arguments.
    """
    result = OrderedDict()
    for group, specs in catalog.items():
        if groups is not None and group not in groups:
            continue
        result[group] = []
        for spec in specs:
            if include is not None and not include(spec):
                continue

            def bound_invoke(_spec: Any = spec, **kwargs: Any) -> Any:
                return invoke(_spec, kwargs)

            schema = (
                schema_for(spec)
                if schema_for is not None
                else create_args_schema(spec.name, spec.arguments)
            )
            result[group].append(StructuredTool.from_function(
                func=bound_invoke,
                name=spec.name,
                description=spec.description,
                args_schema=schema,
                infer_schema=False,
                handle_validation_error=validation_error_handler,
            ))
    return result


def flatten_toolsets(
    toolsets: Mapping[str, Sequence[StructuredTool]],
) -> list[StructuredTool]:
    """Flatten groups, retaining the first tool with each name in catalog order."""
    tools = OrderedDict()
    for group in toolsets.values():
        for tool in group:
            tools.setdefault(tool.name, tool)
    return list(tools.values())


def render_argv(command: tuple[str, ...], values: dict[str, Any]) -> list[str]:
    """Render positional, flag, boolean-switch and variadic argv placeholders.

    This only creates tokens; it does not invoke a shell or execute a command.
    Domain-specific argument or stdin handling stays in the calling adapter.
    """
    argv: list[str] = []
    for part in command:
        if not (part.startswith("{") and part.endswith("}")):
            argv.append(part)
            continue
        token = part[1:-1]
        if token.startswith("?-"):
            flag, key = token.split(":", 1)
            if values.get(key):
                argv.append(flag[1:])
        elif token.startswith("--") or token.startswith("-i:"):
            flag, key = token.split(":", 1)
            value = values.get(key)
            if value is not None and value != "":
                argv.extend([flag, json.dumps(value) if isinstance(value, (dict, list)) else str(value)])
        elif token.startswith("*"):
            argv.extend(map(str, values.get(token[1:], []) or []))
        else:
            value = values.get(token)
            if value is not None:
                argv.append(json.dumps(value) if isinstance(value, (dict, list)) else str(value))
    return argv
