"""Separar un fallo de ejecución de los datos válidos de una tarea."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any


FAILURE_KEY = "__rpa_failure__"


class TaskExecutionError(RuntimeError):
    """El agente informó que no completó o no pudo verificar su encargo."""

    def __init__(self, message: str, output: Any):
        super().__init__(message)
        try:
            self.failed_output = json.loads(json.dumps(output, ensure_ascii=False, allow_nan=False))
        except (TypeError, ValueError, OverflowError, RecursionError):
            self.failed_output = {"unserializable_output_type": type(output).__name__}


def _message(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, Mapping):
        for key in ("message", "reason", "description"):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key].strip()
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return "El agente no completó la tarea y devolvió un diagnóstico no serializable."


def ensure_task_completed(value: Any, output_schema: Mapping[str, Any] | None = None) -> None:
    """Comprobar la señal de fallo antes de validar o publicar los datos.

    __rpa_failure__ es un campo reservado de primer nivel: funciona aunque el
    contrato de éxito exija array, string u otro tipo. Los flags de negocio
    (valid=false, saved=false, etc.) no significan por sí solos un fallo técnico.

    Compatibilidad: un error raíz añadido fuera de un contrato object explícito
    se trata como diagnóstico técnico. Un campo error declarado en el contrato
    sigue siendo un dato de negocio, igual que cualquier error anidado.
    """
    if not isinstance(value, dict):
        return
    if FAILURE_KEY in value:
        failure = value[FAILURE_KEY]
        if not isinstance(failure, dict) or not isinstance(failure.get("message"), str) or not failure["message"].strip():
            raise TaskExecutionError(
                "El agente señaló una tarea fallida sin un message no vacío en __rpa_failure__.", value,
            )
        raise TaskExecutionError(failure["message"].strip(), value)

    if not isinstance(output_schema, Mapping) or output_schema.get("type") != "object":
        return
    declared = {prop.get("name") for prop in output_schema.get("properties", [])
                if isinstance(prop, Mapping)}
    error = value.get("error")
    if declared and "error" not in declared and (
        isinstance(error, str) and bool(error.strip())
        or isinstance(error, dict) and bool(error)
    ):
        raise TaskExecutionError(_message(error), value)


def reported_external_effect(failed_output: Any) -> bool:
    """True when the agent's failure signal says an irreversible action may have happened."""
    if not isinstance(failed_output, Mapping):
        return False
    failure = failed_output.get(FAILURE_KEY)
    return isinstance(failure, Mapping) and failure.get("external_effect") is True


__all__ = ["FAILURE_KEY", "reported_external_effect", "TaskExecutionError", "ensure_task_completed"]
