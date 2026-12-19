"""Una señal de fallo con llaves de cierre de menos sigue siendo un fallo."""
import pytest

from orchestration.executor.agents import AgentCall, AgentOutputError, extract_result


def call(output_type="object"):
    return AgentCall(run_id="r", task_id="t", task_path="root/t", agent_id="system",
                     instructions="x", expected_results="y", inputs={}, output_type=output_type, attempt=1)


def test_failure_missing_closing_brace_is_recovered():
    raw = '{"__rpa_failure__":{"message":"0 registros","evidence":{"ids":["a","b"],"nota":"faltaba {x}."}}'
    result = extract_result(raw, call())
    assert result["__rpa_failure__"]["message"] == "0 registros"


def test_truncated_data_is_never_repaired():
    with pytest.raises(AgentOutputError):
        extract_result('{"records":[{"id":"a"}', call())
