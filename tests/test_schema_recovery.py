"""Repair a real failed executor offline; preserve data, adapters and checkpoints."""

from copy import deepcopy
import json

import pytest
from pydantic import ValidationError

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, DebugConsole, FunctionAgent, WorkflowExecutor
from orchestration.executor import schema_recovery
from orchestration.executor.schema_recovery import (
    SchemaRecoveryError, repair_failed_output_schema, repair_from_debugger,
)


def object_schema(name, child):
    return {"type": "object", "properties": [{"name": name, "schema": child}]}


@pytest.fixture
def failed_workflow(tmp_path):
    records = tmp_path / "records.json"
    records.write_text(json.dumps({"field_evidence": {"company_name": {"region": "encabezado"}}}))
    original_records = records.read_bytes()
    calls = []

    def handle(call, _config):
        calls.append(call)
        if call.task_id == "prepare":
            return {"ready": True}
        return json.loads(records.read_bytes())

    registry = AgentRegistry()
    adapter = FunctionAgent(handle)
    adapter.browser_guard_sentinel = object()
    registry.register("system", adapter, "system")
    Plan = build_plan_model(registry, require_output_schema=True)
    schemas = [object_schema("ready", {"type": "boolean"}),
               object_schema("field_evidence", object_schema("company_name",
                   object_schema("region", {"type": "integer"})))]
    plan = Plan.model_validate({
        "objective": "Read original evidence", "responsibilities": [], "blockers": [],
        "tasks": [{"id": task_id, "kind": "simple", "title": task_id, "instructions": "Read data",
                   "expected_results": "Original data", "agent": "system", "output_type": "object",
                   "output_schema": schema} for task_id, schema in zip(("prepare", "read"), schemas)],
    })
    with WorkflowExecutor(plan, registry, directory=tmp_path / "run") as executor:
        assert executor.run()["status"] == "failed"
        corrected = deepcopy(executor.plan_data)
        region = corrected["tasks"][1]["output_schema"]
        for _ in range(3):
            region = region["properties"][0]["schema"]
        region["type"] = "string"
        corrected_path = tmp_path / "plan.corrected.json"
        corrected_path.write_text(json.dumps(corrected))
        yield executor, corrected_path, calls
    assert records.read_bytes() == original_records


def test_repair_preserves_live_runtime_and_failed_state_then_retry_and_reopen(failed_workflow):
    executor, source, calls = failed_workflow
    before = deepcopy(executor._snapshot().values)
    original_hash = executor.plan_hash
    old_exception = executor.last_exception
    runtimes = {name: getattr(executor, name) for name in
                ("graph", "agents", "supervisors", "config", "checkpointer")}
    sentinel = executor.agents["system"].browser_guard_sentinel
    report = repair_failed_output_schema(executor, "read", source, expected_run_id=executor.run_id)
    assert report["status"] == "applied" and report["retry_required"] is True
    assert report["before_plan_hash"] == original_hash != report["after_plan_hash"]
    assert len(calls) == 2  # Repair invokes no agents and does not retry.
    assert executor.last_exception is old_exception
    assert executor.agents["system"].browser_guard_sentinel is sentinel
    assert all(getattr(executor, name) is instance for name, instance in runtimes.items())
    after = deepcopy(executor._snapshot().values)
    assert after.pop("plan_hash") == executor.plan_hash
    before.pop("plan_hash")
    after["current"].pop("output_schema")
    before["current"].pop("output_schema")
    assert after == before
    assert json.loads((executor.directory / "run.json").read_bytes())["plan_hash"] == executor.plan_hash
    assert json.loads((executor.directory / "plan.json").read_bytes()) == executor.plan_data
    assert executor.tasks["read"] is executor.plan_data["tasks"][1]
    audit = json.loads((__import__("pathlib").Path(report["backup_directory"]) / "audit.json").read_bytes())
    assert audit["status"] == "applied"
    assert executor.retry()["status"] == "running"
    assert calls[-1].attempt == 2 and calls[-1].task_id == "read"
    assert calls[-1].output_schema == executor.tasks["read"]["output_schema"]
    assert executor.run()["status"] == "completed"
    corrected_plan, directory, agents = executor.plan, executor.directory, executor.agents
    executor.close()
    with WorkflowExecutor(corrected_plan, agents, directory=directory) as reopened:
        assert reopened.status == "completed"


@pytest.mark.parametrize("change", ["instructions", "other_schema", "missing_schema", "invalid_schema", "no_change"])
def test_refuses_changes_outside_contract_and_invalid_plans(failed_workflow, change):
    executor, source, _ = failed_workflow
    candidate = json.loads(source.read_bytes())
    if change == "instructions":
        candidate["tasks"][1]["instructions"] = "Changed task"
    elif change == "other_schema":
        candidate["tasks"][0]["output_schema"] = {"type": "object"}
    elif change == "missing_schema":
        candidate["tasks"][1]["output_schema"] = None
    elif change == "invalid_schema":
        candidate["tasks"][1]["output_schema"] = {"type": "array"}
    else:
        candidate = executor.plan_data
    source.write_text(json.dumps(candidate))
    before = executor._snapshot()
    with pytest.raises((SchemaRecoveryError, ValidationError)):
        repair_failed_output_schema(executor, "read", source)
    assert executor._snapshot() == before
    assert not (executor.directory / "schema_repairs").exists()


@pytest.mark.parametrize("wrong", ["task", "run", "source"])
def test_refuses_wrong_target_or_in_place_plan(failed_workflow, wrong):
    executor, source, _ = failed_workflow
    with pytest.raises(SchemaRecoveryError):
        repair_failed_output_schema(executor, "prepare" if wrong == "task" else "read",
            executor.directory / "plan.json" if wrong == "source" else source,
            expected_run_id="different" if wrong == "run" else executor.run_id)


@pytest.mark.parametrize("failure", ["manifest_write", "checkpoint_after_commit", "audit_after_commit"])
def test_failure_rolls_back_json_checkpoint_and_live_objects(failed_workflow, monkeypatch, failure):
    executor, source, calls = failed_workflow
    before = executor._snapshot()
    live = executor.plan, executor.plan_data, executor.tasks, executor.plan_hash
    original_files = {name: (executor.directory / name).read_bytes() for name in ("plan.json", "run.json")}
    original_write = schema_recovery._atomic_write
    original_update = executor.graph.update_state
    failed = False

    def failing_write(path, content):
        nonlocal failed
        targeted = ((failure == "manifest_write" and path == executor.directory / "run.json")
                    or (failure == "audit_after_commit" and path.name == "audit.json"
                        and json.loads(content)["status"] == "applied"))
        if targeted and not failed:
            failed = True
            raise OSError("Simulated write failure")
        return original_write(path, content)

    def failing_update(*args, **kwargs):
        original_update(*args, **kwargs)
        raise OSError("Simulated error after SQLite commit")

    monkeypatch.setattr(schema_recovery, "_atomic_write", failing_write)
    if failure == "checkpoint_after_commit":
        monkeypatch.setattr(executor.graph, "update_state", failing_update)
    with pytest.raises(SchemaRecoveryError, match="Estado original restaurado"):
        repair_failed_output_schema(executor, "read", source)
    assert executor._snapshot() == before
    assert all(current is original for current, original in zip(
        (executor.plan, executor.plan_data, executor.tasks), live[:3]))
    assert executor.plan_hash == live[3]
    assert len(calls) == 2
    assert all((executor.directory / name).read_bytes() == value for name, value in original_files.items())
    audit_path = next((executor.directory / "schema_repairs").glob("*/audit.json"))
    assert json.loads(audit_path.read_bytes())["status"] == "rolled_back"


def test_wrapper_finds_only_the_active_post_mortem_console(failed_workflow, monkeypatch):
    executor, source, _ = failed_workflow
    with pytest.raises(SchemaRecoveryError, match="dentro de pm"):
        repair_from_debugger("read", source)
    results = []

    def simulate_pdb(_traceback):
        results.append(repair_from_debugger("read", source, expected_run_id=executor.run_id))

    monkeypatch.setattr("orchestration.executor.console.pdb.post_mortem", simulate_pdb)
    DebugConsole(executor).do_pm("")
    assert results[0]["status"] == "applied"
    assert executor.status == "failed"
