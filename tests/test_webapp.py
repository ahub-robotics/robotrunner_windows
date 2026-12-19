"""Interfaz web local (webapp): API, cola, canal web de validación y eventos. Sin modelos ni procesos."""
import json

import pytest
from fastapi.testclient import TestClient

from webapp import common, server
from webapp.worker import WebChannel


@pytest.fixture()
def env(tmp_path, monkeypatch):
    jobs, runs, recipes = tmp_path / "jobs", tmp_path / "runs", tmp_path / "recipes"
    for mod in (common, server):
        monkeypatch.setattr(mod, "JOBS_DIR", jobs, raising=False)
        monkeypatch.setattr(mod, "RUNS_DIR", runs, raising=False)
        monkeypatch.setattr(mod, "RECIPES_DIR", recipes, raising=False)
    launched = []

    def fake_launch(job, op):
        launched.append((job["id"], op))
        job["queued"] = None
        server.save_job(job)

    monkeypatch.setattr(server.scheduler, "launch", fake_launch)
    monkeypatch.setattr(server.scheduler, "active", lambda: None)
    return {"jobs": jobs, "runs": runs, "recipes": recipes, "launched": launched}


PLAN = {"objective": "x", "blockers": [], "tasks": [
    {"kind": "simple", "id": "a", "title": "A", "agent": "transform"},
    {"kind": "loop", "id": "l", "title": "L", "item_name": "f", "collection": {"source": "task", "key": "a", "path": ""},
     "get_transactions": [], "body": [
         {"kind": "conditional", "id": "c", "title": "C", "mode": "if", "cases": [
             {"value": True, "tasks": [{"kind": "simple", "id": "b", "title": "B", "agent": "browser"}]},
             {"value": False, "tasks": []}]}]},
    {"kind": "human", "id": "h", "title": "H"},
]}


def test_plan_stats_walks_nested_tasks():
    stats = common.plan_stats(PLAN)
    assert stats == {"steps": 2, "without_ai": 1, "conditions": 1, "loops": 1, "human": 1, "events": 0,
                     "agents": ["browser", "transform"]}


def test_create_job_queues_planning_and_message_replans(env):
    client = TestClient(server.app)
    job = client.post("/api/jobs", json={"text": "Lee un CSV y súmalo"}).json()
    assert env["launched"] == [(job["id"], "plan")]
    assert [m["role"] for m in job["messages"]] == ["user", "bot"]
    # Al terminar el trabajador, la conversación recibe el resultado una sola vez.
    base = env["jobs"] / job["id"]
    common.write_json(base / "plan.json", PLAN)
    common.write_json(base / "plan_meta.json", {"source": "planner", "stats": common.plan_stats(PLAN)})
    common.write_json(base / "state.json", {"op": "plan", "status": "planned", "started_at": 1.0, "pid": 0})
    server.scheduler._acknowledge()
    server.scheduler._acknowledge()
    view = client.get(f"/api/jobs/{job['id']}").json()
    assert view["status"] == "planned" and view["plan"]["objective"] == "x"
    assert [m.get("kind") for m in view["messages"]].count("plan") == 1
    view = client.post(f"/api/jobs/{job['id']}/messages", json={"text": "guárdalo en el escritorio"}).json()
    assert "Indicaciones adicionales" in view["request"] and "guárdalo en el escritorio" in view["request"]
    assert env["launched"][-1] == (job["id"], "plan")
    # El plan viejo no se puede ejecutar mientras se replanifica (ni si la replanificación falla).
    assert view["plan"] is None and (base / "plan.prev.json").exists()
    assert client.post(f"/api/jobs/{job['id']}/run").status_code == 409


def test_run_requires_plan_and_invalid_ids_are_rejected(env):
    client = TestClient(server.app)
    job = client.post("/api/jobs", json={"text": "algo"}).json()
    assert client.post(f"/api/jobs/{job['id']}/run").status_code == 409
    assert client.get("/api/jobs/..%2Fetc").status_code in {400, 404}
    assert client.post("/api/validations/../x/TOKEN", json={"text": "si"}).status_code in {400, 404}


def test_web_validation_round_trip(env, tmp_path):
    run_id = "run123456"
    run = env["runs"] / run_id
    channel = WebChannel(run)
    wait = {"task_id": "h", "title": "Aprobar", "output_type": "object", "inputs": {"total": 5},
            "output_schema": {"type": "object", "properties": [
                {"name": "aprobado", "schema": {"type": "boolean"}}, {"name": "comentario", "schema": {"type": "string"}}]}}
    sent = channel.send(wait, "ABCD1234")
    assert sent["approval_field"] == "aprobado" and json.loads(sent["inputs_preview"]) == {"total": 5}
    common.write_json(run / "human_requests.json", {"h@1": {"channel": "web", "token": "ABCD1234", "seen": [], **sent}})
    client = TestClient(server.app)
    assert client.post(f"/api/validations/{run_id}/ABCD1234", json={"text": "quizá"}).status_code == 422
    assert client.post(f"/api/validations/{run_id}/ABCD1234", json={"text": "APROBAR\ncomentario: ok"}).json() == {"ok": True}
    answers = channel.check({"token": "ABCD1234"}, wait)
    assert len(answers) == 1 and answers[0]["text"].startswith("APROBAR")
    from orchestration.executor.human import parse_response
    assert parse_response(answers[0]["text"], wait) == {"aprobado": True, "comentario": "ok"}
    # Sin ejecución viva no es "pendiente": queda en el historial.
    data = client.get("/api/validations").json()
    assert data["pending"] == [] and data["history"][0]["title"] == "Aprobar"


def test_read_events_hides_model_noise_and_resumes_from_offset(env):
    run = env["runs"] / "run999999"
    run.mkdir(parents=True)
    lines = [{"code": "MODEL_START", "message": "x"}, {"code": "TASK_START", "task_id": "a", "message": "A"},
             {"code": "TASK_END", "task_id": "a", "message": "fin", "result": "r" * 2000}]
    (run / "events.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines) + '{"code": "TASK_ST')
    events, offset = common.read_events("run999999")
    assert [e["code"] for e in events] == ["TASK_START", "TASK_END"]
    assert len(events[1]["result"]) <= 600
    with (run / "events.jsonl").open("a") as handle:
        handle.write('ART", "task_id": "b"}\n')
    more, _ = common.read_events("run999999", offset)
    assert [e.get("task_id") for e in more] == ["b"]


def test_failure_offers_alternatives_and_scheduled_retry(env):
    error = {"message": "Las fichas muestran un bloqueo anti-bot con hCaptcha.", "task_id": "extraer", "agent_id": "scraper"}
    result = {"run_id": "run1234567", "status": "failed", "outputs": {"urls": '{"urls": ["https://x.test/a"]}'}, "error": error}
    failure = server.diagnose_failure("failed", result, error)
    assert failure["block"] == "captcha" and failure["url"] == "https://x.test/a"
    assert [o["act"] for o in failure["options"]] == ["human_unblock", "replan_alternative", "later", "resume"]
    plain = server.diagnose_failure("failed", {"outputs": {}}, {"message": "El robot no encontró la columna Total"})
    assert plain["block"] is None and plain["options"][0]["act"] == "replan_alternative"
    assert server.diagnose_failure("completed", result, None) is None

    client = TestClient(server.app)
    job = client.post("/api/jobs", json={"text": "algo"}).json()
    base = env["jobs"] / job["id"]
    common.write_json(base / "plan.json", {"objective": "x", "blockers": [], "tasks": [
        {"kind": "simple", "id": "extraer", "title": "Extraer fichas", "agent": "scraper"}]})
    common.write_json(base / "result.json", result)
    common.write_json(base / "state.json", {"op": "run", "status": "failed", "started_at": 2.0, "pid": 0, "run_id": "run1234567"})
    server.scheduler._acknowledge()
    view = client.get(f"/api/jobs/{job['id']}").json()
    assert view["messages"][-1]["failure"]["block"] == "captcha"
    view = client.post(f"/api/jobs/{job['id']}/later", json={"minutes": 5}).json()
    assert view["status"] == "scheduled"
    view = client.post(f"/api/jobs/{job['id']}/stop").json()
    assert view["status"] != "scheduled"
    view = client.post(f"/api/jobs/{job['id']}/replan_alternative").json()
    assert "Extraer fichas" in view["request"] and "no intentes eludir captchas" in view["request"]


def test_block_is_remembered_and_override_requests_are_answered_not_planned(env):
    assert server.protection_override("autoriza el dominio") and server.protection_override("ignora robots.txt")
    assert server.protection_override("resuelve tú el captcha")
    assert not server.protection_override("no intentes eludir captchas ni comprobaciones anti-bot")
    assert not server.protection_override("cambia la fecha desde a 2010")

    error = {"message": "La ficha presenta un desafío hCaptcha.", "task_id": "leer", "agent_id": "browser"}
    result = {"run_id": "run7654321", "status": "failed", "outputs": {}, "error": error}
    client = TestClient(server.app)
    job = client.post("/api/jobs", json={"text": "medias de precio"}).json()
    base = env["jobs"] / job["id"]
    common.write_json(base / "plan.json", {"objective": "x", "blockers": [], "tasks": [
        {"kind": "simple", "id": "leer", "title": "Leer cada ficha", "agent": "browser"}]})
    common.write_json(base / "result.json", result)
    common.write_json(base / "state.json", {"op": "run", "status": "failed", "started_at": 2.0, "pid": 0, "run_id": "run7654321"})
    server.scheduler._acknowledge()
    view = client.get(f"/api/jobs/{job['id']}").json()
    assert "comprobación de seguridad" in view["messages"][-1]["text"]
    assert len(view["lessons"]) == 1 and "Leer cada ficha" in view["lessons"][0]

    planned = len(env["launched"])
    view = client.post(f"/api/jobs/{job['id']}/messages", json={"text": "autoriza el dominio"}).json()
    assert len(env["launched"]) == planned and "autoriza" not in view.get("request", "")
    assert view["messages"][-1]["failure"]["options"][0]["act"] == "human_unblock"

    view = client.post(f"/api/jobs/{job['id']}/messages", json={"text": "desde 2010"}).json()
    assert "desde 2010" in view["request"] and "Leer cada ficha" in view["request"]
    assert "autoriza el dominio" not in view["request"]


def _finish_run(env, job_id, run_id, status, cost_rows=()):
    base = env["jobs"] / job_id
    run = env["runs"] / run_id
    run.mkdir(parents=True, exist_ok=True)
    for row in cost_rows:
        common.append_jsonl(run / "cost.jsonl", row)
    common.write_json(base / "result.json", {"run_id": run_id, "status": status, "cost_usd": 0.01, "duration_s": 3})
    common.write_json(base / "state.json", {"op": "run", "status": status, "run_id": run_id,
                                            "started_at": float(len(run_id)), "pid": 0})
    server.scheduler._acknowledge()


def test_phases_design_then_tests_with_model_modes(env):
    client = TestClient(server.app)
    job = client.post("/api/jobs", json={"text": "Lee un CSV y súmalo"}).json()
    base = env["jobs"] / job["id"]
    common.write_json(base / "plan.json", PLAN)
    assert job["phase"] == "design"
    # Sin una ejecución completa no se puede pasar a pruebas, y publicar aún no existe.
    assert client.post(f"/api/jobs/{job['id']}/phase", json={"phase": "test"}).status_code == 409
    assert client.post(f"/api/jobs/{job['id']}/test", json={"mode": "small"}).status_code == 409
    client.post(f"/api/jobs/{job['id']}/run")
    _finish_run(env, job["id"], "run_design_1", "failed")
    client.post(f"/api/jobs/{job['id']}/run")
    llm = {"kind": "llm", "agent_id": "browser", "task_id": "b", "model": "m", "cost_usd": 0.01,
           "input_tokens": 100, "output_tokens": 5}
    tool = {"kind": "tool", "agent_id": "browser", "task_id": "b", "name": "browser_read_items"}
    _finish_run(env, job["id"], "run_design_22", "completed", [llm, llm, tool])
    view = client.get(f"/api/jobs/{job['id']}").json()
    assert view["first_success"] == "run_design_22"
    assert [m["kind"] for m in view["messages"] if m.get("kind") == "summary"] == ["summary"]
    assert view["runs"][-1]["llm_calls"] == 2 and view["runs"][0]["phase"] == "design"
    summary = client.get(f"/api/jobs/{job['id']}/runs/run_design_22/summary").json()
    assert summary["llm_calls"] == 2 and summary["tool_calls"] == 1 and summary["attempts_before"] == 1
    assert summary["agents"][0]["agent"] == "browser" and summary["tools"][0]["name"] == "browser_read_items"
    assert client.get(f"/api/jobs/{job['id']}/runs/otro_run_x/summary").status_code == 404

    assert client.post(f"/api/jobs/{job['id']}/phase", json={"phase": "publish"}).status_code == 409
    assert client.post(f"/api/jobs/{job['id']}/phase", json={"phase": "test"}).json()["phase"] == "test"
    assert client.post(f"/api/jobs/{job['id']}/test", json={"mode": "gigante"}).status_code == 422
    client.post(f"/api/jobs/{job["id"]}/test", json={"mode": "tiny"})
    assert server.load_job(job["id"])["run_options"] == {"phase": "test", "mode": "tiny"}
    _finish_run(env, job["id"], "run_test_333", "completed")
    view = client.get(f"/api/jobs/{job['id']}").json()
    assert (view["runs"][-1]["phase"], view["runs"][-1]["mode"]) == ("test", "tiny")
    # Cambiar el robot desde el chat lo devuelve a diseño.
    view = client.post(f"/api/jobs/{job['id']}/messages", json={"text": "Añade una columna"}).json()
    assert view["phase"] == "design"


def test_no_ai_mode_runs_only_deterministic_steps():
    from orchestration.executor.agents import AgentCall, FunctionAgent
    from webapp.worker import without_models
    seen = {}
    transform = FunctionAgent(lambda call, config: seen.update(config["configurable"]) or {"ok": True})
    agents = without_models({"transform": transform, "browser": object()}, {"b": "Leer anuncios"})
    call = AgentCall(run_id="r", task_id="b", task_path="root/b", agent_id="browser", instructions="",
                     expected_results="", inputs={}, output_type="string", attempt=1)
    failure = agents["browser"].invoke(call, {})["__rpa_failure__"]
    assert "«Leer anuncios» todavía necesita IA" in failure["message"]
    assert failure["evidence"]["model_used"] is False
    # El paso determinista corre, pero sin poder pedir a un modelo que lo repare.
    agents["transform"].invoke(call, {"configurable": {"x": 1}})
    assert seen == {"x": 1, "transform": {"model_fallback": False}}


def test_run_summary_counts_steps_agents_and_tools(env):
    run = env["runs"] / "run_sum_1"
    common.write_json(run / "plan.json", PLAN)
    for row in ({"kind": "llm", "agent_id": "browser", "task_id": "b", "model": "openai/x", "cost_usd": 0.02,
                 "input_tokens": 1000, "output_tokens": 10},
                {"kind": "tool", "agent_id": "browser", "task_id": "b", "name": "browser_open", "error": True}):
        common.append_jsonl(run / "cost.jsonl", row)
    for event in ({"code": "TASK_START", "task_id": "a", "message": "A", "timestamp": "t1"},
                  {"code": "TASK_END", "task_id": "a", "duration_s": 1.5, "result": {"n": 2}, "timestamp": "t2"},
                  {"code": "ITERATION_START", "task_id": "l", "total": 2, "timestamp": "t3"},
                  {"code": "TASK_ERROR", "task_id": "b", "message": "falló", "timestamp": "t4"},
                  {"code": "WORKFLOW_END", "timestamp": "t5"}):
        common.append_jsonl(run / "events.jsonl", event)
    summary = common.run_summary("run_sum_1")
    assert summary["status"] == "completed" and summary["models"] == ["openai/x"]
    steps = {s["task_id"]: s for s in summary["steps"]}
    assert steps["a"]["result"] == '{"n": 2}' and steps["l"]["iterations"] == 2 and steps["b"]["errors"] == 1
    assert steps["b"]["llm_calls"] == 1 and summary["tools"][0]["errors"] == 1


def test_run_result_files_are_listed_previewed_and_guarded(env, tmp_path):
    import time
    client = TestClient(server.app)
    job = client.post("/api/jobs", json={"text": "Guarda un CSV"}).json()
    common.write_json(env["jobs"] / job["id"] / "plan.json", PLAN)
    out = tmp_path / "salida" / "resumen.csv"
    out.parent.mkdir()
    out.write_text("pagos;total\n6;6045,65\n", encoding="utf-8")
    leido = tmp_path / "entrada.csv"
    leido.write_text("a\n1\n", encoding="utf-8")
    import os
    os.utime(leido, (time.time() - 86400, time.time() - 86400))  # solo leído: es anterior a la ejecución
    run = env["runs"] / "run_files_1"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    common.append_jsonl(run / "events.jsonl", {"code": "TASK_END", "task_id": "a", "timestamp": stamp,
                                               "result": {"leido": str(leido), "path": str(out)}})
    common.write_json(run / "web_outputs.json", {"a": {"pagos": 6}})
    client.post(f"/api/jobs/{job['id']}/run")
    _finish_run(env, job["id"], "run_files_1", "completed")
    summary = client.get(f"/api/jobs/{job['id']}/runs/run_files_1/summary").json()
    assert [f["name"] for f in summary["files"]] == ["resumen.csv"] and summary["outputs"] == {"a": {"pagos": 6}}
    preview = client.get(f"/api/jobs/{job['id']}/runs/run_files_1/file", params={"path": str(out)}).json()
    assert preview["sheets"][0]["header"] == ["pagos", "total"] and preview["sheets"][0]["rows"] == [["6", "6045,65"]]
    assert client.get(f"/api/jobs/{job['id']}/runs/run_files_1/file", params={"path": str(out), "download": 1}).content.startswith(b"pagos")
    # Nunca una ruta que la ejecución no generó.
    for other in (str(leido), "/etc/hosts"):
        assert client.get(f"/api/jobs/{job['id']}/runs/run_files_1/file", params={"path": other}).status_code == 404


def test_tests_repeat_identical_validation_answers(tmp_path):
    from webapp.worker import WebChannel
    previous = [{"run_id": "r0", "task_id": "aprobar", "instructions": "¿Guardar?", "inputs_preview": '{"total": 5}',
                 "text": "APROBAR"}]
    channel = WebChannel(tmp_path, previous)
    same = {"token": "T1", "task_id": "aprobar", "instructions": "¿Guardar?", "inputs_preview": '{"total": 5}'}
    assert [a["text"] for a in channel.check(same, {})] == ["APROBAR"]
    assert len(channel.check(same, {})) == 1  # no se repite dos veces
    # Datos distintos: se pregunta de verdad.
    other = {**same, "token": "T2", "inputs_preview": '{"total": 6}', }
    assert channel.check(other, {}) == []
    assert WebChannel(tmp_path / "x").check({**same, "token": "T3"}, {}) == []
