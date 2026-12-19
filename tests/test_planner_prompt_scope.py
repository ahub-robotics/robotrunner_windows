"""Exercise the actual few-shot plans against their validator and executor."""
from copy import deepcopy

import pytest
from pydantic import ValidationError

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent, WorkflowExecutor
from prompts.planner_prompts import build_examples, get_few_shot_messages


def registry_with(handler):
    registry = AgentRegistry()
    for name in ("browser", "excel"):
        registry.register(name, FunctionAgent(handler), name)
    return registry


@pytest.mark.parametrize("example_index", range(3))
def test_few_shot_children_resolve_original_producers_with_loop_inputs(tmp_path, example_index):
    calls = []
    urls = ["https://listing.example/a", "https://listing.example/b"]
    output_path = str(tmp_path / "result.xlsx")

    def handler(call, _config):
        calls.append(call)
        if call.task_id == "crear_excel":
            return {"path": output_path, "worksheet": "Resultados", "columns": ["url"]}
        if call.task_id == "filtrar":
            return {"tab_id": "owned-tab", "listing_ready": True,
                    "effective_filters": [], "pending_criteria": [], "exact_filters_applied": True}
        if call.task_id == "obtener_urls":
            assert call.inputs == {"tab_id": "owned-tab"}
            return urls
        if call.task_id == "leer_detalle":
            assert call.inputs["tab_id"] == "owned-tab"
            assert call.inputs["url"] in urls
            values = {"url": call.inputs["url"]}
            for field in call.output_schema["properties"]:
                name = field["name"]
                values.setdefault(name, 50 if field["schema"]["type"] == "number"
                                  else True if field["schema"]["type"] == "boolean" else "observed")
            return values
        if call.task_id == "guardar_fila":
            assert call.inputs["archivo"] == output_path
            assert call.inputs["registro"]["url"] in urls
            return {"url": call.inputs["registro"]["url"], "row": 2}
        if call.task_id == "cerrar_excel":
            return {"path": call.inputs["archivo"], "closed": True}
        if call.task_id == "cerrar_navegador":
            return {"tab_id": call.inputs["tab_id"], "closed": True}
        raise AssertionError(call.task_id)

    registry = registry_with(handler)
    plan_type = build_plan_model(registry, require_output_schema=True)
    plan = build_examples(plan_type)[example_index]["assistant"]
    loop = next(task for task in plan.tasks if task.kind == "loop")
    assert {item.name for item in loop.inputs} == {"archivo", "tab_id"}
    with WorkflowExecutor(plan, registry, directory=tmp_path / "workflow") as executor:
        state = executor.run()
        assert state["status"] == "completed"
        assert state["results"][loop.id]["processed_count"] == 2
        assert state["results"][loop.id]["failed_count"] == 0
    assert sum(call.task_id == "guardar_fila" for call in calls) == 2


@pytest.mark.parametrize("location", ["get_transactions", "body", "nested_branch"])
def test_few_shot_cannot_read_active_loop_as_input_namespace(location):
    registry = registry_with(lambda *_: None)
    plan_type = build_plan_model(registry, require_output_schema=True)
    plan = deepcopy(build_examples(plan_type)[2]["assistant"].model_dump(mode="json"))
    loop = next(task for task in plan["tasks"] if task["kind"] == "loop")
    if location == "nested_branch":
        target = loop["body"][1]["cases"][0]["tasks"][0]
        name, path = "archivo", "/archivo"
    else:
        target = loop[location][0]
        name, path = "tab_id", "/tab_id"
    binding = next(item for item in target["inputs"] if item["name"] == name)
    binding["source"] = {"source": "task", "key": loop["id"], "path": path}
    with pytest.raises(ValidationError, match="procesar.*todavía no está disponible"):
        plan_type.model_validate(plan)


def test_few_shot_message_conversion_preserves_valid_plans():
    registry = registry_with(lambda *_: None)
    plan_type = build_plan_model(registry, require_output_schema=True)
    messages = get_few_shot_messages(plan_type, ["browser", "excel"])
    proposals = [call["args"] for message in messages
                 for call in getattr(message, "tool_calls", [])]
    assert len(proposals) == 3
    for proposal in proposals:
        plan_type.model_validate(proposal)
