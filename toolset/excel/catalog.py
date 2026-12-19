"""Independent registry of callable Excel tools, grouped like browser tools."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

from pydantic import BaseModel


@dataclass(frozen=True)
class Spec:
    name: str
    description: str
    handler: Callable
    args_schema: type[BaseModel]
    mutates: bool = False


CATALOG: dict[str, list[Spec]] = OrderedDict()


def register(group: str, name: str, args_schema: type[BaseModel], *, mutates: bool = False):
    """Register a documented Python function without exposing executor as input."""
    def decorate(handler):
        if any(spec.name == name for specs in CATALOG.values() for spec in specs):
            raise ValueError(f"Duplicate Excel tool: {name}")
        if not name.startswith("excel_") or not handler.__doc__:
            raise ValueError("Excel tools need an excel_ name and a description")
        CATALOG.setdefault(group, []).append(Spec(name, handler.__doc__.strip(), handler, args_schema, mutates))
        return handler
    return decorate
