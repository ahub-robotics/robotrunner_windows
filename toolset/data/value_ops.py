"""Operaciones de valores para programas deterministas (pasos transform y pasos grabados).

Sin expresiones libres: cada operación hace una cosa concreta y falla con un mensaje claro.

- value:   {"value": X} -> X (nombra un dato o una estructura con referencias ya resueltas)
- entries: {"from": objeto} -> [{"key": clave, ...valor}] (objetos con claves que cambian, p. ej. refs de un snapshot)
- extract: {"from": texto|lista, "pattern": regex, "group": 0, "number": bool, "decimal_separator": ",",
            "group_separator": ".", "default": X} -> el primer acierto (en una lista, el primer elemento que encaja)
- map:     {"from": lista, "fields": {campo: "/puntero" | {"path": "/p", ...extract} | {"const": v} |
            {"template": "{a} {b}"}}, "keep": false} -> {"records", "count"}
- calc:    {"operation": add|subtract|multiply|divide|ceil_div|floor_div|min|max|round|len|sum, "values": [...],
            "digits": 2} -> número
- range:   {"start": 1, "end": n, "step": 1} -> [start..end] (end incluido)
- check:   {"value": X, <condición>, "message": "..."} -> true, o falla con el mensaje
- if:      {"value": X, <condición>, "then": A, "else": B} -> A o B
- bucket:  {"from": lista, "column": "km", "bins": [{"label", "min", "max"}], "label_column": "rango",
            "aggregations": {"n": {"func": "count"}, "precio": {"column": "price", "func": "mean", "digits": 2}}}
           -> una fila por tramo, también los vacíos (count 0, media null). min incluido, max excluido
           (cambia con "min_inclusive"/"max_inclusive" en el tramo).
Condiciones: equals, not_equals, in, min, max, matches (regex), not_empty, length (de una lista o texto).
"""
from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any

OPS = ("value", "extract", "map", "calc", "range", "check", "if", "bucket", "entries")
MAX_RANGE = 10_000


class ValueOpError(ValueError):
    pass


def is_operation(name: Any) -> bool:
    return name in OPS


def _pointer(value: Any, path: str | None) -> Any:
    if not path:
        return value
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueOpError(f"path debe ser un puntero JSON '/...': {path!r}")
    for raw in path[1:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.lstrip("-").isdigit() and -len(value) <= int(part) < len(value):
            value = value[int(part)]
        else:
            raise ValueOpError(f"no existe {path!r}")
    return value


def _number(text: Any, decimal_separator: str = ".", group_separator: str | None = None) -> float | int:
    if isinstance(text, bool):
        raise ValueOpError(f"{text!r} no es un número")
    if isinstance(text, (int, float)):
        return text
    raw = str(text).strip()
    if group_separator:
        raw = raw.replace(group_separator, "")
    if decimal_separator and decimal_separator != ".":
        raw = raw.replace(decimal_separator, ".")
    raw = re.sub(r"[^\d.\-+eE]", "", raw)
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise ValueOpError(f"{text!r} no es un número") from None
    return int(number) if number == number.to_integral_value() else float(number)


def extract(source: Any, pattern: str, group: int | str = 0, number: bool = False, decimal_separator: str = ".",
            group_separator: str | None = None, field: str | None = None, **default: Any) -> Any:
    """field: en una lista de objetos, el campo donde buscar (p. ej. "name")."""
    if not isinstance(pattern, str):
        raise ValueOpError("extract necesita pattern (expresión regular)")
    regex = re.compile(pattern, re.I)
    candidates = source if isinstance(source, list) else [source]
    if field:
        candidates = [c.get(field) if isinstance(c, dict) else None for c in candidates]
    for candidate in candidates:
        if candidate is None:
            continue
        match = regex.search(candidate if isinstance(candidate, str) else str(candidate))
        if match:
            found = match.group(group)
            return _number(found, decimal_separator, group_separator) if number else found
    if "default" in default:
        return default["default"]
    shown = str(source)[:160]
    raise ValueOpError(f"extract: {pattern!r} no aparece en {shown!r}")


def _condition(value: Any, spec: dict) -> bool:
    checks = []
    if "equals" in spec:
        checks.append(_same(value, spec["equals"]))
    if "not_equals" in spec:
        checks.append(not _same(value, spec["not_equals"]))
    if "in" in spec:
        checks.append(any(_same(value, item) for item in spec["in"] or []))
    if "min" in spec:
        checks.append(value is not None and _number(value) >= _number(spec["min"]))
    if "max" in spec:
        checks.append(value is not None and _number(value) <= _number(spec["max"]))
    if "matches" in spec:
        checks.append(value is not None and re.search(spec["matches"], str(value), re.I) is not None)
    if spec.get("not_empty"):
        checks.append(value not in (None, "", [], {}))
    if "length" in spec:
        checks.append(hasattr(value, "__len__") and len(value) == _number(spec["length"]))
    if not checks:
        raise ValueOpError("la condición necesita equals, not_equals, in, min, max, matches, not_empty o length")
    return all(checks)


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return math.isclose(float(a), float(b), rel_tol=0, abs_tol=1e-9)
    return a == b


def _records(source: Any) -> list[dict]:
    if isinstance(source, dict) and isinstance(source.get("records"), list):
        source = source["records"]
    if not isinstance(source, list):
        raise ValueOpError(f"se esperaba una lista de registros, llega {type(source).__name__}")
    return source


def _field(record: Any, spec: Any) -> Any:
    if isinstance(spec, str):
        return _pointer(record, spec)
    if not isinstance(spec, dict):
        raise ValueOpError(f"campo no válido: {spec!r}")
    if "const" in spec:
        return spec["const"]
    if "template" in spec:
        return re.sub(r"{([^{}]+)}", lambda m: "" if (v := _pointer(record, "/" + m.group(1).lstrip("/"))) is None
                      else str(v), spec["template"])
    try:
        value = _pointer(record, spec.get("path"))
    except ValueOpError:
        if "default" in spec:
            return spec["default"]
        raise
    options = {k: v for k, v in spec.items() if k in ("pattern", "group", "number", "decimal_separator",
                                                     "group_separator", "default", "field")}
    if "pattern" in options:
        return extract(value, **options)
    if spec.get("number"):
        if value in (None, "") and "default" in spec:
            return spec["default"]
        return _number(value, spec.get("decimal_separator", "."), spec.get("group_separator"))
    return value


def run(operation: dict) -> Any:
    """``operation`` llega con las referencias ya resueltas."""
    op = operation["op"]
    try:
        return _run(op, operation)
    except ValueOpError:
        raise
    except (KeyError, TypeError, ValueError, ZeroDivisionError, re.error) as exc:
        raise ValueOpError(f"{op}: {type(exc).__name__}: {exc}") from None


def _run(op: str, o: dict) -> Any:
    if op == "value":
        return o.get("value")
    if op == "extract":
        options = {k: v for k, v in o.items() if k in ("pattern", "group", "number", "decimal_separator",
                                                       "group_separator", "default", "field")}
        return extract(o.get("from"), **options)
    if op == "entries":
        source = o.get("from")
        if not isinstance(source, dict):
            raise ValueOpError("entries necesita un objeto")
        return [{"key": k, **v} if isinstance(v, dict) else {"key": k, "value": v} for k, v in source.items()]
    if op == "map":
        fields = o.get("fields")
        if not isinstance(fields, dict) or not fields:
            raise ValueOpError("map necesita fields {campo: '/puntero' o {...}}")
        out = []
        for index, record in enumerate(_records(o.get("from"))):
            row = dict(record) if o.get("keep") and isinstance(record, dict) else {}
            for name, spec in fields.items():
                try:
                    row[name] = _field(record, spec)
                except ValueOpError as exc:
                    raise ValueOpError(f"map: registro {index}, campo {name!r}: {exc}") from None
            out.append(row)
        return {"records": out, "count": len(out), "columns": list(fields) if not o.get("keep") else
                list(dict.fromkeys(k for r in out for k in r))}
    if op == "calc":
        operation, values = o.get("operation"), o.get("values")
        if not isinstance(values, list) or not values:
            raise ValueOpError("calc necesita values (lista)")
        if operation == "len":
            return len(values[0]) if hasattr(values[0], "__len__") else 0
        if operation == "coalesce":
            return next((v for v in values if v not in (None, "")), None)
        numbers = [_number(v) for v in values]
        if operation == "sum":
            return sum(numbers)
        if operation in ("min", "max"):
            return (min if operation == "min" else max)(numbers)
        if operation == "round":
            return round(numbers[0], int(o.get("digits", 0)))
        result = numbers[0]
        for other in numbers[1:]:
            if operation == "add":
                result += other
            elif operation == "subtract":
                result -= other
            elif operation == "multiply":
                result *= other
            elif operation == "divide":
                result /= other
            elif operation == "ceil_div":
                result = math.ceil(result / other)
            elif operation == "floor_div":
                result = math.floor(result / other)
            else:
                raise ValueOpError(f"calc.operation {operation!r} desconocida")
        return result
    if op == "range":
        start, end, step = int(_number(o.get("start", 1))), int(_number(o["end"])), int(_number(o.get("step", 1)))
        if step == 0 or abs(end - start) // abs(step) > MAX_RANGE:
            raise ValueOpError("range demasiado grande o step 0")
        return list(range(start, end + (1 if step > 0 else -1), step))
    if op == "check":
        if not _condition(o.get("value"), o):
            raise ValueOpError(o.get("message") or f"comprobación no superada con {str(o.get('value'))[:200]!r}")
        return True
    if op == "if":
        return o.get("then") if _condition(o.get("value"), o) else o.get("else")
    if op == "bucket":
        column, bins = o.get("column"), o.get("bins")
        if not isinstance(column, str) or not isinstance(bins, list) or not bins:
            raise ValueOpError("bucket necesita column y bins [{label, min, max}]")
        label_column = o.get("label_column", "label")
        aggregations = o.get("aggregations") or {"count": {"func": "count"}}
        records = _records(o.get("from"))
        rows = []
        for spec in bins:
            low, high = spec.get("min"), spec.get("max")

            def inside(record, low=low, high=high, spec=spec):
                try:
                    value = _number(_pointer(record, "/" + column))
                except ValueOpError:
                    return False
                if low is not None and (value < low if spec.get("min_inclusive", True) else value <= low):
                    return False
                if high is not None and (value > high if spec.get("max_inclusive", False) else value >= high):
                    return False
                return True
            members = [r for r in records if inside(r)]
            row = {label_column: spec.get("label")}
            for name, agg in aggregations.items():
                func = agg.get("func", "count")
                if func == "count":
                    row[name] = len(members)
                    continue
                values = [_number(_pointer(r, "/" + agg["column"])) for r in members
                          if _pointer(r, "/" + agg["column"]) not in (None, "")]
                if not values:
                    row[name] = None
                elif func in ("mean", "avg"):
                    row[name] = round(sum(values) / len(values), int(agg.get("digits", 2)))
                elif func in ("sum", "min", "max"):
                    row[name] = {"sum": sum, "min": min, "max": max}[func](values)
                else:
                    raise ValueOpError(f"bucket: func {func!r}; usa count, mean, sum, min o max")
            rows.append(row)
        return {"records": rows, "count": len(rows), "columns": [label_column, *aggregations]}
    raise ValueOpError(f"operación {op!r} desconocida")
