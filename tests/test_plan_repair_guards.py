"""Planner corrections may fix references but must conserve declared work/data."""

from copy import deepcopy

import pytest

from services.plan_repair import PlanRepairError
from services.plan_repair_guards import PlanPreservationError, assert_repair_preserves_data


def ref(key="producer", path="/value"):
    return {"source": "task", "key": key, "path": path}


def task(name, *inputs):
    return {"kind": "simple", "id": name,
            "inputs": [{"name": field, "source": ref()} for field in inputs]}


def gate(name, children=None, result=None, value=True):
    return {"kind": "conditional", "id": name,
            "cases": [{"value": value, "tasks": children or [], "result": result}]}


def caught(before, candidate):
    original, unchanged_candidate = deepcopy(before), deepcopy(candidate)
    with pytest.raises(PlanPreservationError) as raised:
        assert_repair_preserves_data(before, candidate)
    assert before == original
    assert candidate == unchanged_candidate
    assert isinstance(raised.value, PlanRepairError)
    return raised.value.preservation_errors


def test_real_six_operation_pattern_reports_every_lost_input_and_export():
    # Reduced from the accepted patch that nulled two nested results, removed
    # four report inputs and added an empty false case to pass scope validation.
    report = task("report_block", "guard_id", "table_valid", "manifest_valid", "manifest_path")
    inner = gate("gate_coverage", [task("report_success")], ref("report_success", ""))
    outer = gate("gate_manifest", [inner], ref("gate_coverage"))
    before = {"tasks": [outer, report]}
    candidate = deepcopy(before)
    candidate["tasks"][0]["cases"].append({"value": False, "tasks": [], "result": None})
    candidate["tasks"][0]["cases"][0]["result"] = None
    candidate["tasks"][0]["cases"][0]["tasks"][0]["cases"][0]["result"] = None
    candidate["tasks"][1]["inputs"] = []
    errors = caught(before, candidate)
    assert len(errors) == 6
    assert sum(error["code"] == "result_removed" for error in errors) == 2
    assert sum(error["code"] == "input_removed" for error in errors) == 4
    assert all({"code", "task_id", "loc", "msg"} <= error.keys() for error in errors)


def test_reference_corrections_preserve_inputs_and_non_null_exports():
    before = {"tasks": [gate("gate", [task("download", "workdir", "guard_id")], ref("invalid_parent"))]}
    candidate = deepcopy(before)
    case = candidate["tasks"][0]["cases"][0]
    case["result"] = ref("download", "")
    case["tasks"][0]["inputs"][0]["source"] = ref("prepare", "/workdir")
    case["tasks"][0]["inputs"][1]["source"] = ref("protect", "/guard_id")
    assert_repair_preserves_data(before, candidate)


def test_moving_a_task_between_scopes_with_the_same_bindings_is_allowed():
    report = task("report", "guard_id")
    before = {"tasks": [gate("gate", [report], None), task("prepare")]}
    candidate = deepcopy(before)
    moved = candidate["tasks"][0]["cases"][0]["tasks"].pop()
    candidate["tasks"].append(moved)
    assert_repair_preserves_data(before, candidate)


def test_a_misplaced_case_can_move_into_its_control_without_losing_nested_tasks():
    before = {"tasks": [gate("gate", [], None), {"value": False, "tasks": [task("report", "reason")]}]}
    candidate = deepcopy(before)
    case = candidate["tasks"].pop()
    candidate["tasks"][0]["cases"].append(case)
    assert_repair_preserves_data(before, candidate)
    candidate["tasks"][0]["cases"][1]["tasks"] = []
    assert [error["task_id"] for error in caught(before, candidate)] == ["report"]


def test_missing_false_case_may_be_added_without_altering_existing_export():
    before = {"tasks": [gate("gate", [task("done")], ref("done", ""))]}
    candidate = deepcopy(before)
    candidate["tasks"][0]["cases"].append({"value": False, "tasks": [], "result": None})
    assert_repair_preserves_data(before, candidate)


@pytest.mark.parametrize("change,code", [
    ("remove", "task_removed"), ("rename", "task_removed"), ("duplicate", "task_duplicated"),
])
def test_unique_valid_task_ids_cannot_disappear_or_become_ambiguous(change, code):
    before = {"tasks": [task("work", "input_data")]}
    candidate = deepcopy(before)
    if change == "remove":
        candidate["tasks"] = []
    elif change == "rename":
        candidate["tasks"][0]["id"] = "renamed_work"
    else:
        candidate["tasks"].append(deepcopy(candidate["tasks"][0]))
    assert [error["code"] for error in caught(before, candidate)] == [code]


def test_invalid_or_duplicate_base_ids_can_be_repaired_or_renamed():
    before = {"tasks": [task("duplicate"), task("duplicate"), task("INVALID-ID"), {"kind": "simple"}]}
    candidate = {"tasks": [task("first"), task("second"), task("valid_id"), task("new_id")]}
    assert_repair_preserves_data(before, candidate)


def test_unique_descendants_still_survive_when_their_container_id_is_invalid():
    before = {"tasks": [gate("INVALID", [task("valid_work")], None)]}
    candidate = {"tasks": []}
    assert [error["task_id"] for error in caught(before, candidate)] == ["valid_work"]


@pytest.mark.parametrize("change,code", [
    ("remove", "input_removed"), ("rename", "input_removed"), ("duplicate", "input_duplicated"),
])
def test_unique_valid_input_names_are_conserved(change, code):
    before = {"tasks": [task("work", "hash")]}
    candidate = deepcopy(before)
    inputs = candidate["tasks"][0]["inputs"]
    if change == "remove":
        inputs.clear()
    elif change == "rename":
        inputs[0]["name"] = "new_hash"
    else:
        inputs.append(deepcopy(inputs[0]))
    assert [error["code"] for error in caught(before, candidate)] == [code]


def test_invalid_or_duplicate_base_input_names_are_left_to_plan_validation():
    before = {"tasks": [task("work", "duplicate", "duplicate", "INVALID")]}
    candidate = {"tasks": [task("work", "first", "second", "valid_name")]}
    assert_repair_preserves_data(before, candidate)


@pytest.mark.parametrize("change,code", [
    ("null", "result_removed"), ("remove_result", "result_removed"),
    ("remove_case", "case_removed"), ("rename_case", "case_removed"),
    ("duplicate_case", "case_duplicated"),
])
def test_unique_case_exports_cannot_be_discarded(change, code):
    before = {"tasks": [gate("gate", [], ref("producer"))]}
    candidate = deepcopy(before)
    cases = candidate["tasks"][0]["cases"]
    if change == "null":
        cases[0]["result"] = None
    elif change == "remove_result":
        del cases[0]["result"]
    elif change == "remove_case":
        cases.clear()
    elif change == "rename_case":
        cases[0]["value"] = False
    else:
        cases.append(deepcopy(cases[0]))
    assert [error["code"] for error in caught(before, candidate)] == [code]


def test_case_reordering_and_reference_replacement_are_allowed():
    control = gate("gate", [], ref("one"), value=True)
    control["cases"].append({"value": False, "tasks": [], "result": ref("two")})
    before = {"tasks": [control]}
    candidate = deepcopy(before)
    candidate["tasks"][0]["cases"].reverse()
    for case in candidate["tasks"][0]["cases"]:
        case["result"] = ref("corrected")
    assert_repair_preserves_data(before, candidate)


def test_true_and_one_are_distinct_case_values_but_one_and_float_one_are_ambiguous():
    control = gate("switch", [], ref("bool_result"), value=True)
    control["cases"].append({"value": 1, "tasks": [], "result": ref("numeric_result")})
    before = {"tasks": [control]}
    candidate = deepcopy(before)
    candidate["tasks"][0]["cases"][1]["result"] = None
    assert [error["code"] for error in caught(before, candidate)] == ["result_removed"]
    before["tasks"][0]["cases"].append({"value": 1.0, "tasks": [], "result": ref("ambiguous")})
    candidate = deepcopy(before)
    candidate["tasks"][0]["cases"][1]["value"] = "integer_case"
    candidate["tasks"][0]["cases"][2]["value"] = "float_case"
    assert_repair_preserves_data(before, candidate)


@pytest.mark.parametrize("value", [None, "", "false", False, 0, 1.25])
def test_all_valid_json_scalar_case_values_are_protected(value):
    before = {"tasks": [gate("gate", [], ref(), value=value)]}
    candidate = deepcopy(before)
    candidate["tasks"][0]["cases"][0]["result"] = None
    assert [error["code"] for error in caught(before, candidate)] == ["result_removed"]


def test_invalid_case_values_and_missing_values_are_left_to_plan_validation():
    control = gate("gate", [], ref(), value=[])
    control["cases"].append({"tasks": [], "result": ref()})
    before = {"tasks": [control]}
    candidate = deepcopy(before)
    candidate["tasks"][0]["cases"] = [{"value": True, "tasks": [], "result": None}]
    assert_repair_preserves_data(before, candidate)


def test_non_task_data_with_ids_is_not_treated_as_work():
    before = {"tasks": [task("work")]}
    before["tasks"][0]["output_schema"] = {"example": {"kind": "simple", "id": "data_not_task"}}
    candidate = deepcopy(before)
    del candidate["tasks"][0]["output_schema"]
    assert_repair_preserves_data(before, candidate)


def test_guard_does_not_infer_instructions_or_validate_reference_semantics():
    before = {"tasks": [task("work", "input_data")]}
    candidate = deepcopy(before)
    candidate["tasks"][0]["instructions"] = "Updated by the model"
    candidate["tasks"][0]["inputs"][0]["source"] = {"invalid": "Plan must reject this"}
    assert_repair_preserves_data(before, candidate)


def test_all_independent_losses_are_reported_together():
    before = {"tasks": [task("one"), task("two", "keep"), gate("gate", [], ref())]}
    candidate = deepcopy(before)
    candidate["tasks"].pop(0)
    candidate["tasks"][0]["inputs"] = []
    candidate["tasks"][1]["cases"][0]["result"] = None
    errors = caught(before, candidate)
    assert {error["code"] for error in errors} == {"task_removed", "input_removed", "result_removed"}
