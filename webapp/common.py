"""Utilidades compartidas por el servidor web y el proceso trabajador.

Cada robot creado desde la web es un "job" en ``.rpa/web/jobs/<id>/``:

- ``job.json``    — lo escribe solo el servidor: petición, conversación, operación en cola.
- ``state.json``  — lo escribe solo el trabajador: fase, estado, run_id, error, coste.
- ``plan.json``   — plan validado vigente (trabajador, operación ``plan``).
- ``plan_meta.json`` — origen del plan (receta o planificador), bloqueos, coste.
- ``result.json`` — resumen de la última ejecución (trabajador, operación ``run``).
- ``worker.log``  — salida estándar del trabajador (actividad legible).
- ``abort``       — bandera: el operador pidió detener la ejecución.

Las ejecuciones viven en ``runs/<run_id>/`` como las de ``main.py``.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = Path(os.environ.get("RPA_WEB_DIR", ROOT / ".rpa" / "web"))
JOBS_DIR = WEB_DIR / "jobs"
RUNS_DIR = Path(os.environ.get("RPA_WEB_RUNS_DIR", ROOT / "runs"))
RECIPES_DIR = ROOT / ".rpa" / "recipes"
WEB_ANSWERS = "web_answers.jsonl"
JOB_ID = re.compile(r"^[a-z0-9]{8,32}$")
RUN_ID = re.compile(r"^[A-Za-z0-9_-]{6,80}$")
FINAL = {"completed", "failed", "blocked", "aborted", "plan_failed", "planned", "waiting"}


def now() -> float:
    return time.time()


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    """Escritura atómica: quien lee a la vez nunca ve un archivo a medias."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), "utf-8")
    tmp.replace(path)


def append_jsonl(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(data, ensure_ascii=False, default=str) + "\n")


def job_dir(job_id: str) -> Path:
    if not JOB_ID.fullmatch(job_id or ""):
        raise ValueError("Identificador de robot no válido.")
    return JOBS_DIR / job_id


def run_dir(run_id: str) -> Path:
    if not RUN_ID.fullmatch(run_id or ""):
        raise ValueError("Identificador de ejecución no válido.")
    return RUNS_DIR / run_id


def preview(value: Any, limit: int = 400) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# Plan: recuento para el chat (el dibujo lo hace el navegador)
# ---------------------------------------------------------------------------
def _walk(tasks: list[dict]) -> list[dict]:
    found: list[dict] = []
    for task in tasks or []:
        found.append(task)
        kind = task.get("kind")
        if kind == "loop":
            found += _walk(task.get("get_transactions") or [])
            found += _walk(task.get("body") or [])
        elif kind == "conditional":
            for case in task.get("cases") or []:
                found += _walk(case.get("tasks") or [])
            if task.get("default_case"):
                found += _walk(task["default_case"].get("tasks") or [])
    return found


def plan_stats(plan: dict) -> dict:
    tasks = _walk(plan.get("tasks") or [])
    simple = [t for t in tasks if t.get("kind") == "simple"]
    return {
        "steps": len(simple),
        "without_ai": sum(1 for t in simple if t.get("agent") == "transform"),
        "conditions": sum(1 for t in tasks if t.get("kind") == "conditional"),
        "loops": sum(1 for t in tasks if t.get("kind") == "loop"),
        "human": sum(1 for t in tasks if t.get("kind") == "human"),
        "events": sum(1 for t in tasks if t.get("kind") == "event_wait"),
        "agents": sorted({t["agent"] for t in simple if t.get("agent")}),
    }


# ---------------------------------------------------------------------------
# Eventos del motor: versión ligera para la web
# ---------------------------------------------------------------------------
HIDDEN_EVENTS = {"MODEL_START", "MODEL_END", "MODEL_HTTP_START", "MODEL_HTTP_END", "TRACEBACK", "TOOL_START"}
EVENT_FIELDS = ("code", "level", "message", "timestamp", "task_id", "task_path", "agent_id", "attempt",
                "index", "total", "case", "is_default", "duration_s", "name", "error", "result",
                "next_attempt", "max_attempts", "error_type")


def slim_event(event: dict) -> dict | None:
    if event.get("code") in HIDDEN_EVENTS:
        return None
    out = {}
    for key in EVENT_FIELDS:
        if key in event and event[key] not in (None, ""):
            value = event[key]
            out[key] = preview(value, 600) if key in {"message", "error", "result"} else value
    return out


def read_events(run_id: str, offset: int = 0, limit: int = 2000) -> tuple[list[dict], int]:
    """Eventos nuevos desde ``offset`` (bytes) y el nuevo desplazamiento."""
    path = run_dir(run_id) / "events.jsonl"
    try:
        size = path.stat().st_size
    except OSError:
        return [], offset
    if size < offset:
        offset = 0
    events: list[dict] = []
    with path.open("rb") as handle:
        handle.seek(offset)
        data = handle.read(4 * 1024 * 1024)
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    for line in data[: end + 1].splitlines():
        try:
            slim = slim_event(json.loads(line))
        except ValueError:
            continue
        if slim:
            events.append(slim)
    return events[-limit:], offset + end + 1


def run_cost(run_id: str | None) -> float:
    if not run_id:
        return 0.0
    total = 0.0
    try:
        with (run_dir(run_id) / "cost.jsonl").open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("kind") == "llm":
                    total += float(row.get("cost_usd") or 0)
    except (OSError, ValueError):
        pass
    return round(total, 4)


def tail_text(path: Path, offset: int = 0, max_bytes: int = 200_000) -> tuple[str, int]:
    try:
        size = path.stat().st_size
    except OSError:
        return "", offset
    if size < offset:
        offset = 0
    if size - offset > max_bytes:
        offset = size - max_bytes
    with path.open("rb") as handle:
        handle.seek(offset)
        data = handle.read()
    end = data.rfind(b"\n")
    if end < 0:
        return "", offset
    return data[: end + 1].decode("utf-8", "replace"), offset + end + 1


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return False
    try:  # un proceso zombi (terminado sin recoger) cuenta como muerto
        waited, _ = os.waitpid(int(pid), os.WNOHANG)
        return waited == 0
    except ChildProcessError:
        return True
    except OSError:
        return True


# ---------------------------------------------------------------------------
# Resumen de una ejecución: llamadas a la IA, coste, agentes, herramientas y pasos
# ---------------------------------------------------------------------------
# Modos de prueba, de más barato a más caro. Precio orientativo en USD por millón de tokens de
# entrada/salida en OpenRouter (dic-2026); todos aceptan herramientas e imágenes.
MODES = {
    "none": {"label": "Sin IA", "model": None},
    "tiny": {"label": "IA mínima", "model": "qwen/qwen4-35b-a3b", "price": (0.024, 0.144)},
    "cheap": {"label": "IA muy barata", "model": "deepseek/deepseek-v4.1-flash-1017", "price": (0.045, 0.25)},
    "small": {"label": "IA económica", "model": "openai/gpt-6-luna", "price": (0.10, 0.50)},
    "large": {"label": "IA potente", "model": "openai/gpt-6-sol", "price": (2.0, 10.0)},
}


def _jsonl(path: Path) -> list[dict]:
    rows = []
    try:
        with Path(path).open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


def run_usage(run_id: str | None) -> dict:
    """Recuento ligero para la lista de ejecuciones: llamadas a la IA, tokens y coste."""
    usage = {"llm_calls": 0, "tool_calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
    if not run_id:
        return usage
    try:
        rows = _jsonl(run_dir(run_id) / "cost.jsonl")
    except ValueError:
        return usage
    for row in rows:
        if row.get("kind") == "llm":
            usage["llm_calls"] += 1
            usage["input_tokens"] += int(row.get("input_tokens") or 0)
            usage["output_tokens"] += int(row.get("output_tokens") or 0)
            usage["cost_usd"] += float(row.get("cost_usd") or 0)
        elif row.get("kind") == "tool":
            usage["tool_calls"] += 1
    usage["cost_usd"] = round(usage["cost_usd"], 4)
    return usage


def run_summary(run_id: str) -> dict:
    """Qué hizo una ejecución, contado para una persona (la web lo dibuja)."""
    base = run_dir(run_id)
    rows = _jsonl(base / "cost.jsonl")
    events = _jsonl(base / "events.jsonl")
    plan = read_json(base / "plan.json", {}) or {}
    titles = {t.get("id"): t.get("title") for t in _walk(plan.get("tasks") or [])}
    kinds = {t.get("id"): t.get("kind") for t in _walk(plan.get("tasks") or [])}
    usage = run_usage(run_id)
    agents: dict[str, dict] = {}
    tools: dict[str, dict] = {}
    per_task_llm: dict[str, int] = {}
    models: set[str] = set()
    for row in rows:
        agent = row.get("agent_id") or "?"
        entry = agents.setdefault(agent, {"agent": agent, "llm_calls": 0, "tool_calls": 0, "cost_usd": 0.0,
                                          "models": set()})
        if row.get("kind") == "llm":
            entry["llm_calls"] += 1
            entry["cost_usd"] += float(row.get("cost_usd") or 0)
            if row.get("model"):
                entry["models"].add(row["model"])
                models.add(row["model"])
            task = row.get("task_id")
            if task:
                per_task_llm[task] = per_task_llm.get(task, 0) + 1
        elif row.get("kind") == "tool":
            entry["tool_calls"] += 1
            name = row.get("name") or "?"
            tool = tools.setdefault(name, {"name": name, "calls": 0, "errors": 0, "agent": agent})
            tool["calls"] += 1
            tool["errors"] += 1 if row.get("error") else 0
    steps: dict[str, dict] = {}
    order: list[str] = []
    first = last = None
    for event in events:
        stamp = event.get("timestamp")
        if stamp:
            first = first or stamp
            last = stamp
        task = event.get("task_id")
        code = event.get("code")
        if not task or code not in {"TASK_START", "TASK_END", "TASK_ERROR", "ITERATION_START", "BRANCH_SELECTED"}:
            continue
        if task not in steps:
            order.append(task)
            steps[task] = {"task_id": task, "title": titles.get(task) or event.get("message") or task,
                           "kind": kinds.get(task) or event.get("kind"), "agent": event.get("agent_id"),
                           "runs": 0, "errors": 0, "duration_s": 0.0, "result": None, "error": None,
                           "iterations": None}
        step = steps[task]
        if code == "TASK_END":
            step["runs"] += 1
            step["duration_s"] += float(event.get("duration_s") or 0)
            result = event.get("result")
            if step["kind"] == "conditional" and isinstance(result, dict) and "case" in result:
                case = result.get("case")
                step["result"] = ("Se cumplió" if case is True else "No se cumplió" if case is False
                                  else "Otro caso" if result.get("is_default") else f"Caso {preview(case, 80)}")
            elif result is not None:
                step["result"] = preview(result, 500)
        elif code == "TASK_ERROR":
            step["errors"] += 1
            step["error"] = preview(event.get("message") or event.get("error") or "", 400)
        elif code == "ITERATION_START":
            step["iterations"] = event.get("total")
        elif code == "BRANCH_SELECTED":
            step["runs"] += 1
            case = event.get("case")
            step["result"] = ("Otro caso" if str(event.get("is_default")).lower() == "true" else
                              "Se cumplió" if case in (True, "true", "True") else
                              "No se cumplió" if case in (False, "false", "False") else f"Caso {preview(case, 80)}")
    for task, step in steps.items():
        step["llm_calls"] = per_task_llm.get(task, 0)
        step["duration_s"] = round(step["duration_s"], 1)
    status = "running"
    for event in reversed(events):
        if event.get("code") in {"WORKFLOW_END", "WORKFLOW_ABORTED", "WORKFLOW_FAILED"}:
            status = {"WORKFLOW_END": "completed", "WORKFLOW_ABORTED": "aborted"}.get(event["code"], "failed")
            break
    for entry in agents.values():
        entry["models"] = sorted(entry["models"])
        entry["cost_usd"] = round(entry["cost_usd"], 4)
    return {
        "run_id": run_id, "objective": plan.get("objective"), "status": status, "started": first, "ended": last,
        **usage, "models": sorted(models),
        "agents": sorted(agents.values(), key=lambda a: (-a["llm_calls"], -a["tool_calls"])),
        "tools": sorted(tools.values(), key=lambda t: -t["calls"]),
        "steps": [steps[task] for task in order],
    }


# ---------------------------------------------------------------------------
# Resultado de una ejecución: archivos que generó y datos finales
# ---------------------------------------------------------------------------
OUTPUT_EXTENSIONS = ("xlsx", "xlsm", "xls", "csv", "tsv", "json", "pdf", "docx", "html", "txt", "md", "xml")
_PATH = re.compile(r"(/(?:[^\s\"'<>|*?:,;\]\[{}]|\\ )+?\.(?:" + "|".join(OUTPUT_EXTENSIONS) + r"))(?![\w.])", re.I)


def _stamp(text: str | None) -> float | None:
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except (TypeError, ValueError):
        return None


def run_files(run_id: str) -> list[dict]:
    """Archivos que escribió la ejecución: rutas citadas en sus eventos y registro que existen y
    se modificaron mientras corría (así no aparecen los archivos que solo leyó)."""
    base = run_dir(run_id)
    events = _jsonl(base / "events.jsonl")
    times = [t for t in (_stamp(e.get("timestamp")) for e in events) if t]
    if not times:
        return []
    start, end = min(times) - 5, max(times) + 120
    text = ""
    for name in ("events.jsonl", "execution.log"):
        try:
            text += (base / name).read_text("utf-8", errors="replace").replace("\\/", "/")
        except OSError:
            pass
    found: dict[str, dict] = {}
    for match in _PATH.finditer(text):
        raw = match.group(1).replace("\\ ", " ")
        path = Path(raw)
        key = str(path)
        if key in found or base in path.parents:
            continue
        try:
            info = path.stat()
        except OSError:
            continue
        if not path.is_file() or not start <= info.st_mtime <= end:
            continue
        found[key] = {"path": key, "name": path.name, "size": info.st_size, "modified": info.st_mtime,
                      "kind": path.suffix.lower().lstrip(".")}
    return sorted(found.values(), key=lambda f: f["modified"])


def run_outputs(run_id: str) -> dict | None:
    return read_json(run_dir(run_id) / "web_outputs.json")


def file_preview(path: Path, max_rows: int = 300) -> dict:
    """Vista de un archivo de resultado: tablas (CSV/Excel) por hoja, o texto."""
    kind = path.suffix.lower().lstrip(".")
    if kind in {"xlsx", "xlsm"}:
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=True, data_only=True)
        sheets = []
        try:
            for sheet in book.worksheets:
                rows, total = [], 0
                for row in sheet.iter_rows(values_only=True):
                    if all(v is None for v in row):
                        continue
                    total += 1
                    if len(rows) <= max_rows:
                        rows.append(["" if v is None else v if isinstance(v, (int, float)) else str(v) for v in row])
                width = max((len(r) for r in rows), default=0)
                while width and all(len(r) < width or r[width - 1] in ("", None) for r in rows):
                    width -= 1
                rows = [r[:width] for r in rows]
                sheets.append({"name": sheet.title, "header": rows[0] if rows else [], "rows": rows[1:max_rows + 1],
                               "total_rows": max(0, total - 1)})
        finally:
            book.close()
        return {"type": "table", "sheets": sheets}
    if kind in {"csv", "tsv"}:
        import csv
        raw = path.read_text("utf-8-sig", errors="replace")
        try:
            dialect = csv.Sniffer().sniff(raw[:5000], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel_tab if kind == "tsv" else csv.excel
        rows = list(csv.reader(raw.splitlines(), dialect))
        return {"type": "table", "sheets": [{"name": path.name, "header": rows[0] if rows else [],
                                             "rows": rows[1:max_rows + 1], "total_rows": max(0, len(rows) - 1)}]}
    if kind in {"json", "txt", "md", "xml", "html"}:
        text = path.read_text("utf-8", errors="replace")
        if kind == "json":
            try:
                text = json.dumps(json.loads(text), ensure_ascii=False, indent=1)
            except ValueError:
                pass
        return {"type": "text", "text": text[:200_000], "truncated": len(text) > 200_000}
    return {"type": "file"}
