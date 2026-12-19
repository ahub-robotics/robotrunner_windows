"""Resuelve datos y condiciones del plan, sin ejecutar código del planificador.

Las tareas llegan como diccionarios de ``plan.model_dump(mode="json")``.
Los datos resueltos se copian para que un agente no pueda modificar por
referencia los resultados de otra tarea o el elemento de otra iteración.
"""

from __future__ import annotations

from copy import deepcopy
import json
import math
import operator
import re
from typing import Any

from models.output_schema import validate_schema_value


class DataResolutionError(ValueError):
    """Una referencia o condición no se puede resolver con los datos actuales."""


class OutputValidationError(ValueError):
    """El resultado no cumple el contrato declarado o contiene datos ajenos a JSON."""


_JSON_SCALARS = (str, int, float, bool, type(None))
_ARRAY_INDEX = re.compile(r"(?:0|[1-9][0-9]*)\Z")
_BAD_ESCAPE = re.compile(r"~(?![01])")
_ORDER_OPERATORS = {
    "lt": operator.lt,
    "lte": operator.le,
    "gt": operator.gt,
    "gte": operator.ge,
}
_OUTPUT_TYPES = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "number": (int, float),
    "integer": (int,),
    "boolean": (bool,),
    "null": (type(None),),
}


def _escape_token(value: str) -> str:
    """Representa una clave de objeto dentro de un JSON Pointer."""
    return value.replace("~", "~0").replace("/", "~1")


def _check_json(
    value: Any,
    error_type: type[ValueError],
    path: str = "",
    active: set[int] | None = None,
) -> None:
    """Rechaza conversiones implícitas, ciclos y números no finitos."""
    value_type = type(value)
    where = path or "<raíz>"

    if value_type in _JSON_SCALARS:
        if value_type is float and not math.isfinite(value):
            raise error_type(f"{where}: JSON no admite NaN ni infinitos.")
        return

    if value_type not in (dict, list):
        raise error_type(
            f"{where}: {value_type.__name__} no es un tipo JSON; "
            "se requieren dict, list, str, int, float, bool o None."
        )

    active = active if active is not None else set()
    identity = id(value)
    if identity in active:
        raise error_type(f"{where}: una referencia circular no es JSON.")
    active.add(identity)
    try:
        if value_type is dict:
            for key, child in value.items():
                if type(key) is not str:
                    raise error_type(
                        f"{where}: las claves JSON deben ser texto; "
                        f"se recibió {type(key).__name__}."
                    )
                _check_json(child, error_type, f"{path}/{_escape_token(key)}", active)
        else:
            for index, child in enumerate(value):
                _check_json(child, error_type, f"{path}/{index}", active)
    finally:
        active.remove(identity)


def _clone_json(value: Any, error_type: type[ValueError]) -> Any:
    """Valida el árbol y su serialización antes de devolver una copia aislada."""
    try:
        _check_json(value, error_type)
        # Además detecta límites reales del serializador de Python, por ejemplo
        # un entero de miles de dígitos o una profundidad no representable.
        json.dumps(value, allow_nan=False)
        return deepcopy(value)
    except error_type:
        raise
    except (TypeError, ValueError, OverflowError, RecursionError) as error:
        raise error_type(
            f"El dato no puede serializarse como JSON: {type(error).__name__}."
        ) from error


def resolve_pointer(value: Any, pointer: str) -> Any:
    """Devuelve una copia del valor seleccionado por un JSON Pointer RFC 6901.

    ``""`` selecciona la raíz; ``/a~1b`` selecciona la clave ``a/b``.
    Una lista solo acepta índices decimales sin signos ni ceros iniciales.
    No se interpretan fragmentos URI, expresiones Python ni el índice ``-``.
    """
    if type(pointer) is not str:
        raise DataResolutionError("El JSON Pointer debe ser una cadena.")
    if pointer and not pointer.startswith("/"):
        raise DataResolutionError(
            f"JSON Pointer {pointer!r}: debe estar vacío o empezar por '/'."
        )
    if _BAD_ESCAPE.search(pointer):
        raise DataResolutionError(
            f"JSON Pointer {pointer!r}: escape inválido; solo se admiten ~0 y ~1."
        )

    selected = value
    for raw_token in pointer.split("/")[1:] if pointer else ():
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if type(selected) is dict:
            if token not in selected:
                raise DataResolutionError(
                    f"JSON Pointer {pointer!r}: no existe la clave {token!r}."
                )
            selected = selected[token]
        elif type(selected) is list:
            if _ARRAY_INDEX.fullmatch(token) is None:
                raise DataResolutionError(
                    f"JSON Pointer {pointer!r}: índice {token!r} inválido; "
                    "usa 0 o un entero positivo sin ceros iniciales."
                )
            # Comprobar la longitud antes de int() también permite informar
            # correctamente sobre índices con miles de dígitos.
            maximum = str(len(selected) - 1)
            if (
                not selected
                or len(token) > len(maximum)
                or (len(token) == len(maximum) and token > maximum)
            ):
                raise DataResolutionError(
                    f"JSON Pointer {pointer!r}: índice {token!r} fuera de rango "
                    f"para una lista de {len(selected)} elementos."
                )
            selected = selected[int(token)]
        else:
            raise DataResolutionError(
                f"JSON Pointer {pointer!r}: no se puede acceder a {token!r} "
                f"dentro de {type(selected).__name__}."
            )
    return _clone_json(selected, DataResolutionError)


def resolve_ref(
    ref: dict[str, Any], outputs: dict[str, Any], items: dict[str, Any]
) -> Any:
    """Resuelve una DataRef en el ámbito actual, conservando su origen en errores."""
    if type(ref) is not dict:
        raise DataResolutionError("La referencia debe ser un objeto DataRef.")
    source, key, pointer = ref.get("source"), ref.get("key"), ref.get("path", "")
    label = f"Referencia {source}:{key} con ruta {pointer!r}"
    if source not in ("task", "item"):
        raise DataResolutionError(f"{label}: source debe ser 'task' o 'item'.")
    if type(key) is not str or not key:
        raise DataResolutionError(f"{label}: key debe ser un texto no vacío.")
    values = outputs if source == "task" else items
    if key not in values:
        detail = "salida de tarea disponible" if source == "task" else "alias de bucle activo"
        raise DataResolutionError(f"{label}: no hay {detail} con ese nombre.")
    try:
        return resolve_pointer(values[key], pointer)
    except DataResolutionError as error:
        raise DataResolutionError(f"{label}: {error}") from error


def resolve_inputs(
    task: dict[str, Any], outputs: dict[str, Any], items: dict[str, Any]
) -> dict[str, Any]:
    """Materializa los InputBinding sin permitir que dos nombres se sobrescriban."""
    bindings = task.get("inputs", [])
    if type(bindings) is not list:
        raise DataResolutionError("inputs debe ser una lista de InputBinding.")
    resolved: dict[str, Any] = {}
    for position, binding in enumerate(bindings):
        if type(binding) is not dict:
            raise DataResolutionError(f"inputs[{position}] debe ser un objeto.")
        name = binding.get("name")
        if type(name) is not str or not name:
            raise DataResolutionError(f"inputs[{position}].name debe ser texto no vacío.")
        if name in resolved:
            raise DataResolutionError(f"Nombre de input duplicado: {name!r}.")
        try:
            resolved[name] = resolve_ref(binding.get("source"), outputs, items)
        except DataResolutionError as error:
            raise DataResolutionError(f"Input {name!r}: {error}") from error
    return resolved


def _json_equal(left: Any, right: Any) -> bool:
    """Compara dos árboles JSON ya validados sin confundir bool con int."""
    left_type, right_type = type(left), type(right)
    if left_type in (int, float) and right_type in (int, float):
        return left == right
    if left_type is not right_type:
        return False
    if left_type is list:
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    if left_type is dict:
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left
        )
    return left == right


def scalar_equal(left: Any, right: Any) -> bool:
    """Igualdad JSON estricta: 1 == 1.0, pero True != 1 y '1' != 1.

    También admite arrays y objetos referenciados por DataRef; la misma regla
    se aplica recursivamente y el orden de claves de un objeto no importa.
    """
    try:
        _check_json(left, DataResolutionError)
        _check_json(right, DataResolutionError)
        return _json_equal(left, right)
    except RecursionError as error:
        raise DataResolutionError("La comparación JSON excede la profundidad admitida.") from error


def _evaluate_predicate(
    predicate: dict[str, Any], outputs: dict[str, Any], items: dict[str, Any]
) -> bool:
    """Evalúa una comparación con operandos resueltos en el ámbito actual."""
    operation = predicate.get("operator")
    if operation not in {"eq", "ne", "is_empty", "is_not_empty", *_ORDER_OPERATORS}:
        raise DataResolutionError(f"Operador de condición desconocido: {operation!r}.")
    left = resolve_ref(predicate.get("left"), outputs, items)
    raw_right = predicate.get("right")
    if operation in ("is_empty", "is_not_empty"):
        if raw_right is not None:
            raise DataResolutionError(f"{operation} exige right=null.")
        if left is None:
            empty = True
        elif type(left) in (str, list, dict):
            empty = len(left) == 0
        else:
            raise DataResolutionError(
                f"{operation} exige null, string, array u object; "
                f"se recibió {type(left).__name__}."
            )
        return empty if operation == "is_empty" else not empty

    right = (
        resolve_ref(raw_right, outputs, items)
        if type(raw_right) is dict
        else raw_right
    )
    if operation in ("eq", "ne"):
        equal = scalar_equal(left, right)
        return equal if operation == "eq" else not equal
    if type(left) not in (int, float) or type(right) not in (int, float):
        raise DataResolutionError(
            f"{operation} exige dos números; se recibieron "
            f"{type(left).__name__} y {type(right).__name__}. "
            "Un booleano no cuenta como número."
        )
    if any(type(value) is float and not math.isfinite(value) for value in (left, right)):
        raise DataResolutionError(f"{operation} no admite NaN ni infinitos.")
    return _ORDER_OPERATORS[operation](left, right)


def evaluate_condition(
    condition: dict[str, Any], outputs: dict[str, Any], items: dict[str, Any]
) -> bool:
    """Evalúa all/any en orden y con cortocircuito, como and/or en Python."""
    if type(condition) is not dict:
        raise DataResolutionError("La condición debe ser un objeto.")
    mode = condition.get("mode", "all")
    predicates = condition.get("predicates")
    if mode not in ("all", "any"):
        raise DataResolutionError(f"Modo de condición desconocido: {mode!r}.")
    if type(predicates) is not list or not predicates:
        raise DataResolutionError("La condición debe contener al menos un predicado.")

    def evaluate():
        for position, predicate in enumerate(predicates):
            if type(predicate) is not dict:
                raise DataResolutionError(f"predicates[{position}] debe ser un objeto.")
            try:
                yield _evaluate_predicate(predicate, outputs, items)
            except DataResolutionError as error:
                raise DataResolutionError(f"predicates[{position}]: {error}") from error

    return all(evaluate()) if mode == "all" else any(evaluate())


def select_branch(
    task: dict[str, Any], outputs: dict[str, Any], items: dict[str, Any]
) -> tuple[dict[str, Any] | None, Any, bool]:
    """Elige la rama y devuelve (rama, valor_del_caso, es_default).

    Un caso con valor null devuelve ``(rama, None, False)``. La rama por
    defecto devuelve ``(rama, None, True)``: ambas situaciones son distintas.
    El contenido de la rama se copia; ninguna tarea hija se ejecuta aquí.
    """
    mode = task.get("mode")
    if mode == "if":
        selected = evaluate_condition(task.get("condition"), outputs, items)
    elif mode == "switch":
        selected = resolve_ref(task.get("selector"), outputs, items)
        if type(selected) not in _JSON_SCALARS:
            raise DataResolutionError("El selector de switch debe producir un escalar JSON.")
    else:
        raise DataResolutionError(f"Modo de condicional desconocido: {mode!r}.")

    cases = task.get("cases")
    if type(cases) is not list or not cases:
        raise DataResolutionError("El condicional debe contener al menos un caso.")
    for position, case in enumerate(cases):
        if type(case) is not dict or "value" not in case:
            raise DataResolutionError(f"cases[{position}] debe declarar value.")
        value = case["value"]
        if type(value) not in _JSON_SCALARS:
            raise DataResolutionError(f"cases[{position}].value debe ser un escalar JSON.")
        if mode == "if" and type(value) is not bool:
            raise DataResolutionError("Los casos de if deben ser booleanos true/false.")
        if scalar_equal(selected, value):
            return deepcopy(case), value, False

    if mode == "if":
        raise DataResolutionError(f"El if no contiene una rama para {selected!r}.")
    default = task.get("default_case")
    if type(default) is not dict:
        raise DataResolutionError("El switch no tiene default_case para el valor recibido.")
    return deepcopy(default), None, True


def validate_output(value: Any, output_type: str, output_schema: Any = None) -> Any:
    """Valida el tipo exacto declarado y devuelve una copia JSON del resultado.

    ``number`` admite int/float finitos; ``integer`` exige int. En ninguno de
    ambos casos se acepta bool. No convierte tuples, Decimal, Enum ni modelos
    Pydantic: la adaptación debe hacerse antes de llamar a esta función.
    """
    expected = _OUTPUT_TYPES.get(output_type)
    if expected is None:
        raise OutputValidationError(f"Tipo de salida desconocido: {output_type!r}.")
    if type(value) not in expected:
        raise OutputValidationError(
            f"La tarea declara output_type={output_type!r}, "
            f"pero devolvió {type(value).__name__}."
        )
    value = _clone_json(value, OutputValidationError)
    if output_schema is not None:
        try:
            validate_schema_value(value, output_schema)
        except ValueError as exc:
            raise OutputValidationError(f"Contrato de salida incumplido: {exc}") from exc
    return value


__all__ = [
    "DataResolutionError",
    "OutputValidationError",
    "resolve_pointer",
    "resolve_ref",
    "resolve_inputs",
    "evaluate_condition",
    "select_branch",
    "validate_output",
    "scalar_equal",
]
