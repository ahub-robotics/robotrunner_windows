"""Deterministic transform step: no language model, only code and system tools.

Mechanical work of a process (normalize a date or an amount, compare with a
reference date, gather the results of a loop into rows, write or validate a
CSV, hash a file) does not need a model. Each model decision is a chance to
fail, and a batch of N items multiplies them. A plan task with agent
"transform" runs its operations directly, always the same way.

The task's ``instructions`` must be a JSON object::

    {"operations": [
        {"name": "due", "tool": "system_normalize_date",
         "arguments": {"value": {"$input": "due_date_raw"},
                       "input_formats": ["%d-%m-%Y"], "output_format": "%d-%m-%Y"}},
        {"name": "rows", "op": "collect",
         "from": {"$input": "invoices", "path": "/items"},
         "where": [{"path": "/status", "equals": "completed"}],
         "fields": {"ID": "/item/id", "TotalDue": "/outputs/norm/total/value"}},
        {"name": "csv", "tool": "system_write_csv",
         "arguments": {"path": {"$input": "csv_path"}, "rows": {"$op": "rows", "path": "/rows"},
                       "columns": {"$op": "rows", "path": "/columns"}}}
    ]}

References: ``{"$input": name, "path": "/json/pointer"}`` reads a task input and
``{"$op": name, "path": ...}`` the result of an earlier operation. The task's
output is ``{operation name: result}``. Any failure returns the reserved failure
signal with the operation and the tool's own error; nothing is guessed.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
import threading
from typing import Any

from langchain_core.runnables import RunnableConfig

from agents.utils.base import registry
from orchestration.executor.agents import FAILURE_KEY, AgentCall, FunctionAgent
from toolset.data import operations as table_ops
from toolset.data import value_ops

# Pure data and file tools only: no processes, network, applications or settings.
ALLOWED_GROUPS = ("Data validation", "Structured data", "Integrity", "Paths", "Discovery", "Content")
ALLOWED_EXTRA_TOOLS = ("system_get_clock",)
MAX_OPERATIONS = 40


class TransformError(Exception):
    def __init__(self, message: str, *, kind: str | None = None, effects: list | None = None):
        super().__init__(message)
        self.kind = kind          # op o herramienta de la operación que falló
        self.effects = effects or []  # escrituras ya confirmadas (sql_execute) antes del fallo


def _pointer(value: Any, path: str | None) -> Any:
    if not path:
        return value
    if not isinstance(path, str) or not path.startswith("/"):
        raise TransformError(f"path must be a JSON pointer starting with '/': {path!r}")
    parts = path[1:].split("/")
    for position, raw in enumerate(parts):
        part = raw.replace("~1", "/").replace("~0", "~")
        if (part == "records" and position == len(parts) - 1 and isinstance(value, list)
                and all(isinstance(item, dict) for item in value)):
            return value  # ya es la lista de registros (el input se ató con path "/records")
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            raise TransformError(f"path {path!r} does not exist")
    return value


_PLACEHOLDER = re.compile(r"{([^{}]+)}")


def _template(text: Any, inputs: dict[str, Any], results: dict[str, Any]) -> str:
    """{"$template": "Página {pagina}"}: texto con entradas ({nombre} o {nombre/puntero}) o
    resultados ({$op:nombre/puntero})."""
    if not isinstance(text, str):
        raise TransformError("$template must be a string")

    def value(match: re.Match) -> str:
        name, _, path = match.group(1).partition("/")
        if name.startswith("$op:"):
            source, name = results, name[4:]
        else:
            source = inputs
        if name not in source:
            raise TransformError(f"$template: unknown {'operation' if source is results else 'input'} {name!r}")
        found = _pointer(source[name], "/" + path if path else None)
        return found if isinstance(found, str) else json.dumps(found, ensure_ascii=False)
    return _PLACEHOLDER.sub(value, text)


def _resolve(value: Any, inputs: dict[str, Any], results: dict[str, Any]) -> Any:
    if isinstance(value, dict) and set(value) == {"$template"}:
        return _template(value["$template"], inputs, results)
    if isinstance(value, dict):
        if "$input" in value or "$op" in value:
            extra = set(value) - {"$input", "$op", "path"}
            if extra or ("$input" in value) == ("$op" in value):
                raise TransformError(f"invalid reference {value!r}")
            if "$input" in value:
                if value["$input"] not in inputs:
                    raise TransformError(f"unknown input {value['$input']!r}; available: {sorted(inputs)}")
                return _pointer(inputs[value["$input"]], value.get("path"))
            if value["$op"] not in results:
                raise TransformError(f"unknown or later operation {value['$op']!r}")
            return _pointer(results[value["$op"]], value.get("path"))
        return {key: _resolve(item, inputs, results) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve(item, inputs, results) for item in value]
    return value


def _matches(element: Any, condition: dict[str, Any]) -> bool:
    try:
        actual = _pointer(element, condition.get("path"))
    except TransformError:
        actual = None
    if "equals" in condition:
        return actual == condition["equals"]
    if "not_equals" in condition:
        return actual != condition["not_equals"]
    if "in" in condition:
        return actual in condition["in"]
    raise TransformError(f"condition needs equals, not_equals or in: {condition!r}")


def collect(source: Any, where: list[dict] | None, fields: dict[str, str] | None,
            require_all: bool = False, explode: str | None = None) -> dict[str, Any]:
    """Filter a list and pick named fields by JSON pointer; rows keep the field order.

    explode: pointer to a list inside each kept element (e.g. the records one loop iteration
    read); each entry of that list becomes one row and fields are read from the entry."""
    if not isinstance(source, list):
        raise TransformError(f"collect.from must be a list, got {type(source).__name__}")
    where = where or []
    kept = [element for element in source if all(_matches(element, condition) for condition in where)]
    excluded = len(source) - len(kept)
    if require_all and excluded:
        raise TransformError(f"{excluded} of {len(source)} elements do not meet {where!r}")
    if explode:
        entries = []
        for index, element in enumerate(kept):
            try:
                nested = _pointer(element, explode)
            except TransformError as exc:
                raise TransformError(f"element {index}: explode {explode!r}: {exc}") from exc
            if isinstance(nested, str):
                try:
                    nested = json.loads(nested)
                except ValueError:
                    pass
            if not isinstance(nested, list):
                raise TransformError(f"element {index}: explode {explode!r} is not a list")
            entries.extend(nested)
        kept = entries
    if not fields:
        return {"records": kept, "count": len(kept), "excluded": excluded}
    columns = list(fields)
    records = []
    for index, element in enumerate(kept):
        record = {}
        for column, path in fields.items():
            try:
                record[column] = _pointer(element, path)
            except TransformError as exc:
                raise TransformError(f"element {index}: field {column!r}: {exc}") from exc
        records.append(record)
    return {"records": records, "rows": [[record[c] for c in columns] for record in records],
            "columns": columns, "count": len(records), "excluded": excluded}


_SHARED_LOCK = threading.RLock()


def _system_executor(config):
    """The system agent's shared executor (same base_dir and limits), built without a model."""
    import agents.SystemAgent as system_agent
    from toolset.system import SystemExecutor

    settings = (config or {}).get("configurable", {}).get("system", {}) or {}
    if not settings and not system_agent.executor._closed:
        return system_agent.executor, False
    return SystemExecutor(**{"base_dir": Path(system_agent.__file__).resolve().parents[1], **settings}), True


def _system_tools(executor):
    from toolset.system.catalog import CATALOG

    allowed = {spec.name for group in ALLOWED_GROUPS for spec in CATALOG.get(group, [])}
    allowed.update(ALLOWED_EXTRA_TOOLS)
    return {tool.name: tool for tool in executor.tools if tool.name in allowed}


def _tool_reply(raw: Any) -> Any:
    """Las herramientas responden {"ok": ...} o {"success": ...}; ambas formas valen."""
    reply = json.loads(raw) if isinstance(raw, str) else raw
    # Herramientas de proceso (p. ej. el navegador): {"ok", "exit_code", "stdout": "<json>"}.
    if isinstance(reply, dict) and isinstance(reply.get("stdout"), str) and "data" not in reply:
        try:
            inner = json.loads(reply["stdout"])
        except ValueError:
            inner = None
        if isinstance(inner, dict) and ("data" in inner or "success" in inner):
            ok = reply.get("ok") is not False and inner.get("success", True) is not False and not inner.get("error")
            reply = {**inner, "ok": ok}
    if isinstance(reply, dict) and "ok" not in reply and isinstance(reply.get("success"), bool):
        reply = {**reply, "ok": reply["success"] and not reply.get("error")}
    return reply


def run_operations(spec: Any, inputs: dict[str, Any], config: RunnableConfig | None = None,
                   tools: dict[str, Any] | None = None, owner: str | None = None,
                   tool_config: RunnableConfig | None = None) -> dict[str, Any]:
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except ValueError as exc:
            raise TransformError("instructions must be a JSON object with 'operations' "
                                 "(the transform agent runs no model)") from exc
    operations = spec.get("operations") if isinstance(spec, dict) else None
    if not isinstance(operations, list) or not operations or len(operations) > MAX_OPERATIONS:
        raise TransformError(f"'operations' must be a list of 1 to {MAX_OPERATIONS} operations")
    selected = spec.get("output")
    if selected is not None and not isinstance(selected, dict) and (
            not isinstance(selected, list) or not all(isinstance(n, str) for n in selected)):
        raise TransformError("'output' es una lista de nombres de operación a devolver, o un objeto "
                             "{campo: referencia} con la forma exacta de la salida")
    executor = owned = None
    results: dict[str, Any] = {}
    effects: list[dict] = []
    try:
        for operation in operations:
            if not isinstance(operation, dict) or not isinstance(operation.get("name"), str):
                raise TransformError(f"each operation needs a name: {operation!r}")
            name = operation["name"]
            if name in results:
                raise TransformError(f"duplicate operation name {name!r}")
            if "when" in operation:
                # when: {"value": ref, equals/not_equals/in/min/max/matches/not_empty/length}; si no se
                # cumple, la operación no se hace y su resultado es null.
                from toolset.data import value_ops as _vops
                condition = _resolve(operation["when"], inputs, results)
                if not isinstance(condition, dict) or "value" not in condition:
                    raise TransformError(f"operation {name!r}: when needs an object with value and a condition")
                try:
                    holds = _vops._condition(condition["value"], {k: v for k, v in condition.items() if k != "value"})
                except _vops.ValueOpError as exc:
                    raise TransformError(f"operation {name!r}: when: {exc}") from exc
                if not holds:
                    results[name] = None
                    continue
                operation = {k: v for k, v in operation.items() if k != "when"}
            try:
                if operation.get("op") == "collect":
                    results[name] = collect(_resolve(operation.get("from"), inputs, results),
                                            operation.get("where"), operation.get("fields"),
                                            bool(operation.get("require_all", False)),
                                            operation.get("explode"))
                elif value_ops.is_operation(operation.get("op")):
                    arguments = _resolve({k: v for k, v in operation.items() if k not in ("name", "op")},
                                         inputs, results)
                    try:
                        results[name] = value_ops.run({"op": operation["op"], **arguments})
                    except value_ops.ValueOpError as exc:
                        raise TransformError(f"{operation['op']}: {exc}") from None
                elif table_ops.is_operation(operation.get("op")):
                    arguments = _resolve({k: v for k, v in operation.items() if k not in ("name", "op")},
                                         inputs, results)
                    try:
                        results[name] = table_ops.run({"op": operation["op"], "name": name, **arguments}, config,
                                                      owner)
                    except table_ops.OperationError as exc:
                        free = _free_target(operation["op"], arguments, config, str(exc).startswith("el destino ya existe"))
                        if free is None:
                            raise TransformError(f"{operation['op']}: {exc}") from None
                        key, requested, target = free
                        try:
                            reply = table_ops.run({"op": operation["op"], "name": name, **arguments, key: str(target)},
                                                  config, owner)
                        except table_ops.OperationError as again:
                            raise TransformError(f"{operation['op']}: {again}") from None
                        results[name] = _saved_elsewhere(reply, requested, target)
                    if operation["op"] == "sql_execute":
                        effects.append({"operation": name, "rowcount": results[name].get("rowcount")})
                elif "tool" in operation:
                    if tools is None:
                        executor, owned = _system_executor(config)
                        tools = _system_tools(executor)
                    tool = tools.get(operation["tool"])
                    if tool is None:
                        raise TransformError(f"tool {operation['tool']!r} is not available to transform; "
                                             f"use one of: {sorted(tools)[:60]}")
                    arguments = _resolve(operation.get("arguments") or {}, inputs, results)
                    with _SHARED_LOCK:
                        raw = tool.invoke(arguments, config=tool_config) if tool_config else tool.invoke(arguments)
                    reply = _tool_reply(raw)
                    saved_elsewhere = None
                    error = reply.get("error") if isinstance(reply, dict) and reply.get("ok") is not True else None
                    exists = isinstance(error, dict) and error.get("type") == "FileExistsError"
                    free = _free_target(operation["tool"], arguments, config, exists) if exists else None
                    if free is not None:
                        key, requested, target = free
                        with _SHARED_LOCK:
                            raw = tool.invoke({**arguments, key: str(target)})
                        reply = _tool_reply(raw)
                        saved_elsewhere = (requested, target)
                    if (not isinstance(reply, dict) or reply.get("ok") is not True) and operation.get("optional"):
                        results[name] = None  # optional: si la acción no se puede hacer, se sigue sin ella
                        continue
                    if not isinstance(reply, dict) or reply.get("ok") is not True:
                        error = reply.get("error") if isinstance(reply, dict) else reply
                        raise TransformError(f"{operation['tool']} failed: "
                                             f"{json.dumps(error, ensure_ascii=False)[:800]}")
                    results[name] = reply.get("data")
                    if saved_elsewhere:
                        results[name] = _saved_elsewhere(results[name], *saved_elsewhere)
                else:
                    raise TransformError("an operation needs 'tool' or an 'op' (collect, "
                                         + ", ".join(table_ops.OPS) + ")")
            except TransformError as exc:
                raise TransformError(f"operation {name!r}: {exc}",
                                     kind=operation.get("op") or operation.get("tool"), effects=effects) from exc
        if isinstance(selected, dict):
            return _resolve(selected, inputs, results)
        if selected is not None:
            missing = [n for n in selected if n not in results]
            if missing:
                raise TransformError(f"'output' cita operaciones inexistentes {missing}")
            return {n: results[n] for n in selected}
        return results
    finally:
        if owned and executor is not None:
            executor.close()


# Escrituras deterministas que encuentran el destino ocupado (p. ej. el resultado de la ejecución
# anterior) y no pidieron sobrescribir: se guardan en el primer nombre libre (nombre_2.ext, ...),
# sin tocar el archivo existente y diciendo dónde quedó. Así repetir un robot no falla ni necesita IA.
_OUTPUT_KEYS = {"write_table": "path", "render_document": "output"}


def _free_target(kind: str | None, arguments: dict, config: RunnableConfig | None, exists: bool):
    if not exists or not isinstance(arguments, dict) or arguments.get("overwrite") is True:
        return None
    key = _OUTPUT_KEYS.get(kind or "", "path")
    if not (kind in _OUTPUT_KEYS or str(kind or "").startswith("system_write")):
        return None
    raw = arguments.get(key)
    if not isinstance(raw, str) or not raw.strip():
        return None
    requested = Path(raw).expanduser()
    if not requested.is_absolute():
        if kind not in _OUTPUT_KEYS:
            return None  # las herramientas resuelven rutas relativas por su cuenta: no adivinar
        requested = table_ops.base_dir(config) / requested
    if not requested.exists():
        return None
    number = 2
    while (candidate := requested.with_name(f"{requested.stem}_{number}{requested.suffix}")).exists():
        number += 1
    return key, requested, candidate


def _saved_elsewhere(result: Any, requested: Path, target: Path) -> Any:
    note = {"requested_path": str(requested), "saved_to_free_name": True,
            "notice": f"{requested.name} ya existía y no se pidió sobrescribirlo: guardado como {target.name}."}
    return {**result, **note} if isinstance(result, dict) else {"result": result, **note}


FALLBACK_INSTRUCTIONS = """PASO MECÁNICO CON RESPALDO
Este paso se ejecuta normalmente con un programa determinista (sin modelo), pero el programa
falló en esta ejecución. Consigue el MISMO resultado con tus herramientas system_*, corrigiendo
solo la causa del error y sin cambiar el objetivo:
- Si un destino ya existe, comprueba si es un resultado anterior de este mismo proceso (mismo
  nombre y formato) y, solo entonces, reemplázalo (overwrite=true). Si no lo es, informa el fallo.
- Si una ruta de dato no existe, busca en los inputs el campo equivalente por su significado.
- Usa los mismos formatos, columnas, orden y filtros que el programa.
Devuelve un objeto con una clave por cada operación del programa (su name) y, como valor, el
resultado equivalente al de la herramienta (mismas claves).

PROGRAMA:
{program}

ERROR DEL PROGRAMA:
{error}
"""


def _fallback(call: AgentCall, config: RunnableConfig, error: str) -> Any:
    """Deterministic first; on failure the system agent repairs the same step with the diagnosis."""
    from dataclasses import replace

    from agents.SystemAgent import system_task
    from orchestration.executor.agents import ToolAgent

    instructions = FALLBACK_INSTRUCTIONS.format(program=call.instructions[:12000], error=error[:4000])
    agent = ToolAgent(system_task, argument="task",
                      configurable={"models": ((config or {}).get("configurable") or {}).get("models", {})})
    return agent.invoke(replace(call, agent_id="system", instructions=instructions), config)


_TRUE, _FALSE = {"true", "verdadero", "sí", "si", "1"}, {"false", "falso", "no", "0"}


def coerce_to_schema(value: Any, schema: Any) -> Any:
    """Las tablas se leen como texto: convierte "3", "8.8" o "True" al tipo que declara el contrato.

    Solo toca textos que representan exactamente ese tipo; lo demás queda igual y lo juzga
    la validación del contrato. Un texto vacío en un campo nullable pasa a null.
    """
    if schema is None:
        return value
    if hasattr(schema, "model_dump"):
        schema = schema.model_dump(mode="json")
    kind = schema.get("type")
    if kind == "string" and not isinstance(value, str) and isinstance(value, (bool, int, float)):
        # Lo simétrico de abajo: pandas lee "51.33" o "3" como número; el contrato pide texto.
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, float):
            if value != value or value in (float("inf"), float("-inf")):
                return value
            return str(int(value)) if value.is_integer() else repr(value)
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        if text == "" and schema.get("nullable"):
            return None
        if kind in ("number", "integer"):
            try:
                number = float(text)
            except ValueError:
                return value
            if number != number or number in (float("inf"), float("-inf")):
                return value
            if kind == "integer":
                return int(number) if number.is_integer() else value
            return int(number) if number.is_integer() and "." not in text and "e" not in text.lower() else number
        if kind == "boolean":
            lowered = text.lower()
            return True if lowered in _TRUE else False if lowered in _FALSE else value
        return value
    if kind == "object" and isinstance(value, dict):
        props = {prop.get("name"): prop.get("schema") for prop in schema.get("properties") or []}
        return {key: coerce_to_schema(item, props.get(key)) for key, item in value.items()}
    if kind == "array" and isinstance(value, list) and schema.get("items"):
        return [coerce_to_schema(item, schema["items"]) for item in value]
    return value


REPAIR_INSTRUCTIONS = """Eres el reparador del agente transform. Ese agente ejecuta, sin modelo, un programa JSON
{{"operations": [...]}} y una de sus operaciones ha fallado por cómo está escrita (columnas,
claves, formatos o bloques del documento). Corrige SOLO lo necesario para que el programa
funcione: mismo objetivo, mismos name de operación, mismas entradas, mismos archivos de salida y
mismo "output". No añadas pasos que el programa no tenía ni cambies los datos.
Si el contrato de salida pide nombres de columna o de campo distintos de los que traen las
entradas, conserva los del contrato y adapta las entradas (p. ej. renombrándolas con select).

Referencia del agente transform:
{reference}

PROGRAMA QUE FALLÓ:
{program}

ERROR:
{error}

ENTRADAS DISPONIBLES (nombre: forma):
{inputs}

{contract}Responde únicamente con el objeto JSON corregido {{"operations": [...]}} (y "output" si lo tenía),
sin texto alrededor."""


def _shape(value: Any, depth: int = 0) -> Any:
    """Forma de un dato (claves y tipos), sin sus valores, para orientar la reparación."""
    if depth > 3:
        return type(value).__name__
    if isinstance(value, dict):
        return {str(k): _shape(v, depth + 1) for k, v in list(value.items())[:30]}
    if isinstance(value, list):
        return [_shape(value[0], depth + 1), f"... {len(value)} elementos"] if value else []
    return type(value).__name__


def _repair_model(config: RunnableConfig | None):
    """Modelo para reparar: el inyectado en configurable.transform.repair_model o el del agente system."""
    settings = ((config or {}).get("configurable") or {}).get("transform") or {}
    if settings.get("repair_model") is not None:
        return settings["repair_model"]
    from langchain_openrouter import ChatOpenRouter

    from agents.utils.model_config import resolve_agent_model_settings

    chosen = resolve_agent_model_settings(config, "system")
    return ChatOpenRouter(model=chosen["model"], temperature=0, timeout=round(chosen["timeout_seconds"] * 1000),
                          model_kwargs={"retries": None})


def _json_object(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?|```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("la respuesta no contiene un objeto JSON")
    value = json.loads(text[start:end + 1])
    if not isinstance(value, dict) or not isinstance(value.get("operations"), list):
        raise ValueError("el objeto no tiene la lista 'operations'")
    return value


REPAIR_ROUNDS = 2
CONTRACT_KIND = "output_contract"  # TransformError.kind de un resultado que no cumple el contrato del paso


def _contract_text(call: AgentCall) -> str:
    schema = getattr(call, "output_schema", None)
    if schema is None:
        return ""
    from models.output_schema import OutputSchema

    try:
        rendered = OutputSchema.model_validate(schema).to_json_schema()
    except Exception:  # noqa: BLE001 - sin esquema legible, la reparación sigue sin él
        return ""
    return ("CONTRATO DE SALIDA DEL PASO (JSON Schema; el resultado del programa debe cumplirlo con "
            "estos nombres exactos):\n" + json.dumps(rendered, ensure_ascii=False)[:6000] + "\n\n")


def _check_contract(call: AgentCall, value: Any) -> Any:
    """Valida contra el contrato del paso; ValueError con el motivo si no lo cumple."""
    from orchestration.executor.data import validate_output

    return validate_output(value, getattr(call, "output_type", "object") or "object",
                           getattr(call, "output_schema", None))


def _repair_and_rerun(call: AgentCall, config: RunnableConfig, owner: str, error: str, failure: dict) -> Any:
    """Reintento de un programa con un error de contenido: el modelo corrige y se vuelve a ejecutar.

    Hasta REPAIR_ROUNDS correcciones: si el programa corregido falla o su resultado no cumple el
    contrato del paso, ese nuevo error vuelve al modelo con el último programa.
    """
    from langchain_core.messages import HumanMessage

    program = call.instructions if isinstance(call.instructions, str) else json.dumps(
        call.instructions, ensure_ascii=False)
    inputs = json.dumps({name: _shape(value) for name, value in (call.inputs or {}).items()},
                        ensure_ascii=False)[:6000]
    contract = _contract_text(call)
    reference = DESCRIPTION + "\n- " + "\n- ".join(CAPABILITIES)
    current_error, errors = error, []
    model = None
    for _round in range(REPAIR_ROUNDS):
        prompt = REPAIR_INSTRUCTIONS.format(reference=reference, program=program[:16000],
                                            error=current_error[:4000], inputs=inputs, contract=contract)
        try:
            model = model or _repair_model(config)
            reply = model.invoke([HumanMessage(content=prompt)], config=config)
            content = reply.content if hasattr(reply, "content") else reply
            if isinstance(content, list):
                content = "".join(part.get("text", "") if isinstance(part, dict) else str(part)
                                  for part in content)
            repaired = _json_object(str(content))
        except Exception as exc:  # noqa: BLE001 - sin reparación, el fallo con su diagnóstico
            failure[FAILURE_KEY]["evidence"]["repair"] = (
                f"no se pudo corregir el programa: {type(exc).__name__}: {exc}")[:600]
            break
        program = json.dumps(repaired, ensure_ascii=False)
        try:
            result = coerce_to_schema(run_operations(repaired, call.inputs, config, owner=owner),
                                      getattr(call, "output_schema", None))
        except TransformError as again:
            current_error = str(again)
        else:
            try:
                _check_contract(call, result)
            except ValueError as invalid:
                current_error = f"el resultado no cumple el contrato de salida: {invalid}"
            else:
                return result
        errors.append(current_error)
        failure[FAILURE_KEY]["evidence"]["repaired_program"] = program[:4000]
    if errors:
        failure[FAILURE_KEY]["message"] = (f"{error} | el programa corregido también falló: "
                                           + " | ".join(errors))[:4000]
    return failure


def transform_call(call: AgentCall, config: RunnableConfig) -> Any:
    owner = f"{call.run_id}:{call.task_path}"  # sus propios archivos se pueden rehacer al reintentar
    try:
        result = coerce_to_schema(run_operations(call.instructions, call.inputs, config, owner=owner),
                                  getattr(call, "output_schema", None))
        try:
            _check_contract(call, result)
        except ValueError as invalid:
            # Un programa que termina pero no cumple el contrato es un error de contenido: en el
            # reintento lo corrige la reparación, en vez de repetir el mismo programa.
            raise TransformError(f"el resultado no cumple el contrato de salida: {invalid}",
                                 kind=CONTRACT_KIND) from None
        return result
    except TransformError as exc:
        failure = {FAILURE_KEY: {"message": str(exc), "evidence": {"agent": "transform", "model_used": False}}}
        if exc.effects:  # una escritura SQL ya confirmada: repetir el paso la duplicaría
            failure[FAILURE_KEY]["external_effect"] = True
            failure[FAILURE_KEY]["evidence"]["committed_writes"] = exc.effects
            return failure
        settings = ((config or {}).get("configurable") or {}).get("transform") or {}
        # Tablas, SQL y documentos: el agente system no tiene esas herramientas; rehacerlo a mano
        # daría un resultado distinto. El error (columnas disponibles, SQL, plantilla) va tal cual.
        if table_ops.is_operation(exc.kind) or exc.kind == CONTRACT_KIND:
            # Error de contenido de una operación (columnas, headers, plantilla…): repetir el mismo
            # programa daría el mismo error. En un reintento, el modelo corrige las operaciones.
            if getattr(call, "previous_error", None) and settings.get("model_repair", True) is not False:
                return _repair_and_rerun(call, config, owner, str(exc), failure)
            return failure
        if settings.get("model_fallback", True) is False:
            return failure
        return _fallback(call, config, str(exc))


DESCRIPTION = (
    "Paso determinista SIN modelo de lenguaje: ejecuta siempre igual operaciones mecánicas. "
    "instructions debe ser un objeto JSON {\"operations\": [...]}; cada operación tiene name y "
    "tool (herramienta system_* de datos/archivos, con arguments) u op=\"collect\" (from, where, "
    "fields: filtra una lista y extrae campos por JSON pointer; devuelve records, rows y columns). "
    "Referencias: {\"$input\": nombre, \"path\": \"/puntero\"} a un input y {\"$op\": nombre, "
    "\"path\": ...} a una operación anterior. Salida: {nombre de operación: resultado}. Úsalo "
    "para normalizar fechas e importes con formatos explícitos, comparar fechas, reunir la salida "
    "de un bucle (items[].item, items[].status, items[].outputs) y escribir, hashear o validar archivos. "
    "Tablas con pandas (op read_table, filter, join, group, pivot, dedupe, cast, compute, sort, "
    "normalize_columns, concat, write_table a CSV/XLSX/JSON), consultas SQL a bases de datos (op "
    "sql_query; sql_execute solo si se pide modificar datos) e informes Word/PDF/HTML desde plantilla "
    "o bloques (op render_document). 'output': [nombres] limita la salida a esas operaciones."
)

# Claves y tipos que devuelve cada herramienta (comprobados por test contra las
# reales). "any" = puede ser null o variar; no se comprueba su tipo.
RESULT_TYPES = {
    "collect": {"records": "array", "rows": "array", "columns": "array", "count": "integer", "excluded": "integer"},
    "system_normalize_date": {"value": "string", "iso_date": "string", "matched_formats": "array"},
    "system_compare_dates": {"comparison": "integer", "is_due": "boolean", "value_iso": "string",
                             "reference_iso": "string"},
    "system_normalize_decimal": {"value": "string", "scale": "integer", "rounding": "string"},
    "system_get_clock": {"iso": "string", "date": "string", "timestamp": "number", "timezone": "string"},
    "system_write_csv": {"path": "string", "bytes": "integer", "sha256": "string"},
    "system_validate_csv": {"valid": "boolean", "path": "string", "reference_path": "any", "columns": "array",
                            "row_count": "integer", "ids": "any", "error_count": "integer", "errors": "array",
                            "errors_complete": "boolean", "sha256": "string"},
    "system_read_csv": {"path": "string", "columns": "array", "items": "array", "total": "integer",
                        "offset": "integer", "next_offset": "any"},
    "system_write_json": {"path": "string", "bytes": "integer", "sha256": "string"},
    "system_read_json": {"path": "string", "value": "any", "complete": "boolean"},
    "system_hash_file": {"path": "string", "algorithm": "string", "digest": "string", "bytes": "integer"},
    "system_path_exists": {"path": "string", "exists": "boolean", "lexists": "boolean", "is_symlink": "boolean"},
}
RESULT_TYPES.update({op: types for op, (_req, _opt, types) in table_ops.OPS.items()})
RESULT_KEYS = {tool: tuple(types) for tool, types in RESULT_TYPES.items()}


def _result_signature(tool: str) -> str:
    return ", ".join(f"{key}:{kind}" for key, kind in RESULT_TYPES.get(tool, {}).items())


KEY_TOOLS = ("system_normalize_date", "system_compare_dates", "system_normalize_decimal", "system_get_clock",
             "system_write_csv", "system_validate_csv", "system_read_csv", "system_write_json",
             "system_read_json", "system_hash_file", "system_path_exists")


def _signatures() -> list[str]:
    from toolset.system.catalog import CATALOG
    from toolset.system.executor import _register_tools

    _register_tools()
    specs = {spec.name: spec.args_schema for specs in CATALOG.values() for spec in specs}
    lines = []
    for name in KEY_TOOLS:
        if name in specs:
            fields = specs[name].model_fields
            args = ", ".join(key if field.is_required() else key + "?" for key, field in fields.items())
            lines.append(f"{name}({args}) -> {{{_result_signature(name)}}}")
    return lines


CAPABILITIES = ["Firmas exactas: argumentos (? = opcional; no inventes otros) -> claves del resultado: "
                  + "; ".join(_signatures()) + "; op collect -> {" + _result_signature("collect") + "}",
        "op collect: filtrar una lista (where: path + equals/not_equals/in) y extraer campos (fields); "
        "explode: '/puntero' a una lista dentro de cada elemento (p. ej. /outputs/leer/records de cada "
        "iteración) para obtener una fila por entrada de esa lista; fields se leen de la entrada",
        "system_normalize_date / system_compare_dates: fechas con input_formats explícitos",
        "system_normalize_decimal: importes exactos con separadores y símbolos explícitos",
        "system_write_csv / system_validate_csv / system_hash_file / system_write_jsonl / system_read_json",
        "system_get_clock: fecha y hora actuales",
        "Operaciones de tabla/SQL/documentos (\"op\": nombre, claves al mismo nivel; tabla = lista de registros u "
        "objeto con records, p. ej. {\"$op\": \"anterior\"}): " + "; ".join(table_ops.catalog_lines()),
        "filter.where: [{column, op: eq|ne|gt|ge|lt|le|in|not_in|contains|not_contains|startswith|endswith|regex|"
        "is_null|not_null|between, value}]; group.aggregations: {resultado: {column, func: sum|mean|min|max|count|"
        "size|nunique|first|last|median|std|list|join}}; cast.columns: {col: str|int|float|decimal|bool|date|"
        "datetime} con date_formats/decimal_separator/group_separator explícitos; compute: op_type add|subtract|"
        "multiply|divide|round|concat|template|constant|copy|upper|lower|strip|replace|abs|add_days (columns [fecha], "
        "value días o columna)|date_format (columns [fecha], value '%Y-%m')|url_params (columns [url], value "
        "{param: valor o '{columna}'}: añade o sustituye parámetros de consulta); join how=cross sin claves combina "
        "todas las filas (p. ej. elementos x fechas); date_series: periodos [start, end) cada step_days desde start "
        "('today' o AAAA-MM-DD, align_weekday + align next|on_or_after, count o end '+1y'/'+52w'/fecha) o, con from + "
        "start_column + count, por cada fila de una tabla",
        "sql_query/sql_execute: connection = 'secret:env/DB_...' (URL en .env), nombre configurado o "
        "'sqlite:///archivo.db'; nunca una URL con credenciales. Una sola sentencia con parámetros :nombre en params",
        "render_document: output .docx|.pdf|.html; template (.docx con marcas Jinja {{ dato }}, o .html) + data, "
        "o content: [{type: heading|paragraph|table|list|key_values|page_break, ...}] con estas claves y ninguna otra: "
        "heading {text, level?}; paragraph {text}; table {table, columns?, headers? (lista o {columna: título}), "
        "number_format?}; list {items: [textos], ordered?}; key_values {items: {etiqueta: valor}}; page_break {}. "
        "Un informe es para personas: da siempre headers con títulos legibles en el idioma de la petición "
        "(p. ej. {\"price_gbp\": \"Precio (£)\"}) y etiquetas legibles en key_values, y number_format con los "
        "decimales de cada columna numérica (importes 2). Sin headers se usa el nombre de columna humanizado y "
        "los decimales se muestran con 2. Filtros de plantilla: num(decimales) y fecha('%d/%m/%Y')",
    ]
registry.register(agent_id="transform", agent=transform_call, description=DESCRIPTION,
                  capabilities=CAPABILITIES)

def _catalog_schemas() -> dict[str, Any]:
    from toolset.system.catalog import CATALOG
    from toolset.system.executor import _register_tools

    _register_tools()
    allowed = {spec.name: spec.args_schema for group in ALLOWED_GROUPS for spec in CATALOG.get(group, [])}
    allowed.update({spec.name: spec.args_schema for specs in CATALOG.values() for spec in specs
                    if spec.name in ALLOWED_EXTRA_TOOLS})
    return allowed


def _references(value: Any):
    if isinstance(value, dict):
        if "$input" in value or "$op" in value:
            yield value
            return
        for item in value.values():
            yield from _references(item)
    elif isinstance(value, list):
        for item in value:
            yield from _references(item)


def _check_literal_types(name: str, tool: str, fields: dict, arguments: dict) -> None:
    """Arguments written literally in the plan are validated against the tool's own schema."""
    from typing import Annotated

    from pydantic import TypeAdapter, ValidationError

    for key, value in arguments.items():
        if any(True for _ in _references(value)):
            continue
        field = fields[key]
        annotation = Annotated[(field.annotation, *field.metadata)] if field.metadata else field.annotation
        try:
            TypeAdapter(annotation).validate_python(value)
        except ValidationError as exc:
            first = exc.errors()[0]
            raise ValueError(f"{name}: {tool}.{key} = {json.dumps(value, ensure_ascii=False)[:80]} no es válido: "
                             f"{first.get('msg')}") from None


def _check_date_formats(name: str, arguments: dict) -> None:
    """Literal date formats must use the tools' supported directives (dates only, no times)."""
    from toolset.system.tools.tabular import _date_pattern

    formats = []
    for key in ("input_formats",):
        if isinstance(arguments.get(key), list):
            formats += [f for f in arguments[key] if isinstance(f, str)]
    for key in ("output_format", "reference_format"):
        if isinstance(arguments.get(key), str):
            formats.append(arguments[key])
    for fmt in formats:
        try:
            _date_pattern(fmt)
        except ValueError as exc:
            raise ValueError(f"{name}: formato de fecha {fmt!r} no admitido ({exc}). Solo fechas con "
                             "%Y %m %d %b %B; para la fecha de hoy usa system_get_clock -> /date "
                             "(YYYY-MM-DD)") from None


def validate_task(task: Any) -> None:
    """Static check at planning time: a transform program that cannot run is refused before execution.

    Never crashes: any unexpected shape becomes a ValueError the planner can act on."""
    try:
        _validate_task(task)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"estructura de operations no válida ({type(exc).__name__}: {exc}). Forma: "
                         '{"operations":[{"name":"x","tool":"system_...","arguments":{...}}, '
                         '{"name":"y","op":"collect","from":...}]}') from None


def _validate_task(task: Any) -> None:
    try:
        spec = json.loads(task.instructions)
    except ValueError:
        raise ValueError("agent transform no usa modelo: instructions debe ser SOLO un objeto JSON "
                         '{"operations":[...]}, no texto. Usa otro agente si el paso requiere juicio.') from None
    operations = spec.get("operations") if isinstance(spec, dict) else None
    if not isinstance(operations, list) or not 1 <= len(operations) <= MAX_OPERATIONS:
        raise ValueError(f"'operations' debe ser una lista de 1 a {MAX_OPERATIONS} operaciones")
    inputs = {binding.name for binding in task.inputs}
    schemas = _catalog_schemas()
    names: list[str] = []
    kinds: dict[str, str] = {}
    joined: set[str] = set()  # operaciones cuya tabla viene de un join (con columnas de ambos lados)
    for position, operation in enumerate(operations):
        if not isinstance(operation, dict) or not isinstance(operation.get("name"), str) or not operation["name"]:
            raise ValueError(f"operación {position}: necesita name")
        name = operation["name"]
        if name in names:
            raise ValueError(f"operación {name!r} duplicada")
        if operation.get("op") == "collect":
            unknown = set(operation) - {"name", "op", "from", "where", "fields", "require_all", "explode"}
            if unknown or "from" not in operation:
                raise ValueError(f"{name}: collect admite from, where, fields, require_all, explode "
                                 f"(desconocidas: {sorted(unknown)})")
            if operation.get("explode") is not None and not (
                    isinstance(operation["explode"], str) and operation["explode"].startswith("/")):
                raise ValueError(f"{name}: explode es un '/puntero' a una lista dentro de cada elemento")
            for condition in operation.get("where") or []:
                if not isinstance(condition, dict) or not {"equals", "not_equals", "in"} & set(condition):
                    raise ValueError(f"{name}: cada where necesita path y equals, not_equals o in")
            if operation.get("fields") is not None and not (
                    isinstance(operation["fields"], dict)
                    and all(isinstance(p, str) and p.startswith("/") for p in operation["fields"].values())):
                raise ValueError(f"{name}: fields es {{columna: '/puntero'}}")
            explode = (operation.get("explode") or "").rstrip("/")
            nested = sorted(column for column, pointer in (operation.get("fields") or {}).items()
                            if explode and (pointer == explode or pointer.startswith(explode + "/")))
            if nested:
                example = operation["fields"][nested[0]][len(explode):] or "/campo"
                raise ValueError(f"{name}: con explode, fields se leen DENTRO de cada elemento de {explode}: "
                                 f"escribe {example!r}, no {operation['fields'][nested[0]]!r} "
                                 f"(columnas afectadas: {nested})")
            payload = operation.get("from")
        elif value_ops.is_operation(operation.get("op")):
            payload = {k: v for k, v in operation.items() if k not in ("name", "op")}
        elif table_ops.is_operation(operation.get("op")):
            table_ops.validate(operation)
            payload = {k: v for k, v in operation.items() if k not in ("name", "op")}
            source = operation.get("from")
            from_join = isinstance(source, dict) and source.get("$op") in joined
            if operation["op"] == "join" or (from_join and operation["op"] not in ("select", "group", "pivot",
                                                                                   "summary")):
                joined.add(name)
            if operation["op"] == "write_table" and from_join and not operation.get("columns"):
                raise ValueError(f"{name}: la tabla viene de un join y lleva las columnas de ambas tablas; indica "
                                 "en write_table columns con las columnas que pide la petición (lista, o "
                                 "{nombre_en_archivo: columna} para renombrar)")
        elif "tool" in operation:
            if not isinstance(operation["tool"], str):
                raise ValueError(f'{name}: "tool" es el nombre de la herramienta (texto) y "arguments" va al '
                                 f'mismo nivel: {{"name":"{name}","tool":"system_...","arguments":{{...}}}}')
            schema = schemas.get(operation["tool"])
            if schema is None:
                raise ValueError(f"{name}: herramienta {operation['tool']!r} no disponible; usa una de {sorted(schemas)}")
            arguments = operation.get("arguments") or {}
            if not isinstance(arguments, dict):
                raise ValueError(f"{name}: arguments debe ser un objeto")
            fields = schema.model_fields
            unknown = set(arguments) - set(fields)
            missing = {key for key, field in fields.items() if field.is_required()} - set(arguments)
            if unknown or missing:
                raise ValueError(f"{name}: argumentos de {operation['tool']} incorrectos; desconocidos "
                                 f"{sorted(unknown)}, faltan {sorted(missing)}; admitidos {sorted(fields)}")
            payload = arguments
            target = arguments.get("path")
            expected = {"system_write_csv": (".csv", ".txt", ".tsv"), "system_write_json": (".json",)}.get(
                operation["tool"])
            if expected and isinstance(target, str) and Path(target).suffix.lower() not in (*expected, ""):
                raise ValueError(f"{name}: {operation['tool']} no escribe archivos {Path(target).suffix};"
                                 f" para Excel/CSV/JSON usa op write_table (formato por la extensión)")
            _check_literal_types(name, operation["tool"], fields, arguments)
            _check_date_formats(name, arguments)
        else:
            raise ValueError(f"{name}: necesita 'tool' u 'op' (collect, {', '.join(table_ops.OPS)}); "
                             f"op={operation.get('op')!r} no existe")
        for reference in _references(payload):
            if "$input" in reference and reference["$input"] not in inputs:
                raise ValueError(f"{name}: $input {reference['$input']!r} no está en inputs de la tarea {sorted(inputs)}")
            if "$op" in reference and reference["$op"] not in names:
                raise ValueError(f"{name}: $op {reference['$op']!r} no es una operación anterior")
            if set(reference) - {"$input", "$op", "path"}:
                raise ValueError(f"{name}: referencia con claves extra {reference!r}")
        names.append(name)
        kinds[name] = operation["op"] if "op" in operation else operation["tool"]
    selected = spec.get("output")
    if selected is not None:
        if not isinstance(selected, list) or not selected or set(selected) - set(names):
            raise ValueError(f"'output' es una lista de nombres de operación a devolver (existen {names})")
        names = [n for n in names if n in selected]
    unknown_top = set(spec) - {"operations", "output"}
    if unknown_top:
        raise ValueError(f"instructions solo admite 'operations' y 'output' (desconocidas: {sorted(unknown_top)})")
    schema = getattr(task, "output_schema", None)
    properties = getattr(schema, "properties", None) or []
    extra = sorted({prop.name for prop in properties} - set(names))
    if extra:
        raise ValueError(
            f"output_schema declara {extra}, pero la salida es {{nombre de operación: resultado}} con "
            f"operaciones {names}. Declara cada operación como propiedad de primer nivel y, dentro, solo "
            f"claves de su resultado; p. ej. {{name:'{names[-1]}', schema:{{type:'object', properties:["
            f"{', '.join(repr(k) for k in RESULT_KEYS.get(kinds[names[-1]], ())[:2])} ...]}}}}")
    for prop in properties:
        keys = RESULT_KEYS.get(kinds[prop.name])
        own_type = getattr(getattr(prop, "value_schema", None), "type", None)
        if keys and own_type not in (None, "object"):
            example = "records" if "records" in keys else keys[0]
            raise ValueError(
                f"output_schema de {prop.name!r}: {kinds[prop.name]} devuelve un OBJETO con claves {list(keys)}, "
                f"no {own_type}. Declara {{name:'{prop.name}', schema:{{type:'object', properties:[{{name:'{example}', "
                f"...}}]}}}} y en las tareas siguientes referencia /{prop.name}/{example}")
        nested = [child.name for child in (getattr(getattr(prop, "value_schema", None), "properties", None) or [])]
        unknown = sorted(set(nested) - set(keys or nested))
        if unknown:
            raise ValueError(f"output_schema de {prop.name!r}: {kinds[prop.name]} no devuelve {unknown}; "
                             f"sus claves son {list(keys)}")
        types = RESULT_TYPES.get(kinds[prop.name], {})
        if table_ops.is_operation(kinds[prop.name]) or kinds[prop.name] == "collect":
            for child in getattr(getattr(prop, "value_schema", None), "properties", None) or []:
                items = getattr(getattr(child, "value_schema", None), "items", None)
                if child.name == "rows":
                    raise ValueError(f"output_schema de {prop.name!r}: no declares rows (filas con tipos mixtos); "
                                     "declara records (lista de objetos) o solo count/columns")
                if child.name == "records" and items is not None and getattr(items, "type", None) != "object":
                    raise ValueError(f"output_schema de {prop.name!r}: records es una lista de OBJETOS (uno por fila)")
        for child in getattr(getattr(prop, "value_schema", None), "properties", None) or []:
            real = types.get(child.name, "any")
            declared = getattr(getattr(child, "value_schema", None), "type", None)
            if real == "any" or declared is None or declared == real or (declared == "number" and real == "integer"):
                continue
            raise ValueError(f"output_schema de {prop.name!r}: {child.name} es {real} en {kinds[prop.name]}, "
                             f"no {declared}. Tipos reales: {{{_result_signature(kinds[prop.name])}}}")


def _register_validator():
    from models.Plan import register_instruction_validator

    register_instruction_validator("transform", validate_task)


_register_validator()

TRANSFORM_AGENT = FunctionAgent(transform_call)


def transform_agent(**settings: Any) -> FunctionAgent:
    """Paso transform con ajustes de main (database, reports, system, transform) añadidos al config."""
    settings = {key: value for key, value in settings.items() if value}
    if not settings:
        return TRANSFORM_AGENT

    def call(agent_call: AgentCall, config: RunnableConfig) -> Any:
        configurable = {**settings, **((config or {}).get("configurable") or {})}
        return transform_call(agent_call, {**(config or {}), "configurable": configurable})
    return FunctionAgent(call)
