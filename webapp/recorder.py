"""Grabar los pasos con IA de una ejecución buena para repetirlos sin modelo.

Cómo funciona
-------------
1. Durante cada ejecución se guarda la traza completa: qué herramientas llamó cada paso con IA,
   con qué argumentos y qué devolvieron (``tool_trace.jsonl``), y qué entradas recibió y qué
   salida entregó el paso (``task_trace.jsonl``).
2. «Grabar» convierte cada paso con IA en un programa determinista (el mismo lenguaje de
   operaciones que el agente ``transform``: herramientas del agente + operaciones de tabla +
   referencias a las entradas). Un modelo lo escribe UNA vez a partir de la traza.
3. El programa solo se acepta si, ejecutado contra lo que se grabó (las herramientas responden
   lo mismo que respondieron entonces), reproduce exactamente la salida que dio la IA. Si no lo
   consigue, ese paso sigue con IA y se dice por qué.
4. Al ejecutar, un paso grabado corre su programa sin modelo. Si algo no encaja (la web cambió,
   una herramienta falla), la IA retoma el paso; en «Sin IA» el paso falla y lo dice.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from webapp.common import RUNS_DIR, _walk, job_dir, now, read_json, write_json

RECORDING = "recording.json"
TASK_TRACE = "task_trace.jsonl"
TOOL_TRACE = "tool_trace.jsonl"
NO_MODEL_AGENTS = {"transform"}
AGENT_MODULES = {"browser": "BrowserAgent", "excel": "ExcelAgent", "system": "SystemAgent",
                 "document": "DocumentAgent", "scraper": "ScraperAgent", "desktop": "DesktopAgent",
                 "console": "ConsoleAgent", "mail": "MailAgent", "database": "DatabaseAgent",
                 "cloud": "CloudAgent", "messaging": "MessagingAgent"}
MAX_SAMPLES_IN_PROMPT = 3
MAX_ATTEMPTS = 5


class ReplayError(Exception):
    """El programa grabado no pudo completar el paso."""


# ---------------------------------------------------------------------------
# Plan y estado de la grabación
# ---------------------------------------------------------------------------
def task_hash(task: dict) -> str:
    keep = {k: task.get(k) for k in ("id", "agent", "instructions", "expected_results", "inputs", "output_schema",
                                     "output_type")}
    return hashlib.sha256(json.dumps(keep, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:16]


def ai_tasks(plan: dict) -> list[dict]:
    return [t for t in _walk((plan or {}).get("tasks") or [])
            if t.get("kind") == "simple" and t.get("agent") and t.get("agent") not in NO_MODEL_AGENTS]


def load(job_id: str) -> dict:
    return read_json(job_dir(job_id) / RECORDING, {}) or {}


def active_programs(job_id: str, plan: dict) -> dict[str, dict]:
    """Programas grabados que siguen valiendo para el plan actual (el paso no cambió)."""
    steps = load(job_id).get("steps") or {}
    current = {t["id"]: task_hash(t) for t in ai_tasks(plan)}
    return {task_id: step for task_id, step in steps.items()
            if step.get("status") == "recorded" and step.get("program") and current.get(task_id) == step.get("task_hash")}


def status(job_id: str, plan: dict | None) -> dict:
    """Resumen para la web: qué pasos con IA están grabados y cuáles no (y por qué)."""
    data = load(job_id)
    steps = data.get("steps") or {}
    out = []
    for task in ai_tasks(plan or {}):
        step = steps.get(task["id"]) or {}
        valid = step.get("task_hash") == task_hash(task)
        state = step.get("status") if valid else ("changed" if step else "pending")
        out.append({"id": task["id"], "title": task.get("title") or task["id"], "agent": task.get("agent"),
                    "status": state, "reason": step.get("reason") if valid else None,
                    "verified": step.get("verified") if valid else None})
    recorded = sum(1 for s in out if s["status"] == "recorded")
    not_run = sum(1 for s in out if s["status"] == "not_run")
    return {"run_id": data.get("run_id"), "recorded_at": data.get("recorded_at"), "running": data.get("running"),
            "steps": out, "recorded": recorded, "not_run": not_run, "total": len(out),
            "complete": recorded > 0 and recorded + not_run == len(out),
            "cost_usd": data.get("cost_usd")}


def has_trace(run_id: str) -> bool:
    base = RUNS_DIR / run_id
    return (base / TASK_TRACE).exists() and (base / TOOL_TRACE).exists()


# ---------------------------------------------------------------------------
# Muestras: lo que hizo cada paso con IA en una ejecución
# ---------------------------------------------------------------------------
def _lines(path: Path) -> list[dict]:
    rows = []
    try:
        for line in path.read_text("utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass
    return rows


def samples(run_id: str) -> dict[str, list[dict]]:
    base = RUNS_DIR / run_id
    ok_attempts = {(e.get("task_path"), str(e.get("attempt"))) for e in _lines(base / "events.jsonl")
                   if e.get("code") == "TASK_END"}
    calls: dict[tuple, list] = {}
    for row in _lines(base / TOOL_TRACE):
        calls.setdefault((row.get("task_path"), str(row.get("attempt"))), []).append(row)
    found: dict[str, list[dict]] = {}
    for row in _lines(base / TASK_TRACE):
        key = (row.get("task_path"), str(row.get("attempt")))
        if row.get("replayed") or key not in ok_attempts:
            continue
        tool_calls = [{"tool": c.get("tool"), "inputs": c.get("inputs"), "output": c.get("output"),
                       "failed": bool(c.get("failed")), "truncated": bool(c.get("output_truncated"))}
                      for c in calls.get(key, []) if c.get("tool") and not str(c.get("tool")).endswith("Agent")]
        found.setdefault(row["task_id"], []).append({
            "task_path": row.get("task_path"), "inputs": row.get("inputs") or {}, "output": row.get("output"),
            "calls": tool_calls})
    return found


# ---------------------------------------------------------------------------
# Verificación: el programa contra lo grabado
# ---------------------------------------------------------------------------
def _canon(value: Any) -> str:
    return json.dumps(_normal(value), ensure_ascii=False, sort_keys=True)


def _normal(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        number = float(value)
        return int(number) if number.is_integer() else round(number, 6)
    if isinstance(value, str):
        text = value.strip()
        if text and text[0] in "[{":
            try:
                return _normal(json.loads(text))
            except ValueError:
                pass
        return text
    if isinstance(value, dict):
        return {str(k): _normal(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normal(v) for v in value]
    return str(value)


def _expected(output: Any, schema: dict | None) -> Any:
    """La salida grabada, limitada a los campos que declara el plan (si declara alguno)."""
    names = [p.get("name") for p in ((schema or {}).get("properties") or []) if isinstance(p, dict)]
    if isinstance(output, str):
        try:
            output = json.loads(output)
        except ValueError:
            return output
    if names and isinstance(output, dict):
        return {n: output.get(n) for n in names if n in output}
    return output


def _prose(text: Any) -> bool:
    """Texto libre que escribió la IA (explicaciones, evidencias): no es un dato que deba coincidir."""
    return (isinstance(text, str) and len(text) >= 40 and len(text.split()) >= 6
            and not re.match(r"^(https?://|/|[A-Za-z]:\\)", text))


def _diff(expected: Any, actual: Any, path: str = "") -> str | None:
    a, b = _normal(expected), _normal(actual)
    if a == b:
        return None
    if _prose(a) and isinstance(b, str) and b.strip():
        return None
    if isinstance(a, dict) and isinstance(b, dict):
        for key in a:
            if key not in b:
                return f"falta el campo {path}/{key}"
            found = _diff(a[key], b[key], f"{path}/{key}")
            if found:
                return found
        extra = set(b) - set(a)
        return f"sobran campos en {path or '/'}: {sorted(extra)}" if extra else None
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return f"{path or '/'}: se esperaban {len(a)} elementos y salen {len(b)}"
        for index, (x, y) in enumerate(zip(a, b)):
            found = _diff(x, y, f"{path}/{index}")
            if found:
                return found
        return None
    return f"{path or '/'}: se esperaba {json.dumps(a, ensure_ascii=False)[:200]} y sale {json.dumps(b, ensure_ascii=False)[:200]}"


class _Miss(Exception):
    pass


class _StubTool:
    """Herramienta que responde lo que respondió en la ejecución grabada."""

    def __init__(self, name: str, recorded: list[dict], needed: set[str], current: list, seen: list | None = None):
        self.name, self.recorded, self.needed, self.current = name, recorded, needed, current
        self.seen = seen if seen is not None else []

    def invoke(self, arguments: dict, config: Any = None) -> Any:
        wanted = _canon(arguments)
        # En orden: la misma llamada repetida (p. ej. leer la URL antes y después de navegar) responde lo
        # que respondió en ese momento de la ejecución grabada.
        position = self.current[1] if len(self.current) > 1 else 0
        order = list(range(position, len(self.recorded))) + list(range(0, position))
        for index in order:
            call = self.recorded[index]
            if call["tool"] == self.name and not call["failed"] and call["canon"] == wanted:
                if call.get("truncated"):
                    raise _Miss(f"la respuesta grabada de {self.name} está recortada")
                if index >= position:
                    if len(self.current) > 1:
                        self.current[1] = index + 1
                self.seen.append((self.current[0], self.name, wanted, True))
                return call["output"]
        for call in self.recorded:  # la misma llamada falló en la ejecución grabada: falla igual
            if call["tool"] == self.name and call["failed"] and call["canon"] == wanted:
                self.seen.append((self.current[0], self.name, wanted, True))
                return call["output"]
        self.seen.append((self.current[0], self.name, wanted, False))
        if self.current and self.current[0] in self.needed:
            raise _Miss(f"{self.name} con {json.dumps(arguments, ensure_ascii=False)[:300]} no se llamó así en "
                        "la ejecución grabada")
        return {"ok": True, "data": {}}


def _referenced(program: dict) -> set[str]:
    """Operaciones cuyo resultado usa otra operación o la salida: deben salir de lo grabado."""
    names: set[str] = set()

    def scan(value: Any) -> None:
        if isinstance(value, dict):
            if "$op" in value:
                names.add(value["$op"])
            if isinstance(value.get("$template"), str):
                names.update(m[4:].split("/")[0] for m in re.findall(r"{(\$op:[^{}]+)}", value["$template"]))
            for item in value.values():
                scan(item)
        elif isinstance(value, list):
            for item in value:
                scan(item)
    for operation in program.get("operations") or []:
        scan({k: v for k, v in operation.items() if k != "name"})
    scan(program.get("output"))
    if isinstance(program.get("output"), list):
        names.update(program["output"])
    return names


def verify(program: dict, task: dict, task_samples: list[dict]) -> dict:
    """Ejecuta el programa contra cada muestra grabada. Vale si reproduce la salida de al menos
    una muestra y no contradice ninguna."""
    from agents.TransformAgent import TransformError, _resolve, run_operations

    if not isinstance(program, dict) or not isinstance(program.get("operations"), list):
        return {"ok": False, "reason": "no es un programa con 'operations'"}
    needed = _referenced(program)
    tools_used = {op.get("tool") for op in program["operations"] if isinstance(op, dict) and op.get("tool")}
    passed, unverifiable, failures = 0, [], []
    passed_paths: set = set()
    calls_by_sample: list[tuple[list, list]] = []
    for sample in task_samples:
        recorded = []
        for call in sample["calls"]:
            try:
                arguments = _resolve(call.get("inputs") or {}, sample["inputs"], {})
            except TransformError:
                arguments = call.get("inputs") or {}
            recorded.append({**call, "canon": _canon(arguments), "sample_inputs": sample["inputs"]})
        current: list = [None, 0]  # operación en curso y posición en la traza grabada
        seen: list = []
        calls_by_sample.append((seen, recorded))
        tools = {name: _StubTool(name, recorded, needed, current, seen) for name in tools_used}
        spec = copy.deepcopy(program)
        # Una muestra es fiel si todas las llamadas del programa coinciden con llamadas grabadas. Si la IA
        # navegó de otra forma en esa iteración, el programa no se puede comparar con ella (no es un fallo).
        def faithful() -> bool:
            return all(matched for _op, _tool, _canon, matched in seen)
        try:
            output = _run_tracking(run_operations, spec, sample["inputs"], tools, current)
        except _Miss as exc:
            unverifiable.append((sum(1 for x in seen if x[3]), f"{sample['task_path']}: {exc}"))
            continue
        except TransformError as exc:
            cause = exc.__cause__ if isinstance(exc.__cause__, _Miss) else None
            if cause or "no se llamó así" in str(exc) or "está recortada" in str(exc) or not faithful():
                unverifiable.append((sum(1 for x in seen if x[3]), f"{sample['task_path']}: {exc}"))
            else:
                failures.append(f"{sample['task_path']}: {exc}")
            continue
        except Exception as exc:  # un programa mal formado nunca rompe la grabación
            failures.append(f"{sample['task_path']}: {type(exc).__name__}: {exc}")
            continue
        difference = _diff(_expected(sample["output"], task.get("output_schema")), output)
        if difference:
            if faithful():
                failures.append(f"{sample['task_path']}: {difference}")
            else:
                unverifiable.append((sum(1 for x in seen if x[3]), f"{sample['task_path']}: {difference}"))
        else:
            passed += 1
            passed_paths.add(sample["task_path"])
    failures += _fixed_where_recording_varied(calls_by_sample)
    failures += _special_cases(program, task_samples)
    ok = passed > 0 and not failures
    # Formas de trabajar de la IA (iteraciones con otra secuencia de herramientas) que el programa no reproduce.
    from collections import Counter
    usage = Counter(n for x in task_samples for n in {c["tool"] for c in x["calls"]})
    common = {n for n, k in usage.items() if k >= 0.6 * len(task_samples)} if task_samples else set()
    covered = {_signature(x, common) for x in task_samples if x["task_path"] in passed_paths}
    uncovered = [x for x in task_samples if x["calls"] and _signature(x, common) not in covered]
    return {"ok": ok, "passed": passed, "unverifiable": len(unverifiable), "failed": len(failures),
            "uncovered": uncovered,
            "reason": None if ok else (failures[0] if failures else (
                # la iteración que más se acercó: es la pista más útil para corregir el programa
                max(unverifiable, key=lambda u: u[0])[1] + " (es la iteración grabada que más se acercó)"
                if unverifiable else "no hay muestras"))}


def _fixed_where_recording_varied(calls_by_sample: list[tuple[list, list]]) -> list[str]:
    """Una acción con argumentos fijos en todas las iteraciones, cuando la IA la hizo con argumentos
    distintos en cada una, es un dato que debería salir de las entradas (p. ej. «Página 1»)."""
    found = []
    # En cada muestra: una acción que no coincide con lo grabado y deja fuera un dato de las entradas que
    # la IA sí usó en esa herramienta (p. ej. el id de la pestaña) está mal escrita o es una constante.
    for index, (seen, _recorded) in enumerate(calls_by_sample):
        for op_name, tool, canon, matched in seen:
            if not matched and _input_dependent(calls_by_sample, tool, [index], canon):
                message = (f"la operación {op_name!r} ({tool}) no usa el dato de las entradas que la IA usó en esa "
                           f"herramienta (llama con {canon[:200]}); usa una referencia a la entrada")
                if message not in found:
                    found.append(message)
    if len(calls_by_sample) < 2:
        return found
    per_op: dict[tuple, list] = {}
    for index, (seen, _recorded) in enumerate(calls_by_sample):
        for op_name, tool, canon, matched in seen:
            per_op.setdefault((op_name, tool), []).append((index, canon, matched))
    for (op_name, tool), uses in per_op.items():
        arguments = {canon for _i, canon, _m in uses}
        misses = [i for i, _c, matched in uses if not matched]
        if len(arguments) != 1 or not misses:
            continue
        recorded = [{c["canon"] for c in calls_by_sample[i][1] if c["tool"] == tool and not c["failed"]}
                    for i in sorted({i for i, _c, _m in uses})]
        recorded = [r for r in recorded if r]
        if len(recorded) >= 2 and not set.intersection(*recorded) and _input_dependent(
                calls_by_sample, tool, sorted({i for i, _c, _m in uses}), next(iter(arguments))):
            found.append(f"la operación {op_name!r} ({tool}) usa siempre los mismos argumentos, pero la ejecución "
                         "grabada los cambió en cada iteración: deben salir de las entradas")
    return found


def _special_cases(program: dict, task_samples: list[dict]) -> list[str]:
    """Un when que compara una entrada con un valor concreto de una iteración grabada (p. ej. pagina == 9)
    se ajusta a la grabación, no al paso: en otra ejecución esa iteración será otra."""
    if len(task_samples) < 3:
        return []
    values: dict[str, set] = {}
    for x in task_samples:
        for k, v in _scalars_view(x["inputs"]).items():
            values.setdefault(k, set()).add(json.dumps(v))
    found = []
    for op in program.get("operations") or []:
        condition = op.get("when") if isinstance(op, dict) else None
        if not isinstance(condition, dict) or not isinstance(condition.get("value"), dict):
            continue
        key = condition["value"].get("$input")
        if key not in values or len(values[key]) < 3:
            continue
        literals = [condition.get("equals"), condition.get("not_equals"), *(condition.get("in") or [])]
        hit = [v for v in literals if v is not None and not isinstance(v, dict) and json.dumps(v) in values[key]]
        if hit:
            found.append(f"la operación {op.get('name')!r} tiene un when que trata aparte {key} = {hit[0]}, un caso "
                         "concreto de la ejecución grabada: decide con lo que se lee en la página, no con ese valor")
    return found


def _input_dependent(calls_by_sample, tool: str, samples_used: list[int], program_args: str) -> bool:
    """¿La IA metió en esa herramienta un valor de las entradas de la iteración que el programa no usa?"""
    for index in samples_used:
        seen, recorded = calls_by_sample[index]
        inputs = recorded[0].get("sample_inputs") if recorded else None
        for value in _scalars(inputs or {}):
            token = re.compile(r"(?<![\w.])" + re.escape(value) + r"(?![\w.])")
            if token.search(program_args):
                continue
            if any(c["tool"] == tool and not c["failed"] and token.search(c["canon"]) for c in recorded):
                return True
    return False


def _scalars(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in _scalars(v)]
    if isinstance(value, list):
        return [] if len(value) > 20 else [s for v in value for s in _scalars(v)]
    if isinstance(value, bool) or value is None:
        return []
    text = str(value)
    return [text] if 0 < len(text) <= 200 else []


def _run_tracking(run_operations, spec: dict, inputs: dict, tools: dict, current: list) -> Any:
    """run_operations marcando qué operación está en curso (para saber si su resultado se usa)."""
    operations = spec["operations"]
    wrapped = {}
    for name, stub in tools.items():
        wrapped[name] = stub
    # Cada herramienta sabe qué operación la llama mirando el nombre de la operación en curso.
    order = [op.get("name") for op in operations if isinstance(op, dict)]
    position = {"i": 0}

    class Tracker(dict):
        def get(self, key, default=None):
            # run_operations pide la herramienta justo antes de llamarla: la operación en curso
            # es la siguiente con esa herramienta.
            while position["i"] < len(operations) and operations[position["i"]].get("tool") != key:
                position["i"] += 1
            current[0] = order[position["i"]] if position["i"] < len(order) else None
            position["i"] += 1
            return super().get(key, default)
    return run_operations(spec, inputs, None, tools=Tracker(wrapped))


# ---------------------------------------------------------------------------
# Compilar: un modelo escribe el programa una vez
# ---------------------------------------------------------------------------
LANGUAGE = """LENGUAJE DEL PROGRAMA (JSON, sin modelo al ejecutarse)
{"operations": [ ... hasta 30 ... ], "output": { ...forma exacta de la salida del paso... }}
Cada operación tiene "name" único y es UNA de:
- Herramienta: {"name": "abrir", "tool": "browser_tab_new", "arguments": {...}}. Su resultado es el campo
  "data" de la respuesta de la herramienta. Si la herramienta falla, el programa se detiene.
- Recoger: {"name": "filas", "op": "collect", "from": <lista>, "where": [{"path": "/estado", "equals": "ok"}],
  "fields": {"columna": "/puntero/json"}, "explode": "/lista/interior"} -> {"records", "rows", "columns", "count"}.
- Tabla (entrada "from" = lista de objetos o {"records": [...]}, salida {"records": [...], "columns", "count"}):
  select{columns}, rename{columns:{viejo:nuevo}}, filter{where:[{column, op, value}]}, sort{by:[{column, descending}]},
  limit{n}, dedupe{subset, keep}, group{by, aggregations:{col:{column, func}}}, cast{columns:{col: int|float|decimal|str|bool|date},
  decimal_separator, group_separator, currency_symbols:["€","km"], errors:"fail"|"null"},
  compute{column, op_type: add|subtract|multiply|divide|round|concat|template|constant|copy|upper|lower|strip|replace|abs,
  columns, value, template:"{col} x", old, new}, fill_nulls{values}, concat{tables}.
- Valores (resultado = el valor; sirven para datos sueltos y comprobaciones):
  value{value}; entries{from: objeto} -> [{"key", ...valor}] (para objetos con claves que cambian en cada visita,
  como "refs" de un snapshot: después usa extract con field="name");
  extract{from, pattern (regex), group, number, decimal_separator, group_separator, default, field}
  (en una lista toma el primer elemento que encaja: p. ej. el año entre atributos variables con "^(19|20)\\d{2}$");
  map{from: lista, fields: {campo: "/puntero" | {"path": "/p", "pattern": ..., "number": true, ...} | {"const": v} |
  {"template": "{a} {b}"}}, keep} -> {"records", "count"} (convierte cada registro: precio "24.500 €" -> 24500, etc.);
  calc{operation: add|subtract|multiply|divide|ceil_div|floor_div|min|max|round|len|sum, values: [...]};
  range{start, end (incluido), step} -> lista; if{value, <condición>, then, else};
  check{value, <condición>, message}: si no se cumple, el paso se detiene (y la IA lo retoma): úsalo para las
  comprobaciones que exige el paso (que la página es la pedida, que se leyeron todas las tarjetas...);
  bucket{from, column, bins: [{label, min, max}], label_column, aggregations: {n: {func: count},
  media: {column, func: mean|sum|min|max, digits}}} -> una fila por tramo, también los vacíos (min incluido, max excluido).
  Condiciones: equals, not_equals, in, min, max, matches (regex), not_empty, length.
Referencias (en argumentos, "from", "output"...):
- {"$input": "nombre", "path": "/puntero"}: una entrada del paso.
- {"$op": "nombre", "path": "/puntero"}: el resultado de una operación anterior.
- {"$template": "Página {pagina}"}: texto con entradas ({nombre} o {nombre/puntero}) o resultados ({$op:nombre/puntero}).
"output" es un objeto con la forma EXACTA de la salida del paso: sus valores son constantes o referencias.

REGLAS
- Reproduce lo que la IA hizo y SALIÓ BIEN, sin los pasos de exploración (capturas, snapshots, html, recuentos
  de comprobación) que no aportan nada al resultado.
- Todo lo que cambie de una ejecución a otra sale de las entradas o de lo que devuelvan las herramientas;
  nunca copies como constante un dato que debería leerse (precios, recuentos, ids, urls, fechas).
- No uses referencias de elementos de una captura (como "@e123"): cambian en cada visita. Usa localizadores
  estables (rol y nombre visible, texto, selector CSS). Si un nombre visible incluye un recuento que cambia
  (p. ej. "Mostrar 1.166 resultados"), usa exact=false con la parte que no cambia ("Mostrar").
- Las mismas herramientas, con los mismos nombres de argumento, que aparecen en la traza. Para LEER datos usa
  llamadas que estén en la traza con esos mismos argumentos (el programa se comprueba contra sus respuestas
  grabadas): si la IA sacó un dato de un snapshot o de un texto, llama igual y sácalo con extract/map.
- Pon check SOLO para lo que las instrucciones del paso exigen expresamente comprobar; no inventes otras
  comprobaciones (p. ej. «no hay duplicados») que la IA no hizo: un check de más rompe ejecuciones buenas.
- Si una acción es optional o lleva when, las esperas y lecturas que dependen de ella también.
- Lo que el paso exige comprobar, compruébalo con check (mejor detenerse que entregar un dato malo), sobre el
  estado DESPUÉS de las acciones que lo producen (no sobre una captura anterior de otra pestaña).
- Los campos de texto libre de la salida (explicaciones, evidencias) no tienen que coincidir palabra por palabra:
  pon un texto fijo que diga lo que el programa comprueba, o un $template con los datos leídos.
- Si el paso no se puede expresar así (necesita juicio en cada ejecución), responde {"not_recordable": "motivo"}.
- Basta con que el programa reproduzca UNA de las ejecuciones grabadas con exactitud. Si en otras la IA leyó
  o navegó de otra forma, no importa: elige la forma más simple y estable (una sola secuencia, sin ramas).
- Una operación de herramienta admite "optional": true: si la herramienta falla, su resultado es null y se sigue.
- Cualquier operación admite "when": {"value": <ref>, "equals"|"not_equals"|"in"|"matches"|"not_empty"...}. Si
  no se cumple, no se hace y su resultado es null. Úsalo cuando en algunas iteraciones la IA se saltó acciones
  (p. ej. no pulsó el enlace de la página porque ya estaba en ella: lee antes la URL y pulsa solo si hace falta).
  Para quedarte con el primer valor no nulo usa calc{"operation":"coalesce","values":[...]} o un if.
Responde SOLO el JSON."""


def _shape(value: Any, depth: int = 0) -> Any:
    """Recorta listas largas (deja 3 elementos y el total) para que se vea la estructura completa."""
    if isinstance(value, list):
        items = [_shape(v, depth + 1) for v in value[:3]]
        return items + ([f"… ({len(value)} elementos en total)"] if len(value) > 3 else [])
    if isinstance(value, dict):
        return {k: _shape(v, depth + 1) for k, v in value.items()}
    if isinstance(value, str) and len(value) > 5000:
        return value[:5000] + f"… ({len(value)} caracteres)"
    return value


def _brief(value: Any, limit: int) -> str:
    value = _shape(value)
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return text
    if isinstance(value, dict) and isinstance(value.get("data"), dict):
        data = value["data"]
        short = {k: (v[:3] + [f"... ({len(v)} en total)"] if isinstance(v, list) and len(v) > 3 else v)
                 for k, v in data.items()}
        text = json.dumps({**value, "data": short}, ensure_ascii=False, default=str)
    return text[:limit] + ("…" if len(text) > limit else "")


NOISE = ("lifecycle", "_boundary")


def program_view(output: Any) -> Any:
    """Lo que ve el programa de la respuesta de una herramienta: su campo data (sin ruido técnico)."""
    from agents.TransformAgent import _tool_reply
    try:
        reply = _tool_reply(output)
    except (ValueError, TypeError):
        return output
    if not isinstance(reply, dict):
        return reply
    data = reply.get("data") if reply.get("ok") is True else {"ERROR": reply.get("error")}
    if isinstance(data, dict):
        data = {k: v for k, v in data.items() if k not in NOISE}
    return data


def _sample_text(sample: dict) -> str:
    lines = [f"ENTRADAS: {_brief(sample['inputs'], 6000)}",
             "LLAMADAS (en orden; tras -> está el RESULTADO tal como lo recibe el programa, es decir, el campo "
             "data de la respuesta: en el programa se lee con {\"$op\": nombre, \"path\": \"/campo\"}):"]
    for index, call in enumerate(sample["calls"], 1):
        status = "FALLÓ" if call["failed"] else "ok"
        lines.append(f"{index}. {call['tool']} {_brief(call['inputs'], 1200)} -> [{status}] "
                     f"{_brief(program_view(call['output']), 6000)}")
    lines.append(f"SALIDA QUE ENTREGÓ EL PASO: {_brief(sample['output'], 6000)}")
    return "\n".join(lines)


def _signature(sample: dict, common: set | None = None) -> tuple:
    names = [c["tool"] for c in sample["calls"] if not c["failed"] and (common is None or c["tool"] in common)]
    return tuple(n for i, n in enumerate(names) if i == 0 or names[i - 1] != n)


ACTION = re.compile(r"click|find_role|find_text|press|fill|type|select|check|wait_url|navigate|goto|open", re.I)


def _skipped_actions(task_samples: list[dict]) -> str:
    """Acciones que la IA hizo en casi todas las iteraciones pero no en unas pocas: ahí el programa necesitará
    when. Se cuentan las entradas de esas iteraciones y lo que la IA hizo en ellas."""
    if len(task_samples) < 3:
        return ""
    lines = []
    tools = {c["tool"] for x in task_samples for c in x["calls"]}
    for tool in sorted(t for t in tools if ACTION.search(t)):
        failed_only = [x for x in task_samples if any(c["tool"] == tool and c["failed"] for c in x["calls"])
                       and not any(c["tool"] == tool and not c["failed"] for c in x["calls"])]
        if failed_only and len(failed_only) <= 0.25 * len(task_samples):
            shown = "; ".join(f"entradas {json.dumps(_scalars_view(x['inputs']), ensure_ascii=False)}"
                              for x in failed_only[:4])
            lines.append(f"- {tool}: falló en {shown} y la IA siguió sin ella (el paso salió bien). Pon "
                         "\"optional\": true en esa operación (si falla, su resultado es null y se sigue) y en las "
                         "que dependan de ella, y saca los datos de otra lectura cuando sea null (calc coalesce).")
            continue
        missing = [x for x in task_samples if tool not in {c["tool"] for c in x["calls"] if not c["failed"]}]
        if not missing or len(missing) > 0.25 * len(task_samples):
            continue
        shown = "; ".join(f"entradas {json.dumps(_scalars_view(x['inputs']), ensure_ascii=False)} → hizo "
                          f"{' → '.join(_signature(x)[:7])}" for x in missing[:4])
        lines.append(f"- {tool}: lo hizo en {len(task_samples) - len(missing)} de {len(task_samples)} iteraciones; "
                     f"no en: {shown}")
    if not lines:
        return ""
    # Lecturas que la IA hizo antes de cualquier acción en casi todas las iteraciones, con los mismos
    # argumentos: son las únicas con las que el programa puede decidir y seguir siendo comprobable.
    from collections import Counter
    before = Counter()
    for x in task_samples:
        seen = set()
        for c in x["calls"]:
            if ACTION.search(c["tool"]):
                break
            if not c["failed"] and not c["tool"].endswith(("_switch", "_list")):
                seen.add((c["tool"], _canon(c["inputs"] or {})))
        before.update(seen)
    shared = [f"{tool} {args}" for (tool, args), n in before.most_common() if n >= 0.85 * len(task_samples)]
    if shared:
        lines.append("Para decidir si hace falta la acción, usa SOLO lo que la IA leyó antes de actuar en casi todas "
                     "las iteraciones (con estos mismos argumentos): " + "; ".join(shared[:4]) +
                     ". Una lectura nueva (p. ej. browser_get_url antes de pulsar) no se puede comprobar con lo grabado. "
                     "En un snapshot, origin es la URL de la página en ese momento.")
    return ("\n\nACCIONES QUE LA IA NO HIZO SIEMPRE (fíjate en las entradas de esas iteraciones; si fue porque ya no "
            "hacía falta, p. ej. ya estaba en esa página, pon when en esas operaciones y lee lo que necesites de "
            "otra forma en ese caso; si fue otra forma de hacer lo mismo, ignóralo):\n" + "\n".join(lines))


def _scalars_view(inputs: Any) -> dict:
    return {k: v for k, v in (inputs or {}).items() if isinstance(v, (str, int, float)) and len(str(v)) <= 80}


def _pick(task_samples: list[dict]) -> list[dict]:
    """Muestras para el modelo: las de la forma de trabajar más repetida (contando solo las herramientas que
    aparecen en casi todas las iteraciones; así el programa encaja con más iteraciones grabadas) y, a
    igualdad, las más cortas."""
    from collections import Counter
    usage = Counter(name for sample in task_samples for name in {c["tool"] for c in sample["calls"]})
    common = {name for name, n in usage.items() if n >= 0.6 * len(task_samples)}
    counts = Counter(_signature(s, common) for s in task_samples)
    chosen, seen = [], set()
    for sample in sorted(task_samples, key=lambda s: (-counts[_signature(s, common)], len(s["calls"]))):
        key = _canon(sample["inputs"])
        if key not in seen:
            chosen.append(sample)
            seen.add(key)
        if len(chosen) >= MAX_SAMPLES_IN_PROMPT:
            break
    return chosen


def _tool_specs(agent_id: str, names: set[str]) -> str:
    try:
        tools = agent_tools(agent_id, None)
    except Exception:
        return ""
    out = []
    for name in sorted(names):
        tool = tools.get(name)
        if tool is not None:
            out.append(f"- {name}: {(getattr(tool, 'description', '') or '').strip()[:300]} "
                       f"Argumentos: {json.dumps(getattr(tool, 'args', {}), ensure_ascii=False)[:600]}")
    return "\n".join(out)


def _ask(model_name: str, prompt: str, logger) -> tuple[Any, float]:
    from langchain_core.messages import HumanMessage, SystemMessage
    from agents.utils.model_config import _selected_model, default_openrouter_model

    chat = _selected_model(default_openrouter_model("browser"), model_name)
    reply = chat.invoke([SystemMessage(content=LANGUAGE), HumanMessage(content=prompt)],
                        config={"callbacks": [logger]} if logger else None)
    text = reply.content if isinstance(reply.content, str) else json.dumps(reply.content)
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError("la respuesta no contiene JSON")
    return json.loads(match.group(0)), 0.0


# Agentes que solo trabajan con datos locales (libros, documentos): un paso suyo que no se dio en la
# ejecución grabada se puede escribir a partir de sus instrucciones, sin ver una web ni una aplicación.
LOCAL_AGENTS = {"excel", "document"}


def _check_static(program: Any, agent_id: str) -> str | None:
    """Comprobación sin ejecución: herramientas que existen, argumentos que aceptan, referencias válidas."""
    if not isinstance(program, dict) or not isinstance(program.get("operations"), list) or not program["operations"]:
        return "no es un programa con 'operations'"
    from toolset.data import value_ops
    tools = agent_tools(agent_id, None)
    names: set[str] = set()
    for op in program["operations"]:
        if not isinstance(op, dict) or not isinstance(op.get("name"), str):
            return f"operación sin nombre: {op!r}"
        if "tool" in op:
            tool = tools.get(op["tool"])
            if tool is None:
                return f"la herramienta {op['tool']!r} no existe para el agente {agent_id}"
            schema = getattr(tool, "args", {}) or {}
            extra = set(op.get("arguments") or {}) - set(schema)
            if extra:
                return f"{op['tool']} no acepta {sorted(extra)}; acepta {sorted(schema)}"
            required = {k for k, v in schema.items() if isinstance(v, dict) and "default" not in v}
            missing = required - set(op.get("arguments") or {})
            if missing:
                return f"a {op['tool']} le faltan {sorted(missing)}"
        elif not value_ops.is_operation(op.get("op")):
            from toolset.data import table_ops
            if not table_ops.is_operation(op.get("op")) and op.get("op") != "collect":
                return f"operación desconocida {op.get('op')!r}"
        names.add(op["name"])
    for ref in re.findall(r'"\$op":\s*"([^"]+)"', json.dumps(program)):
        if ref not in names:
            return f"$op {ref!r} no es ninguna operación"
    return None


def compile_from_instructions(task: dict, *, ask=None, logger=None) -> dict:
    """Paso de un caso que no se dio, con un agente local: programa escrito desde las instrucciones."""
    tools = agent_tools(task["agent"], None)
    base = (f"PASO: {task.get('id')} · agente {task.get('agent')}\nTÍTULO: {task.get('title')}\n"
            f"INSTRUCCIONES DEL PASO:\n{task.get('instructions')}\n\nRESULTADO ESPERADO: {task.get('expected_results')}\n"
            f"ENTRADAS: {json.dumps([i.get('name') for i in task.get('inputs') or []], ensure_ascii=False)}\n"
            f"ESQUEMA DE SALIDA: {json.dumps(task.get('output_schema'), ensure_ascii=False)[:3000]}\n\n"
            f"HERRAMIENTAS:\n{_tool_specs(task['agent'], set(tools))[:40000]}\n\n"
            "Este paso no se ejecutó en la ejecución grabada (es de un caso que no se dio), así que no hay traza: "
            "escribe el programa directamente a partir de las instrucciones, con las entradas como $input. Haz solo "
            "lo que piden; usa textos fijos claros para lo que haya que escribir.")
    ask = ask or (lambda prompt, attempt: _ask("openai/gpt-6-sol", prompt, logger)[0])
    prompt, last = base, None
    for attempt in range(3):
        try:
            program = ask(prompt, attempt)
        except Exception as exc:
            last = f"no se pudo obtener el programa: {exc}"
            continue
        if isinstance(program, dict) and program.get("not_recordable"):
            return {"status": "not_run", "reason": f"Caso que no se dio; lo hará la IA: {program['not_recordable']}"}
        last = _check_static(program, task["agent"])
        if last is None:
            return {"status": "recorded", "program": program,
                    "verified": {"passed": 0, "unverifiable": 0, "uncovered": 0, "from_instructions": True}}
        prompt = base + f"\n\nTU PROGRAMA ANTERIOR:\n{json.dumps(program, ensure_ascii=False)}\n\nERROR: {last}\nCorrígelo."
    return {"status": "not_run", "reason": f"Caso que no se dio; no pude escribirlo desde las instrucciones ({last})."}


def compile_task(task: dict, task_samples: list[dict], *, ask=None, logger=None, start: dict | None = None) -> dict:
    """Escribe y verifica el programa de un paso. Devuelve el estado del paso grabado."""
    if not task_samples:
        if task.get("agent") in LOCAL_AGENTS:
            return compile_from_instructions(task, ask=ask, logger=logger)
        return {"status": "not_run", "reason": ("No se ejecutó en esa ejecución (es de un caso que no se dio). "
                                                "Si algún día hace falta, lo hará la IA.")}
    usable = [s for s in task_samples if s["calls"]]
    if not usable:
        return {"status": "needs_ai", "reason": "No hay traza de herramientas de este paso en la ejecución elegida."}
    chosen = _pick(usable)
    tools = {c["tool"] for s in chosen for c in s["calls"]}
    base = (f"PASO: {task.get('id')} · agente {task.get('agent')}\nTÍTULO: {task.get('title')}\n"
            f"INSTRUCCIONES DEL PASO:\n{task.get('instructions')}\n\nRESULTADO ESPERADO: {task.get('expected_results')}\n"
            f"ESQUEMA DE SALIDA: {json.dumps(task.get('output_schema'), ensure_ascii=False)[:3000]}\n\n"
            f"HERRAMIENTAS:\n{_tool_specs(task.get('agent'), tools)}\n\n"
            + "\n\n".join(f"EJECUCIÓN GRABADA {i}:\n{_sample_text(s)}" for i, s in enumerate(chosen, 1))
            + _skipped_actions(usable)
            + "\n\nEscribe el programa que repite este paso sin modelo para cualquier entrada.")
    ask = ask or (lambda prompt, attempt: _ask("openai/gpt-6-sol" if attempt >= 1 else "openai/gpt-6-luna",
                                              prompt, logger)[0])
    prompt, last, partial = base, None, None
    pending = start  # programa ya válido que solo hay que completar: se mejora y, si no se puede, se conserva
    for attempt in range(MAX_ATTEMPTS):
        if pending is not None:
            program, pending = pending, None
        else:
            try:
                program = ask(prompt, attempt)
            except Exception as exc:
                last = f"no se pudo obtener el programa: {exc}"
                prompt = (base + f"\n\nTu respuesta anterior no era JSON válido ({exc}). Ojo con las comillas y las "
                          "barras invertidas dentro de las expresiones regulares (\\\\d). Responde SOLO el objeto JSON.")
                continue
        if isinstance(program, dict) and program.get("not_recordable"):
            return {"status": "needs_ai", "reason": f"Necesita decidir en cada ejecución: {program['not_recordable']}"}
        check = verify(program, task, usable)
        if check["ok"]:
            result = {"status": "recorded", "program": program,
                      "verified": {"passed": check["passed"], "unverifiable": check["unverifiable"],
                                   "uncovered": len(check.get("uncovered") or [])}}
            missing = check.get("uncovered") or []
            better = partial is None or (check["passed"], -len(missing)) > (
                partial["verified"]["passed"], -partial["verified"]["uncovered"])
            if better:
                partial = result
            if not missing:
                return result
            if attempt >= MAX_ATTEMPTS - 1:
                return partial
            other = sorted(missing, key=lambda x: len(x["calls"]))[0]
            last = "no cubre todas las formas en que se hizo el paso"
            prompt = (base + f"\n\nTU PROGRAMA ANTERIOR:\n{json.dumps(program, ensure_ascii=False)}\n\n"
                      "Reproduce bien algunas iteraciones, pero en otras la IA hizo el paso de otra forma y tu programa "
                      "no encaja con ellas. Esta es una de esas iteraciones:\n"
                      f"{_sample_text(other)}\n\nAjusta el programa (usa when para las acciones que no siempre "
                      "hacen falta) para que valga para las dos formas. Si no se puede, devuelve el mismo programa.")
            continue
        last = check["reason"]
        hint = (" Esa comprobación (check) no se cumple con lo que se grabó: o la haces sobre otro dato grabado que "
                "sí lo demuestre, o la quitas." if "check:" in str(last) else "")
        prompt = (base + f"\n\nTU PROGRAMA ANTERIOR:\n{json.dumps(program, ensure_ascii=False)}\n\n"
                  f"NO REPRODUCE LO GRABADO: {last}.{hint}\nCorrígelo.")
    if partial:
        return partial
    return {"status": "needs_ai", "reason": f"No he conseguido un programa que repita exactamente lo grabado ({last})."}


def record(job_id: str, run_id: str, plan: dict, *, log=print, ask=None, logger=None) -> dict:
    """Graba todos los pasos con IA del plan a partir de la ejecución run_id."""
    found = samples(run_id)
    previous = load(job_id).get("steps") or {}
    steps = {}
    for task in ai_tasks(plan):
        digest = task_hash(task)
        old = previous.get(task["id"])
        if old and old.get("status") == "recorded" and old.get("task_hash") == digest:
            usable = [s for s in found.get(task["id"]) or [] if s["calls"]]
            check = verify(old["program"], task, usable) if usable else {"ok": True}
            gaps = check.get("uncovered") and "uncovered" not in (old.get("verified") or {})
            if check["ok"] and gaps:
                log(f"«{task.get('title')}»: lo grabado no cubre todas las formas en que se hizo; lo completo.")
            elif check["ok"]:
                steps[task["id"]] = old
                log(f"«{task.get('title')}»: ya estaba grabado (vuelto a comprobar).")
                continue
            else:
                log(f"«{task.get('title')}»: lo grabado ya no pasa la comprobación ({check['reason']}); lo grabo de nuevo.")
        log(f"Grabando «{task.get('title')}»…")
        start = old.get("program") if old and old.get("status") == "recorded" and old.get("task_hash") == digest else None
        result = compile_task(task, found.get(task["id"]) or [], ask=ask, logger=logger, start=start)
        steps[task["id"]] = {**result, "task_hash": digest, "title": task.get("title"), "agent": task.get("agent"),
                             "run_id": run_id, "recorded_at": now()}
        log(f"  → {'grabado' if result['status'] == 'recorded' else 'sigue con IA: ' + result['reason']}")
    data = {"run_id": run_id, "recorded_at": now(), "steps": steps}
    write_json(job_dir(job_id) / RECORDING, data)
    return data


# ---------------------------------------------------------------------------
# Repetir: el programa con las herramientas reales del agente
# ---------------------------------------------------------------------------
def agent_tools(agent_id: str, config: Any) -> dict[str, Any]:
    import importlib

    module = importlib.import_module(f"agents.{AGENT_MODULES[agent_id]}")
    if hasattr(module, "_runtime") and config is not None:
        tools = module._runtime(config)[0].tools
    else:
        tools = module.tools
    # Nunca los delegados con modelo (p. ej. el resolutor de captchas): solo herramientas.
    return {t.name: t for t in tools if not t.name.endswith("Agent") and "captcha" not in t.name.lower()}


# Errores de «todavía no está»: la página o la aplicación tarda en cargar. La IA esperaba mirando la
# pantalla; el programa grabado reintenta un rato antes de rendirse.
NOT_READY = re.compile(r"no element|not found|not visible|not attached|detached|timed? ?out|no node|"
                       r"not (yet )?(ready|loaded)|waiting for|no se encontr|temporarily unavailable", re.I)
# Un clic que taparía otro elemento (banner, cabecera fija): se hace como lo haría una persona con el
# teclado, desplazando hasta el elemento, enfocándolo y pulsando Intro.
COVERED = re.compile(r"covered by|would land on|intercepts? pointer|obscured", re.I)
ELEMENT_REF = re.compile(r"@e\d+")
READY_WAIT_S = 12.0


class _Patient:
    def __init__(self, tool: Any, sleep=time.sleep, siblings: dict | None = None):
        self.tool, self.name, self.sleep = tool, tool.name, sleep
        self.siblings = siblings if siblings is not None else {}

    def _call(self, name: str, arguments: dict, config: Any) -> Any:
        tool = self.siblings[name]
        return tool.invoke(arguments, config=config) if config else tool.invoke(arguments)

    def _covered_click(self, arguments: dict, reply: dict, config: Any) -> Any | None:
        from agents.TransformAgent import _tool_reply
        is_click = self.name.endswith("_click") or str(arguments.get("action", "")).lower() == "click"
        error = json.dumps(reply.get("error"), ensure_ascii=False, default=str)
        ref = ELEMENT_REF.search(error)
        needed = {"browser_scrollintoview", "browser_focus", "browser_press"}
        if not (is_click and COVERED.search(error) and ref and needed <= set(self.siblings)):
            return None
        selector = ref.group(0)
        # Primero se mueve la página para que el elemento deje de estar tapado (como haría una persona).
        moves = [("browser_scrollintoview", {"selector": selector}),
                 ("browser_scroll", {"direction": "down", "pixels": 250}),
                 ("browser_scroll", {"direction": "up", "pixels": 500})]
        for tool_name, move in moves:
            if tool_name not in self.siblings:
                continue
            self._call(tool_name, move, config)
            again = self.tool.invoke(arguments, config=config) if config else self.tool.invoke(arguments)
            if _tool_reply(again).get("ok") is True:
                return again
        focus = _tool_reply(self._call("browser_focus", {"selector": selector}, config))
        press = _tool_reply(self._call("browser_press", {"key": "Enter"}, config)) if focus.get("ok") else focus
        if press.get("ok") is True:
            return {"ok": True, "data": {"clicked": selector, "via": "teclado (el clic quedaba tapado)"}}
        return None

    def _free_label(self, arguments: dict, reply: dict, config: Any) -> Any | None:
        """Una etiqueta de pestaña ya usada (p. ej. de una ejecución anterior) no es un fallo del paso: se
        abre con la siguiente etiqueta libre."""
        error = json.dumps(reply.get("error"), ensure_ascii=False, default=str)
        label = arguments.get("label")
        if not (isinstance(label, str) and re.search(r"label.*already used|already used.*label", error, re.I)):
            return None
        from agents.TransformAgent import _tool_reply
        for n in range(2, 20):
            again = self.tool.invoke({**arguments, "label": f"{label}_{n}"}, config=config) if config else \
                self.tool.invoke({**arguments, "label": f"{label}_{n}"})
            reply2 = _tool_reply(again)
            if reply2.get("ok") is True:
                return again
            if not re.search(r"already used", json.dumps(reply2.get("error"), default=str), re.I):
                return again
        return None

    def invoke(self, arguments: dict, config: Any = None) -> Any:
        from agents.TransformAgent import _tool_reply
        waited = 0.0
        while True:
            raw = self.tool.invoke(arguments, config=config) if config else self.tool.invoke(arguments)
            try:
                reply = _tool_reply(raw)
            except (ValueError, TypeError):
                return raw
            if isinstance(reply, dict) and reply.get("ok") is not True:
                rescued = self._free_label(arguments, reply, config) or self._covered_click(arguments, reply, config)
                if rescued is not None:
                    return rescued
            if not isinstance(reply, dict) or reply.get("ok") is True or waited >= READY_WAIT_S:
                return raw
            if not NOT_READY.search(json.dumps(reply.get("error"), ensure_ascii=False, default=str)):
                return raw
            if "_wait" in self.name and re.search(r"timed? ?out", json.dumps(reply.get("error"), default=str), re.I):
                return raw  # las esperas ya esperan: no se repiten
            self.sleep(1.0)
            waited += 1.0


def replay(step: dict, call: Any, config: dict, agent_id: str, configurable: dict | None = None) -> Any:
    from agents.TransformAgent import TransformError, run_operations

    merged = {**(config or {}), "configurable": {**((config or {}).get("configurable") or {}), **(configurable or {})}}
    raw_tools = agent_tools(agent_id, merged)
    tools = {name: _Patient(tool, siblings=raw_tools) for name, tool in raw_tools.items()}
    program = copy.deepcopy(step["program"])
    # Una acción optional se hace tal cual: si falla, se sigue sin ella, igual que hizo la IA al grabarla
    # (sin esperas ni rodeos que la fuercen y cambien la página).
    for op in program.get("operations") or []:
        if isinstance(op, dict) and op.get("optional") and op.get("tool") in raw_tools:
            plain = f"{op['tool']}#optional"
            tools[plain] = raw_tools[op["tool"]]
            op["tool"] = plain
    try:
        return run_operations(program, dict(call.inputs or {}), merged, tools=tools,
                              owner=f"{call.run_id}:{call.task_path}", tool_config=merged)
    except TransformError as exc:
        raise ReplayError(str(exc)) from None


# ---------------------------------------------------------------------------
# Proceso: python -m webapp.recorder <job_id> <run_id>
# ---------------------------------------------------------------------------
def main(argv: list[str]) -> int:
    import os
    import sys
    import traceback

    if len(argv) != 3:
        print("Uso: python -m webapp.recorder <job_id> <run_id>", file=sys.stderr)
        return 2
    os.chdir(Path(__file__).resolve().parent.parent)
    job_id, run_id = argv[1], argv[2]
    path = job_dir(job_id) / RECORDING
    state = load(job_id)
    write_json(path, {**state, "running": {"run_id": run_id, "started_at": now(), "pid": os.getpid()}})
    cost_path = job_dir(job_id) / "recording_cost.jsonl"
    try:
        from services.logger import AgentLogger

        plan = read_json(job_dir(job_id) / "plan.json") or {}
        logger = AgentLogger(jsonl_path=cost_path.resolve(), workflow_run_id=f"record-{run_id}")
        before = _cost(cost_path)
        data = record(job_id, run_id, plan, log=lambda text: print(text, flush=True), logger=logger)
        data["cost_usd"] = round(_cost(cost_path) - before, 4)
        write_json(path, data)
        try:
            logger.close()
        except Exception:
            pass
        print(f"Grabación terminada: {sum(1 for s in data['steps'].values() if s['status'] == 'recorded')} de "
              f"{len(data['steps'])} pasos grabados · {data['cost_usd']} USD", flush=True)
        return 0
    except Exception as exc:
        traceback.print_exc()
        write_json(path, {**load(job_id), "running": None,
                          "error": f"{type(exc).__name__}: {str(exc)[:500]}", "error_at": now()})
        return 1


def _cost(path: Path) -> float:
    return sum(float(row.get("cost_usd") or 0) for row in _lines(path))


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv))
