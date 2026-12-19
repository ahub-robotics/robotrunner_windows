"""Generic repair of a final answer that is not valid JSON; no model or tools are called."""
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage

from agents.utils import final_answer as fa
from orchestration.executor.agents import AgentCall, make_prompt


def call(output_type="object"):
    return AgentCall(run_id="r", task_id="escribir", task_path="root/escribir", agent_id="excel",
                     instructions="Guarda las filas.", expected_results="Objeto con path.",
                     inputs={}, output_type=output_type, attempt=1)


def request_for(output_type="object"):
    return ModelRequest(model=None, messages=[HumanMessage(content=make_prompt(call(output_type)))],
                        system_message=None, tools=[], tool_choice=None, response_format=None,
                        state={"messages": []}, runtime=None)


class Model:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        return ModelResponse(result=[self.answers.pop(0)])


def test_engine_prompt_states_the_expected_type():
    # Guards the coupling between make_prompt and the repair guard.
    for kind in ("object", "array", "string", "number"):
        assert fa.expected_type([HumanMessage(content=make_prompt(call(kind)))]) == kind


def test_empty_final_answer_gets_one_in_conversation_repair():
    model = Model(AIMessage(content=""), AIMessage(content='{"path": "/tmp/x.xlsx"}'))
    response = fa.with_final_answer_repair(request_for(), model)
    assert response.result[-1].content == '{"path": "/tmp/x.xlsx"}'
    assert len(model.requests) == 2
    repair = model.requests[1].messages
    assert isinstance(repair[-1], HumanMessage) and "continúa ahora llamando a las herramientas" in repair[-1].content
    assert len(repair) == 2  # empty answer is not echoed back


def test_repair_may_resume_unfinished_work_with_tools():
    # An empty stop halfway through a task must be able to continue, not give up.
    resumed = AIMessage(content="", tool_calls=[{"name": "excel_write_range", "args": {}, "id": "2"}])
    model = Model(AIMessage(content=""), resumed)
    response = fa.with_final_answer_repair(request_for(), model)
    assert response.result[-1] is resumed
    assert len(model.requests) == 2
    assert "sin repetir acciones que ya se completaron" in model.requests[1].messages[-1].content


def test_prose_answer_is_echoed_and_repaired_only_once():
    model = Model(AIMessage(content="He guardado el archivo."), AIMessage(content="Sigue sin JSON"))
    response = fa.with_final_answer_repair(request_for(), model)
    assert response.result[-1].content == "Sigue sin JSON"  # engine reports it; no loop
    assert len(model.requests) == 2
    assert model.requests[1].messages[1].content == "He guardado el archivo."


def test_valid_json_fenced_json_failure_signal_and_tool_calls_pass_through():
    for answer in ('{"ok": true}', "```json\n[1, 2]\n```", '{"__rpa_failure__": {"message": "x"}}'):
        model = Model(AIMessage(content=answer))
        fa.with_final_answer_repair(request_for(), model)
        assert len(model.requests) == 1
    model = Model(AIMessage(content="", tool_calls=[{"name": "excel_save", "args": {}, "id": "1"}]))
    fa.with_final_answer_repair(request_for(), model)
    assert len(model.requests) == 1


def test_string_contracts_and_non_engine_conversations_are_untouched():
    model = Model(AIMessage(content="texto libre"))
    fa.with_final_answer_repair(request_for("string"), model)
    assert len(model.requests) == 1
    plain = request_for().override(messages=[HumanMessage(content="hola")])
    model = Model(AIMessage(content=""))
    fa.with_final_answer_repair(plain, model)
    assert len(model.requests) == 1


def _truncated_call():
    return AIMessage(content="", invalid_tool_calls=[{
        "name": "excel_write_range", "args": '{"values": [["abc', "id": "9",
        "error": "Function excel_write_range arguments:\n\n{...} are not valid JSON. "
                 "Received JSONDecodeError Unterminated string", "type": "invalid_tool_call"}])


def test_truncated_tool_call_is_reported_back_and_may_be_retried_twice():
    write = AIMessage(content="", tool_calls=[{"name": "excel_write_range", "args": {}, "id": "3"}])
    model = Model(_truncated_call(), _truncated_call(), write)
    response = fa.with_final_answer_repair(request_for(), model)
    assert response.result[-1] is write
    assert len(model.requests) == 3
    instruction = model.requests[1].messages[-1].content
    assert "excel_write_range" in instruction and "Unterminated string" in instruction
    assert "llamadas más pequeñas" in instruction


def test_truncated_tool_call_is_repaired_even_without_engine_contract():
    plain = request_for().override(messages=[HumanMessage(content="hola")])
    model = Model(_truncated_call(), AIMessage(content="hecho"))
    response = fa.with_final_answer_repair(plain, model)
    assert response.result[-1].content == "hecho"
    assert len(model.requests) == 2
