"""Narrowing the system tools must not hide read_task_input from the model."""
from types import SimpleNamespace

from agents.SystemAgent import SystemToolSelectionMiddleware
from agents.utils.task_inputs import read_task_input


def test_middleware_keeps_tools_from_other_middleware():
    own = SimpleNamespace(name="system_read_text")
    hidden = SimpleNamespace(name="system_run_command")
    executor = SimpleNamespace(tools=[own, hidden], model_tools=lambda: [own])
    seen = {}

    class Request:
        tools = [own, hidden, read_task_input]

        def override(self, tools):
            seen["tools"] = [tool.name for tool in tools]
            return self

    SystemToolSelectionMiddleware(executor).wrap_model_call(Request(), lambda request: None)
    assert seen["tools"] == ["system_read_text", "read_task_input"]
