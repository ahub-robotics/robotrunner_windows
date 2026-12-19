"""Planner response transport preserves recursion without relaxing validation."""
from copy import deepcopy
import json
import socket

from langchain.agents.middleware import ModelRequest
from langchain.agents.structured_output import OutputToolBinding, ToolStrategy
from langchain_core.tools import StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_openrouter import ChatOpenRouter
from pydantic import BaseModel, ConfigDict, ValidationError
import pytest

from agents.utils.model_config import AgentModelConfigMiddleware, default_openrouter_model
from agents.utils.planner_model import PlannerChatOpenRouter, _strict_response_schema
from models.Plan import build_plan_model


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-not-a-real-key")

    def forbidden(*args, **kwargs):
        raise AssertionError("Transport tests must not connect to any service")

    monkeypatch.setattr(socket.socket, "connect", forbidden)


@pytest.fixture
def plan_type():
    class Registry:
        def get_catalog(self):
            return [{"agent_id": "browser"}, {"agent_id": "system"}, {"agent_id": "excel"}]

    return build_plan_model(Registry(), require_output_schema=True)


def binding(schema):
    return OutputToolBinding.from_schema_spec(ToolStrategy(schema=schema).schema_specs[0])


def walk(value):
    yield value
    if isinstance(value, dict):
        for item in value.values():
            yield from walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk(item)


def test_real_tool_strategy_schema_keeps_recursive_refs_and_size(plan_type):
    output = binding(plan_type)
    original = deepcopy(output.tool.args_schema)
    regular = convert_to_openai_tool(output.tool)["function"]["parameters"]
    model = default_openrouter_model("planner").with_response_schemas(plan_type)
    bound = model.bind_tools([output.tool], tool_choice="any", parallel_tool_calls=False)
    tool = bound.kwargs["tools"][0]
    parameters = tool["function"]["parameters"]

    assert parameters == _strict_response_schema(original)
    assert plan_type.model_json_schema() == original
    assert output.tool.args_schema == original
    assert len(json.dumps(parameters)) < len(json.dumps(regular)) / 4
    assert not any(value == {} for value in walk(parameters))
    refs = [value["$ref"] for value in walk(parameters) if isinstance(value, dict) and "$ref" in value]
    assert refs and all(ref.startswith("#/$defs/") for ref in refs)
    for ref in refs:
        target = parameters
        for part in ref[2:].split("/"):
            target = target[part.replace("~1", "/").replace("~0", "~")]
        assert isinstance(target, dict) and target
    assert tool["function"]["strict"] is True
    for node in walk(parameters):
        if isinstance(node, dict) and node.get("type") == "object":
            assert node["additionalProperties"] is False
            assert node["required"] == list(node["properties"])
    assert not any(isinstance(node, dict) and "default" in node for node in walk(parameters))
    assert bound.kwargs["tool_choice"] == "required"
    assert bound.kwargs["parallel_tool_calls"] is False


def test_original_pydantic_parser_still_rejects_nested_unknown_fields(plan_type):
    output = binding(plan_type)
    model = default_openrouter_model("planner").with_response_schemas(plan_type)
    model.bind_tools([output.tool])
    draft = {"objective": "Inspect a resource", "responsibilities": [], "blockers": [], "tasks": [{
        "kind": "simple", "id": "inspect", "title": "Inspect", "instructions": "Read the resource",
        "expected_results": "Observed status", "agent": "browser", "output_type": "object",
        "output_schema": {"type": "object", "properties": [
            {"name": "status", "schema": {"type": "string", ",": None}},
        ]},
    }]}
    original = deepcopy(draft)
    with pytest.raises(ValueError) as caught:
        output.parse(draft)
    assert isinstance(caught.value.__cause__, ValidationError)
    assert any(error["type"] == "extra_forbidden" and error["loc"][-1] == ","
               for error in caught.value.__cause__.errors())
    assert draft == original


def test_registration_and_model_override_preserve_config_without_mutating_shared_model(plan_type, monkeypatch):
    import agents.utils.model_config as config_module

    original = default_openrouter_model("planner")
    registered = original.with_response_schemas(plan_type)
    monkeypatch.setattr(config_module, "get_config", lambda: {"configurable": {"models": {
        "planner": {"model": "openai/gpt-6-sol", "temperature": 0.25},
    }}})
    configured = AgentModelConfigMiddleware("planner")._configured(
        ModelRequest(model=registered, messages=[], tools=[]))
    assert isinstance(configured.model, PlannerChatOpenRouter)
    assert configured.model.model_name == "openai/gpt-6-sol"
    assert configured.model._response_schemas == registered._response_schemas
    assert configured.model.client is registered.client is original.client
    assert configured.model_settings["temperature"] == 0.25
    assert configured.model_settings["timeout_ms"] == 120000
    assert configured.model_settings["retries"] is None
    assert original.model_name == "openai/gpt-6-luna" and original.temperature == 0.0
    assert original._response_schemas == {}
    sent = configured.model.bind_tools([binding(plan_type).tool]).kwargs["tools"][0]
    assert sent["function"]["parameters"] == _strict_response_schema(plan_type.model_json_schema())


def test_only_registered_exact_response_tools_are_preserved(plan_type):
    model = default_openrouter_model("planner")
    tool = binding(plan_type).tool
    ordinary = model.bind_tools([tool]).kwargs["tools"][0]
    assert "$defs" not in ordinary["function"]["parameters"]
    registered = model.with_response_schemas(plan_type)
    changed_schema = deepcopy(tool.args_schema)
    changed_schema["description"] = "Different contract with the same name"
    changed = StructuredTool(name=tool.name, description=tool.description, args_schema=changed_schema)
    sent = registered.bind_tools([changed]).kwargs["tools"][0]
    assert "$defs" not in sent["function"]["parameters"]
    renamed = StructuredTool(name="unregistered", description=tool.description, args_schema=tool.args_schema)
    sent = registered.bind_tools([renamed]).kwargs["tools"][0]
    assert "$defs" not in sent["function"]["parameters"]


@pytest.mark.parametrize("strict", [None, True])
def test_registered_tools_always_request_strict_single_response(plan_type, strict):
    model = default_openrouter_model("planner").with_response_schemas(plan_type)
    bound = model.bind_tools([binding(plan_type).tool], strict=strict)
    sent = bound.kwargs["tools"][0]
    assert sent["function"]["strict"] is True
    assert sent["function"]["parameters"] == _strict_response_schema(plan_type.model_json_schema())
    assert bound.kwargs["parallel_tool_calls"] is False


@pytest.mark.parametrize("options", [{"strict": False}, {"parallel_tool_calls": True}])
def test_registered_tools_reject_explicit_weaker_transport(plan_type, options):
    model = default_openrouter_model("planner").with_response_schemas(plan_type)
    with pytest.raises(ValueError, match="[Ss]trict|parallel_tool_calls=False"):
        model.bind_tools([binding(plan_type).tool], **options)


def test_model_default_parallel_conflict_is_not_silently_ignored(plan_type):
    model = PlannerChatOpenRouter(model="openai/gpt-6-luna", model_kwargs={"parallel_tool_calls": True})
    model = model.with_response_schemas(plan_type)
    with pytest.raises(ValueError, match="parallel_tool_calls=False"):
        model.bind_tools([binding(plan_type).tool])
    explicit = model.bind_tools([binding(plan_type).tool], parallel_tool_calls=False)
    assert explicit.kwargs["parallel_tool_calls"] is False


def test_patch_registration_and_invalid_registration_are_bounded(plan_type):
    class PlanPatch(BaseModel):
        model_config = ConfigDict(extra="forbid")
        operations: list[str]

    class Unrelated(BaseModel):
        value: str

    original = default_openrouter_model("planner")
    registered = original.with_response_schemas(plan_type, PlanPatch)
    assert set(registered._response_schemas) == {"Plan", "PlanPatch"}
    sent = registered.bind_tools([binding(PlanPatch).tool]).kwargs["tools"][0]
    assert sent["function"]["parameters"] == _strict_response_schema(PlanPatch.model_json_schema())
    with pytest.raises(ValueError, match="Only Plan and PlanPatch"):
        original.with_response_schemas(Unrelated)
    with pytest.raises(ValueError, match="Duplicate"):
        original.with_response_schemas(plan_type, plan_type)
    with pytest.raises(TypeError, match="Pydantic"):
        original.with_response_schemas({"type": "object"})
    assert original._response_schemas == {}


def test_specialist_factories_keep_their_standard_transport():
    for role in ("browser", "excel", "system", "document", "captcha_solver"):
        assert type(default_openrouter_model(role)) is ChatOpenRouter


def test_strict_normalization_preserves_value_constraints_and_literal_property_names():
    original = {"type": "object", "additionalProperties": False, "properties": {
        "default": {"type": "string", "default": "ready", "pattern": "^[a-z]+$", "minLength": 1},
        "count": {"type": "integer", "default": 0, "minimum": 0, "maximum": 10},
        "values": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 4},
        "optional": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
    }, "required": ["values"]}
    before = deepcopy(original)
    strict = _strict_response_schema(original)
    assert strict["required"] == ["default", "count", "values", "optional"]
    assert strict["properties"]["default"] == {"type": "string", "pattern": "^[a-z]+$", "minLength": 1}
    assert strict["properties"]["count"] == {"type": "integer", "minimum": 0, "maximum": 10}
    assert strict["properties"]["values"] == original["properties"]["values"]
    assert strict["properties"]["optional"]["anyOf"] == original["properties"]["optional"]["anyOf"]
    assert original == before
    assert _strict_response_schema(strict) == strict


@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": {}, "additionalProperties": True},
    {"type": "object", "additionalProperties": {"type": "string"}},
])
def test_strict_normalization_refuses_to_restrict_an_open_data_dictionary(schema):
    with pytest.raises(ValueError, match="closed objects"):
        _strict_response_schema(schema)


def test_current_prompt_examples_remain_valid_with_explicit_defaults(plan_type):
    jsonschema = pytest.importorskip("jsonschema")
    from prompts.planner_prompts import build_examples

    strict = _strict_response_schema(plan_type.model_json_schema())
    jsonschema.Draft202012Validator.check_schema(strict)
    validator = jsonschema.Draft202012Validator(strict)
    for example in build_examples(plan_type):
        plan = example["assistant"]
        payload = plan.model_dump(mode="json")
        validator.validate(payload)
        assert binding(plan_type).parse(payload) == plan


def test_strict_json_schema_rejects_observed_structural_errors(plan_type):
    jsonschema = pytest.importorskip("jsonschema")
    from prompts.planner_prompts import build_examples

    baseline = build_examples(plan_type)[-1]["assistant"].model_dump(mode="json")
    validator = jsonschema.Draft202012Validator(_strict_response_schema(plan_type.model_json_schema()))
    bad_schema = deepcopy(baseline)
    task = next(node for node in walk(bad_schema) if isinstance(node, dict) and node.get("kind") == "simple")
    task["output_schema"]["properties"][0]["schema"][","] = None
    bad_result = deepcopy(baseline)
    task = next(node for node in walk(bad_result) if isinstance(node, dict) and node.get("kind") == "conditional")
    task["result"] = None
    bad_kind = deepcopy(baseline)
    del bad_kind["tasks"][0]["kind"]
    for invalid in (bad_schema, bad_result, bad_kind):
        with pytest.raises(jsonschema.ValidationError):
            validator.validate(invalid)
        with pytest.raises(ValueError):
            binding(plan_type).parse(invalid)


def test_real_patch_schema_and_original_parser_accept_the_same_payload():
    jsonschema = pytest.importorskip("jsonschema")
    from services.plan_repair import PlanPatch

    original = PlanPatch.model_json_schema()
    strict = _strict_response_schema(original)
    jsonschema.Draft202012Validator.check_schema(strict)
    payload = {"base_sha256": "a" * 64, "operations": [
        {"op": "remove", "path": "/tasks/0/output_schema/properties/0/schema/,",
         "value": None, "value_json": None},
    ]}
    jsonschema.Draft202012Validator(strict).validate(payload)
    assert binding(PlanPatch).parse(payload).model_dump(mode="json") == payload
    assert strict["properties"]["operations"]["maxItems"] == original["properties"]["operations"]["maxItems"]
    properties = strict["$defs"]["PatchOperation"]["properties"]
    assert properties["value_json"]["anyOf"][0]["maxLength"] == 262144
    assert properties["value"]["anyOf"][0]["maxLength"] == 262144
