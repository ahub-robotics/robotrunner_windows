"""Exercise local planner repairs through the real graph, without network calls."""

from copy import deepcopy
import asyncio
import json
import socket

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field, ValidationError
import pytest

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent
from orchestration.planner_runtime import ValidatedPlanner
from services.plan_repair import hash_draft
from services.planner_validation import PlannerValidationError


class ScriptedPatchPlanner(BaseChatModel):
    """Record the actual narrowed tools and return one scripted tool call."""

    responses: list[AIMessage]
    calls: list = Field(default_factory=list)
    tool_bindings: list = Field(default_factory=list)

    @property
    def _llm_type(self):
        return "offline-patch-planner"

    def bind_tools(self, tools, **kwargs):
        self.tool_bindings.append([
            tool.get("function", tool).get("name") if isinstance(tool, dict) else tool.name
            for tool in tools
        ])
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        index = len(self.calls)
        assert index < len(self.responses), "Planner made an unexpected extra model call"
        self.calls.append(deepcopy(messages))
        return ChatResult(generations=[ChatGeneration(message=self.responses[index].model_copy(deep=True))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Planner repair regressions must not access the network")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def scalar(kind="string"):
    return {"type": kind}


def object_schema(**fields):
    return {"type": "object", "properties": [
        {"name": name, "schema": schema} for name, schema in fields.items()
    ]}


def simple(key, schema, inputs=None):
    return {"kind": "simple", "id": key, "title": key,
            "instructions": "Preserve the observed guard and validate the artifact hash",
            "expected_results": "Verified output", "agent": "system", "inputs": inputs or [],
            "output_type": schema["type"], "output_schema": schema}


def ref(key, path=""):
    return {"source": "task", "key": key, "path": path}


@pytest.fixture
def plan_type():
    registry = AgentRegistry()
    registry.register("system", FunctionAgent(lambda *_: {}), "System")
    return build_plan_model(registry, require_output_schema=True)


@pytest.fixture
def valid_draft(plan_type):
    draft = {"objective": "Publish a verified artifact", "responsibilities": [], "blockers": [], "tasks": [
        simple("prepare", object_schema(ready=scalar("boolean"), guard_id=scalar(), sha256=scalar())),
        {"kind": "conditional", "id": "publication_gate", "title": "Verify readiness",
         "instructions": "Publish only when ready", "expected_results": "Observed outcome",
         "inputs": [], "mode": "if", "selector": None,
         "condition": {"mode": "all", "predicates": [
             {"left": ref("prepare", "/ready"), "operator": "eq", "right": True}]},
         "cases": [{"value": True, "tasks": [
             simple("publish", object_schema(accepted=scalar("boolean")), [
                 {"name": "guard_id", "source": ref("prepare", "/guard_id")},
                 {"name": "expected_sha256", "source": ref("prepare", "/sha256")},
             ])], "result": ref("publish")},
             {"value": False, "tasks": [], "result": None}],
         "default_case": None},
    ]}
    plan_type.model_validate(draft)
    return draft


COMMA_POINTER = "/tasks/1/cases/0/tasks/0/output_schema/properties/0/schema/,"


def invalid_comma(draft):
    draft = deepcopy(draft)
    draft["tasks"][1]["cases"][0]["tasks"][0]["output_schema"]["properties"][0]["schema"][","] = None
    return draft


def operation(op, path, value=None):
    return {"op": op, "path": path, "value_json": json.dumps(value, ensure_ascii=False)}


def patch(draft, *operations):
    return {"base_sha256": hash_draft(draft), "operations": list(operations)}


def response(name, args, index):
    return AIMessage(content="", tool_calls=[
        {"name": name, "args": args, "id": f"proposal-{index}", "type": "tool_call"}
    ])


def configuration(path, retries=2):
    return {"recursion_limit": 12, "configurable": {"planner": {
        "max_validation_retries": retries, "diagnostics_path": str(path)}}}


def invoke(plan_type, model, path, retries=2):
    planner = ValidatedPlanner(model, plan_type, "Produce the requested plan.")
    return planner.invoke({"messages": [{"role": "user", "content": "Publish the artifact"}]},
                          config=configuration(path, retries))


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_valid_initial_plan_needs_no_repair_tool(plan_type, valid_draft, tmp_path):
    model = ScriptedPatchPlanner(responses=[response("Plan", valid_draft, 0)])
    result = invoke(plan_type, model, tmp_path / "attempts.jsonl")
    assert result["structured_response"] == plan_type.model_validate(valid_draft)
    assert model.tool_bindings == [["Plan"]]
    assert len(model.calls) == 1


def test_two_small_patches_preserve_tasks_bindings_and_fix_hidden_if_error(plan_type, valid_draft, tmp_path):
    invalid = invalid_comma(valid_draft)
    gate = invalid["tasks"][1]
    gate["cases"].pop()
    gate["default_case"] = {"tasks": [], "result": None}
    first_candidate = deepcopy(invalid)
    del first_candidate["tasks"][1]["cases"][0]["tasks"][0]["output_schema"]["properties"][0]["schema"][","]
    with pytest.raises(ValidationError, match="Un if no admite default_case"):
        plan_type.model_validate(first_candidate)
    first = patch(invalid, operation("remove", COMMA_POINTER))
    second = patch(first_candidate,
                   operation("add", "/tasks/1/cases/-", {"value": False, "tasks": [], "result": None}),
                   operation("replace", "/tasks/1/default_case", None))
    original = deepcopy(invalid)
    model = ScriptedPatchPlanner(responses=[response("Plan", invalid, 0),
        response("PlanPatch", first, 1), response("PlanPatch", second, 2)])
    path = tmp_path / "attempts.jsonl"
    result = invoke(plan_type, model, path)
    assert result["structured_response"] == plan_type.model_validate(valid_draft)
    assert invalid == original
    assert model.tool_bindings == [["Plan"], ["PlanPatch"], ["PlanPatch"]]
    assert hash_draft(invalid) in str(model.calls[1])
    assert hash_draft(first_candidate) in str(model.calls[2])
    # The parent validator is masked by the bad child, but both corrections
    # must already be visible to the model within its fixed retry budget.
    feedback = "\n".join(str(message.content) for message in model.calls[1] if message.type == "tool")
    assert "Valores observados en cases: [true]" in feedback
    assert "Casos booleanos que faltan: [false]" in feedback
    assert "MISMO parche" in feedback
    assert len(model.calls) == 3
    rejected = [r for r in records(path) if r["status"] == "validation_error"]
    assert len(rejected) == 2
    assert records(path)[-1]["status"] == "accepted"
    assert records(path)[-1]["validation_errors"] == 2


@pytest.mark.parametrize("invalid_patch", ["stale_hash", "missing_path", "invalid_contract"])
def test_invalid_patches_exhaust_existing_budget_without_extra_model_call(
        plan_type, valid_draft, tmp_path, invalid_patch):
    invalid = invalid_comma(valid_draft)
    repair = patch(invalid, operation("remove", COMMA_POINTER))
    if invalid_patch == "stale_hash":
        repair["base_sha256"] = "0" * 64
    elif invalid_patch == "missing_path":
        repair["operations"] = [operation("remove", "/tasks/99")]
    else:
        repair["operations"] = [{"op": "delete_everything", "path": COMMA_POINTER, "value_json": "null"}]
    before = deepcopy(invalid)
    model = ScriptedPatchPlanner(responses=[response("Plan", invalid, 0),
        response("PlanPatch", repair, 1), response("PlanPatch", repair, 2)])
    path = tmp_path / "attempts.jsonl"
    with pytest.raises(PlannerValidationError) as caught:
        invoke(plan_type, model, path)
    assert caught.value.reason == "validation_exhausted"
    assert caught.value.validation_errors == 3
    assert len(model.calls) == 3
    assert invalid == before
    assert records(path)[-1]["terminal"] is True
    assert not any(r["status"] == "accepted" for r in records(path))


def test_stale_patch_does_not_replace_the_base_for_next_correction(plan_type, valid_draft, tmp_path):
    invalid = invalid_comma(valid_draft)
    good = patch(invalid, operation("remove", COMMA_POINTER))
    stale = deepcopy(good)
    stale["base_sha256"] = "0" * 64
    model = ScriptedPatchPlanner(responses=[response("Plan", invalid, 0),
        response("PlanPatch", stale, 1), response("PlanPatch", good, 2)])
    result = invoke(plan_type, model, tmp_path / "attempts.jsonl")
    assert result["structured_response"] == plan_type.model_validate(valid_draft)
    assert hash_draft(invalid) in str(model.calls[2])
    assert model.tool_bindings == [["Plan"], ["PlanPatch"], ["PlanPatch"]]


def test_patch_cannot_convert_rejected_plan_into_unconfirmed_business_blockers(plan_type, valid_draft, tmp_path):
    invalid = deepcopy(valid_draft)
    invalid['tasks'] = []  # Neither tasks nor confirmed blockers: an invalid initial proposal.
    retreat = patch(invalid, operation("replace", "/blockers", ["Cannot generate valid JSON"]))
    model = ScriptedPatchPlanner(responses=[response("Plan", invalid, 0), response("PlanPatch", retreat, 1)])
    with pytest.raises(PlannerValidationError) as caught:
        invoke(plan_type, model, tmp_path / "attempts.jsonl")
    assert caught.value.reason == "unresolved_blockers"
    assert len(model.calls) == 2


def test_patch_cannot_pass_by_discarding_inputs_and_result(plan_type, valid_draft, tmp_path):
    invalid = invalid_comma(valid_draft)
    discard = patch(invalid, operation("remove", COMMA_POINTER),
                    operation("replace", "/tasks/1/cases/0/tasks/0/inputs", []),
                    operation("replace", "/tasks/1/cases/0/result", None))
    good = patch(invalid, operation("remove", COMMA_POINTER))
    model = ScriptedPatchPlanner(responses=[response("Plan", invalid, 0),
        response("PlanPatch", discard, 1), response("PlanPatch", good, 2)])
    path = tmp_path / "attempts.jsonl"
    result = invoke(plan_type, model, path)
    assert result['structured_response'] == plan_type.model_validate(valid_draft)
    assert hash_draft(invalid) in str(model.calls[2])
    rejected = [record for record in records(path) if record['status'] == 'validation_error']
    assert len(rejected) == 2
    assert len(rejected[-1]['error']['preservation_errors']) == 3
    assert sum(record['status'] == 'repair_applied' for record in records(path)) == 1


def test_zero_corrections_never_exposes_patch_tool(plan_type, valid_draft, tmp_path):
    model = ScriptedPatchPlanner(responses=[response("Plan", invalid_comma(valid_draft), 0)])
    with pytest.raises(PlannerValidationError) as caught:
        invoke(plan_type, model, tmp_path / "attempts.jsonl", retries=0)
    assert caught.value.validation_errors == 1
    assert model.tool_bindings == [["Plan"]]


def test_async_repairs_and_reused_planner_keep_invocation_state_isolated(plan_type, valid_draft, tmp_path):
    invalid = invalid_comma(valid_draft)
    repair = patch(invalid, operation("remove", COMMA_POINTER))
    model = ScriptedPatchPlanner(responses=[response("Plan", invalid, 0),
        response("PlanPatch", repair, 1), response("Plan", valid_draft, 2)])
    planner = ValidatedPlanner(model, plan_type, "Produce the requested plan.")
    payload = {"messages": [{"role": "user", "content": "Publish the artifact"}]}
    before = deepcopy(payload)

    async def run():
        first = await planner.ainvoke(payload, config=configuration(tmp_path / "first.jsonl"))
        second = await planner.ainvoke(payload, config=configuration(tmp_path / "second.jsonl"))
        return first, second

    first, second = asyncio.run(run())
    assert first["structured_response"] == second["structured_response"] == plan_type.model_validate(valid_draft)
    assert payload == before
    assert model.tool_bindings == [["Plan"], ["PlanPatch"], ["Plan"]]
    assert records(tmp_path / "first.jsonl")[-1]["validation_errors"] == 1
    assert records(tmp_path / "second.jsonl")[-1]["validation_errors"] == 0
