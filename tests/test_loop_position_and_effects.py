"""Loop iterations know their real position; irreversible failures are not retried blindly."""
import pytest

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent, WorkflowExecutor
from orchestration.executor.agents import make_prompt

OBJ = {"type": "object", "properties": [{"name": "ok", "schema": {"type": "boolean"}}]}
ROWS = {"type": "array", "items": {"type": "object", "properties": [
    {"name": "row_number", "schema": {"type": "integer"}}]}}


def plan_and_registry(handle):
    registry = AgentRegistry()
    registry.register("system", FunctionAgent(handle), "system")
    Plan = build_plan_model(registry, require_output_schema=True)
    ref = {"source": "task", "key": "leer", "path": ""}
    plan = Plan.model_validate({
        "objective": "Enviar filas", "responsibilities": [], "blockers": [], "tasks": [
            {"id": "leer", "kind": "simple", "title": "leer", "instructions": "Leer filas",
             "expected_results": "Filas", "agent": "system", "output_type": "array",
             "output_schema": ROWS, "inputs": []},
            {"kind": "loop", "id": "rondas", "title": "Rondas", "instructions": "Cada fila",
             "expected_results": "Todas", "inputs": [], "get_transactions": [],
             "collection": ref, "item_name": "fila", "max_items": None,
             "body": [{"id": "enviar", "kind": "simple", "title": "enviar",
                       "instructions": "Enviar la fila", "expected_results": "Enviada",
                       "agent": "system", "output_type": "object", "output_schema": OBJ,
                       "inputs": [{"name": "fila", "source": {"source": "item", "key": "fila",
                                                               "path": ""}}]}]},
        ]})
    return plan, registry


def run(tmp_path, handle):
    plan, registry = plan_and_registry(handle)
    with WorkflowExecutor(plan, registry, directory=tmp_path / "run",
                          transaction_max_retries=2) as executor:
        return executor.run()


def test_each_iteration_receives_its_real_position_in_the_prompt(tmp_path):
    seen = []

    def handle(call, _config):
        if call.task_id == "leer":
            return [{"row_number": n} for n in (2, 3, 4)]
        seen.append(call)
        return {"ok": True}

    assert run(tmp_path, handle)["status"] == "completed"
    positions = [(c.loop_context[0]["iteration"], c.loop_context[0]["total"],
                  c.loop_context[0]["is_last"]) for c in seen]
    assert positions == [(1, 3, False), (2, 3, False), (3, 3, True)]
    prompt = make_prompt(seen[1])
    assert "iteración 2 de 3 (no es la última)" in prompt
    assert "No la deduzcas" in prompt


def failing_on_second_row(external_effect):
    attempts = []

    def handle(call, _config):
        if call.task_id == "leer":
            return [{"row_number": n} for n in (2, 3, 4)]
        attempts.append(call.inputs["fila"]["row_number"])
        if call.inputs["fila"]["row_number"] == 3:
            failure = {"message": "Enviado, pero no se vio el resultado esperado"}
            if external_effect:
                failure["external_effect"] = True
            return {"__rpa_failure__": failure}
        return {"ok": True}
    return handle, attempts


@pytest.mark.parametrize("external_effect, expected", [
    (True, [2, 3, 4]),          # no blind retry: the next transaction continues
    (False, [2, 3, 3, 3, 4]),   # ordinary failures keep the configured retries
])
def test_failure_after_irreversible_action_is_not_retried(tmp_path, external_effect, expected):
    handle, attempts = failing_on_second_row(external_effect)
    run(tmp_path, handle)
    assert attempts == expected


def test_failure_protocol_mentions_external_effect():
    from orchestration.executor.agents import AgentCall
    call = AgentCall(run_id="r", task_id="t", task_path="root/t", agent_id="browser",
                     instructions="x", expected_results="y", inputs={}, output_type="object",
                     attempt=1)
    assert '"external_effect": true' in make_prompt(call)
    assert "POSICIÓN EN EL BUCLE" not in make_prompt(call)


def test_prompt_states_previous_tasks_already_ran():
    from orchestration.executor.agents import AgentCall
    call = AgentCall(run_id="r", task_id="t", task_path="root/t", agent_id="browser",
                     instructions="Solo después de que las filas estén leídas, pulsar Start.",
                     expected_results="x", inputs={"tab_id": "t2"}, output_type="object", attempt=1)
    prompt = make_prompt(call)
    assert "ORDEN DE EJECUCIÓN" in prompt and "da esa condición por cumplida" in prompt


def test_prompt_includes_original_request_only_when_given():
    from orchestration.executor.agents import AgentCall
    base = dict(run_id="r", task_id="t", task_path="root/t", agent_id="scraper",
                instructions="Extraer desde la URL inicial.", expected_results="x", inputs={},
                output_type="object", attempt=1)
    assert "PETICIÓN ORIGINAL" not in make_prompt(AgentCall(**base))
    prompt = make_prompt(AgentCall(**base, user_request="Ve a https://example.test/list y guarda..."))
    assert "PETICIÓN ORIGINAL DEL USUARIO" in prompt and "https://example.test/list" in prompt


def test_tasks_after_a_loop_with_discarded_transactions_are_warned(tmp_path):
    registry = AgentRegistry()
    seen = {}

    def handle(call, _config):
        seen[call.task_id] = call
        if call.task_id == "leer":
            return [{"row_number": n} for n in (2, 3, 4)]
        if call.task_id == "enviar" and call.inputs["fila"]["row_number"] == 3:
            return {"__rpa_failure__": {"message": "No se pudo descargar"}}
        return {"ok": True}
    registry.register("system", FunctionAgent(handle), "system")
    plan, _ = plan_and_registry(handle)
    data = plan.model_dump(mode="json")
    data["tasks"].append({"id": "publicar", "kind": "simple", "title": "publicar",
                          "instructions": "Publicar el resultado", "expected_results": "Publicado",
                          "agent": "system", "output_type": "object", "output_schema": OBJ, "inputs": []})
    plan = type(plan).model_validate(data)
    with WorkflowExecutor(plan, registry, directory=tmp_path / "run", transaction_max_retries=0) as executor:
        executor.run()
    notices = seen["publicar"].engine_notices
    assert notices and notices[0]["loop_id"] == "rondas" and notices[0]["failed_count"] == 1
    assert notices[0]["failed_items"][0]["iteration"] == 2
    prompt = make_prompt(seen["publicar"])
    assert "RESULTADOS INCOMPLETOS" in prompt and "No envíes, subas ni publiques" in prompt
    assert seen["leer"].engine_notices is None


def test_loop_stops_when_first_transactions_all_fail(tmp_path):
    attempts = []

    def handle(call, _config):
        if call.task_id == "leer":
            return [{"row_number": n} for n in range(2, 10)]
        attempts.append(call.inputs["fila"]["row_number"])
        return {"__rpa_failure__": {"message": "falta invoice_url"}}
    plan, registry = plan_and_registry(handle)
    with WorkflowExecutor(plan, registry, directory=tmp_path / "run", transaction_max_retries=0) as executor:
        state = executor.run()
    assert state["status"] == "failed"
    assert attempts == [2, 3, 4]


def test_isolated_failures_after_a_success_keep_going(tmp_path):
    attempts = []

    def handle(call, _config):
        if call.task_id == "leer":
            return [{"row_number": n} for n in range(2, 8)]
        attempts.append(call.inputs["fila"]["row_number"])
        if call.inputs["fila"]["row_number"] in (3, 4, 5):
            return {"__rpa_failure__": {"message": "dato ilegible"}}
        return {"ok": True}
    plan, registry = plan_and_registry(handle)
    with WorkflowExecutor(plan, registry, directory=tmp_path / "run", transaction_max_retries=0) as executor:
        executor.run()
    assert attempts == [2, 3, 4, 5, 6, 7]


def single_task(handle):
    registry = AgentRegistry()
    registry.register("system", FunctionAgent(handle), "system")
    Plan = build_plan_model(registry, require_output_schema=True)
    plan = Plan.model_validate({"objective": "x", "responsibilities": [], "blockers": [], "tasks": [
        {"id": "hacer", "kind": "simple", "title": "hacer", "instructions": "Hacer",
         "expected_results": "Hecho", "agent": "system", "output_type": "object",
         "output_schema": OBJ, "inputs": []}]})
    return plan, registry


def test_task_outside_loop_recovers_with_diagnosis(tmp_path):
    calls = []

    def handle(call, _config):
        calls.append(call)
        if len(calls) == 1:
            return {"ok": "sí"}  # forma inesperada: incumple el contrato
        return {"ok": True}

    plan, registry = single_task(handle)
    with WorkflowExecutor(plan, registry, directory=tmp_path / "r", task_max_retries=1) as executor:
        state = executor.run()
    assert state["status"] == "completed" and len(calls) == 2
    assert calls[1].previous_error and "Contrato" in calls[1].previous_error["message"]
    assert "usa otra que consiga el mismo efecto" in make_prompt(calls[1])


def test_task_outside_loop_not_retried_after_external_effect(tmp_path):
    calls = []

    def handle(call, _config):
        calls.append(call)
        return {"__rpa_failure__": {"message": "Enviado sin confirmar", "external_effect": True}}

    plan, registry = single_task(handle)
    with WorkflowExecutor(plan, registry, directory=tmp_path / "r", task_max_retries=1) as executor:
        state = executor.run()
    assert state["status"] == "failed" and len(calls) == 1


def test_loop_results_include_outputs_of_tasks_inside_the_chosen_branch(tmp_path):
    seen = {}

    def handle(call, _config):
        if call.task_id == "leer":
            return [{"row_number": 1}, {"row_number": 2}]
        if call.task_id == "dentro":
            return {"ok": True}
        if call.task_id == "despues":
            seen["items"] = call.inputs["resultados"]
            return {"ok": True}
        raise AssertionError(call.task_id)

    registry = AgentRegistry()
    registry.register("system", FunctionAgent(handle), "system")
    Plan = build_plan_model(registry, require_output_schema=True)
    body_task = {"id": "dentro", "kind": "simple", "title": "d", "instructions": "d", "expected_results": "d",
                 "agent": "system", "output_type": "object", "output_schema": OBJ, "inputs": []}
    plan = Plan.model_validate({"objective": "x", "responsibilities": [], "blockers": [], "tasks": [
        {"id": "leer", "kind": "simple", "title": "leer", "instructions": "Leer", "expected_results": "Filas",
         "agent": "system", "output_type": "array", "output_schema": ROWS, "inputs": []},
        {"kind": "loop", "id": "rondas", "title": "R", "instructions": "R", "expected_results": "R", "inputs": [],
         "get_transactions": [], "collection": {"source": "task", "key": "leer", "path": ""},
         "item_name": "fila", "max_items": None,
         "body": [{"kind": "conditional", "id": "rama", "title": "r", "instructions": "r", "expected_results": "r",
                   "inputs": [], "mode": "switch",
                   "selector": {"source": "item", "key": "fila", "path": "/row_number"},
                   "cases": [{"value": 1, "tasks": [body_task], "result": None}],
                   "default_case": {"tasks": [], "result": None}}]},
        {"id": "despues", "kind": "simple", "title": "c", "instructions": "c", "expected_results": "c",
         "agent": "system", "output_type": "object", "output_schema": OBJ,
         "inputs": [{"name": "resultados", "source": {"source": "task", "key": "rondas", "path": "/items"}}]}]})
    with WorkflowExecutor(plan, registry, directory=tmp_path / "r") as executor:
        assert executor.run()["status"] == "completed"
    first, second = seen["items"]
    assert first["outputs"]["dentro"] == {"ok": True} and first["outputs"]["rama"]["case"] == 1
    assert "dentro" not in second["outputs"]


def test_retry_receives_failure_evidence(tmp_path):
    calls = []

    def handle(call, _config):
        calls.append(call)
        if len(calls) == 1:
            return {"__rpa_failure__": {"message": "faltan páginas",
                                        "evidence": {"dataset_id": "ds_123", "pages_failed": 4}}}
        return {"ok": True}

    plan, registry = single_task(handle)
    with WorkflowExecutor(plan, registry, directory=tmp_path / "r", task_max_retries=1) as executor:
        state = executor.run()
    assert state["status"] == "completed" and len(calls) == 2
    assert "ds_123" in calls[1].previous_error["evidence"]
    assert "ds_123" in make_prompt(calls[1])
