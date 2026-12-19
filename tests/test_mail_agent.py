"""Pruebas offline del agente mail con un servidor IMAP/SMTP simulado."""
from __future__ import annotations

import json
import re
import smtplib
from email.message import EmailMessage
from email.parser import BytesParser
from email import policy

import pytest

from toolset import secret_refs
from toolset.mail import MailClient, MailExecutor
from toolset.mail.client import decode_folder, encode_folder, parse_list_line
from toolset.mail.executor import html_to_text, safe_filename


def _message(subject, sender="cliente@example.com", to="robot@example.com", body="Hola", attachment=None,
             html=None):
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, to, subject
    message["Date"] = "Thu, 10 Dec 2026 10:00:00 +0100"
    message["Message-ID"] = f"<{abs(hash(subject))}@example.com>"
    message.set_content(body)
    if html:
        message.add_alternative(html, subtype="html")
    if attachment:
        name, data = attachment
        message.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return message.as_bytes()


class FakeIMAP:
    def __init__(self, store):
        self.store = store  # {folder: [ {uid, raw, flags} ]}
        self.selected = None
        self.literal = None
        self.capabilities = ("IMAP4REV1", "MOVE")
        self.commands = []

    def login(self, user, password):
        if password != "pw-secreta":
            import imaplib
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")
        return "OK", [b"ok"]

    def logout(self):
        return "BYE", []

    def list(self):
        lines = []
        for name in [n for n in self.store if not n.startswith("_")]:
            flags = "\\HasNoChildren" + (" \\Sent" if name == "Enviados" else "")
            lines.append(f'({flags}) "/" "{encode_folder(name)}"'.encode())
        return "OK", lines

    def append(self, name, flags, date_time, raw):
        entries = self.store[decode_folder(name.strip('"'))]
        entries.append({"uid": max([e["uid"] for e in entries] or [0]) + 1, "raw": raw, "flags": {"\\Seen"}})
        return "OK", []

    def create(self, name):
        self.store.setdefault(decode_folder(name.strip('"')), [])
        return "OK", []

    def select(self, name, readonly=False):
        folder = decode_folder(name.strip('"'))
        if folder not in self.store:
            return "NO", [b"no such folder"]
        self.selected = folder
        return "OK", [str(len(self.store[folder])).encode()]

    def _parsed(self, entry):
        return BytesParser(policy=policy.default).parsebytes(entry["raw"])

    def _match(self, entry, criteria, literal):
        message = self._parsed(entry)
        i = 0
        while i < len(criteria):
            key = criteria[i].upper()
            if key in {"ALL"}:
                i += 1
            elif key == "UNSEEN":
                if "\\Seen" in entry["flags"]:
                    return False
                i += 1
            elif key in {"FROM", "SUBJECT", "TO"}:
                value = criteria[i + 1].strip('"').lower()
                if value not in str(message.get(key.title(), "")).lower():
                    return False
                i += 2
            elif key == "TEXT":
                if i + 1 < len(criteria):
                    value, i = criteria[i + 1].strip('"'), i + 2
                else:
                    value, i = literal.decode(), i + 1
                if value.lower() not in entry["raw"].decode("utf-8", "ignore").lower() + str(message["Subject"]).lower():
                    return False
            elif key == "HEADER":
                if criteria[i + 2].strip('"') not in str(message.get(criteria[i + 1], "")):
                    return False
                i += 3
            elif key in {"SINCE", "BEFORE", "CHARSET"}:
                i += 2
            else:
                raise AssertionError(f"criterio no simulado {key}")
        return True

    def uid(self, command, *args):
        self.commands.append((command, args))
        entries = self.store[self.selected]
        command = command.upper()
        if command == "SEARCH":
            literal, self.literal = self.literal, None
            uids = [str(e["uid"]) for e in entries if self._match(e, list(args), literal)]
            return "OK", [" ".join(uids).encode()]
        wanted = set(args[0].split(","))
        chosen = [e for e in entries if str(e["uid"]) in wanted]
        if command == "FETCH":
            out = []
            for e in chosen:
                if "BODY.PEEK[]" in args[1] or "(BODY[])" in args[1]:
                    if "(BODY[])" in args[1]:
                        e["flags"].add("\\Seen")
                    out += [(f'1 (UID {e["uid"]} BODY[] {{{len(e["raw"])}}}'.encode(), e["raw"]), b")"]
                    continue
                message = self._parsed(e)
                names = [p.get_filename() for p in message.iter_attachments()]
                structure = " ".join(f'("application" "octet-stream" ("name" "{n}") NIL NIL "base64" 10 NIL '
                                     f'("attachment" ("filename" "{n}")))' for n in names)
                header = e["raw"].split(b"\n\n", 1)[0] + b"\n\n"
                flags = " ".join(sorted(e["flags"]))
                meta = (f'1 (UID {e["uid"]} FLAGS ({flags}) RFC822.SIZE {len(e["raw"])} BODYSTRUCTURE ({structure} '
                        f'"mixed") BODY[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID)] {{{len(header)}}}').encode()
                out += [(meta, header), b")"]
            return "OK", out
        if command == "STORE":
            for e in chosen:
                flag = args[2].strip("()")
                (e["flags"].add if args[1].startswith("+") else e["flags"].discard)(flag)
            return "OK", []
        if command == "MOVE":
            target = decode_folder(args[1].strip('"'))
            for e in chosen:
                entries.remove(e)
                self.store[target].append(e)
            return "OK", []
        raise AssertionError(command)


class FakeSMTP:
    def __init__(self, store, outbox, fail_stage=None):
        self.store, self.outbox, self.fail_stage = store, outbox, fail_stage

    def login(self, user, password):
        if self.fail_stage == "login":
            raise OSError("conexión cerrada")

    def send_message(self, message, to_addrs):
        if self.fail_stage == "data":
            raise smtplib.SMTPServerDisconnected("cortado tras DATA")
        self.outbox.append((message, list(to_addrs)))
        raw = message.as_bytes()
        autosave = self.store.get("_autosave")
        for folder in ("INBOX", "Enviados") if autosave else ("INBOX",):
            entries = self.store[folder]
            entries.append({"uid": max([e["uid"] for e in entries] or [0]) + 1, "raw": raw, "flags": set()})
        return {}

    def quit(self):
        pass


@pytest.fixture
def mail(tmp_path):
    store = {"INBOX": [
        {"uid": 1, "raw": _message("Factura 001", attachment=("factura_001.pdf", b"%PDF-1")), "flags": set()},
        {"uid": 2, "raw": _message("Reunión del lunes", sender="jefa@example.com",
                                   html="<p>Hola <b>equipo</b></p><script>x()</script>"), "flags": {"\\Seen"}},
        {"uid": 3, "raw": _message("Pedido 77", attachment=("pedido.xlsx", b"PK..")), "flags": set()},
    ], "Enviados": []}
    outbox, smtp_state = [], {"fail": None}
    client = MailClient(imap_host="imap.test", smtp_host="smtp.test", username="robot@example.com",
                        password="pw-secreta", backoff=0,
                        imap_factory=lambda host, port, timeout: FakeIMAP(store),
                        smtp_factory=lambda host, port, timeout, sec: FakeSMTP(store, outbox, smtp_state["fail"]))
    executor = MailExecutor(settings={"address": "robot@example.com", "state_dir": str(tmp_path / "state"),
                                      "download_dir": str(tmp_path / "descargas")}, client=client, environ={})
    executor.store, executor.outbox, executor.smtp_state = store, outbox, smtp_state
    return executor


def test_folder_names_roundtrip_utf7():
    for name in ("INBOX", "Elementos enviados", "Facturación/2026", "Ö & co"):
        assert decode_folder(encode_folder(name)) == name
    assert parse_list_line(b'(\\HasNoChildren \\Sent) "/" "Enviados"') == {
        "name": "Enviados", "flags": ["\\HasNoChildren", "\\Sent"]}


def test_search_filters_and_attachments(mail):
    data = mail.invoke("mail_search", {})["data"]
    assert [m["uid"] for m in data["messages"]] == ["3", "2", "1"]
    pdfs = mail.invoke("mail_search", {"attachment_extension": "pdf"})["data"]["messages"]
    assert [(m["uid"], m["attachment_names"]) for m in pdfs] == [("1", ["factura_001.pdf"])]
    unread = mail.invoke("mail_search", {"unread_only": True, "has_attachments": True})["data"]["messages"]
    assert {m["uid"] for m in unread} == {"1", "3"}
    # Filtro no ASCII en asunto: se aplica sobre las cabeceras ya decodificadas.
    meeting = mail.invoke("mail_search", {"subject_contains": "reunión"})["data"]["messages"]
    assert [m["uid"] for m in meeting] == ["2"]


def test_read_converts_html_and_does_not_mark_seen(mail):
    data = mail.invoke("mail_read", {"uid": "1"})["data"]
    assert data["subject"] == "Factura 001" and data["attachments"][0]["filename"] == "factura_001.pdf"
    assert "\\Seen" not in mail.store["INBOX"][0]["flags"]
    assert html_to_text("<p>Hola <b>equipo</b></p><script>x()</script>") == "Hola equipo"


def test_download_is_idempotent(mail):
    first = mail.invoke("mail_download_attachments", {"uid": "1"})["data"]["saved"][0]
    again = mail.invoke("mail_download_attachments", {"uid": "1"})["data"]["saved"][0]
    assert first["path"] == again["path"] and again["reused_existing"] is True
    assert safe_filename("../../etc/passwd") == "passwd"
    none = mail.invoke("mail_download_attachments", {"uid": "1", "extensions": ["xlsx"]})["data"]
    assert none["count"] == 0 and none["skipped"] == ["factura_001.pdf"]


def test_send_requires_recipients_from_task_and_never_repeats(mail, tmp_path):
    mail.begin_task("Envía el informe a ana@example.com")
    blocked = mail.invoke("mail_send", {"to": ["otro@evil.test"], "subject": "x", "body": "y"})
    assert blocked["error"]["code"] == "POLICY" and not mail.outbox
    file = tmp_path / "informe.csv"
    file.write_text("a,b\n1,2\n")
    args = {"to": ["ana@example.com"], "subject": "Informe", "body": "Adjunto", "attachments": [str(file)]}
    sent = mail.invoke("mail_send", args)["data"]
    assert sent["status"] == "sent" and len(mail.outbox) == 1
    assert mail.delivered_effects()[0]["tool"] == "mail_send"
    repeated = mail.invoke("mail_send", args)["data"]
    assert repeated["status"] == "already_sent" and len(mail.outbox) == 1


def test_recipients_from_task_inputs_are_allowed(mail):
    mail.begin_task("Envía a cada contacto de la entrada", inputs={"contactos": [{"email": "luis@example.com"}]})
    assert mail.invoke("mail_send", {"to": ["luis@example.com"], "subject": "s", "body": "b"})["ok"]


def test_sent_copy_is_saved_when_server_does_not(mail):
    mail.begin_task("a ana@example.com")
    mail.invoke("mail_send", {"to": ["ana@example.com"], "subject": "Copia", "body": "b"})
    assert len(mail.store["Enviados"]) == 1 and b"Subject: Copia" in mail.store["Enviados"][0]["raw"]


def test_uncertain_send_without_verifiable_sent_folder_is_not_repeated(mail):
    mail.begin_task("Escribe a ana@example.com")
    args = {"to": ["ana@example.com"], "subject": "Incierto", "body": "b"}
    mail.smtp_state["fail"] = "data"
    assert mail.invoke("mail_send", args)["error"]["delivery"] == "uncertain"
    mail.smtp_state["fail"] = None
    again = mail.invoke("mail_send", args)["error"]
    assert again["code"] == "DUPLICATE" and not mail.outbox


def test_uncertain_send_is_checked_in_sent_folder_before_retry(mail):
    mail.client().smtp_host = "smtp.gmail.com"  # servidor que guarda solo la copia de enviados
    mail.store["_autosave"] = True
    mail.begin_task("Escribe a ana@example.com")
    args = {"to": ["ana@example.com"], "subject": "Incierto", "body": "b"}
    mail.smtp_state["fail"] = "data"
    failed = mail.invoke("mail_send", args)
    assert failed["error"]["delivery"] == "uncertain" and failed["error"]["details"]["message_id"]
    assert mail.delivered_effects()[0]["delivery"] == "uncertain"
    # No está en enviados y la carpeta existe: se permite un nuevo intento.
    mail.smtp_state["fail"] = None
    assert mail.invoke("mail_send", args)["data"]["status"] == "sent"
    assert mail.invoke("mail_send", args)["data"]["status"] == "already_sent"


def test_failure_before_data_is_not_uncertain(mail):
    mail.begin_task("a ana@example.com")
    mail.smtp_state["fail"] = "login"
    error = mail.invoke("mail_send", {"to": ["ana@example.com"], "subject": "s", "body": "b"})["error"]
    assert error["delivery"] == "not_delivered"


def test_reply_threads_and_quotes(mail):
    mail.begin_task("Responde al correo uid 1")
    data = mail.invoke("mail_reply", {"uid": "1", "body": "Recibido"})["data"]
    message, recipients = mail.outbox[0]
    assert recipients == ["cliente@example.com"] and message["Subject"] == "Re: Factura 001"
    assert message["In-Reply-To"] == data["in_reply_to"]
    assert "> Hola" in message.get_body().get_content()


def test_update_marks_and_moves(mail):
    assert mail.invoke("mail_update", {"uids": ["1"], "action": "mark_read"})["ok"]
    assert "\\Seen" in mail.store["INBOX"][0]["flags"]
    moved = mail.invoke("mail_update", {"uids": ["3"], "action": "move", "target_folder": "Procesados"})
    assert moved["ok"] and [e["uid"] for e in mail.store["Procesados"]] == [3]


def test_password_never_in_output_and_auth_error(tmp_path):
    secret = secret_refs.register("mail", "pw", "pw-mala")
    executor = MailExecutor(settings={"address": "r@example.com", "imap_host": "imap.test", "password_ref": secret,
                                      "state_dir": str(tmp_path)}, environ={})
    executor.client().imap_factory = lambda host, port, timeout: FakeIMAP({"INBOX": []})
    result = executor.invoke("mail_status")
    assert result["error"]["code"] == "AUTH" and "pw-mala" not in json.dumps(result)


def test_not_configured_without_env(tmp_path):
    result = MailExecutor(settings={"state_dir": str(tmp_path)}, environ={}).invoke("mail_list_folders")
    assert result["error"]["code"] == "NOT_CONFIGURED"


def test_mail_agent_is_registered_for_planner():
    from agents.utils.base import registry
    import agents.MailAgent  # noqa: F401
    catalog = {entry["agent_id"]: entry for entry in registry.get_catalog()}
    assert "mail" in catalog
    assert any(cap.startswith("mail_reply:") for cap in catalog["mail"]["capabilities"])


def test_captcha_gate_only_authorized_domains():
    from agents.CaptchaSolverAgent import authorization_failure, captcha_settings
    settings = captcha_settings({"configurable": {"captcha": {"allowed_domains": ["https://portal.miempresa.es"]}}})
    assert authorization_failure("https://2captcha.com/demo/normal", settings) is None
    assert authorization_failure("https://portal.miempresa.es/login", settings) is None
    denied = json.loads(authorization_failure("https://www.coches.net/", settings))
    assert denied["__rpa_failure__"]["evidence"]["code"] == "CAPTCHA_NOT_AUTHORIZED"
    off = captcha_settings({"configurable": {"captcha": {"enabled": False}}})
    assert authorization_failure("https://2captcha.com/demo", off) is not None
    with pytest.raises(ValueError):
        captcha_settings({"configurable": {"captcha": {"dominios": []}}})


def test_alias_sender_gets_reply_to_of_the_read_mailbox(mail):
    assert "Reply-To" not in mail._new_message("s", "b", None, ["ana@example.com"], [])
    mail.settings.address = "alias@example.com"
    mail.settings.username = "buzon@example.com"
    message = mail._new_message("s", "b", None, ["ana@example.com"], [])
    assert message["From"] == "alias@example.com" and message["Reply-To"] == "buzon@example.com"
