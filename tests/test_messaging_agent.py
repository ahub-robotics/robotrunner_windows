"""Pruebas offline del agente messaging (Telegram, Slack, Teams, WhatsApp simulados) y del canal de validación."""
from __future__ import annotations

import json
import time

import pytest
import requests

from orchestration.executor.human import HumanGateway, MessagingChannel
from toolset.messaging import MessagingExecutor
from toolset.messaging.providers import SlackProvider, TeamsProvider, TelegramProvider, WhatsAppProvider

TOKEN = "123456:ABC-token-secreto"


class R:
    def __init__(self, status=200, body=None, text=""):
        self.status_code, self._body = status, body
        self.text = text or (json.dumps(body) if body is not None else "")
        self.content = self.text.encode()
        self.headers = {}

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body


class FakeTelegram:
    def __init__(self):
        self.sent, self.updates, self.next_id, self.fail_next = [], [], 100, None

    def incoming(self, text, chat=555, reply_to=None, is_bot=False):
        self.next_id += 1
        msg = {"message_id": self.next_id, "date": int(time.time()) + 1, "chat": {"id": chat, "type": "private", "first_name": "Enrique"},
               "from": {"id": 1, "is_bot": is_bot, "first_name": "Enrique"}, "text": text}
        if reply_to:
            msg["reply_to_message"] = {"message_id": reply_to}
        self.updates.append({"update_id": self.next_id, "message": msg})

    def post(self, url, timeout=None, json=None, data=None, files=None, headers=None):
        method = url.rsplit("/", 1)[-1]
        params = json or data or {}
        if self.fail_next:
            exc, self.fail_next = self.fail_next, None
            raise exc
        if method == "getMe":
            return R(200, {"ok": True, "result": {"username": "robot_bot", "is_bot": True}})
        if method in {"sendMessage", "sendDocument"}:
            self.next_id += 1
            self.sent.append((method, params))
            return R(200, {"ok": True, "result": {"message_id": self.next_id}})
        if method == "getUpdates":
            offset = params.get("offset") or 0
            return R(200, {"ok": True, "result": [u for u in self.updates if u["update_id"] >= offset]})
        return R(404, {"ok": False, "error_code": 404, "description": "Not Found"})


def _telegram(tmp_path, fake=None, **settings):
    fake = fake or FakeTelegram()
    provider = TelegramProvider({"token": TOKEN, "default": "555"}, session=fake, state_dir=tmp_path)
    ex = MessagingExecutor(providers={"telegram": provider}, environ={"TELEGRAM_BOT_TOKEN": TOKEN},
                           settings={"state_dir": str(tmp_path), **settings})
    ex.sleep = lambda s: None
    return ex, fake


def test_send_default_destination_and_dedupe(tmp_path):
    ex, fake = _telegram(tmp_path)
    ex.begin_task("Avisa por Telegram")
    first = ex.invoke("msg_send", {"to": "telegram", "text": "Proceso terminado"})
    assert first["ok"] and first["data"]["status"] == "sent" and first["data"]["message_ref"].startswith("telegram:555:")
    again = ex.invoke("msg_send", {"to": "telegram", "text": "Proceso terminado"})
    assert again["data"]["status"] == "already_sent" and len(fake.sent) == 1
    assert ex.delivered_effects()[0]["tool"] == "msg_send"


def test_destination_policy(tmp_path):
    ex, fake = _telegram(tmp_path)
    ex.begin_task("Avisa por Telegram")
    denied = ex.invoke("msg_send", {"to": "telegram:999", "text": "hola"})
    assert denied["error"]["code"] == "POLICY" and not fake.sent
    ex.begin_task("Envía el resumen al chat de Telegram 999")
    assert ex.invoke("msg_send", {"to": "telegram:999", "text": "hola"})["ok"]


def test_long_text_is_split_and_file_sent(tmp_path):
    ex, fake = _telegram(tmp_path)
    ex.begin_task("x")
    path = tmp_path / "informe.csv"
    path.write_text("a,b\n1,2\n")
    out = ex.invoke("msg_send", {"to": "telegram", "text": "x" * 9000, "attachments": [str(path)]})
    assert out["ok"] and [m for m, _ in fake.sent] == ["sendMessage"] * 3 + ["sendDocument"]


def test_uncertain_send_is_not_repeated_and_token_is_redacted(tmp_path):
    ex, fake = _telegram(tmp_path)
    ex.begin_task("x")
    fake.fail_next = requests.ReadTimeout(f"timeout on https://api.telegram.org/bot{TOKEN}/sendMessage")
    out = ex.invoke("msg_send", {"to": "telegram", "text": "importante"})
    assert out["error"]["delivery"] == "uncertain"
    assert TOKEN not in json.dumps(out)
    again = ex.invoke("msg_send", {"to": "telegram", "text": "importante"})
    assert again["error"]["code"] == "DUPLICATE" and not fake.sent


def test_read_and_replies(tmp_path):
    ex, fake = _telegram(tmp_path)
    fake.incoming("primer mensaje")
    fake.incoming("otro", chat=777)
    out = ex.invoke("msg_read", {"source": "telegram"})["data"]
    assert out["matched"] == 1 and out["messages"][0]["text"] == "primer mensaje"
    # La bandeja local conserva lo ya leído aunque Telegram no lo vuelva a entregar.
    assert ex.invoke("msg_read", {"source": "telegram", "contains": "PRIMER"})["data"]["matched"] == 1


def test_human_validation_by_telegram(tmp_path):
    ex, fake = _telegram(tmp_path)
    channel = MessagingChannel(ex)
    wait = {"task_id": "aprobar", "title": "Aprobar", "instructions": "¿Apruebas el pago de 100 €?", "output_type": "object",
            "output_schema": {"type": "object", "properties": [{"name": "aprobado", "schema": {"type": "boolean"}}]},
            "_address": "telegram"}
    sent = channel.send(wait, "AB12CD34")
    assert "[RPA AB12CD34]" in fake.sent[0][1]["text"]
    request = {"token": "AB12CD34", "sent_at": time.time() - 5, **sent}
    assert channel.check(request, wait) == []
    msg_id = int(sent["message_ref"].split(":")[-1])
    fake.incoming("APROBAR", reply_to=msg_id)
    answers = channel.check(request, wait)
    assert len(answers) == 1 and answers[0]["text"] == "APROBAR"
    channel.close(request, wait, "answered")
    assert "continúa" in fake.sent[-1][1]["text"]


def test_gateway_routes_messaging_assignee():
    gateway = HumanGateway(channels={}, messaging_assignee="telegram")
    assert gateway.resolve_channel({"assignee": "slack:#validaciones"}) == ("messaging", "slack:#validaciones")
    assert gateway.resolve_channel({"assignee": "Responsable", "channel": "messaging"}) == ("messaging", "telegram")
    with pytest.raises(ValueError):
        HumanGateway(channels={}).resolve_channel({"assignee": "Responsable", "channel": "messaging"})


class FakeHTTP:
    def __init__(self, responder):
        self.responder, self.calls = responder, []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.responder("POST", url, kwargs)

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.responder("GET", url, kwargs)


def test_slack_channel_name_thread_and_replies(tmp_path):
    def responder(method, url, kwargs):
        api = url.rsplit("/", 1)[-1]
        if api == "conversations.list":
            return R(200, {"ok": True, "channels": [{"id": "C1", "name": "avisos"}]})
        if api == "chat.postMessage":
            return R(200, {"ok": True, "ts": "1700000000.000100", "channel": "C1"})
        if api == "conversations.replies":
            return R(200, {"ok": True, "messages": [{"ts": "1700000000.000100", "text": "pregunta", "bot_id": "B1"},
                                                     {"ts": "1700000001.000200", "thread_ts": "1700000000.000100",
                                                      "text": "RECHAZAR", "user": "U1"}]})
        return R(200, {"ok": False, "error": "unknown_method"})
    http = FakeHTTP(responder)
    provider = SlackProvider({"token": "xoxb-1", "default": "#avisos"}, session=http)
    ex = MessagingExecutor(providers={"slack": provider}, environ={}, settings={"state_dir": str(tmp_path)})
    ex.begin_task("x")
    sent = ex.invoke("msg_send", {"to": "slack", "text": "Hola"})["data"]
    assert sent["message_ref"] == "slack:C1:1700000000.000100"
    replies = ex.replies(sent["message_ref"], "TOKEN", time.time())
    assert [m.text for m in replies] == ["RECHAZAR"]


def test_teams_webhook_sends_card_and_refuses_files(tmp_path):
    http = FakeHTTP(lambda m, u, k: R(202, None, ""))
    provider = TeamsProvider({"webhooks": {"default": "https://example.test/hook"}}, session=http)
    ex = MessagingExecutor(providers={"teams": provider}, environ={}, settings={"state_dir": str(tmp_path)})
    ex.begin_task("x")
    assert ex.invoke("msg_send", {"to": "teams", "text": "Aviso"})["data"]["status"] == "sent"
    payload = http.calls[0][2]["json"]
    assert payload["attachments"][0]["content"]["body"][0]["text"] == "Aviso"
    path = tmp_path / "a.txt"
    path.write_text("x")
    out = ex.invoke("msg_send", {"to": "teams", "text": "Con archivo", "attachments": [str(path)]})
    assert out["error"]["code"] == "UNSUPPORTED" and "cloud" in out["error"]["next"]
    assert ex.invoke("msg_read", {"source": "teams"})["error"]["code"] == "UNSUPPORTED"


def test_whatsapp_text_and_window_error(tmp_path):
    def responder(method, url, kwargs):
        body = kwargs.get("json") or {}
        if body.get("text", {}).get("body") == "fuera":
            return R(400, {"error": {"code": 131047, "message": "Re-engagement message"}})
        return R(200, {"messages": [{"id": "wamid.1"}]})
    http = FakeHTTP(responder)
    provider = WhatsAppProvider({"token": "t", "phone_number_id": "99", "default": "+34600000000"}, session=http)
    ex = MessagingExecutor(providers={"whatsapp": provider}, environ={}, settings={"state_dir": str(tmp_path)})
    ex.begin_task("x")
    ok = ex.invoke("msg_send", {"to": "whatsapp", "text": "hola"})["data"]
    assert ok["message_ref"] == "whatsapp:34600000000:wamid.1"
    bad = ex.invoke("msg_send", {"to": "whatsapp", "text": "fuera"})
    assert bad["error"]["code"] == "POLICY" and "plantilla" in bad["error"]["next"]


def test_configured_from_env_without_network(tmp_path):
    env = {"TELEGRAM_BOT_TOKEN": "x" * 20, "TEAMS_WEBHOOK_URL": "https://a", "TEAMS_WEBHOOK_URL_VENTAS": "https://b",
           "WHATSAPP_TOKEN": "t"}
    known = MessagingExecutor(environ=env, settings={"state_dir": str(tmp_path)}).configured()
    assert known["telegram"]["configured"] and known["telegram"]["can_read"]
    assert known["teams"]["default"] == ["default", "ventas"]
    assert known["whatsapp"]["configured"] is False and "slack" not in known
