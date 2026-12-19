import json

import pytest
from langchain_core.messages import AIMessage

from agents.utils import task_inputs
from orchestration.executor import input_refs
from orchestration.executor.agents import AgentCall, AgentOutputError, extract_result, make_prompt

RECORDS = [{"text": f"Cita número {i} " + "x" * 80, "author": f"Autor {i}"} for i in range(100)]


def call(inputs, output_type="object"):
    return AgentCall(run_id="r", task_id="t", task_path="root/t", agent_id="excel",
                     instructions="Escribe las filas", expected_results="Archivo", inputs=inputs,
                     output_type=output_type, attempt=1)


def test_large_inputs_are_summarized_not_copied_into_the_prompt():
    prompt = make_prompt(call({"records": RECORDS, "path": "/tmp/a.xlsx"}))
    assert "ENTRADAS POR REFERENCIA" in prompt and '"items": 100' in prompt
    assert "Cita número 50" not in prompt  # only a sample travels
    assert '"/tmp/a.xlsx"' in prompt       # small inputs stay inline


def test_small_inputs_keep_the_previous_prompt():
    prompt = make_prompt(call({"fila": {"first_name": "Ana"}}))
    assert "ENTRADAS POR REFERENCIA" not in prompt and '"first_name": "Ana"' in prompt


def test_reference_shapes_records_into_rows_with_header_and_slice():
    inputs = {"records": RECORDS}
    ref = {"$input": "records", "columns": ["text", "author"], "header": ["Texto", "Autor"],
           "start": 0, "end": 2}
    assert input_refs.resolve({"values": ref}, inputs) == {"values": [
        ["Texto", "Autor"], [RECORDS[0]["text"], "Autor 0"], [RECORDS[1]["text"], "Autor 1"]]}
    assert input_refs.resolve({"$input": "records/3/author"}, inputs) == "Autor 3"


def test_invalid_references_explain_what_exists():
    with pytest.raises(input_refs.InputReferenceError, match="records"):
        input_refs.resolve({"$input": "quotes"}, {"records": RECORDS})
    with pytest.raises(input_refs.InputReferenceError, match="faltan"):
        input_refs.resolve({"$input": "records", "columns": ["texto"]}, {"records": RECORDS})


def test_ordinary_dicts_with_other_keys_are_not_references():
    value = {"$input": "records", "other": 1}
    assert input_refs.resolve(value, {"records": RECORDS}) == value


def test_final_answer_may_cite_inputs():
    message = AIMessage(content=json.dumps({"rows": {"$input": "records", "end": 1}, "n": 100}))
    assert extract_result(message, call({"records": RECORDS})) == {"rows": RECORDS[:1], "n": 100}
    bad = AIMessage(content=json.dumps({"rows": {"$input": "nope"}}))
    with pytest.raises(AgentOutputError):
        extract_result(bad, call({"records": RECORDS}))


class Request:
    def __init__(self, args):
        self.tool_call = {"name": "excel_write_range", "args": args, "id": "1"}

    def override(self, tool_call):
        return Request(tool_call["args"])


def test_tool_arguments_are_resolved_from_the_run_config(monkeypatch):
    config = {"configurable": {input_refs.CONFIG_KEY: {"records": RECORDS}}}
    monkeypatch.setattr(task_inputs, "get_config", lambda: config)
    resolved, error = task_inputs.resolve_tool_request(
        Request({"values": {"$input": "records", "columns": ["author"], "end": 2}}))
    assert error is None and resolved.tool_call["args"] == {"values": [["Autor 0"], ["Autor 1"]]}
    _, error = task_inputs.resolve_tool_request(Request({"values": {"$input": "nope"}}))
    assert error is not None and error.status == "error" and "records" in error.content


def test_read_task_input_pages_through_data():
    config = {"configurable": {input_refs.CONFIG_KEY: {"records": RECORDS}}}
    page = json.loads(task_inputs.read_task_input.invoke(
        {"name": "records", "offset": 98, "limit": 5}, config=config))
    assert page["data"]["total"] == 100 and len(page["data"]["items"]) == 2
    assert page["data"]["next_offset"] is None
