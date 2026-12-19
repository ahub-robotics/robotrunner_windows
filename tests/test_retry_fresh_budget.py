"""Un reintento que pide una persona tras un fallo recibe de nuevo todos sus intentos."""
import pytest

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent, WorkflowExecutor


def test_human_retry_gets_fresh_attempts_after_limit(tmp_path):
    outcome = {"fail": True}

    def handle(call, _config):
        if outcome["fail"]:
            raise RuntimeError("fallo temporal")
        return {"ok": True}

    registry = AgentRegistry()
    registry.register("system", FunctionAgent(handle), "system")
    Plan = build_plan_model(registry, require_output_schema=True)
    plan = Plan.model_validate({
        "objective": "x", "responsibilities": [], "blockers": [],
        "tasks": [{"id": "t", "kind": "simple", "title": "t", "instructions": "Do", "expected_results": "ok",
                   "agent": "system", "output_type": "object",
                   "output_schema": {"type": "object", "properties": [{"name": "ok", "schema": {"type": "boolean"}}]}}],
    })
    with WorkflowExecutor(plan, registry, directory=tmp_path / "run", max_attempts=2) as executor:
        state = executor.run()
        while state["status"] == "failed" and (state["current"] or {}).get("attempt", 0) < 2:
            executor.retry()
            state = executor.run()
        assert state["status"] == "failed"
        with pytest.raises(ValueError):
            executor.retry()
        outcome["fail"] = False
        executor.retry(fresh_budget=True)
        assert executor.run()["status"] == "completed"
