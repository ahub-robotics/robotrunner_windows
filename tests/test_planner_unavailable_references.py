"""Diagnose lexical scope even when structural errors block Plan validators."""

from copy import deepcopy

import pytest
from pydantic import ValidationError

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent
from services.plan_reference_diagnostics import (
    active_task_reference_diagnostics,
    plan_reference_diagnostics,
)


def ref(key, path="", source="task"):
    return {"source": source, "key": key, "path": path}


def binding(name, source):
    return {"name": name, "source": source}


def object_schema(**fields):
    return {"type": "object", "properties": [
        {"name": name, "schema": schema} for name, schema in fields.items()]}


def simple(key, inputs=None, schema=None):
    schema = schema or object_schema()
    return {"kind": "simple", "id": key, "title": key, "instructions": "Observe actual data",
            "expected_results": "Verified data", "agent": "system", "inputs": inputs or [],
            "output_type": schema["type"], "output_schema": schema}


def plan(tasks):
    return {"objective": "Process all rows", "responsibilities": [], "blockers": [], "tasks": tasks}


def gate(key, true_tasks, false_tasks):
    return {"kind": "conditional", "id": key, "title": key, "instructions": "Choose a branch",
            "expected_results": "Observed result", "inputs": [], "mode": "if", "selector": None,
            "condition": {"mode": "all", "predicates": [
                {"left": ref("source", "/ready"), "operator": "eq", "right": True}]},
            "cases": [{"value": True, "tasks": true_tasks, "result": None},
                      {"value": False, "tasks": false_tasks, "result": None}], "default_case": None}


def source():
    return simple("source", schema=object_schema(ready={"type": "boolean"},
                                                 workdir={"type": "string"}))


def loop(key="process_rows", acquisition=None, body=None):
    return {"kind": "loop", "id": key, "title": key, "instructions": "Process each row",
            "expected_results": "All rows handled", "inputs": [], "get_transactions": acquisition or [],
            "collection": ref("rows"), "item_name": "row", "body": body or [simple("process_row")],
            "max_items": None}


def rows(key="rows"):
    return simple(key, schema={"type": "array", "items": object_schema(id={"type": "string"})})


@pytest.fixture
def plan_type():
    registry = AgentRegistry()
    registry.register("system", FunctionAgent(lambda *_: {}), "System")
    return build_plan_model(registry, require_output_schema=True)


def test_reports_other_branch_reference_before_nested_schema_error_is_fixed(plan_type):
    validate = simple("validar_csv", schema=object_schema(issues={"type": "string", ",": None}))
    abandon = simple("abandonar_validacion", [binding("issues", ref("validar_csv", "/issues"))])
    draft = plan([source(), gate("gate_cobertura", [validate], [abandon])])
    original = deepcopy(draft)
    with pytest.raises(ValidationError) as caught:
        plan_type.model_validate(draft)
    assert any(error["loc"][-1] == "," for error in caught.value.errors())
    assert "todavía no está disponible" not in str(caught.value)
    assert active_task_reference_diagnostics(draft) == []
    issues = plan_reference_diagnostics(draft)
    assert len(issues) == 1
    assert issues[0]["loc"] == ["tasks", 1, "cases", 1, "tasks", 0, "inputs", 0, "source"]
    assert issues[0]["type"] == "unavailable_task_reference"
    assert issues[0]["reference"] == ref("validar_csv", "/issues")
    assert issues[0]["available_task_ids"] == ["source"]
    assert "suggested_reference" not in issues[0]
    assert draft == original
    del validate["output_schema"]["properties"][0]["schema"][","]
    with pytest.raises(ValidationError, match="todavía no está disponible"):
        plan_type.model_validate(draft)


@pytest.mark.parametrize("producer", ["future", "never_declared"])
def test_future_and_unknown_task_outputs_are_not_available(producer):
    draft = plan([simple("reader", [binding("value", ref(producer))]), simple("future")])
    issues = plan_reference_diagnostics(draft)
    assert len(issues) == 1
    assert issues[0]["reference"] == ref(producer)
    assert issues[0]["available_task_ids"] == []
    assert "suggested_reference" not in issues[0]
    assert active_task_reference_diagnostics(draft) == []


def test_loop_body_outputs_and_item_aliases_do_not_escape(plan_type):
    inner = simple("invoice", [binding("id", ref("row", "/id", source="item"))])
    draft = plan([rows(), loop(body=[inner]), simple("summary", [
        binding("private_output", ref("invoice")), binding("inactive_item", ref("row", source="item")),
        binding("loop_summary", ref("process_rows")),
    ])])
    issues = plan_reference_diagnostics(draft)
    assert [(issue["type"], issue["reference"]["key"]) for issue in issues] == [
        ("unavailable_task_reference", "invoice"), ("inactive_item_reference", "row")]
    assert issues[0]["available_task_ids"] == ["process_rows", "rows"]
    assert all(issue["active_item_aliases"] == [] for issue in issues)
    with pytest.raises(ValidationError, match="todavía no está disponible"):
        plan_type.model_validate(draft)


def test_acquisition_outputs_survive_but_own_item_is_not_active_during_acquisition(plan_type):
    acquired = rows()
    acquired["inputs"] = [binding("too_early", ref("row", source="item"))]
    draft = plan([loop(acquisition=[acquired], body=[
        simple("per_row", [binding("id", ref("row", "/id", source="item")),
                           binding("all_rows", ref("rows"))])]),
        simple("summary", [binding("all_rows", ref("rows")), binding("summary", ref("process_rows"))])])
    issues = plan_reference_diagnostics(draft)
    assert len(issues) == 1
    assert issues[0]["loc"] == ["tasks", 0, "get_transactions", 0, "inputs", 0, "source"]
    assert issues[0]["type"] == "inactive_item_reference"
    acquired["inputs"] = []
    assert plan_reference_diagnostics(draft) == []
    plan_type.model_validate(draft)


def test_previous_outputs_branch_results_and_exported_control_result_are_valid(plan_type):
    first = simple("first", [binding("workdir", ref("source", "/workdir"))])
    second = simple("second", [binding("previous", ref("first"))])
    control = gate("choose", [first, second], [simple("alternative")])
    control["cases"][0]["result"] = ref("second")
    control["cases"][1]["result"] = ref("alternative")
    draft = plan([source(), control, simple("report", [binding("result", ref("choose", "/value"))])])
    assert plan_reference_diagnostics(draft) == []
    plan_type.model_validate(draft)


def test_default_branch_and_nested_outer_item_stay_in_their_lexical_scope(plan_type):
    switch = {"kind": "conditional", "id": "select", "title": "select", "instructions": "Select",
              "expected_results": "Result", "inputs": [], "mode": "switch", "condition": None,
              "selector": ref("source", "/ready"),
              "cases": [{"value": True, "tasks": [simple("selected")], "result": ref("selected")}],
              "default_case": {"tasks": [simple("fallback")], "result": ref("fallback")}}
    outer = loop()
    inner = loop("inner", acquisition=[rows("inner_rows")], body=[simple("nested", [
        binding("outer", ref("row", "/id", source="item")),
        binding("inner", ref("nested_row", "/id", source="item"))])])
    inner["collection"] = ref("inner_rows")
    inner["item_name"] = "nested_row"
    inner["get_transactions"][0]["inputs"] = [binding("outer", ref("row", "/id", source="item"))]
    outer["body"] = [inner]
    draft = plan([source(), switch, rows(), outer])
    assert plan_reference_diagnostics(draft) == []
    plan_type.model_validate(draft)


def test_active_ancestor_keeps_specialized_origin_suggestion():
    control = loop(body=[simple("download", [binding("directory", ref("process_rows", "/workdir"))])])
    control["inputs"] = [binding("workdir", ref("source", "/workdir"))]
    draft = plan([source(), rows(), control])
    old_issues = active_task_reference_diagnostics(draft)
    issues = plan_reference_diagnostics(draft)
    assert issues == old_issues
    assert len(issues) == 1
    assert issues[0]["type"] == "active_task_reference"
    assert issues[0]["suggested_reference"] == ref("source", "/workdir")


def test_only_reference_slots_are_scanned_not_literal_data_or_schema_properties():
    draft = plan([source(), gate("choose", [], [])])
    draft["tasks"][1]["condition"]["predicates"][0]["right"] = "unknown_task"
    # Arbitrary draft content is not a reference merely because it resembles one.
    draft["tasks"][0]["output_schema"]["metadata"] = ref("unknown_task")
    draft["literal_data"] = {"source": "item", "key": "inactive", "path": ""}
    assert plan_reference_diagnostics(draft) == []


def test_event_correlation_and_conditional_operands_are_reference_slots():
    control = gate("choose", [], [])
    control["condition"]["predicates"][0]["right"] = ref("future")
    wait = {"kind": "event_wait", "id": "wait_event", "correlation": [
        {"field": "id", "value": ref("row", source="item")}]}
    draft = plan([source(), control, wait, simple("future")])
    issues = plan_reference_diagnostics(draft)
    assert [issue["loc"] for issue in issues] == [
        ["tasks", 1, "condition", "predicates", 0, "right"],
        ["tasks", 2, "correlation", 0, "value"],
    ]


def test_scanner_budget_preserves_fail_closed_no_partial_claims():
    draft = plan([simple("reader", [binding("missing", ref("unknown"))])])
    draft["literal_data"] = [None] * 50001
    assert plan_reference_diagnostics(draft) == []


@pytest.mark.parametrize("draft", [None, [], 7, {"tasks": None},
                                   {"tasks": [None, {}, {"kind": "loop", "inputs": [None]}]}])
def test_malformed_shapes_do_not_mask_original_validation_error(draft):
    assert plan_reference_diagnostics(draft) == []
