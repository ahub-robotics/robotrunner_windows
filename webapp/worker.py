"""Proceso trabajador de la web: planifica o ejecuta un robot y termina.

Uso: ``python -m webapp.worker <job_id> plan|run|resume``

- ``plan``: receta si la hay; si no, reconocimiento + planificador. Escribe ``plan.json``.
- ``run``: ejecuta ``plan.json`` en una ejecución nueva (``runs/<run_id>``).
- ``resume``: reabre la última ejecución (mismo run_id y carpeta: el motor recupera sus
  checkpoints); si había fallado, pide el reintento explícito de la tarea fallida.

Las validaciones humanas sin canal propio (o con canal ``terminal``) se piden en la web:
el canal ``web`` deja la petición en ``<run>/human_requests.json`` y lee las respuestas de
``<run>/web_answers.jsonl``, que escribe el servidor. Correo y Robot Console siguen igual.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
import traceback
from pathlib import Path
from uuid import uuid4

from webapp.common import (MODES, RUNS_DIR, WEB_ANSWERS, job_dir, now, plan_stats, preview, read_json,
                           run_cost, write_json)


class AbortRequested(Exception):
    """El operador pidió detener la ejecución desde la web."""


# ---------------------------------------------------------------------------
# Canal web de validación humana
# ---------------------------------------------------------------------------
class WebChannel:
    name = "web"

    def __init__(self, directory: Path, previous: list[dict] | None = None):
        self.directory = Path(directory)
        # En Pruebas: respuestas que el usuario ya dio a esta misma pregunta con estos mismos datos.
        self.previous = previous or []

    def send(self, wait: dict, token: str) -> dict:
        from orchestration.executor.human import _approval_field, _fields, response_help
        fields = _fields(wait)
        inputs = wait.get("inputs") or {}
        return {
            "task_id": wait.get("task_id"), "task_path": wait.get("task_path"),
            "title": wait.get("title") or wait.get("task_id"),
            "instructions": wait.get("instructions", ""),
            "expected_results": wait.get("expected_results", ""),
            "inputs_preview": preview(inputs, 6000) if inputs else "",
            "fields": [{"name": n, "type": k} for n, k in fields],
            "approval_field": _approval_field(fields),
            "output_type": wait.get("output_type", "string"),
            "deadline": wait.get("deadline"), "on_timeout": wait.get("on_timeout"),
            "help": response_help(wait), "assignee": wait.get("assignee"),
        }

    def check(self, request: dict, wait: dict) -> list[dict]:
        answers = []
        path = self.directory / WEB_ANSWERS
        self._repeat(request, path)
        try:
            lines = path.read_text("utf-8").splitlines()
        except OSError:
            return []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("token") == request.get("token") and row.get("id") and isinstance(row.get("text"), str):
                answers.append({"id": row["id"], "text": row["text"]})
        return answers

    def _repeat(self, request: dict, path: Path) -> None:
        """Repite la respuesta anterior del usuario si la pregunta y los datos son idénticos."""
        if not self.previous or request.get("repeat_checked"):
            return
        request["repeat_checked"] = True
        same = next((p for p in reversed(self.previous)
                     if p["task_id"] == request.get("task_id") and p["instructions"] == request.get("instructions")
                     and p["inputs_preview"] == request.get("inputs_preview")), None)
        if same:
            from webapp.common import append_jsonl
            append_jsonl(path, {"id": uuid4().hex[:12], "token": request.get("token"), "text": same["text"],
                                "at": now(), "repeated_from": same["run_id"]})
            print(f"[validación] «{request.get('title')}»: mismos datos que en la prueba anterior; "
                  "repito tu respuesta sin volver a preguntarte.", flush=True)

    def notify_invalid(self, request: dict, wait: dict, answer: dict, reason: str) -> None:
        from webapp.common import append_jsonl
        append_jsonl(self.directory / "web_invalid.jsonl",
                     {"token": request.get("token"), "id": answer.get("id"), "reason": reason, "at": now()})

    def close(self, request: dict, wait: dict, outcome: str, value=None) -> None:
        return None


def previous_answers(job: dict) -> list[dict]:
    """Respuestas web ya dadas en ejecuciones de este robot (para repetirlas en Pruebas)."""
    found = []
    for run in job.get("runs") or []:
        base = RUNS_DIR / str(run.get("run_id"))
        journal = read_json(base / "human_requests.json", {}) or {}
        texts = {}
        try:
            for line in (base / WEB_ANSWERS).read_text("utf-8").splitlines():
                row = json.loads(line)
                texts.setdefault(row.get("token"), row.get("text"))
        except (OSError, ValueError):
            pass
        for item in journal.values():
            if item.get("channel") == "web" and item.get("outcome") == "answered" and texts.get(item.get("token")):
                found.append({"run_id": run.get("run_id"), "task_id": item.get("task_id"),
                              "instructions": item.get("instructions"), "inputs_preview": item.get("inputs_preview"),
                              "text": texts[item["token"]]})
    return found


def make_gateway(config: dict, directory: Path, abort_flag: Path, previous: list[dict] | None = None):
    from orchestration.executor.human import HumanGateway

    class WebGateway(HumanGateway):
        """Como HumanGateway, pero lo que iría al terminal se pide en la web."""

        def resolve_channel(self, wait):
            try:
                name, address = super().resolve_channel(wait)
            except ValueError:
                name, address = "web", None
            if name == "messaging" and name in self.channels:
                # Sin Telegram/Slack configurado (o un proveedor que no lee respuestas): se pregunta en la web.
                provider = (address or "").split(":", 1)[0].lower()
                info = self.channels[name].executor.configured().get(provider) or {}
                if not (info.get("configured") and info.get("can_read")):
                    name = "web"
            if name in {"terminal", "web"} or name not in self.channels:
                name = "web"
            # La web responde al momento; correo y consola se consultan sin prisa.
            self.poll_seconds = 2.0 if name == "web" else self._remote_poll
            return name, address

    def sleep(seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            if abort_flag.exists():
                raise AbortRequested()
            time.sleep(min(0.5, max(0.0, end - time.time())))

    gateway = WebGateway.from_config(config, sleep=sleep, log=lambda text: print(f"[validación] {text}", flush=True))
    gateway._remote_poll = gateway.poll_seconds
    gateway.channels["web"] = WebChannel(directory, previous)
    return gateway


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
class Worker:
    def __init__(self, job_id: str, op: str):
        self.job_id, self.op = job_id, op
        self.dir = job_dir(job_id)
        self.job = read_json(self.dir / "job.json", {}) or {}
        self.abort_flag = self.dir / "abort"
        self.state = {"op": op, "status": "running", "phase": op, "pid": os.getpid(), "started_at": now(),
                      "run_id": None, "error": None}

    def save(self, **changes) -> None:
        self.state.update(changes, updated_at=now())
        write_json(self.dir / "state.json", self.state)

    @staticmethod
    def log(text: str) -> None:
        print(text, flush=True)

    def request(self) -> str:
        request = (self.job.get("request") or "").strip()
        if not request:
            raise ValueError("El robot no tiene petición.")
        return request

    def make_config(self, run_id: str, directory: Path, logger):
        from main import build_config
        config = build_config(run_id, directory, logger)
        human = config["configurable"].setdefault("human", {})
        human["default_channel"] = "web"
        mode = (self.job.get("run_options") or {}).get("mode") if self.op != "plan" else None
        if mode in MODES and MODES[mode]["model"]:
            # Prueba con un modelo concreto: todos los especialistas usan ese modelo.
            from agents.utils.model_config import DEFAULT_AGENT_MODELS
            config["configurable"]["models"] = {
                agent: {**(config["configurable"].get("models") or {}).get(agent, {}), "model": MODES[mode]["model"]}
                for agent in DEFAULT_AGENT_MODELS if agent not in {"planner", "recon", "captcha_solver"}}
        if mode == "none":
            # Sin IA: los pasos deterministas no piden ayuda a un modelo si fallan.
            config["configurable"]["transform"] = {**(config["configurable"].get("transform") or {}),
                                                   "model_fallback": False}
            config["configurable"]["captcha"] = {"enabled": False, "allowed_domains": []}
        if self.job.get("captcha_solver") is False:
            # Robot marcado para no resolver captchas automáticamente: un captcha se informa como
            # bloqueo y la persona elige (resolverlo a mano, otra vía, reintentar).
            config["configurable"]["captcha"] = {"enabled": False, "allowed_domains": []}
        return config

    # -----------------------------------------------------------------------
    def plan(self) -> None:
        from langchain_core.messages import HumanMessage
        from orchestration.planner import Plan, messages, planner
        from orchestration.recipes import RecipeStore, resolve_recipe_settings
        from orchestration.recon import planner_request, print_recon_summary, resolve_recon_settings, run_recon
        from services.logger import AgentLogger
        from services.planner_validation import PlannerValidationError

        request = self.request()
        run_id = uuid4().hex
        directory = RUNS_DIR / run_id
        logger = AgentLogger(jsonl_path=directory.resolve() / "cost.jsonl", workflow_run_id=run_id)
        self.save(phase="planning", planning_run_id=run_id)
        try:
            config = self.make_config(run_id, directory, logger)
            settings = resolve_recipe_settings(config)
            recipes = RecipeStore(settings["directory"], max_failures=settings["max_failures"]) if settings["enabled"] else None
            # Volver a planificar un robot que ya tenía plan es pedir otro plan: la receta guardada
            # repetiría el anterior (aunque su resultado no convenciera), así que no se reutiliza.
            replanning = (self.dir / "plan.prev.json").exists()
            reused = recipes.load(request, Plan) if recipes and not replanning else None
            meta = {"source": "planner", "planning_run_id": run_id, "created_at": now()}
            if reused:
                plan, recipe = reused
                meta.update(source="recipe", recipe_key=recipe.get("key"), recipe_uses=recipe.get("uses"))
                self.log(f"Receta reutilizada ({recipe.get('key')}): sin reconocimiento ni planificador.")
            else:
                self.save(phase="recon")
                self.log("Reconociendo las fuentes de la petición…")
                resolve_recon_settings(config)
                recon = run_recon(request, config, directory=directory)
                print_recon_summary(recon)
                self.save(phase="planning")
                self.log("Generando el plan…")
                result = planner.invoke(
                    {"messages": [*messages, HumanMessage(content=planner_request(request, recon.dossier, check_robots=True))]},
                    config=config)
                plan = result.get("structured_response")
                if plan is None:
                    raise RuntimeError("El planificador no devolvió un plan.")
            data = plan.model_dump(mode="json")
            write_json(self.dir / "plan.json", data)
            meta.update(stats=plan_stats(data), objective=data.get("objective"), blockers=data.get("blockers") or [],
                        cost_usd=run_cost(run_id), request=request)
            write_json(self.dir / "plan_meta.json", meta)
            self.log("Plan listo.")
            self.save(status="planned", phase="done", ended_at=now(), cost_usd=meta["cost_usd"])
        except PlannerValidationError as exc:
            error = exc.to_error()
            self.log(f"Planificación no resuelta: {preview(error, 800)}")
            self.save(status="plan_failed", phase="done", ended_at=now(), cost_usd=run_cost(run_id),
                      error={"type": "PlannerValidationError", "message": preview(error.get("message") if isinstance(error, dict) else error, 1500)})
        finally:
            try:
                logger.close()
            except Exception:
                pass

    # -----------------------------------------------------------------------
    def run(self, resume: bool = False) -> None:
        from main import crear_agentes, resolve_execution_settings
        from orchestration.executor import WorkflowExecutor
        from orchestration.executor.entry import crear_registro
        from orchestration.planner import Plan
        from orchestration.recipes import RecipeStore, resolve_recipe_settings
        from services.logger import AgentLogger
        from toolset.browser.tab_cleanup import RunTabTracker

        plan_data = read_json(self.dir / "plan.json")
        if not plan_data:
            raise ValueError("No hay un plan que ejecutar.")
        meta = read_json(self.dir / "plan_meta.json", {}) or {}
        request = meta.get("request") or self.request()
        plan = Plan.model_validate(plan_data)
        previous = read_json(self.dir / "result.json", {}) or {}
        if resume:
            run_id = previous.get("run_id") or (self.job.get("runs") or [{}])[-1].get("run_id")
            if not run_id:
                raise ValueError("No hay una ejecución anterior que continuar.")
            before = read_json(RUNS_DIR / run_id / "plan.json")
            if before is not None and _canonical(before) != _canonical(plan.model_dump(mode="json")):
                # El plan cambió desde esa ejecución (se replanificó): sus checkpoints son de otro
                # plan y no se pueden reanudar. Se empieza una ejecución nueva con el plan vigente.
                self.log("El plan cambió desde la ejecución que falló: empiezo una ejecución nueva con el plan actual.")
                resume, run_id = False, uuid4().hex
        else:
            run_id = uuid4().hex
        directory = RUNS_DIR / run_id
        logger = AgentLogger(jsonl_path=directory.resolve() / "cost.jsonl", workflow_run_id=run_id)
        self.save(phase="executing", run_id=run_id, run_dir=str(directory.resolve()))
        write_json(self.dir / "result.json", {"run_id": run_id, "status": "running", "started_at": now()})
        tabs = RunTabTracker().start()
        state = {"status": "failed"}
        started = time.time()
        try:
            config = self.make_config(run_id, directory, logger)
            settings = resolve_execution_settings(config)
            agents = crear_agentes(config)
            from webapp import recorder
            from webapp.common import _walk
            titles = {t.get("id"): t.get("title") for t in _walk(plan_data.get("tasks") or [])}
            programs = recorder.active_programs(self.job_id, plan_data)
            if programs:
                self.log(f"{len(programs)} paso(s) grabado(s): se repiten sin IA; la IA solo entra si algo no encaja.")
            agents = with_recordings(agents, programs, directory, titles,
                                     no_ai=(self.job.get("run_options") or {}).get("mode") == "none", log=self.log)
            registry = crear_registro(agents)
            recipe_settings = resolve_recipe_settings(config)
            recipes = (RecipeStore(recipe_settings["directory"], max_failures=recipe_settings["max_failures"])
                       if recipe_settings["enabled"] else None)
            with WorkflowExecutor(plan=plan, agents=registry, directory=directory, run_id=run_id,
                                  callbacks=[logger], user_request=request, **settings) as executor:
                original_step = executor.step

                def guarded_step():
                    if self.abort_flag.exists():
                        raise AbortRequested()
                    return original_step()

                executor.step = guarded_step  # el bucle de run() consulta la bandera entre tareas
                options = self.job.get("run_options") or {}
                previous = previous_answers(self.job) if options.get("phase") == "test" else None
                gateway = make_gateway(config, directory, self.abort_flag, previous)
                try:
                    if resume and executor.inspect()["status"] == "failed":
                        self.log("Reintentando la tarea que falló…")
                        executor.retry(fresh_budget=True)  # la persona eligió reintentar
                    self.log(f"Ejecución {run_id} en marcha.")
                    state = executor.run()
                    state = gateway.drive(executor, state)
                except AbortRequested:
                    self.log("Detenido por el operador.")
                    state = executor.abort()
                saved_recipe = None
                if recipes and not resume:
                    completed = state["status"] == "completed"
                    if meta.get("source") == "recipe":
                        recipes.record(request, ok=completed, run_id=run_id)
                    elif completed:
                        saved_recipe = str(recipes.save(request, plan, run_id=run_id))
                outputs = {key: preview(value, 1200) for key, value in (state.get("outputs") or {}).items()}
                # Resultado completo de la ejecución, para revisarlo en la web (cada valor hasta ~200 KB).
                write_json(directory / "web_outputs.json",
                           {key: value if len(json.dumps(value, ensure_ascii=False, default=str)) <= 200_000
                            else preview(value, 200_000) for key, value in (state.get("outputs") or {}).items()})
                wait = state.get("wait") or None
                result = {
                    "run_id": run_id, "status": state["status"], "started_at": started, "ended_at": now(),
                    "duration_s": round(time.time() - started, 1), "cost_usd": run_cost(run_id),
                    "outputs": outputs, "error": state.get("error"), "recipe_saved": saved_recipe,
                    "wait": ({k: wait.get(k) for k in ("kind", "task_id", "title", "deadline", "event_source",
                                                       "event_name")} if wait else None),
                    "log": str((directory / "execution.log").resolve()),
                }
                write_json(self.dir / "result.json", result)
                self.save(status=state["status"], phase="done", ended_at=now(), cost_usd=result["cost_usd"],
                          error=state.get("error"))
                self.log(f"Resultado: {state['status']} · {result['duration_s']} s · {result['cost_usd']} USD")
        finally:
            _close_runtimes(tabs, logger)


def _canonical(plan: dict) -> str:
    return json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def with_recordings(agents: dict, programs: dict, directory: Path, titles: dict | None = None, *,
                    no_ai: bool = False, log=print) -> dict:
    """Pasos con IA: si están grabados se repiten sin modelo; si el programa grabado no encaja, la IA
    retoma el paso (en «Sin IA», falla diciendo por qué). Cada paso deja su traza para grabarlo."""
    from dataclasses import replace
    from orchestration.executor.agents import FunctionAgent
    from orchestration.executor.outcome import FAILURE_KEY
    from webapp import recorder
    from webapp.common import append_jsonl

    if no_ai:
        agents = without_models(agents, titles)
    trace = Path(directory) / recorder.TASK_TRACE

    def note(call, output, replayed: bool) -> None:
        try:
            append_jsonl(trace, {"task_id": call.task_id, "task_path": call.task_path, "attempt": call.attempt,
                                 "agent_id": call.agent_id, "inputs": call.inputs, "output": output,
                                 "replayed": replayed, "at": now()})
        except Exception:
            pass

    def wrap(agent_id: str, adapter, original):
        def call(agent_call, config):
            step = programs.get(agent_call.task_id)
            title = (titles or {}).get(agent_call.task_id) or agent_call.task_id
            failure = None
            if step is not None:
                try:
                    output = recorder.replay(step, agent_call, config, agent_id, getattr(original, "configurable", None))
                    log(f"«{title}»: repetido sin IA (grabado).")
                    note(agent_call, output, True)
                    return output
                except recorder.ReplayError as exc:
                    failure = str(exc)
                    log(f"«{title}»: lo grabado no encaja ({preview(failure, 300)}).")
                    if no_ai:
                        return {FAILURE_KEY: {
                            "message": f"Prueba sin IA: el paso grabado «{title}» no ha encajado esta vez: {failure}",
                            "evidence": {"agent": agent_id, "model_used": False, "replay_failed": True}}}
                    log("  La IA retoma este paso.")
                    agent_call = replace(agent_call, previous_error={
                        "type": "RecordedStepFailed",
                        "message": ("Se intentó repetir este paso como se grabó y falló en: " + failure +
                                    ". Parte de las acciones pudo haberse hecho ya: revisa el estado actual.")})
            output = adapter.invoke(agent_call, config)
            note(agent_call, output, False)
            return output
        return FunctionAgent(call)

    originals = dict(agents)
    return {agent_id: (adapter if agent_id in recorder.NO_MODEL_AGENTS else wrap(agent_id, adapter, originals[agent_id]))
            for agent_id, adapter in agents.items()}


def without_models(agents: dict, titles: dict | None = None) -> dict:
    """Modo «sin IA»: solo corren los pasos deterministas. Un paso que necesita un modelo no se
    ejecuta: falla al momento diciendo cuál es, sin gastar tokens."""
    from orchestration.executor.agents import FunctionAgent
    from orchestration.executor.outcome import FAILURE_KEY

    def needs_ai(agent_id: str):
        def refuse(call, config):
            return {FAILURE_KEY: {
                "message": (f"Prueba sin IA: el paso «{(titles or {}).get(call.task_id) or call.task_id}» todavía necesita IA "
                            f"(agente {agent_id}) y no está grabado para repetirse sin modelo."),
                "evidence": {"agent": agent_id, "model_used": False, "needs_ai": True}}}
        return FunctionAgent(refuse)

    def strict(adapter):
        # El paso determinista no puede pedir a un modelo que lo repare: si falla, falla.
        def call(agent_call, config):
            configurable = {**((config or {}).get("configurable") or {}), "transform": {"model_fallback": False}}
            return adapter.invoke(agent_call, {**(config or {}), "configurable": configurable})
        return FunctionAgent(call)

    return {agent_id: (strict(adapter) if agent_id == "transform" else needs_ai(agent_id))
            for agent_id, adapter in agents.items()}


def _close_runtimes(tabs, logger) -> None:
    from agents.ConsoleAgent import close_console_runtimes
    from agents.DatabaseAgent import close_database_runtimes
    from agents.DesktopAgent import close_desktop_runtimes
    from agents.DocumentAgent import close_document_runtimes
    from agents.MailAgent import close_mail_runtimes
    from agents.CloudAgent import close_cloud_runtimes
    from agents.MessagingAgent import close_messaging_runtimes
    from agents.ScraperAgent import close_scraper_runtimes
    from agents.SystemAgent import close_system_runtimes
    for closer in (close_system_runtimes, close_document_runtimes, close_scraper_runtimes, close_desktop_runtimes,
                   close_console_runtimes, close_mail_runtimes, close_database_runtimes,
                   close_cloud_runtimes, close_messaging_runtimes):
        try:
            closer()
        except Exception as exc:  # cerrar nunca tapa el resultado
            print(f"Aviso al cerrar: {exc}", flush=True)
    try:
        closed = tabs.close()
        if closed.get("closed"):
            print(f"Pestañas cerradas: {len(closed['closed'])}", flush=True)
    except Exception as exc:
        print(f"Aviso al cerrar pestañas: {exc}", flush=True)
    try:
        print(logger.format_summary(), flush=True)
    except Exception:
        pass
    try:
        logger.close()
    except Exception:
        pass


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[2] not in {"plan", "run", "resume"}:
        print("Uso: python -m webapp.worker <job_id> plan|run|resume", file=sys.stderr)
        return 2
    os.chdir(Path(__file__).resolve().parent.parent)  # rutas relativas del motor (runs/, outputs/)
    worker = Worker(argv[1], argv[2])
    worker.abort_flag.unlink(missing_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: worker.abort_flag.touch())
    worker.save()
    try:
        if worker.op == "plan":
            worker.plan()
        else:
            worker.run(resume=worker.op == "resume")
        return 0
    except Exception as exc:
        traceback.print_exc()
        failed = "plan_failed" if worker.op == "plan" else "failed"
        worker.save(status=failed, phase="done", ended_at=now(),
                    error={"type": type(exc).__name__, "message": preview(str(exc), 1500)})
        if worker.op != "plan":
            result = read_json(worker.dir / "result.json", {}) or {}
            result.update(status="failed", ended_at=now(), error=worker.state["error"])
            write_json(worker.dir / "result.json", result)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
