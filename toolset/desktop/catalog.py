"""Registro de herramientas de agent-desktop agrupadas por sección de su documentación.

Mismo modelo que toolset/browser/catalog.py: cada grupo vive en su módulo de
toolset/desktop/tools/ y llama a register(group, entries, effect=..., headed=...)
con (nombre, descripción, plantilla de comando, argumentos).

Cada especificación declara además su efecto, que el executor usa para reglas
deterministas (sin depender del modelo):
- "observe": solo lee la interfaz.
- "idempotent": deja un estado objetivo; repetirla no duplica nada (check, set_value...).
- "effect": puede producir un efecto no repetible (click, type, press...). Si se
  entrega y la tarea falla después, el motor no la reintenta a ciegas.
"headed" marca comandos que necesitan entrada física (ratón, foco). Quedan fuera
de las herramientas del modelo salvo que la configuración permita el modo headed.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Literal

from toolset.toolUtils import parse_arguments

Effect = Literal["observe", "idempotent", "effect"]


@dataclass(frozen=True)
class Spec:
    name: str
    description: str
    command: tuple[str, ...]
    arguments: tuple[tuple[str, str, str, bool], ...] = ()
    effect: Effect = "observe"
    headed: bool = False


CATALOG: dict[str, list[Spec]] = OrderedDict()


def add(group: str, name: str, description: str, command: str, args: str = "", *,
        effect: Effect = "observe", headed: bool = False) -> None:
    """Declara parámetros como name:type:r_u_o:descripción; ..."""
    if not name.startswith("desktop_"):
        raise ValueError("Las herramientas de escritorio empiezan por desktop_")
    if any(spec.name == name for specs in CATALOG.values() for spec in specs):
        raise ValueError(f"Herramienta duplicada: {name}")
    CATALOG.setdefault(group, []).append(
        Spec(name, description, tuple(command.split()), parse_arguments(args), effect, headed))


# Las plantillas usan {campo} posicional, {--flag:campo} opcional con valor,
# {?--flag:campo} interruptor booleano y {*campo} lista posicional (toolUtils.render_argv).
def register(group: str, entries: list[tuple[str, str, str, str]], *,
             effect: Effect = "observe", headed: bool = False) -> None:
    for entry in entries:
        add(group, *entry, effect=effect, headed=headed)
