"""Independent typed registry, matching the project's domain toolsets."""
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
    image_result: bool = False


CATALOG: dict[str, list[Spec]] = OrderedDict()


def register(group: str, name: str, args_schema: type[BaseModel], *, image_result=False):
    def decorate(handler):
        if not name.startswith("document_") or not handler.__doc__:
            raise ValueError("Document tools need a document_ name and a description")
        if any(item.name == name for specs in CATALOG.values() for item in specs):
            raise ValueError(f"Duplicate document tool: {name}")
        CATALOG.setdefault(group, []).append(Spec(name, handler.__doc__.strip(), handler,
                                                  args_schema, image_result))
        return handler
    return decorate
