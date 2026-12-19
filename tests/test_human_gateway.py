"""Validación humana: el motor espera, el canal publica la petición y la respuesta reanuda el plan."""
import json
import time

import pytest

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent, WorkflowExecutor
from orchestration.executor.human import ConsoleChannel, HumanGateway, MailChannel, parse_response

APPROVAL = {"type": "object", "properties": [
    {"name": "aprobado", "schema": {"type": "boolean"}}, {"name": "comentario", "schema": {"type": "string"}}]}
OK = {"type": "object", "properties": [{"name": "ok", "schema": {"type": "boolean"}}]}


def build(handle, **human):
    registry = AgentRegistry()
    registry.register("system", FunctionAgent(handle), "system")
    Plan = build_plan_model(registry, require_output_schema=True)
    task = {"id": "aprobar", "kind": "human", "title": "Aprobar el pago", "instructions": "¿Se paga la factura?",
            "expected_results": "Decisión", "assignee": "jefa@example.com", "output_type": "object",
            "output_schema": APPROVAL, "inputs": [], **human}
    plan = Plan.model_validate({"objective": "Pagar", "responsibilities": [], "blockers": [], "tasks": [
        task,
        {"id": "pagar", "kind": "simple", "title": "Pagar", "instructions": "Pagar si se aprobó",
         "expected_results": "Pagado", "agent": "system", "output_type": "object", "output_schema": OK,
         "inputs": [{"name": "decision", "source": {"source": "task", "key": "aprobar", "path": ""}}]}]})
    return plan, registry


class FakeChannel:
    name = "mail"

    def __init__(self, answers=()):
        self.answers = list(answers)
        self.sent, self.invalid, self.closed = [], [], []

    def send(self, wait, token):
        self.sent.append((wait["_address"], token))
        return {"to": wait["_address"], "message_id": "<x>"}

    def check(self, request, wait):
        return [self.answers.pop(0)] if self.answers else []

    def notify_invalid(self, request, wait, answer, reason):
        self.invalid.append(reason)

    def close(self, request, wait, outcome, value=None):
        self.closed.append(outcome)


def run(tmp_path, channel, *, poll=0.0, **human):
    seen = []

    def handle(call, _config):
        seen.append(call.inputs["decision"])
        return {"ok": True}

    plan, registry = build(handle, **human)
    gateway = HumanGateway({"mail": channel}, poll_seconds=poll, log=lambda _m: None)
    with WorkflowExecutor(plan, registry, directory=tmp_path / "run") as executor:
        state = executor.run()
        assert state["status"] == "waiting"
        state = gateway.drive(executor, state)
        journal = json.loads((tmp_path / "run" / "human_requests.json").read_text())
    return state, seen, journal


def test_answer_by_channel_resumes_plan(tmp_path):
    channel = FakeChannel([{"id": "1", "text": "Aprobado, adelante\ncomentario: pagar hoy"}])
    state, seen, journal = run(tmp_path, channel)
    assert state["status"] == "completed"
    assert seen == [{"aprobado": True, "comentario": "pagar hoy"}]
    assert channel.sent == [("jefa@example.com", next(iter(journal.values()))["token"])]
    assert channel.closed == ["answered"]


def test_invalid_answer_is_reported_and_waiting_continues(tmp_path):
    channel = FakeChannel([{"id": "1", "text": "quizá mañana"}, {"id": "2", "text": "RECHAZAR porque falta el PO"}])
    state, seen, _ = run(tmp_path, channel)
    assert len(channel.invalid) == 1 and len(channel.sent) == 1
    assert seen == [{"aprobado": False, "comentario": "porque falta el PO"}]


def test_timeout_uses_declared_default(tmp_path):
    state, seen, journal = run(tmp_path, FakeChannel(), poll=0.4, timeout_seconds=1, on_timeout="default",
                               timeout_default_json='{"aprobado": false, "comentario": "sin respuesta"}')
    assert state["status"] == "completed"
    assert seen == [{"aprobado": False, "comentario": "sin respuesta"}]
    assert next(iter(journal.values()))["outcome"] == "timeout:default"


def test_timeout_fail_fails_the_task(tmp_path):
    channel = FakeChannel()
    plan, registry = build(lambda c, _: {"ok": True}, timeout_seconds=1, on_timeout="fail")
    gateway = HumanGateway({"mail": channel}, poll_seconds=0.4, log=lambda _m: None)
    with WorkflowExecutor(plan, registry, directory=tmp_path / "run", task_max_retries=0) as executor:
        state = gateway.drive(executor, executor.run())
    assert state["status"] == "failed" and len(channel.sent) == 1 and channel.closed == ["timeout:fail"]


def test_default_requires_valid_json_and_timeout():
    registry = AgentRegistry()
    registry.register("system", FunctionAgent(lambda c, _: {}), "system")
    with pytest.raises(Exception):
        build(lambda c, _: {}, on_timeout="default", timeout_default_json='{"aprobado": false}')
    with pytest.raises(Exception):
        build(lambda c, _: {}, timeout_seconds=5, on_timeout="default", timeout_default_json="no-json")


def test_terminal_channel_is_left_to_the_debug_console(tmp_path):
    plan, registry = build(lambda c, _: {"ok": True}, assignee="Responsable de compras")
    gateway = HumanGateway({"mail": FakeChannel()}, default_channel="terminal", log=lambda _m: None)
    with WorkflowExecutor(plan, registry, directory=tmp_path / "run") as executor:
        state = gateway.drive(executor, executor.run())
        assert state["status"] == "waiting"
        assert executor.respond({"aprobado": True, "comentario": ""})["status"] in {"running", "ready", "completed"}


def test_channel_outage_is_retried(tmp_path):
    class Flaky(FakeChannel):
        calls = 0

        def check(self, request, wait):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise OSError("red caída")
            return [{"id": "1", "text": "sí"}]
    state, seen, _ = run(tmp_path, Flaky())
    assert state["status"] == "completed" and seen[0]["aprobado"] is True


ORDER = {"type": "object", "properties": [{"name": "pedido", "schema": {"type": "integer"}}]}


@pytest.mark.parametrize("text, wait, expected", [
    ('{"aprobado": true, "comentario": "ok"}', {"output_type": "object", "output_schema": APPROVAL},
     {"aprobado": True, "comentario": "ok"}),
    ("aprobado: no\ncomentario: importe erróneo", {"output_type": "object", "output_schema": APPROVAL},
     {"aprobado": False, "comentario": "importe erróneo"}),
    ("1.234,50", {"output_type": "number"}, 1234.5),
    ("Sí", {"output_type": "boolean"}, True),
    ("4711", {"output_type": "object", "output_schema": ORDER}, {"pedido": 4711}),
    ("El pedido es 4711", {"output_type": "object", "output_schema": ORDER}, {"pedido": 4711}),
])
def test_parse_response(text, wait, expected):
    assert parse_response(text, wait) == expected


def test_mail_channel_only_accepts_the_assignee_reply():
    class FakeMail:
        def __init__(self):
            self.sent, self.replies = [], []

        def begin_task(self, *a):
            pass

        def send(self, to, subject, body):
            self.sent.append((to, subject, body))
            return {"message_id": "<req@x>"}

        def search(self, **kw):
            assert kw["subject_contains"] == "ABCD1234"
            return {"messages": [
                {"uid": "1", "message_id": "<req@x>", "from": "jefa@example.com"},     # la propia petición
                {"uid": "2", "message_id": "<o@x>", "from": "intruso@evil.test"},      # otro remitente
                {"uid": "3", "message_id": "<r@x>", "from": "Jefa <jefa@example.com>"}]}

        def read(self, uid, max_chars):
            return {"body": "APROBAR\n\nEl jue, 10 dic 2026, Robot escribió:\n> petición"}

        def reply(self, uid, body, quote_original):
            self.replies.append(uid)

    mail = FakeMail()
    channel = MailChannel(mail)
    wait = {"title": "Pago", "task_id": "t", "instructions": "¿Pagar?", "expected_results": "", "inputs": {},
            "output_type": "object", "output_schema": APPROVAL, "started_at": time.time(), "_address": "jefa@example.com"}
    request = {**channel.send(wait, "ABCD1234"), "token": "ABCD1234"}
    assert "[RPA ABCD1234]" in mail.sent[0][1] and "APROBAR o RECHAZAR" in mail.sent[0][2]
    answers = channel.check(request, wait)
    assert [a["id"] for a in answers] == ["3"] and answers[0]["text"] == "APROBAR"


def test_console_channel_reads_edited_answer_and_closes_item():
    class FakeConsole:
        def __init__(self):
            self.items, self.status = {}, {}

        def create_queue(self, name, robot_id=None):
            return {"queue_id": "Q1"}

        def add_items(self, queue_id, items, unique_by=None):
            self.items["I1"] = dict(items[0])
            return {"items": [{"item_id": "I1"}]}

        def get_item(self, item_id):
            return {"item_id": item_id, "status": self.status.get(item_id, "pending"), "data": self.items[item_id]}

        def set_item_status(self, ids, status, reason=None):
            self.status[ids[0]] = status

    console = FakeConsole()
    channel = ConsoleChannel(console, robot_id="R1")
    wait = {"title": "Pago", "task_id": "t", "assignee": "Compras", "instructions": "¿Pagar?",
            "expected_results": "", "inputs": {}, "output_type": "object", "output_schema": APPROVAL}
    request = channel.send(wait, "TOK1")
    assert channel.check(request, wait) == []                       # aún con el texto de ejemplo
    console.items["I1"]["RESPUESTA"] = "rechazar: no hay presupuesto"
    answer = channel.check(request, wait)[0]
    assert parse_response(answer["text"], wait) == {"aprobado": False, "comentario": "no hay presupuesto"}
    channel.close(request, wait, "answered")
    assert console.status["I1"] == "ok"


def test_plan_rejects_a_separate_task_that_sends_the_human_request():
    registry = AgentRegistry()
    for agent in ("system", "mail"):
        registry.register(agent, FunctionAgent(lambda c, _: {}), agent)
    Plan = build_plan_model(registry, require_output_schema=True)
    human = {"id": "aprobar", "kind": "human", "title": "Aprobar", "instructions": "¿Pagar?",
             "expected_results": "Decisión", "assignee": "jefa@example.com", "output_type": "object",
             "output_schema": APPROVAL, "inputs": []}
    send = {"id": "pedir", "kind": "simple", "title": "Pedir aprobación", "agent": "mail",
            "instructions": "Envía a jefa@example.com la solicitud de aprobación", "expected_results": "Enviado",
            "output_type": "object", "output_schema": OK, "inputs": []}
    with pytest.raises(Exception, match="Petición humana duplicada"):
        Plan.model_validate({"objective": "x", "responsibilities": [], "blockers": [], "tasks": [send, human]})
    other = {**send, "instructions": "Envía el informe a otro@example.com"}
    Plan.model_validate({"objective": "x", "responsibilities": [], "blockers": [], "tasks": [other, human]})


def test_mail_reply_drops_signature_and_quote():
    from orchestration.executor.human import _quoted_cut
    body = "APROBAR\n\nEnviado desde mi iPhone\n\nEl jue, 10 dic 2026, robot escribió:\n> petición"
    assert _quoted_cut(body) == "APROBAR"
    assert _quoted_cut("APROBAR\nok, adelante\n-- \nEnrique") == "APROBAR\nok, adelante"
