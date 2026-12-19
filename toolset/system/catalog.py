"""Typed, capability-aware registry for system automation tools."""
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
    available: Callable | None = None

    def unavailable_reason(self, executor) -> str | None:
        if self.available is None:
            return None
        try:
            return self.available(executor)
        except Exception as exc:
            return f"Capability probe failed: {type(exc).__name__}: {exc}"


CATALOG: dict[str, list[Spec]] = OrderedDict()


def register(group: str, name: str, args_schema: type[BaseModel], *,
             mutates: bool = False, available: Callable | None = None):
    """Register a real operation; unavailable backends stay out of model tools."""
    def decorate(handler):
        if not name.startswith("system_") or not handler.__doc__:
            raise ValueError("System tools need a system_ name and a docstring")
        if any(s.name == name for specs in CATALOG.values() for s in specs):
            raise ValueError(f"Duplicate system tool: {name}")
        CATALOG.setdefault(group, []).append(
            Spec(name, handler.__doc__.strip(), handler, args_schema, mutates, available))
        return handler
    return decorate
