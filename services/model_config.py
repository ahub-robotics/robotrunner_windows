"""Resolve planning and execution models without loading credentials or clients."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os


DEFAULT_EXECUTION_MODEL = "openai/gpt-6-sol"
DEFAULT_PLANNER_MODEL = "openai/gpt-6-sol"


@dataclass(frozen=True)
class ModelNames:
    execution: str
    planner: str


def resolve_model_names(
    *, model: str | None = None, planner_model: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> ModelNames:
    """Keep a global override compatible while allowing a planning override.

    Explicit arguments take precedence over their corresponding environment
    variables. A planning-specific choice then takes precedence over the global
    choice; without either override the two roles use their respective defaults.
    """
    environment = os.environ if environ is None else environ
    global_model = model or environment.get("RPA_MODEL")
    return ModelNames(
        execution=global_model or DEFAULT_EXECUTION_MODEL,
        planner=(planner_model or environment.get("RPA_PLANNER_MODEL")
                 or global_model or DEFAULT_PLANNER_MODEL),
    )
