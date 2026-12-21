"""Servidor web local del motor RPA (FastAPI + WebSocket).

Arranque: ``.venv/bin/python -m webapp`` → http://127.0.0.1:8765

- Solo escucha en 127.0.0.1: es una herramienta del Mac, sin usuarios ni contraseñas.
- Cada planificación o ejecución corre en un proceso trabajador aparte (``webapp.worker``):
  si el servidor se reinicia, la ejecución sigue y la web la vuelve a encontrar.
- Un solo trabajador a la vez (cola FIFO): el Chrome del robot (CDP 9223), el escritorio y
  las cuentas son compartidos, y dos ejecuciones simultáneas se pisarían.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from webapp.common import (JOBS_DIR, MODES, RECIPES_DIR, ROOT, RUNS_DIR, WEB_ANSWERS, WEB_DIR, append_jsonl, job_dir,
                           now, pid_alive, plan_stats, preview, read_events, read_json, run_cost, run_dir, run_summary,
                           run_usage, tail_text, write_json, run_files, run_outputs, file_preview)

STATIC = Path(__file__).resolve().parent / "static"
PYTHON = os.environ.get("RPA_WEB_PYTHON") or sys.executable
_lock = threading.RLock()


# ---------------------------------------------------------------------------
# Robots (jobs)
# ---------------------------------------------------------------------------
def _title(text: str) -> str:
    first = " ".join((text or "").split())
    return first if len(first) <= 70 else first[:69].rstrip() + "…"


def load_job(job_id: str) -> dict:
    data = read_json(job_dir(job_id) / "job.json")
    if not data:
        raise HTTPException(404, "No existe ese robot.")
    return data


def save_job(job: dict) -> None:
    job["updated_at"] = now()
    write_json(job_dir(job["id"]) / "job.json", job)


def add_message(job: dict, role: str, text: str, **extra) -> dict:
    message = {"id": secrets.token_hex(5), "role": role, "text": text, "at": now(), **extra}
    job.setdefault("messages", []).append(message)
    return message


def job_view(job_id: str, full: bool = True) -> dict:
    job = load_job(job_id)
    base = job_dir(job_id)
    state = read_json(base / "state.json", {}) or {}
    if state.get("status") == "running" and not pid_alive(state.get("pid")):
        state = {**state, "status": "failed" if state.get("op") != "plan" else "plan_failed",
                 "error": state.get("error") or {"type": "WorkerLost", "message": "El proceso trabajador terminó sin informar."}}
    view = {**job, "state": state, "meta": read_json(base / "plan_meta.json"), "result": read_json(base / "result.json")}
    # Resultados anteriores a las alternativas: se diagnostican al vuelo (no se reescribe job.json).
    last = next((m for m in reversed(view.get("messages") or []) if m.get("kind") == "result"), None)
    if last and "failure" not in last and view["result"]:
        last["failure"] = diagnose_failure(last.get("status"), view["result"], view["result"].get("error"))
    view["status"] = public_status(job, state)
    view["phase"] = job.get("phase") or "design"
    view["runs"] = [{"phase": "design", "mode": "design", **run} for run in job.get("runs") or []]
    first_ok = next((run for run in view["runs"] if run.get("status") == "completed"), None)
    view["first_success"] = first_ok.get("run_id") if first_ok else None
    view["plan_at"] = _plan_at(job)
    view["plan_validated"] = _plan_validated(job)
    if full:
        view["plan"] = read_json(base / "plan.json")
        view["recording"] = _recording_view(job, view["plan"])
        recorded = [step["id"] for step in view["recording"]["steps"] if step["status"] == "recorded"]
        if recorded and isinstance(view.get("meta"), dict) and isinstance(view["meta"].get("stats"), dict):
            # Un paso con IA grabado se repite sin modelo: cuenta como «sin IA».
            stats = dict(view["meta"]["stats"])
            stats["without_ai"] = (stats.get("without_ai") or 0) + len(recorded)
            stats["recorded"] = recorded
            view["meta"] = {**view["meta"], "stats": stats}
    else:
        view.pop("messages", None)
        view["last_message"] = (job.get("messages") or [{}])[-1].get("text", "")
    return view


def _recordable_run(job: dict, plan: dict | None) -> str | None:
    """La última ejecución completa con el plan actual que dejó traza para grabarla."""
    from webapp import recorder
    if not plan:
        return None
    current = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    for run in reversed(job.get("runs") or []):
        if run.get("status") != "completed" or not recorder.has_trace(run["run_id"]):
            continue
        before = read_json(run_dir(run["run_id"]) / "plan.json")
        if before is not None and json.dumps(before, ensure_ascii=False, sort_keys=True,
                                             separators=(",", ":")) == current:
            return run["run_id"]
    return None


def _recording_view(job: dict, plan: dict | None) -> dict:
    from webapp import recorder
    view = recorder.status(job["id"], plan)
    running = view.get("running")
    proc = _RECORDERS.get(job["id"])
    if proc is not None and proc.poll() is not None:
        _RECORDERS.pop(job["id"], None)
    if running and (not pid_alive(running.get("pid")) or (proc is not None and proc.poll() is not None)):
        view["running"] = None
    view["error"] = recorder.load(job["id"]).get("error")
    view["source_run"] = _recordable_run(job, plan)
    return view


def _plan_at(job: dict) -> float:
    """Cuándo se preparó el plan vigente (las ejecuciones anteriores eran de otro plan)."""
    plans = [m.get("at") or 0 for m in job.get("messages") or [] if m.get("kind") == "plan"]
    return max(plans) if plans else 0


def _plan_validated(job: dict) -> bool:
    """El plan vigente ha funcionado de principio a fin al menos una vez."""
    since = _plan_at(job)
    return any(run.get("status") == "completed" and (run.get("started_at") or 0) >= since
               for run in job.get("runs") or [])


def public_status(job: dict, state: dict) -> str:
    if job.get("queued"):
        return "queued"
    if job.get("scheduled"):
        return "scheduled"
    status = state.get("status")
    if status == "running":
        if state.get("op") == "plan":
            return "planning"
        return "waiting" if _pending_for_run(state.get("run_id")) else "running"
    return status or "draft"


def list_jobs() -> list[dict]:
    jobs = []
    if JOBS_DIR.exists():
        for path in JOBS_DIR.iterdir():
            if (path / "job.json").exists():
                try:
                    jobs.append(job_view(path.name, full=False))
                except Exception:
                    continue
    return sorted(jobs, key=lambda job: job.get("updated_at", 0), reverse=True)


# ---------------------------------------------------------------------------
# Cola de trabajadores
# ---------------------------------------------------------------------------
class Scheduler:
    def __init__(self):
        self.procs: dict[str, subprocess.Popen] = {}

    def active(self) -> str | None:
        """Robot con un trabajador vivo (lanzado por este servidor o por uno anterior)."""
        for proc_job, proc in list(self.procs.items()):
            if proc.poll() is not None:
                self.procs.pop(proc_job, None)
        if not JOBS_DIR.exists():
            return None
        for path in JOBS_DIR.iterdir():
            state = read_json(path / "state.json", {}) or {}
            if state.get("status") == "running" and pid_alive(state.get("pid")):
                return path.name
        for proc_job in self.procs:
            return proc_job
        return None

    def enqueue(self, job: dict, op: str) -> None:
        job["queued"] = {"op": op, "at": now()}
        save_job(job)
        self.tick()

    def tick(self) -> None:
        with _lock:
            self._acknowledge()
            if self.active():
                return
            queued = []
            if JOBS_DIR.exists():
                for path in JOBS_DIR.iterdir():
                    job = read_json(path / "job.json")
                    if job and job.get("scheduled") and not job.get("queued") and job["scheduled"]["at"] <= now():
                        job["queued"] = {"op": job["scheduled"]["op"], "at": now()}
                        job["scheduled"] = None
                        add_message(job, "bot", "Es la hora: reintento el paso que falló.", kind="running")
                        save_job(job)
                    if job and job.get("queued"):
                        queued.append(job)
            if not queued:
                return
            job = min(queued, key=lambda item: item["queued"]["at"])
            self.launch(job, job["queued"]["op"])

    def launch(self, job: dict, op: str) -> None:
        base = job_dir(job["id"])
        (base / "abort").unlink(missing_ok=True)
        log = (base / "worker.log").open("a", encoding="utf-8")
        log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} · {op} =====\n")
        log.flush()
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        proc = subprocess.Popen([PYTHON, "-u", "-m", "webapp.worker", job["id"], op], cwd=str(ROOT),
                                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                                start_new_session=True)
        log.close()
        self.procs[job["id"]] = proc
        write_json(base / "state.json", {"op": op, "status": "running", "phase": "starting", "pid": proc.pid,
                                         "started_at": now()})
        job["queued"] = None
        job["acknowledged"] = None
        if op != "plan":
            job.setdefault("runs", [])
        save_job(job)

    def _acknowledge(self) -> None:
        """Cuando un trabajador termina, deja su resultado en la conversación (una vez)."""
        if not JOBS_DIR.exists():
            return
        for path in JOBS_DIR.iterdir():
            job = read_json(path / "job.json")
            state = read_json(path / "state.json", {}) or {}
            if not job or not state.get("started_at"):
                continue
            if job.get("acknowledged") == state.get("started_at"):
                continue
            running = state.get("status") == "running"
            if running and pid_alive(state.get("pid")):
                self._note_run(job, state)
                continue
            if running:  # murió sin informar (o lo cortó el operador)
                stopped = (path / "abort").exists()
                state = {**state, "status": ("aborted" if stopped else "failed") if state.get("op") != "plan" else "plan_failed",
                         "error": {"type": "Stopped" if stopped else "WorkerLost",
                                   "message": "Detenido por el operador." if stopped else
                                   "El proceso trabajador terminó sin informar."}}
                write_json(path / "state.json", state)
            job["acknowledged"] = state["started_at"]
            self._conclude(job, state)
            save_job(job)

    @staticmethod
    def _note_run(job: dict, state: dict) -> None:
        run_id = state.get("run_id")
        if run_id and all(run.get("run_id") != run_id for run in job.get("runs", [])):
            options = job.get("run_options") or {}
            job.setdefault("runs", []).append({"run_id": run_id, "started_at": state.get("started_at"),
                                               "phase": options.get("phase", "design"),
                                               "mode": options.get("mode", "design")})
            save_job(job)

    def _conclude(self, job: dict, state: dict) -> None:
        base = job_dir(job["id"])
        status = state.get("status")
        error = (state.get("error") or {})
        if state.get("op") == "plan":
            if status == "planned":
                meta = read_json(base / "plan_meta.json", {}) or {}
                stats = meta.get("stats") or {}
                origin = ("He reutilizado la receta guardada de esta petición, sin planificador."
                          if meta.get("source") == "recipe" else "He preparado el plan y lo he dibujado a la derecha.")
                add_message(job, "bot", origin, kind="plan", stats=stats, blockers=meta.get("blockers") or [],
                            objective=meta.get("objective"), cost_usd=meta.get("cost_usd"))
            else:
                add_message(job, "bot", "No he podido preparar un plan válido. "
                            + preview(error.get("message") or "Error desconocido.", 900)
                            + " Puedes reformular la petición o añadir detalles.", kind="error")
            return
        self._note_run(job, state)
        result = read_json(base / "result.json", {}) or {}
        run_id = result.get("run_id") or state.get("run_id")
        for run in job.get("runs", []):
            if run.get("run_id") == run_id:
                run.update(status=status, ended_at=state.get("ended_at"), cost_usd=result.get("cost_usd"),
                           duration_s=result.get("duration_s"), llm_calls=run_usage(run_id)["llm_calls"],
                           error=preview((result.get("error") or error or {}).get("message") or "", 300)
                           if status != "completed" else None)
        error = error or result.get("error") or {}
        failure = diagnose_failure(status, result, error)
        lesson = _lesson(job, failure)
        if lesson and lesson not in job.setdefault("lessons", []):
            job["lessons"].append(lesson)
        add_message(job, "bot", _result_text(status, result, error), kind="result", status=status, run_id=run_id,
                    outputs=result.get("outputs") or {}, cost_usd=result.get("cost_usd"),
                    duration_s=result.get("duration_s"), recipe_saved=result.get("recipe_saved"),
                    failure=failure)
        if status == "completed" and any(run.get("run_id") == run_id and run.get("phase", "design") == "design"
                                         for run in job.get("runs", [])):
            completed = sum(1 for run in job["runs"] if run.get("status") == "completed")
            add_message(job, "bot", ("¡Primera ejecución completa de principio a fin! " if completed == 1 else
                                     "Otra ejecución completa de principio a fin. ")
                        + "Te he preparado un resumen de lo que ha hecho: llamadas a la IA, coste, agentes y "
                          "herramientas. Cuando te encaje, pasa a la fase de pruebas.", kind="summary", run_id=run_id)


def _result_text(status: str, result: dict, error: dict) -> str:
    if status == "completed":
        text = "Ejecución completada."
        if result.get("recipe_saved"):
            text += " La he guardado como receta: la próxima vez irá sin planificador."
        return text
    if status == "aborted":
        return "Ejecución detenida a petición tuya. Los efectos externos ya hechos no se deshacen."
    if status == "waiting":
        wait = result.get("wait") or {}
        return f"La ejecución está en pausa esperando: {wait.get('title') or wait.get('task_id') or 'un evento'}."
    message = error.get("message") if isinstance(error, dict) else str(error or "")
    text = f"No he podido terminar: {preview(message or 'error sin detalle', 900)}\n\n"
    if _block_word(message):
        text += ("Es una comprobación de seguridad de la web (captcha o anti-bot). En webs de terceros el robot no "
                 "la resuelve ni la esquiva por su cuenta, y eso no se puede autorizar desde el chat; sí puedes "
                 "resolverla tú a mano o pedirme que busque otra vía que no pase por esas páginas.\n\n")
    return text + "Lo ya conseguido está en «Resultados de las tareas». Elige cómo seguir:"


# ---------------------------------------------------------------------------
# Alternativas ante un fallo: nunca solo "failed"
# ---------------------------------------------------------------------------
_BLOCK_WORDS = ("captcha", "anti-bot", "antibot", "bloqueo", "bloquead", "access denied", "acceso denegado",
                "http 403", "error 403", "http 429", "too many requests", "demasiadas peticiones", "verifica que eres",
                "no eres un robot", "not a robot",
                "cloudflare", "login", "iniciar sesión", "inicio de sesión", "credencial")
_URL = re.compile(r"https?://[^\s\"'<>»)]+")


def _block_word(text: str | None) -> str | None:
    lowered = (text or "").lower()
    return next((word for word in _BLOCK_WORDS if word in lowered), None)


# Peticiones del chat que piden saltarse una protección de la web. No se pasan al planificador
# (no puede cumplirlas y solo lo confunden): se contestan en el chat con las alternativas reales.
_OVERRIDE = re.compile(
    r"\b(autoriz\w*|permit\w*|habilit\w*)\b.{0,40}\b(dominio|captchas?|hcaptcha|recaptcha|anti-?bot)\b"
    r"|\b(resuelv\w*|resolver|salt\w*|evit\w*|esquiv\w*|elud\w*|bypass\w*|burl\w*|quit\w*|ignor\w*|pas\w* de)\b"
    r".{0,30}\b(captchas?|hcaptcha|recaptcha|anti-?bots?|robots(\.txt)?|cloudflare)\b",
    re.IGNORECASE)
_NEGATION = re.compile(r"\b(no|sin|nunca|jam[aá]s|ni)\b[^.;\n]{0,15}$", re.IGNORECASE)


def protection_override(text: str) -> bool:
    """¿Pide el texto saltarse o autorizar una protección de la web? «no eludas el captcha» no cuenta."""
    text = text or ""
    return any(not _NEGATION.search(text[:match.start()]) for match in _OVERRIDE.finditer(text))


def compose_request(job: dict) -> str:
    """Petición para el planificador: original + indicaciones del chat + lo aprendido de fallos anteriores."""
    request = job["original_request"]
    adjustments = [item for item in job.get("adjustments") or [] if not protection_override(item)]
    if adjustments:
        request += "\n\nIndicaciones adicionales del usuario:\n" + "\n".join(f"- {item}" for item in adjustments)
    lessons = job.get("lessons") or []
    if lessons:
        request += ("\n\nLo aprendido en ejecuciones anteriores (el plan nuevo debe tenerlo en cuenta):\n"
                    + "\n".join(f"- {item}" for item in lessons))
    return request


def _lesson(job: dict, failure: dict | None) -> str | None:
    """Un bloqueo de la web es un hecho del sitio, no del plan: se recuerda para los planes siguientes."""
    if failure and "robots.txt" in (failure.get("message") or "").lower():
        where = f" (por ejemplo {failure['url']})" if failure.get("url") else ""
        return (f"robots.txt del sitio no permite al scraper descargar las páginas que necesitaba el paso "
                f"«{failure.get('task_id')}»{where}. No asignes scraper a esas páginas: usa browser.")
    if not failure or not failure.get("block"):
        return None
    plan = read_json(job_dir(job["id"]) / "plan.json") or read_json(job_dir(job["id"]) / "plan.prev.json") or {}
    from webapp.common import _walk
    title = next((t.get("title") for t in _walk(plan.get("tasks") or []) if t.get("id") == failure.get("task_id")),
                 failure.get("task_id"))
    where = f" (por ejemplo {failure['url']})" if failure.get("url") else ""
    return (f"El paso «{title}» quedó bloqueado por una comprobación de seguridad de la web "
            f"({failure['block']}) al abrir páginas de ese tipo{where}. No planifiques visitas a ese tipo de página: "
            "obtén los datos de páginas que sí cargaron (por ejemplo, el listado o los resultados de búsqueda) "
            "o reduce las visitas. No intentes resolver ni eludir captchas o comprobaciones anti-bot.")


def _texts(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _texts(item)]
    if isinstance(value, list):
        return [text for item in value for text in _texts(item)]
    return []


def diagnose_failure(status: str, result: dict, error) -> dict | None:
    """Qué falló, si parece un bloqueo de la web, qué datos ya hay y qué alternativas tiene la persona.

    Determinista: solo mira el estado, el error y las salidas que el motor ya guardó."""
    if status not in {"failed", "blocked"}:
        return None
    error = error if isinstance(error, dict) else {"message": str(error or "")}
    texts = _texts(error)
    joined = " ".join(texts).lower()
    block = _block_word(joined)
    urls = [url for text in texts for url in _URL.findall(text)]
    if not urls:  # la página bloqueada suele ser una de las que el robot ya tenía delante
        urls = [url for value in (result.get("outputs") or {}).values() for url in _URL.findall(str(value))]
    done = [key for key, value in (result.get("outputs") or {}).items() if value not in (None, "", "null")]
    options = []
    if block:
        options.append({"act": "human_unblock", "label": "Lo resuelvo yo en el Chrome del robot y continúa",
                        "help": "Abro la página bloqueada en el Chrome del robot; resuelves la comprobación a mano y el robot sigue desde ese paso."})
    options.append({"act": "replan_alternative", "label": "Buscar otra vía",
                    "help": "Vuelvo a planificar sabiendo dónde falló, para llegar al mismo resultado por otro camino."})
    options.append({"act": "later", "label": "Reintentar en 30 min",
                    "help": "Reintento el mismo paso más tarde; los bloqueos por exceso de visitas suelen pasar solos."})
    options.append({"act": "resume", "label": "Reintentar ahora", "help": "Repite el paso que falló."})
    return {"task_id": error.get("task_id"), "agent_id": error.get("agent_id"),
            "message": preview(error.get("message") or "", 600), "block": block,
            "url": urls[0] if urls else None, "completed_outputs": done, "options": options}


def _alternative_instruction(job: dict) -> str | None:
    last = next((m for m in reversed(job.get("messages") or []) if m.get("kind") == "result"), None)
    failure = (last or {}).get("failure")
    if not failure:
        return None
    plan = read_json(job_dir(job["id"]) / "plan.json") or read_json(job_dir(job["id"]) / "plan.prev.json") or {}
    from webapp.common import _walk
    title = next((t.get("title") for t in _walk(plan.get("tasks") or []) if t.get("id") == failure.get("task_id")),
                 failure.get("task_id"))
    text = (f"La ejecución anterior falló en el paso «{title}»: {failure.get('message')} "
            "Busca otra vía para conseguir el mismo resultado que no dependa de ese punto")
    if failure.get("block"):
        text += (" (por ejemplo, obtener los datos de páginas que ya se pudieron leer, como el listado, "
                 "o reducir las visitas); no intentes eludir captchas ni comprobaciones anti-bot")
    return text + "."


scheduler = Scheduler()


# ---------------------------------------------------------------------------
# Validaciones humanas
# ---------------------------------------------------------------------------
def _run_ids_with_requests() -> list[str]:
    if not RUNS_DIR.exists():
        return []
    paths = sorted(RUNS_DIR.glob("*/human_requests.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    return [path.parent.name for path in paths[:300]]


def _job_for_run(run_id: str) -> dict | None:
    if not JOBS_DIR.exists():
        return None
    for path in JOBS_DIR.iterdir():
        job = read_json(path / "job.json") or {}
        state = read_json(path / "state.json", {}) or {}
        if state.get("run_id") == run_id or any(r.get("run_id") == run_id for r in job.get("runs", [])):
            return {"id": job.get("id"), "title": job.get("title")}
    return None


def _pending_for_run(run_id: str | None) -> list[dict]:
    if not run_id:
        return []
    journal = read_json(run_dir(run_id) / "human_requests.json", {}) or {}
    return [item for item in journal.values() if item.get("channel") == "web" and not item.get("outcome")]


def validations() -> dict:
    pending, history = [], []
    live_runs = set()
    if JOBS_DIR.exists():
        for path in JOBS_DIR.iterdir():
            state = read_json(path / "state.json", {}) or {}
            if state.get("status") == "running" and state.get("run_id") and pid_alive(state.get("pid")):
                live_runs.add(state["run_id"])
    for run_id in _run_ids_with_requests():
        journal = read_json(run_dir(run_id) / "human_requests.json", {}) or {}
        invalid = {}
        for line in (run_dir(run_id) / "web_invalid.jsonl").read_text("utf-8").splitlines() if (
                run_dir(run_id) / "web_invalid.jsonl").exists() else []:
            try:
                row = json.loads(line)
                invalid[row.get("token")] = row.get("reason")
            except ValueError:
                pass
        repeated = {}
        try:
            for line in (run_dir(run_id) / WEB_ANSWERS).read_text("utf-8").splitlines():
                row = json.loads(line)
                if row.get("repeated_from"):
                    repeated[row.get("token")] = row["repeated_from"]
        except (OSError, ValueError):
            pass
        job = None
        for key, item in journal.items():
            job = job or _job_for_run(run_id) or {}
            entry = {"run_id": run_id, "key": key, "job": job, **{k: item.get(k) for k in (
                "channel", "token", "sent_at", "answered_at", "outcome", "response", "title", "instructions",
                "expected_results", "inputs_preview", "fields", "approval_field", "output_type", "deadline",
                "help", "assignee", "task_id")}}
            entry["title"] = entry.get("title") or item.get("subject") or entry.get("task_id") or key
            entry["invalid"] = invalid.get(item.get("token"))
            entry["repeated"] = bool(repeated.get(item.get("token")))
            if not item.get("outcome") and run_id in live_runs:
                entry["answerable"] = item.get("channel") == "web"
                pending.append(entry)
            else:
                if not item.get("outcome"):
                    entry["outcome"] = "sin respuesta (ejecución terminada)"
                history.append(entry)
    return {"pending": pending, "history": history[:200]}


# ---------------------------------------------------------------------------
# Recetas
# ---------------------------------------------------------------------------
def recipes() -> list[dict]:
    rows = []
    for path in sorted(RECIPES_DIR.glob("*.json")) if RECIPES_DIR.exists() else []:
        data = read_json(path) or {}
        if not data.get("plan"):
            continue
        rows.append({"key": data.get("key"), "request": data.get("request"), "uses": data.get("uses", 0),
                     "successes": data.get("successes", 0), "retired": data.get("retired", False),
                     "retired_reason": data.get("retired_reason"), "updated_at": data.get("updated_at"),
                     "created_at": data.get("created_at"), "stats": plan_stats(data["plan"]),
                     "objective": data["plan"].get("objective")})
    return sorted(rows, key=lambda row: row.get("updated_at") or "", reverse=True)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
class TextIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


class AnswerIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


app = FastAPI(title="RPA Agent · estudio local", docs_url="/api/docs", redoc_url=None)


@app.middleware("http")
async def _no_cache_static(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"  # revalida: tras actualizar la web no hace falta forzar recarga
    return response


def _scheduler_lock():
    """Solo un proceso servidor lanza trabajos: si quedara otro vivo, no duplica ejecuciones."""
    from toolset.file_lock import lock_file
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(WEB_DIR / "scheduler.lock", "w")
    try:
        lock_file(handle, blocking=False)
    except OSError:
        handle.close()
        return None
    return handle


@app.on_event("startup")
async def _start_loop() -> None:
    async def loop():
        lock = None
        while True:
            try:
                lock = lock or _scheduler_lock()
                if lock:
                    await asyncio.to_thread(scheduler.tick)
            except Exception as exc:  # la cola nunca debe parar el servidor
                print(f"[cola] {exc}", file=sys.stderr)
            await asyncio.sleep(1.0)
    asyncio.create_task(loop())


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "active": scheduler.active(), "root": str(ROOT)}


@app.get("/api/jobs")
def api_jobs() -> list[dict]:
    return list_jobs()


@app.post("/api/jobs")
def api_create(body: TextIn) -> dict:
    job_id = secrets.token_hex(6)
    job = {"id": job_id, "title": _title(body.text), "created_at": now(), "request": body.text.strip(),
           "original_request": body.text.strip(), "adjustments": [], "messages": [], "runs": []}
    add_message(job, "user", body.text.strip())
    add_message(job, "bot", "Recibido. Reviso las fuentes que nombras y preparo el plan; lo verás como flujograma.")
    job_dir(job_id).mkdir(parents=True, exist_ok=True)
    scheduler.enqueue(job, "plan")
    return job_view(job_id)


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str) -> dict:
    return job_view(job_id)


def _busy(job_id: str) -> bool:
    job = load_job(job_id)
    state = read_json(job_dir(job_id) / "state.json", {}) or {}
    return bool(job.get("queued")) or (state.get("status") == "running" and pid_alive(state.get("pid")))


@app.post("/api/jobs/{job_id}/messages")
def api_message(job_id: str, body: TextIn) -> dict:
    """Un mensaje en el chat ajusta la petición y vuelve a planificar."""
    with _lock:
        if _busy(job_id):
            raise HTTPException(409, "El robot está trabajando; espera a que termine o detenlo.")
        job = load_job(job_id)
        job["scheduled"] = None  # un plan nuevo no puede reanudar la ejecución del anterior
        job["awaiting_unblock"] = None
        text = body.text.strip()
        add_message(job, "user", text)
        if protection_override(text):
            # No se replanifica: el planificador no puede autorizar ni saltarse protecciones de una web.
            last = next((m for m in reversed(job.get("messages") or []) if m.get("kind") == "result"), None)
            failure = (last or {}).get("failure") if (last or {}).get("status") in {"failed", "blocked"} else None
            extra = {"kind": "result", "status": last.get("status"), "run_id": last.get("run_id"),
                     "failure": failure} if failure else {}
            add_message(job, "bot",
                        "Eso no lo puedo hacer: el robot no resuelve ni esquiva captchas, comprobaciones anti-bot "
                        "ni robots.txt de webs de terceros, y no hay forma de autorizarlo desde aquí. "
                        + ("Lo que sí puedo hacer:" if failure else
                           "Si una web te bloquea, puedes resolver la comprobación tú en el Chrome del robot o "
                           "pedirme otra vía que no pase por esas páginas."), **extra)
            save_job(job)
            return job_view(job_id)
        job.setdefault("adjustments", []).append(text)
        job["request"] = compose_request(job)
        if (job.get("phase") or "design") != "design":
            job["phase"] = "design"
            add_message(job, "bot", "Como cambia lo que hace el robot, vuelve a la fase de diseño: las pruebas "
                        "anteriores eran del robot sin este cambio.")
        add_message(job, "bot", "Entendido. Vuelvo a planificar con tus indicaciones.")
        # El plan anterior ya no responde a la petición: no se puede ejecutar por error si la
        # nueva planificación falla o se detiene (se conserva como .prev para consultarlo).
        base = job_dir(job_id)
        for name in ("plan.json", "plan_meta.json"):
            if (base / name).exists():
                (base / name).replace(base / name.replace(".json", ".prev.json"))
        scheduler.enqueue(job, "plan")
    return job_view(job_id)


@app.post("/api/jobs/{job_id}/run")
def api_run(job_id: str) -> dict:
    with _lock:
        if _busy(job_id):
            raise HTTPException(409, "El robot ya está trabajando.")
        if not (job_dir(job_id) / "plan.json").exists():
            raise HTTPException(409, "Todavía no hay plan.")
        job = load_job(job_id)
        job["phase"] = "design" if (job.get("phase") or "design") == "design" else job["phase"]
        job["run_options"] = {"phase": "design", "mode": "design"}
        add_message(job, "bot", "Ejecutando. Sigue el progreso en el flujograma; si hace falta tu validación te la pediré aquí y en Validaciones.", kind="running")
        scheduler.enqueue(job, "run")
    return job_view(job_id)


@app.post("/api/jobs/{job_id}/resume")
def api_resume(job_id: str) -> dict:
    with _lock:
        if _busy(job_id):
            raise HTTPException(409, "El robot ya está trabajando.")
        result = read_json(job_dir(job_id) / "result.json", {}) or {}
        if result.get("status") not in {"failed", "waiting", "blocked"}:
            raise HTTPException(409, "Solo se puede continuar una ejecución fallida, bloqueada o en espera.")
        job = load_job(job_id)
        job["awaiting_unblock"] = None
        job["scheduled"] = None
        add_message(job, "bot", "Continúo la misma ejecución desde donde se quedó (se reintenta la tarea que falló).", kind="running")
        scheduler.enqueue(job, "resume")
    return job_view(job_id)


class PhaseIn(BaseModel):
    phase: str = Field(pattern="^(design|test|publish)$")


@app.post("/api/jobs/{job_id}/phase")
def api_phase(job_id: str, body: PhaseIn) -> dict:
    """Diseño → Pruebas → Publicación. A pruebas solo con una ejecución completa de principio a fin."""
    with _lock:
        job = load_job(job_id)
        if body.phase == "publish":
            raise HTTPException(409, "La publicación en Robot Console llega en la siguiente fase.")
        if body.phase == "test" and not _plan_validated(job):
            raise HTTPException(409, "Para pasar a pruebas hace falta una ejecución completa de principio a fin "
                                     "con el plan actual.")
        if (job.get("phase") or "design") != body.phase:
            job["phase"] = body.phase
            if body.phase == "test":
                add_message(job, "bot", "Robot en fase de pruebas. Lanza la batería de pruebas desde la pestaña "
                            "Pruebas: así vemos si funciona siempre y con cuánta IA.", kind="phase")
            save_job(job)
    return job_view(job_id)


class TestIn(BaseModel):
    mode: str = Field(pattern="^(none|tiny|cheap|small|large)$")


@app.post("/api/jobs/{job_id}/test")
def api_test(job_id: str, body: TestIn) -> dict:
    with _lock:
        if _busy(job_id):
            raise HTTPException(409, "El robot ya está trabajando.")
        if not (job_dir(job_id) / "plan.json").exists():
            raise HTTPException(409, "Todavía no hay plan.")
        job = load_job(job_id)
        if (job.get("phase") or "design") != "test":
            raise HTTPException(409, "Primero pasa el robot a la fase de pruebas.")
        job["run_options"] = {"phase": "test", "mode": body.mode}
        add_message(job, "bot", f"Prueba lanzada: {MODES[body.mode]['label']}.", kind="running")
        scheduler.enqueue(job, "run")
    return job_view(job_id)


_RECORDERS: dict[str, subprocess.Popen] = {}


@app.post("/api/jobs/{job_id}/record")
def api_record(job_id: str) -> dict:
    """Graba los pasos con IA de la última ejecución buena para repetirlos sin modelo."""
    with _lock:
        job = load_job(job_id)
        plan = read_json(job_dir(job_id) / "plan.json")
        view = _recording_view(job, plan)
        if view.get("running"):
            raise HTTPException(409, "Ya estoy grabando este robot.")
        run_id = view.get("source_run")
        if not run_id:
            raise HTTPException(409, "Antes necesito una ejecución completa con IA del plan actual: lanza una prueba "
                                     "con IA y, cuando termine bien, pulsa Grabar.")
        base = job_dir(job_id)
        log = (base / "worker.log").open("a", encoding="utf-8")
        log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} · grabar {run_id} =====\n")
        log.flush()
        proc = subprocess.Popen([PYTHON, "-u", "-m", "webapp.recorder", job_id, run_id], cwd=str(ROOT), stdout=log,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                env={**os.environ, "PYTHONUNBUFFERED": "1"}, start_new_session=True)
        log.close()
        from webapp import recorder
        write_json(base / recorder.RECORDING, {**recorder.load(job_id), "error": None,
                                               "running": {"run_id": run_id, "started_at": now(), "pid": proc.pid}})
        _RECORDERS[job_id] = proc  # se guarda para recoger el proceso al terminar (no bloquea la cola)
        add_message(job, "bot", "Grabando los pasos con IA de la última ejecución buena para repetirlos sin modelo. "
                                "Tardará unos minutos; lo verás en la pestaña Pruebas.", kind="running")
        save_job(job)
    return job_view(job_id)


@app.get("/api/jobs/{job_id}/runs/{run_id}/summary")
def api_run_summary(job_id: str, run_id: str) -> dict:
    job = load_job(job_id)
    runs = job.get("runs") or []
    if all(run.get("run_id") != run_id for run in runs):
        raise HTTPException(404, "Esa ejecución no es de este robot.")
    summary = run_summary(run_id)
    index = next(i for i, run in enumerate(runs) if run.get("run_id") == run_id)
    phase = runs[index].get("phase", "design")
    before = [run for run in runs[:index] if run.get("phase", "design") == phase]
    summary["phase"], summary["mode"] = phase, runs[index].get("mode", "design")
    summary["attempts_before"] = len(before)
    summary["failed_before"] = sum(1 for run in before if run.get("status") in {"failed", "blocked"})
    summary["duration_s"] = runs[index].get("duration_s")
    summary["files"] = run_files(run_id)
    summary["job_id"] = job_id
    outputs = run_outputs(run_id)
    if outputs is None:
        last = read_json(job_dir(job_id) / "result.json", {}) or {}
        message = next((m for m in reversed(job.get("messages") or [])
                        if m.get("kind") == "result" and m.get("run_id") == run_id), None)
        outputs = last.get("outputs") if last.get("run_id") == run_id else (message or {}).get("outputs")
    summary["outputs"] = outputs or {}
    return summary


def _run_file(job_id: str, run_id: str, path: str) -> Path:
    job = load_job(job_id)
    if all(run.get("run_id") != run_id for run in job.get("runs") or []):
        raise HTTPException(404, "Esa ejecución no es de este robot.")
    # Solo archivos que generó esa ejecución (nunca una ruta cualquiera del disco).
    if path not in {f["path"] for f in run_files(run_id)}:
        raise HTTPException(404, "Ese archivo no lo generó esta ejecución o ya no existe.")
    return Path(path)


@app.get("/api/jobs/{job_id}/runs/{run_id}/file")
def api_run_file(job_id: str, run_id: str, path: str, download: bool = False):
    target = _run_file(job_id, run_id, path)
    if download:
        return FileResponse(target, filename=target.name)
    try:
        return {"name": target.name, "path": str(target), **file_preview(target)}
    except Exception as exc:
        return {"name": target.name, "path": str(target), "type": "error",
                "message": f"No he podido abrir la vista previa: {preview(str(exc), 300)}"}


@app.post("/api/jobs/{job_id}/replan_alternative")
def api_replan_alternative(job_id: str) -> dict:
    """Replanifica con el diagnóstico del último fallo como indicación."""
    text = _alternative_instruction(load_job(job_id))
    if not text:
        raise HTTPException(409, "No hay un fallo reciente del que partir.")
    return api_message(job_id, TextIn(text=text))


class LaterIn(BaseModel):
    minutes: int = Field(default=30, ge=1, le=24 * 60)


@app.post("/api/jobs/{job_id}/later")
def api_later(job_id: str, body: LaterIn | None = None) -> dict:
    minutes = (body or LaterIn()).minutes
    with _lock:
        if _busy(job_id):
            raise HTTPException(409, "El robot ya está trabajando.")
        result = read_json(job_dir(job_id) / "result.json", {}) or {}
        if result.get("status") not in {"failed", "waiting", "blocked"}:
            raise HTTPException(409, "No hay una ejecución fallida que reintentar.")
        job = load_job(job_id)
        at = now() + minutes * 60
        job["scheduled"] = {"op": "resume", "at": at}
        add_message(job, "bot", f"De acuerdo: reintento el paso que falló a las {time.strftime('%H:%M', time.localtime(at))}. "
                    "Si quieres, puedes cancelarlo con «Detener».", kind="scheduled")
        save_job(job)
    return job_view(job_id)


@app.post("/api/jobs/{job_id}/human_unblock")
def api_human_unblock(job_id: str) -> dict:
    """Abre la página bloqueada en el Chrome del robot para que la persona resuelva la comprobación."""
    job = load_job(job_id)
    last = next((m for m in reversed(job.get("messages") or []) if m.get("kind") == "result"), None)
    failure = (last or {}).get("failure") or {}
    url = failure.get("url")
    opened = False
    if url:
        import urllib.parse
        import urllib.request
        port = os.environ.get("RPA_ROBOT_CDP_PORT", "9223")
        try:
            request = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?{urllib.parse.quote(url, safe=':/?&=%#')}",
                                             method="PUT")
            target = json.load(urllib.request.urlopen(request, timeout=5))
            urllib.request.urlopen(f"http://127.0.0.1:{port}/json/activate/{target['id']}", timeout=5)
            opened = True
        except Exception:
            opened = False
    with _lock:
        job = load_job(job_id)
        job["awaiting_unblock"] = True
        add_message(job, "bot", ("He abierto la página bloqueada en el Chrome del robot. " if opened else
                                 "Abre en el Chrome del robot la web donde se bloqueó. ")
                    + "Resuelve la comprobación a mano y pulsa «Ya está, continúa».", kind="unblock", url=url)
        save_job(job)
    return job_view(job_id)


@app.post("/api/jobs/{job_id}/stop")
def api_stop(job_id: str) -> dict:
    with _lock:
        return _stop(job_id)


def _stop(job_id: str) -> dict:
    job = load_job(job_id)
    if job.get("scheduled"):
        job["scheduled"] = None
        add_message(job, "bot", "He cancelado el reintento programado.")
        save_job(job)
        return job_view(job_id)
    if job.get("queued"):
        job["queued"] = None
        add_message(job, "bot", "He quitado la tarea de la cola.")
        save_job(job)
        return job_view(job_id)
    state = read_json(job_dir(job_id) / "state.json", {}) or {}
    if state.get("status") != "running" or not pid_alive(state.get("pid")):
        raise HTTPException(409, "No hay nada en marcha.")
    (job_dir(job_id) / "abort").touch()
    if state.get("op") == "plan":  # planificar no tiene efectos externos: se corta en seco
        _kill(state.get("pid"))
    return job_view(job_id)


@app.post("/api/jobs/{job_id}/kill")
def api_kill(job_id: str) -> dict:
    state = read_json(job_dir(job_id) / "state.json", {}) or {}
    if state.get("status") != "running" or not pid_alive(state.get("pid")):
        raise HTTPException(409, "No hay nada en marcha.")
    _kill(state.get("pid"))
    return job_view(job_id)


def _kill(pid) -> None:
    try:
        os.killpg(int(pid), signal.SIGKILL)
    except (OSError, ValueError):
        try:
            os.kill(int(pid), signal.SIGKILL)
        except (OSError, ValueError):
            pass


@app.get("/api/jobs/{job_id}/events")
def api_events(job_id: str, run_id: str | None = None, offset: int = 0) -> dict:
    load_job(job_id)
    if not run_id:
        state = read_json(job_dir(job_id) / "state.json", {}) or {}
        run_id = state.get("run_id") or (read_json(job_dir(job_id) / "result.json", {}) or {}).get("run_id")
    if not run_id:
        return {"run_id": None, "events": [], "offset": 0}
    events, offset = read_events(run_id, offset)
    return {"run_id": run_id, "events": events, "offset": offset, "cost_usd": run_cost(run_id)}


@app.get("/api/validations")
def api_validations() -> dict:
    return validations()


@app.post("/api/validations/{run_id}/{token}")
def api_answer(run_id: str, token: str, body: AnswerIn) -> dict:
    journal = read_json(run_dir(run_id) / "human_requests.json", {}) or {}
    item = next((value for value in journal.values() if value.get("token") == token), None)
    if not item:
        raise HTTPException(404, "No existe esa validación.")
    if item.get("outcome"):
        raise HTTPException(409, "Esa validación ya está resuelta.")
    if item.get("channel") != "web":
        raise HTTPException(409, f"Esta validación se responde por {item.get('channel')}.")
    from orchestration.executor.human import parse_response
    wait = {"output_type": item.get("output_type", "string"),
            "output_schema": _schema_from_fields(item)}
    try:
        parse_response(body.text, wait)  # aviso inmediato; el trabajador vuelve a validar con el esquema real
    except ValueError as exc:
        raise HTTPException(422, f"Respuesta no válida: {exc}")
    append_jsonl(run_dir(run_id) / WEB_ANSWERS, {"id": secrets.token_hex(6), "token": token, "text": body.text,
                                                 "at": now()})
    return {"ok": True}


def _schema_from_fields(item: dict) -> dict | None:
    fields = item.get("fields") or []
    if not fields:
        return None
    return {"type": "object", "properties": [{"name": f["name"], "schema": {"type": f["type"]}} for f in fields]}


@app.get("/api/recipes")
def api_recipes() -> list[dict]:
    return recipes()


@app.post("/api/recipes/{key}/use")
def api_use_recipe(key: str) -> dict:
    data = read_json(RECIPES_DIR / f"{key}.json") if key.isalnum() else None
    if not data or not data.get("request"):
        raise HTTPException(404, "No existe esa receta.")
    return api_create(TextIn(text=data["request"]))


@app.get("/api/jobs/{job_id}/log")
def api_log(job_id: str, offset: int = 0) -> dict:
    text, offset = tail_text(job_dir(job_id) / "worker.log", offset)
    return {"text": text, "offset": offset}


# ---------------------------------------------------------------------------
# WebSocket: estado, eventos y actividad en vivo de un robot
# ---------------------------------------------------------------------------
@app.websocket("/ws/jobs/{job_id}")
async def ws_job(socket: WebSocket, job_id: str) -> None:
    await socket.accept()
    try:
        job_dir(job_id)
    except ValueError:
        await socket.close(code=4404)
        return
    run_id, event_offset, log_offset, last_signature = None, 0, 0, None
    try:
        _, log_offset = await asyncio.to_thread(tail_text, job_dir(job_id) / "worker.log", 0, 30_000)
        log_offset = max(0, log_offset - 30_000)
        while True:
            view = await asyncio.to_thread(job_view, job_id)
            current = (view.get("state") or {}).get("run_id") or (view.get("result") or {}).get("run_id")
            if current != run_id:
                run_id, event_offset = current, 0
                await socket.send_json({"type": "reset_events", "run_id": run_id})
            signature = json.dumps([view.get("updated_at"), view.get("status"), view.get("state"),
                                    view.get("result"), len(view.get("messages") or []),
                                    view.get("recording")], default=str)
            if signature != last_signature:
                last_signature = signature
                view["pending"] = _pending_for_run(run_id) if view["status"] in {"running", "waiting"} else []
                await socket.send_json({"type": "job", "job": view})
            if run_id:
                events, event_offset = await asyncio.to_thread(read_events, run_id, event_offset)
                if events:
                    await socket.send_json({"type": "events", "run_id": run_id, "events": events,
                                            "cost_usd": await asyncio.to_thread(run_cost, run_id)})
            text, log_offset = await asyncio.to_thread(tail_text, job_dir(job_id) / "worker.log", log_offset)
            if text:
                await socket.send_json({"type": "log", "text": text})
            await asyncio.sleep(0.8)
    except (WebSocketDisconnect, RuntimeError):
        return
    except HTTPException:
        await socket.close(code=4404)


# ---------------------------------------------------------------- conexiones (credenciales en .env)
class ChatIn(BaseModel):
    chat_id: str = Field(min_length=1, max_length=30)


def _local_origin(request) -> None:
    """Las acciones de conexiones solo desde la propia web (no desde otra página abierta en el navegador)."""
    origin = request.headers.get("origin")
    if origin and not re.fullmatch(r"https?://(127\.0\.0\.1|localhost)(:\d+)?", origin):
        raise HTTPException(403, "Origen no permitido.")


@app.get("/api/connections")
def api_connections() -> list[dict]:
    from webapp import connections
    return connections.listing()


@app.post("/api/connections/{group}/form")
def api_connection_form(group: str, request: Request) -> dict:
    from webapp import connections
    _local_origin(request)
    connections.open_form(group)
    return {"ok": True}


@app.post("/api/connections/{group}/check")
async def api_connection_check(group: str, request: Request) -> dict:
    from webapp import connections
    _local_origin(request)
    return await asyncio.to_thread(connections.check, group)


@app.post("/api/connections/telegram/default_chat")
def api_telegram_chat(body: ChatIn, request: Request) -> dict:
    from webapp import connections
    _local_origin(request)
    connections.set_telegram_chat(body.chat_id)
    return {"ok": True}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.exception_handler(ValueError)
async def _value_error(_, exc: ValueError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=400)
