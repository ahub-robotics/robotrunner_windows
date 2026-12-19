from copy import deepcopy
import json

from langchain.agents.structured_output import StructuredOutputValidationError
from langchain_core.messages import AIMessage
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.outputs import ChatGeneration, ChatResult
import pytest
from pydantic import Field, ValidationError

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent
from orchestration.planner_runtime import ValidatedPlanner
from services.plan_reference_diagnostics import active_task_reference_diagnostics
from services.plan_repair import hash_draft
from services.planner_validation import PlanningValidationSession, PlannerValidationError


def ref(key, path="", source="task"):
    return {"source": source, "key": key, "path": path}


def simple(key, inputs=None, output=None):
    output = output or {"type": "object"}
    return {"kind": "simple", "id": key, "title": key, "instructions": "Observe actual data",
            "expected_results": "Verified data", "agent": "system", "inputs": inputs or [],
            "output_type": output["type"], "output_schema": output}


def binding(name, source):
    return {"name": name, "source": source}


def object_schema(name):
    return {"type": "object", "properties": [{"name": name, "schema": {"type": "string"}}]}


@pytest.fixture
def plan_type():
    registry = AgentRegistry()
    registry.register("system", FunctionAgent(lambda *_: {}), "System")
    return build_plan_model(registry, require_output_schema=True)


@pytest.fixture
def draft():
    # Same cause as the OCR report: two references to inputs of the active loop.
    return {"objective": "Read all invoices", "responsibilities": [], "blockers": [], "tasks": [
        simple("crear_carpeta_trabajo", output=object_schema("workdir")),
        simple("fijar_fecha_utc", output=object_schema("reference_date")),
        simple("leer_filas", output={"type": "array", "items": {"type": "object"}}),
        {"kind": "loop", "id": "procesar_facturas", "title": "Process", "instructions": "All rows",
         "expected_results": "Complete", "inputs": [
             binding("workdir", ref("crear_carpeta_trabajo", "/workdir")),
             binding("reference_date", ref("fijar_fecha_utc", "/reference_date"))],
         "get_transactions": [], "collection": ref("leer_filas"), "item_name": "fila", "max_items": None,
         "body": [simple("descargar_factura", [binding("workdir", ref("procesar_facturas", "/workdir"))]),
                  simple("comparar_fecha", [binding("reference_date", ref("procesar_facturas", "/reference_date"))])]},
        simple("resumen", [binding("processed", ref("procesar_facturas"))]),
    ]}


def error_for(plan_type, draft):
    with pytest.raises(ValidationError) as captured:
        plan_type.model_validate(draft)
    return StructuredOutputValidationError(
        tool_name=plan_type.__name__, source=captured.value,
        ai_message=AIMessage(content="", tool_calls=[{
            "name": plan_type.__name__, "args": draft, "id": "draft-1", "type": "tool_call"}]),
    )


def test_both_ancestor_references_reported_before_structural_validation(plan_type, draft, tmp_path):
    draft["tasks"][3].pop("expected_results")
    before = deepcopy(draft)
    session = PlanningValidationSession(plan_type, tmp_path / "attempts.jsonl")
    feedback = session.handle_error(error_for(plan_type, draft))
    assert "expected_results" in feedback
    assert '"key": "crear_carpeta_trabajo"' in feedback
    assert '"key": "fijar_fecha_utc"' in feedback
    assert draft == before  # The diagnostic never repairs a plan behind the caller's back.
    log = json.loads(session.diagnostics_path.read_text())
    assert log["terminal"] is False
    assert len(log["reference_errors"]) == 2
    assert log["proposals"][0]["args"] == before
    assert log["reference_errors"][0]["loc"] == ["tasks", 3, "body", 0, "inputs", 0, "source"]


def test_suggested_origins_repair_only_scope_and_completed_summary_is_valid(plan_type, draft):
    issues = active_task_reference_diagnostics(draft)
    assert len(issues) == 2  # No warning for the summary after the loop.
    for issue in issues:
        value = draft
        for part in issue["loc"][:-1]:
            value = value[part]
        value[issue["loc"][-1]] = issue["suggested_reference"]
    assert active_task_reference_diagnostics(draft) == []
    plan_type.model_validate(draft)


def test_feedback_preserves_retry_budget_and_invalid_plan_rejection(plan_type, draft, tmp_path):
    session = PlanningValidationSession(plan_type, tmp_path / "attempts.jsonl", max_validation_retries=2)
    exc = error_for(plan_type, draft)
    session.handle_error(exc)
    session.handle_error(exc)
    with pytest.raises(PlannerValidationError, match="3 propuestas rechazadas"):
        session.handle_error(exc)
    assert session.validation_errors == 3
    assert json.loads(session.diagnostics_path.read_text().splitlines()[-1])["terminal"] is True
    with pytest.raises(ValidationError, match="todavía no está disponible"):
        plan_type.model_validate(draft)


class ScriptedPlanner(BaseChatModel):
    responses: list[AIMessage]
    calls: list = Field(default_factory=list)

    @property
    def _llm_type(self):
        return "offline-planner-regression"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls.append(messages)
        return ChatResult(generations=[ChatGeneration(message=self.responses[len(self.calls) - 1])])


def test_actual_planner_feedback_repairs_both_references_in_one_retry(plan_type, draft, tmp_path):
    corrected = deepcopy(draft)
    loop = corrected["tasks"][3]
    for child, parent_binding in zip(loop["body"], loop["inputs"]):
        child["inputs"][0]["source"] = deepcopy(parent_binding["source"])
    draft["tasks"][3].pop("expected_results")
    patch = {"base_sha256": hash_draft(draft), "operations": [
        {"op": "add", "path": "/tasks/3/expected_results",
         "value_json": json.dumps(loop["expected_results"])},
        *[{"op": "replace", "path": f"/tasks/3/body/{i}/inputs/0/source",
           "value_json": json.dumps(child["inputs"][0]["source"])}
          for i, child in enumerate(loop["body"])],
    ]}
    model = ScriptedPlanner(responses=[AIMessage(content="", tool_calls=[{
        "name": name, "args": proposal, "id": f"proposal-{i}", "type": "tool_call"}])
        for i, (name, proposal) in enumerate(((plan_type.__name__, draft), ("PlanPatch", patch)))])
    path = tmp_path / "attempts.jsonl"
    planner = ValidatedPlanner(model, plan_type, "Produce the requested plan.")
    result = planner.invoke({"messages": [{"role": "user", "content": "Process invoices"}]},
                            config={"configurable": {"planner": {
                                "max_validation_retries": 2, "diagnostics_path": str(path)}}})
    assert result["structured_response"].tasks[3].id == "procesar_facturas"
    feedback = "\n".join(str(message.content) for message in model.calls[1]
                         if message.type == "tool")
    assert '"key": "crear_carpeta_trabajo"' in feedback
    assert '"key": "fijar_fecha_utc"' in feedback
    log = [json.loads(line) for line in path.read_text().splitlines()]
    assert [record["status"] for record in log] == ["validation_error", "repair_applied", "accepted"]
    assert log[-1]["validation_errors"] == 1


@pytest.mark.parametrize("mutation", ["duplicate_binding", "duplicate_id", "future_origin", "active_origin",
                                    "invalid_pointer", "invalid_source", "inactive_item"])
def test_no_suggestion_for_ambiguous_or_inaccessible_origin(draft, mutation):
    loop = draft["tasks"][3]
    if mutation == "duplicate_binding":
        loop["inputs"].append(deepcopy(loop["inputs"][0]))
    elif mutation == "duplicate_id":
        draft["tasks"].append(deepcopy(draft["tasks"][0]))
    elif mutation == "future_origin":
        loop["inputs"][0]["source"] = ref("resumen", "/workdir")
    elif mutation == "active_origin":
        loop["inputs"][0]["source"] = ref("procesar_facturas", "/workdir")
    elif mutation == "invalid_pointer":
        loop["inputs"][0]["source"]["path"] = "/invalid~2"
    elif mutation == "invalid_source":
        loop["inputs"][0]["source"]["source"] = "input"
    else:
        loop["inputs"][0]["source"] = ref("unknown", source="item")
    issue = next(item for item in active_task_reference_diagnostics(draft)
                 if item["loc"] == ["tasks", 3, "body", 0, "inputs", 0, "source"])
    assert "suggested_reference" not in issue


def test_nested_pointer_preserves_escaped_tokens(draft):
    loop = draft["tasks"][3]
    loop["inputs"][0]["source"]["path"] = "/folders/a~1b"
    loop["body"][0]["inputs"][0]["source"]["path"] = "/workdir/x~0y/0"
    issue = active_task_reference_diagnostics(draft)[0]
    assert issue["suggested_reference"] == ref("crear_carpeta_trabajo", "/folders/a~1b/x~0y/0")


def test_branch_outputs_do_not_escape_to_sibling_suggestions(draft):
    loop = draft["tasks"][3]
    draft["tasks"][3] = {"kind": "conditional", "id": "gate", "cases": [
        {"value": True, "tasks": [simple("private_origin")]},
        {"value": False, "tasks": [loop]},
    ]}
    loop["inputs"][0]["source"] = ref("private_origin", "/workdir")
    issues = active_task_reference_diagnostics(draft)
    assert len(issues) == 2
    assert "suggested_reference" not in issues[0]


def test_acquisition_does_not_activate_own_item_alias(draft):
    loop = draft["tasks"][3]
    loop["inputs"][0]["source"] = ref("fila", "/workdir", source="item")
    loop["get_transactions"] = [loop["body"].pop(0)]
    issue = next(item for item in active_task_reference_diagnostics(draft)
                 if "get_transactions" in item["loc"])
    assert "suggested_reference" not in issue


def test_origin_must_be_accessible_when_parent_input_is_bound(draft):
    loop = draft["tasks"][3]
    loop["inputs"][0]["source"] = ref("acquired_later", "/workdir")
    loop["get_transactions"] = [simple("acquired_later")]
    assert "suggested_reference" not in active_task_reference_diagnostics(draft)[0]


def test_partial_scan_never_claims_that_an_origin_is_unique(draft):
    draft["tasks"].extend(simple(f"filler_{i}") for i in range(10000))
    draft["tasks"].append(deepcopy(draft["tasks"][0]))
    assert active_task_reference_diagnostics(draft) == []


def test_large_non_task_collections_also_consume_budget(draft):
    draft["tasks"][3]["inputs"].extend([None] * 50001)
    assert active_task_reference_diagnostics(draft) == []


@pytest.mark.parametrize("value", [None, [], 7, {"tasks": None}, {"tasks": [None, {}, {"kind": "loop", "inputs": [None]}]},
                                   {"tasks": [{"id": [], "kind": "conditional", "cases": [0, {}]}]}])
def test_malformed_drafts_do_not_mask_original_validation_errors(value):
    assert active_task_reference_diagnostics(value) == []
