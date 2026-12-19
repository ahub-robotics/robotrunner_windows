"""Registry of browser tool specifications, grouped by documentation section.

Every group lives in its own module under toolset/browser/tools/ and calls
register(group, entries) with the tool name, description, command template and
argument specification.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass

from toolset.toolUtils import parse_arguments


@dataclass(frozen=True)
class Spec:
    name: str
    description: str
    command: tuple[str, ...]
    arguments: tuple[tuple[str, str, str, bool], ...] = ()
    # (name, kind, help, required). kind: str | int | float | bool | json | list


CATALOG: dict[str, list[Spec]] = OrderedDict()


def add(group: str, name: str, description: str, command: str,
        args: str = "") -> None:
    """Declare parameters: name:type:required_or_optional:description; ..."""
    parameters = parse_arguments(args)
    CATALOG.setdefault(group, []).append(Spec(name, description, tuple(command.split()), parameters))


# Each command template uses {field} as a positional value, {--flag:field} as
# an optional flag/value pair, {?--flag:field} as a boolean switch,
# and {*field} as a variadic positional list.
def register(group: str, entries: list[tuple[str, str, str, str]]):
    for entry in entries:
        add(group, *entry)


def _apply_catalog_aliases() -> None:
    """Map documentation-only sections onto tools registered by other groups."""
    # 'Read agent-friendly text' is documented as its own section; browser_read
    # incorporates every option without registering a duplicate tool name.
    CATALOG["Read agent-friendly text"] = [CATALOG["Core"][1]]
    CATALOG["Batch execution"] = [CATALOG["Pre-navigation setup"][0]]
    # Snapshot deltas and iframe support are captured in Core.snapshot and Tabs & frames.
    CATALOG["Snapshot deltas"] = [next(s for s in CATALOG["Core"] if s.name == "browser_snapshot")]
    CATALOG["Iframe support"] = [next(s for s in CATALOG["Tabs & frames"] if s.name == "browser_frame_switch")]
    CATALOG["Stable tab ids and labels"] = [next(s for s in CATALOG["Tabs & frames"] if s.name == "browser_tab_switch")]
