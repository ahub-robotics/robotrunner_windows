"""Local planner patches preserve unrelated workflow data and fail atomically."""

from copy import deepcopy
import json

import pytest
from pydantic import ValidationError

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent
from services.plan_repair import (
    MAX_JSON_DEPTH, MAX_OPERATIONS, MAX_PATH_LENGTH, MAX_VALUE_JSON_LENGTH,
    PatchOperation, PlanPatch, PlanRepairError, apply_plan_patch, hash_draft, resolve_operation_value,
)


def operation(op, path, value=None):
    return {"op": op, "path": path, "value_json": json.dumps(value)}


def patch(draft, *operations):
    return {"base_sha256": hash_draft(draft), "operations": list(operations)}


def test_hash_is_canonical_for_objects_but_preserves_values_and_list_order():
    assert hash_draft({"b": 2, "a": [1, "á"]}) == hash_draft({"a": [1, "á"], "b": 2})
    assert hash_draft({"a": [1, 2]}) != hash_draft({"a": [2, 1]})
    assert hash_draft({"a": True}) != hash_draft({"a": 1})


def test_sequential_object_and_array_operations_return_an_independent_copy():
    draft = {"rows": [{"id": "a"}, {"id": "b"}], "metadata": {"untouched": [1]}}
    original = deepcopy(draft)
    candidate = apply_plan_patch(draft, patch(draft,
        operation("test", "/rows/0/id", "a"),
        operation("add", "/rows/1", {"id": "middle"}),
        operation("replace", "/rows/2/id", "last"),
        operation("remove", "/rows/0"),
        operation("add", "/rows/-", {"id": "appended"}),
        operation("add", "/new", None)))
    assert candidate["rows"] == [{"id": "middle"}, {"id": "last"}, {"id": "appended"}]
    assert candidate["new"] is None
    candidate["metadata"]["untouched"].append(2)
    assert draft == original


def test_add_to_existing_object_key_replaces_it_and_add_at_array_length_appends():
    draft = {"a": 1, "rows": []}
    result = apply_plan_patch(draft, patch(draft,
        operation("add", "/a", 2), operation("add", "/rows/0", "first")))
    assert result == {"a": 2, "rows": ["first"]}


def test_pointer_decodes_escapes_once_and_supports_empty_object_keys():
    draft = {"a/b": {"~1": 1}, "": 2, "-": 3}
    result = apply_plan_patch(draft, patch(draft,
        operation("replace", "/a~1b/~01", 7),
        operation("replace", "/", 8),
        operation("remove", "/-")))
    assert result == {"a/b": {"~1": 7}, "": 8}


def test_stale_patch_cannot_change_a_newer_draft():
    first = {"value": 1}
    repair = patch(first, operation("replace", "/value", 3))
    current = {"value": 2}
    with pytest.raises(PlanRepairError, match="stale"):
        apply_plan_patch(current, repair)
    assert current == {"value": 2}


def test_failure_after_successful_operation_is_atomic():
    draft = {"value": 1, "items": ["original"]}
    original = deepcopy(draft)
    with pytest.raises(PlanRepairError, match=r"operations\[1\].*must exist"):
        apply_plan_patch(draft, patch(draft,
            operation("replace", "/value", 2), operation("remove", "/missing")))
    assert draft == original


@pytest.mark.parametrize("op,path", [
    ("remove", "/missing"), ("replace", "/missing"), ("test", "/missing"),
    ("add", "/missing/child"), ("replace", "/scalar/child"),
    ("add", "/rows/2"), ("remove", "/rows/1"),
    ("replace", "/rows/-"), ("test", "/rows/-"),
    ("add", "/rows/01"), ("add", "/rows/+0"), ("add", "/rows/-1"),
    ("add", "/rows/١"), ("add", "/rows/-/child"),
])
def test_invalid_targets_and_indices_are_rejected(op, path):
    draft = {"rows": ["one"], "scalar": True}
    original = deepcopy(draft)
    with pytest.raises(PlanRepairError):
        apply_plan_patch(draft, patch(draft, operation(op, path)))
    assert draft == original


@pytest.mark.parametrize("path", ["", "#/a", "a", "/~", "/~2", "/a~x", "/" + "x" * MAX_PATH_LENGTH])
def test_invalid_json_pointers_and_root_replacement_are_rejected(path):
    with pytest.raises(ValidationError):
        PatchOperation(op="replace", path=path, value_json="null")


@pytest.mark.parametrize("text", [
    "", "undefined", "1 2", '{"a":1,}', '{"a":1,"a":2}',
    '{"nested":{"a":1,"a":2}}', "NaN", "Infinity", "-Infinity", "1e9999", "[NaN]",
    '["unterminated]', '"raw\nnewline"',
])
def test_value_json_must_be_strict_and_finite_without_duplicate_keys(text):
    with pytest.raises(ValidationError):
        PatchOperation(op="add", path="/value", value_json=text)


def test_remove_accepts_only_null_values_in_either_encoding():
    assert PatchOperation(op="remove", path="/value", value_json=" null ").value_json == " null "
    assert resolve_operation_value(PatchOperation(op="remove", path="/value", value=None)) is None
    assert resolve_operation_value(PatchOperation(op="remove", path="/value")) is None
    with pytest.raises(ValidationError):
        PatchOperation(op="remove", path="/value", value_json='"null"')
    for value in ("null", 0, False, "", 1.5):
        with pytest.raises(ValidationError):
            PatchOperation(op="remove", path="/value", value=value)


@pytest.mark.parametrize("value", ["informe_bloqueo_manifiesto", "true", "null", "", 42, 1.25, True, False, None])
def test_native_scalars_are_applied_without_double_encoding_or_type_coercion(value):
    draft = {"value": "old"}
    op = {"op": "replace", "path": "/value", "value": value, "value_json": None}
    parsed = PatchOperation.model_validate(op)
    assert resolve_operation_value(parsed) == value
    assert type(resolve_operation_value(parsed)) is type(value)
    result = apply_plan_patch(draft, patch(draft, op))
    assert result["value"] == value
    assert type(result["value"]) is type(value)
    assert draft == {"value": "old"}


@pytest.mark.parametrize("value", [False, 0, "", "informe"])
def test_two_non_null_value_encodings_are_rejected(value):
    with pytest.raises(ValidationError, match="not both"):
        PatchOperation(op="replace", path="/value", value=value, value_json="null")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), {}, [], (1,), b"text"])
def test_native_values_reject_nonfinite_numbers_and_non_scalars(value):
    with pytest.raises(ValidationError):
        PatchOperation(op="replace", path="/value", value=value)


def test_malformed_json_text_is_never_reinterpreted_as_a_native_string():
    draft = {"key": "old"}
    with pytest.raises(PlanRepairError, match="value_json"):
        apply_plan_patch(draft, patch(draft, {
            "op": "replace", "path": "/key", "value": None,
            "value_json": "informe_bloqueo_manifiesto",
        }))
    assert draft == {"key": "old"}


def test_native_and_legacy_json_operations_can_be_mixed_in_one_atomic_patch():
    draft = {"name": "old", "rows": [], "obsolete": True}
    result = apply_plan_patch(draft, patch(draft,
        {"op": "replace", "path": "/name", "value": "new"},
        operation("add", "/rows/-", {"value": False, "tasks": []}),
        operation("test", "/name", "new"),
        {"op": "remove", "path": "/obsolete", "value": None, "value_json": None}))
    assert result == {"name": "new", "rows": [{"value": False, "tasks": []}]}
    assert draft == {"name": "old", "rows": [], "obsolete": True}


def test_patch_contract_rejects_extra_fields_invalid_hash_and_limits():
    draft = {"value": 1}
    valid = patch(draft, operation("replace", "/value", 2))
    assert PlanPatch.model_validate({**valid, "base_sha256": valid["base_sha256"].upper()}).base_sha256 == valid["base_sha256"]
    for invalid in [
        {**valid, "extra": True},
        {**valid, "base_sha256": "g" * 64},
        {**valid, "base_sha256": "0" * 63},
        {**valid, "operations": []},
        {**valid, "operations": valid["operations"] * (MAX_OPERATIONS + 1)},
        {**valid, "operations": [{**valid["operations"][0], "unknown": 1}]},
        {**valid, "operations": [operation("move", "/value")]},
        {**valid, "operations": [{"op": "add", "path": "/value", "value_json": 1}]},
        {**valid, "operations": [{"op": "add", "path": "/value", "value_json": " " * (MAX_VALUE_JSON_LENGTH + 1)}]},
        {**valid, "operations": [{"op": "add", "path": "/value", "value": "x" * (MAX_VALUE_JSON_LENGTH + 1)}]},
    ]:
        with pytest.raises(ValidationError):
            PlanPatch.model_validate(invalid)


@pytest.mark.parametrize("first,second", [
    (1, 1.0), ({"x": 1, "y": [2]}, {"y": [2.0], "x": 1.0}),
    (None, None), (False, False), ("same", "same"),
])
def test_test_operation_uses_json_equality(first, second):
    draft = {"value": first}
    assert apply_plan_patch(draft, patch(draft, operation("test", "/value", second))) == draft


@pytest.mark.parametrize("first,second", [(True, 1), (False, 0), ([1], [True]), ({"a": 1}, {"a": True}), ("1", 1)])
def test_test_operation_does_not_conflate_booleans_strings_and_numbers(first, second):
    draft = {"value": first}
    with pytest.raises(PlanRepairError, match="test operation"):
        apply_plan_patch(draft, patch(draft, operation("test", "/value", second)))


@pytest.mark.parametrize("draft", [[], {1: "bad key"}, {"v": float("inf")}, {"v": (1, 2)}, {"v": object()}])
def test_hash_rejects_non_json_drafts(draft):
    with pytest.raises(PlanRepairError):
        hash_draft(draft)


def test_depth_cycles_and_aggregate_limits_are_enforced(monkeypatch):
    cycle = {}
    cycle["self"] = cycle
    with pytest.raises(PlanRepairError, match="cycles"):
        hash_draft(cycle)
    nested = {"v": None}
    for _ in range(MAX_JSON_DEPTH + 1):
        nested = {"v": nested}
    with pytest.raises(PlanRepairError, match="nesting"):
        hash_draft(nested)
    monkeypatch.setattr("services.plan_repair.MAX_PATCH_VALUE_LENGTH", 5)
    with pytest.raises(ValidationError, match="combined"):
        PlanPatch.model_validate(patch({"v": 1}, operation("add", "/a", "abc"), operation("add", "/b", "def")))
    with pytest.raises(ValidationError, match="combined"):
        PlanPatch.model_validate(patch({"v": 1},
            {"op": "add", "path": "/a", "value": "abc"},
            {"op": "add", "path": "/b", "value": "def"}))
    monkeypatch.setattr("services.plan_repair.MAX_PATCH_VALUE_LENGTH", 1_048_576)
    monkeypatch.setattr("services.plan_repair.MAX_DRAFT_BYTES", 25)
    draft = {"a": 1}
    with pytest.raises(PlanRepairError, match="serialized size"):
        apply_plan_patch(draft, patch(draft, operation("add", "/b", "x" * 30)))
    assert draft == {"a": 1}


def test_mutated_pydantic_instances_are_revalidated():
    draft = {"value": 1}
    parsed = PlanPatch.model_validate(patch(draft, operation("replace", "/value", 2)))
    parsed.operations[0].path = ""
    with pytest.raises(PlanRepairError, match="Invalid PlanPatch"):
        apply_plan_patch(draft, parsed)
    assert draft == {"value": 1}


def test_small_real_failure_pattern_is_repaired_without_rewriting_workflow():
    registry = AgentRegistry()
    registry.register("system", FunctionAgent(lambda *_: {}), "system")
    Plan = build_plan_model(registry, require_output_schema=True)
    scalar = {"type": "boolean", "properties": [], "items": None, "nullable": False}
    producer = {
        "kind": "simple", "id": "preflight", "title": "Preflight", "instructions": "Verify prerequisites",
        "expected_results": "Verified readiness", "agent": "system", "output_type": "object",
        "output_schema": {"type": "object", "properties": [{"name": "ready", "schema": scalar}]},
    }
    draft = {
        "objective": "Preserve the planned flow", "responsibilities": [], "blockers": [],
        "tasks": [producer, {
            "kind": "conditional", "id": "gate", "title": "Gate", "instructions": "Continue only when ready",
            "expected_results": "Selected branch", "mode": "if",
            "condition": {"mode": "all", "predicates": [{
                "left": {"source": "task", "key": "preflight", "path": "/ready"},
                "operator": "eq", "right": True,
            }]},
            "cases": [{"value": True, "tasks": []}], "default_case": {"tasks": [], "result": None},
        }],
    }
    scalar[","] = None
    original = deepcopy(draft)
    with pytest.raises(ValidationError):
        Plan.model_validate(draft)
    candidate = apply_plan_patch(draft, patch(draft,
        operation("remove", "/tasks/0/output_schema/properties/0/schema/,"),
        operation("replace", "/tasks/1/default_case", None),
        operation("add", "/tasks/1/cases/-", {"value": False, "tasks": [], "result": None})))
    assert Plan.model_validate(candidate).tasks[1].cases[1].value is False
    assert candidate["tasks"][1]["condition"] == draft["tasks"][1]["condition"]
    assert candidate["tasks"][0]["instructions"] == draft["tasks"][0]["instructions"]
    assert draft == original


def test_applying_a_patch_never_implies_accepting_a_plan():
    draft = {"not_a_plan": True}
    candidate = apply_plan_patch(draft, patch(draft, operation("add", "/anything", "still invalid")))
    assert candidate == {"not_a_plan": True, "anything": "still invalid"}
