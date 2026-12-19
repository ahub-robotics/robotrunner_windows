"""The planner's graph step limit never cuts planning before its correction budget."""
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent
from orchestration.planner_runtime import ValidatedPlanner


def test_recursion_limit_covers_all_corrections(tmp_path):
    registry = AgentRegistry()
    registry.register("system", FunctionAgent(lambda c, k: {}), "s")
    planner = ValidatedPlanner(FakeListChatModel(responses=["x"]), build_plan_model(registry), "sys")
    config = {"recursion_limit": 10, "configurable": {"planner": {
        "max_validation_retries": 4, "diagnostics_path": str(tmp_path / "p.jsonl")}}}
    _, _, _, invocation = planner._prepare({"messages": []}, config)
    assert invocation["recursion_limit"] >= 3 * 5 + 4
    assert config["recursion_limit"] == 10


def test_stuck_planning_restarts_from_scratch(tmp_path, monkeypatch):
    registry = AgentRegistry()
    registry.register("system", FunctionAgent(lambda c, k: {}), "s")
    planner = ValidatedPlanner(FakeListChatModel(responses=["x"]), build_plan_model(registry), "sys")
    calls = []

    class Graph:
        def invoke(self, payload, config=None):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("atascado")
            return {"ok": True}

    class Session:
        def register_runtime_error(self, exc):
            pass

        def finish(self, result):
            return result

    monkeypatch.setattr(planner, "_prepare", lambda input, config: (Graph(), Session(), input, {}))
    config = {"configurable": {"planner": {"max_fresh_attempts": 2}}}
    assert planner.invoke({"messages": []}, config) == {"ok": True} and len(calls) == 2
    calls.clear()
    import pytest
    with pytest.raises(RuntimeError):
        planner.invoke({"messages": []}, {"configurable": {"planner": {"max_fresh_attempts": 1}}})


def test_fresh_attempt_receives_previous_design_rejections():
    from orchestration.planner_runtime import _with_lessons
    payload = {"messages": ["peticion"]}
    assert _with_lessons(payload, []) is payload
    extended = _with_lessons(payload, ["scraper dentro de un loop"])
    assert len(extended["messages"]) == 2 and "scraper dentro de un loop" in extended["messages"][-1].content
    assert payload["messages"] == ["peticion"]
