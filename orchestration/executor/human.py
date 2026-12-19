"""Validación humana: publica las tareas ``human`` del plan y recoge la respuesta.

El motor (WorkflowExecutor) se detiene en una HumanTask con estado ``waiting``. Este
módulo, sin modelo y de forma determinista:

1. Elige el canal: ``mail`` (correo al assignee), ``robot_console`` (item en una cola de
   Robot Console que la persona edita desde la web), ``messaging`` (Telegram o Slack: la
   persona responde en el mismo chat o hilo) o ``terminal`` (consola de depuración).
2. Publica la petición una sola vez por espera (diario en ``<run>/human_requests.json``):
   reanudar o repetir el bucle no la vuelve a enviar.
3. Consulta el canal cada ``poll_seconds`` hasta que llega una respuesta válida o vence el
   plazo de la tarea. La respuesta se convierte a ``output_schema`` sin modelo (JSON,
   ``campo: valor`` o una palabra de aprobación); si no encaja, se avisa a la persona.
4. Entrega la respuesta con ``executor.respond`` o deja que ``executor.poll`` aplique
   ``on_timeout`` (block, fail o default) y continúa la ejecución.

Configuración en ``config["configurable"]["human"]``::

    {"default_channel": "mail" | "robot_console" | "messaging" | "terminal",
     "default_assignee": "persona@empresa.com",     # si assignee no es una dirección
     "messaging_assignee": "telegram",              # destino si channel=messaging y assignee no lo es
     "poll_seconds": 20, "max_wait_seconds": 86400,  # espera máxima sin plazo en la tarea
     "robot_console": {"robot_id": "...", "queue_name": "Validaciones humanas"}}
"""
from __future__ import annotations

import json
import re
import secrets
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from .data import OutputValidationError, validate_output

_EMAIL = re.compile(r"[A-Za-z0-9._%+'\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
YES = {"si", "s", "yes", "y", "ok", "vale", "true", "1", "aprobar", "aprobado", "aprobada", "apruebo",
       "aceptar", "aceptado", "acepto", "approve", "approved", "conforme", "adelante", "confirmo", "confirmar"}
NO = {"no", "n", "false", "0", "rechazar", "rechazado", "rechazada", "rechazo", "denegar", "denegado",
      "reject", "rejected", "cancelar", "cancelado", "parar", "deniego"}
PLACEHOLDER = "ESCRIBE AQUI TU RESPUESTA"
_SETTINGS = {"default_channel", "default_assignee", "messaging_assignee", "poll_seconds", "max_wait_seconds",
             "robot_console", "mail"}
_MESSAGING = re.compile(r"^\s*(telegram|slack)(:\S.*)?\s*$", re.I)


def _norm(text: Any) -> str:
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return re.sub(r"[\s_\-]+", "", text).casefold()


def _words(text: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()
    return re.findall(r"[a-z0-9]+", plain)


# ---------------------------------------------------------------------------
# Petición y conversión de la respuesta (sin modelo)
# ---------------------------------------------------------------------------
def _fields(wait: Mapping[str, Any]) -> list[tuple[str, str]]:
    schema = wait.get("output_schema") or {}
    if (schema.get("type") or wait.get("output_type")) != "object":
        return []
    return [(prop["name"], (prop.get("schema") or {}).get("type", "string"))
            for prop in schema.get("properties", []) if isinstance(prop, Mapping)]


def _approval_field(fields: list[tuple[str, str]]) -> str | None:
    booleans = [name for name, kind in fields if kind == "boolean"]
    return booleans[0] if len(booleans) == 1 else None


def response_help(wait: Mapping[str, Any]) -> str:
    fields = _fields(wait)
    approval = _approval_field(fields)
    if approval and len(fields) <= 2:
        extra = [name for name, kind in fields if name != approval]
        text = "Responde en la primera línea APROBAR o RECHAZAR."
        if extra:
            text += f" Debajo puedes añadir {extra[0]}: tu texto."
        return text
    if fields:
        lines = "\n".join(f"{name}: <{ {'boolean': 'sí/no', 'number': 'número', 'integer': 'número entero'}.get(kind, 'texto')}>"
                          for name, kind in fields)
        return "Responde con una línea por campo:\n" + lines
    kind = wait.get("output_type", "string")
    return {"boolean": "Responde SÍ o NO.", "number": "Responde con un número.",
            "integer": "Responde con un número entero."}.get(kind, "Responde con el texto pedido.")


def request_text(wait: Mapping[str, Any]) -> str:
    inputs = wait.get("inputs") or {}
    data = json.dumps(inputs, ensure_ascii=False, indent=1, default=str)
    if len(data) > 6000:
        data = data[:6000] + "\n… (datos recortados)"
    deadline = wait.get("deadline")
    plazo = (time.strftime("%d/%m/%Y %H:%M", time.localtime(deadline)) if deadline else "sin plazo")
    return (f"El robot RPA necesita tu validación para continuar.\n\n"
            f"{wait.get('title') or wait.get('task_id')}\n{wait.get('instructions', '')}\n\n"
            f"Qué se espera: {wait.get('expected_results', '')}\n\n"
            + (f"Datos:\n{data}\n\n" if inputs else "")
            + f"{response_help(wait)}\n\nPlazo: {plazo}.")


def _coerce(raw: str, kind: str) -> Any:
    raw = raw.strip()
    if kind == "boolean":
        words = _words(raw)
        if words and words[0] in YES:
            return True
        if words and words[0] in NO:
            return False
        raise ValueError(f"'{raw[:40]}' no es sí/no")
    if kind in {"number", "integer"}:
        cleaned = raw.replace(" ", "")
        if re.fullmatch(r"-?\d{1,3}(\.\d{3})+(,\d+)?", cleaned) or re.fullmatch(r"-?\d+,\d+", cleaned):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        value = float(cleaned)
        if kind == "integer":
            if value != int(value):
                raise ValueError(f"'{raw}' no es un entero")
            return int(value)
        return value
    if kind == "null":
        return None
    return raw


def parse_response(text: str, wait: Mapping[str, Any]) -> Any:
    """Convierte la respuesta escrita por una persona al tipo y esquema de la tarea."""
    text = (text or "").strip()
    if not text or text.upper() == PLACEHOLDER:
        raise ValueError("La respuesta está vacía.")
    output_type = wait.get("output_type", "string")
    schema = wait.get("output_schema")
    candidates: list[Any] = []
    match = re.search(r"[\{\[].*[\}\]]", text, re.S)
    if match:
        try:
            candidates.append(json.loads(match.group(0)))
        except ValueError:
            pass
    fields = _fields(wait)
    if fields:
        by_name = {_norm(name): (name, kind) for name, kind in fields}
        value: dict[str, Any] = {}
        rest: list[str] = []
        for line in text.splitlines():
            key, sep, raw = line.partition(":")
            if sep and _norm(key) in by_name:
                name, kind = by_name[_norm(key)]
                value[name] = _coerce(raw, kind)
            elif line.strip():
                rest.append(line.strip())
        approval = _approval_field(fields)
        if approval and approval not in value and rest:
            words = _words(rest[0])
            if words and (words[0] in YES or words[0] in NO):
                value[approval] = words[0] in YES
                first = re.sub(r"^\W*\w+\W*", "", rest[0], count=1).strip()
                rest = ([first] if first else []) + rest[1:]
        missing = [(name, kind) for name, kind in fields if name not in value]
        if len(missing) == 1 and missing[0][1] == "string":
            value[missing[0][0]] = "\n".join(rest).strip()
        elif len(missing) == 1 and len(rest) == 1:
            # Un solo campo pendiente y una sola línea libre: la persona respondió solo el valor ("4711").
            name, kind = missing[0]
            try:
                value[name] = _coerce(rest[0], kind)
            except ValueError:
                numbers = re.findall(r"-?\d[\d.,]*", rest[0]) if kind in {"number", "integer"} else []
                if len(numbers) == 1:
                    value[name] = _coerce(numbers[0].rstrip(".,"), kind)
        else:
            for name, kind in missing:
                if kind == "string":
                    value[name] = ""
        candidates.append(value)
    elif output_type in {"boolean", "number", "integer", "string"}:
        candidates.append(_coerce(text.splitlines()[0] if output_type != "string" else text, output_type))
    errors = []
    for candidate in candidates:
        try:
            return validate_output(candidate, output_type, schema)
        except OutputValidationError as exc:
            errors.append(str(exc))
    raise ValueError("; ".join(errors) or "No se pudo interpretar la respuesta.")


# ---------------------------------------------------------------------------
# Canales
# ---------------------------------------------------------------------------
class Channel(Protocol):
    name: str

    def send(self, wait: dict, token: str) -> dict: ...

    def check(self, request: dict, wait: dict) -> list[dict]: ...

    def notify_invalid(self, request: dict, wait: dict, answer: dict, reason: str) -> None: ...

    def close(self, request: dict, wait: dict, outcome: str, value: Any = None) -> None: ...


_SIGNATURE = re.compile(r"^\s*(Enviado|Sent|Obtener|Get)\s+(desde|from)\s+(mi|my)?\s*\S.*$", re.I)


def _quoted_cut(body: str) -> str:
    """Quita la cita del mensaje original de una respuesta de correo."""
    lines = []
    for line in (body or "").splitlines():
        if line.lstrip().startswith(">"):
            break
        if re.match(r"^\s*(El|On)\s.+(escribió|wrote)\s*:?\s*$", line) or re.match(r"^-{2,}\s*(Original|Mensaje)", line):
            break
        if line.rstrip() == "--" or _SIGNATURE.match(line):
            break  # firma: "-- " estándar o la automática del móvil/cliente
        lines.append(line)
    return "\n".join(lines).strip()


class MailChannel:
    """Envía la petición por correo y lee la respuesta del assignee (mismo token en el asunto)."""

    name = "mail"

    def __init__(self, executor):
        self.executor = executor  # toolset.mail.MailExecutor

    @staticmethod
    def _subject(wait: dict, token: str) -> str:
        # La petición que lee la persona: primera frase de instructions (el título es interno del plan).
        text = re.split(r"(?<=[.?!])\s|\n", (wait.get("instructions") or "").strip(), maxsplit=1)[0]
        text = text or wait.get("title") or wait.get("task_id") or ""
        return f"[RPA {token}] Validación: {text[:110]}"

    def send(self, wait: dict, token: str) -> dict:
        to = wait["_address"]
        self.executor.begin_task(f"Validación humana para {to}")
        result = self.executor.send(to=[to], subject=self._subject(wait, token),
                                    body=request_text(wait) + "\n\nResponde a este correo sin cambiar el asunto.")
        return {"to": to, "message_id": result.get("message_id"), "subject": self._subject(wait, token)}

    def check(self, request: dict, wait: dict) -> list[dict]:
        found = self.executor.search(subject_contains=request["token"], since=date.today().isoformat()
                                     if not wait.get("started_at") else
                                     date.fromtimestamp(wait["started_at"]).isoformat(), limit=20,
                                     newest_first=False)
        answers = []
        for message in found["messages"]:
            if message.get("message_id") == request.get("message_id"):
                continue  # la propia petición (si el assignee es el mismo buzón)
            sender = [a.lower() for a in _EMAIL.findall(message.get("from", ""))]
            if request["to"].lower() not in sender:
                continue  # solo cuenta la respuesta de la persona asignada
            body = self.executor.read(message["uid"], max_chars=4000)["body"]
            answers.append({"id": message["uid"], "text": _quoted_cut(body), "from": request["to"]})
        return answers

    def notify_invalid(self, request: dict, wait: dict, answer: dict, reason: str) -> None:
        self.executor.begin_task(f"Aviso a {request['to']}")
        self.executor.reply(answer["id"], quote_original=True, body=(
            f"No he podido entender la respuesta ({reason[:300]}).\n{response_help(wait)}"))

    def close(self, request: dict, wait: dict, outcome: str, value: Any = None) -> None:
        return None


class MessagingChannel:
    """Envía la petición por Telegram o Slack y recoge la respuesta en el mismo chat o hilo."""

    name = "messaging"

    def __init__(self, executor):
        self.executor = executor  # toolset.messaging.MessagingExecutor

    def send(self, wait: dict, token: str) -> dict:
        to = wait["_address"]
        self.executor.begin_task(f"Validación humana para {to}")
        text = (f"[RPA {token}] " + request_text(wait)
                + "\n\nResponde a ESTE mensaje (en Telegram con «Responder»; en Slack, en su hilo).")
        result = self.executor.send(to=to, text=text)
        ref = result.get("message_ref")
        if not ref:
            raise RuntimeError("El envío no devolvió la referencia del mensaje.")
        return {"to": to, "message_ref": ref}

    def check(self, request: dict, wait: dict) -> list[dict]:
        found = self.executor.replies(request["message_ref"], request["token"], request.get("sent_at") or 0)
        return [{"id": message.ref, "text": message.text, "from": message.sender} for message in found]

    def notify_invalid(self, request: dict, wait: dict, answer: dict, reason: str) -> None:
        self.executor.begin_task(request["to"])
        self.executor.send(to=request["to"], reply_to=request["message_ref"],
                           text=f"No he podido entender la respuesta ({reason[:300]}).\n{response_help(wait)}")

    def close(self, request: dict, wait: dict, outcome: str, value: Any = None) -> None:
        self.executor.begin_task(request["to"])
        text = ("Respuesta recibida: el robot continúa." if outcome == "answered"
                else f"Validación cerrada sin respuesta ({outcome}).")
        self.executor.send(to=request["to"], reply_to=request["message_ref"], text=f"[RPA {request['token']}] {text}")


class ConsoleChannel:
    """Crea un item en una cola de Robot Console; la persona edita su campo RESPUESTA en la web."""

    name = "robot_console"

    def __init__(self, executor, *, robot_id: str | None = None, queue_name: str = "Validaciones humanas"):
        self.executor = executor  # toolset.console.ConsoleExecutor
        self.robot_id = robot_id
        self.queue_name = queue_name

    def send(self, wait: dict, token: str) -> dict:
        queue = self.executor.create_queue(self.queue_name, robot_id=self.robot_id)
        queue_id = queue.get("queue_id") or queue.get("QueueId")
        data = {"TOKEN": token, "PARA": wait.get("assignee"), "TAREA": wait.get("title") or wait.get("task_id"),
                "PETICION": request_text(wait), "FORMATO": response_help(wait), "RESPUESTA": PLACEHOLDER}
        added = self.executor.add_items(queue_id, [data], unique_by=["TOKEN"])
        items = added.get("items") or []
        if not items:
            existing = [item for item in self.executor.list_items(queue_id, limit=500)["items"]
                        if (item.get("data") or {}).get("TOKEN") == token]
            if not existing:
                raise RuntimeError("No se pudo crear el item de validación en la consola.")
            items = [{"item_id": existing[0]["item_id"]}]
        return {"queue_id": queue_id, "item_id": items[0]["item_id"]}

    def check(self, request: dict, wait: dict) -> list[dict]:
        item = self.executor.get_item(request["item_id"])
        data = item.get("data") or {}
        answer = next((value for key, value in data.items() if _norm(key) == "respuesta"), "")
        if isinstance(answer, list):
            answer = "\n".join(map(str, answer))
        answer = str(answer or "").strip()
        if answer and answer.upper() != PLACEHOLDER:
            return [{"id": f"{request['item_id']}:{answer}", "text": answer}]
        status = item.get("status")
        approval = _approval_field(_fields(wait))
        if status in {"ok", "fail"} and approval:
            # Marcar el item como ok/fail en la consola equivale a aprobar/rechazar.
            return [{"id": f"{request['item_id']}:{status}", "text": "APROBAR" if status == "ok" else "RECHAZAR"}]
        return []

    def notify_invalid(self, request: dict, wait: dict, answer: dict, reason: str) -> None:
        try:
            self.executor.log(f"Validación {request['item_id']}: respuesta no válida ({reason[:200]}). "
                              f"{response_help(wait)}", level="warning")
        except Exception:
            pass

    def close(self, request: dict, wait: dict, outcome: str, value: Any = None) -> None:
        status = "ok" if outcome == "answered" else "fail"
        reason = None if outcome == "answered" else f"Sin respuesta: {outcome}"
        self.executor.set_item_status([request["item_id"]], status, reason=reason)


def _describe(exc: Exception) -> str:
    message = getattr(exc, "message", None) or str(exc)
    try:
        from toolset.secret_refs import redact_env
        message = redact_env(message)
    except Exception:
        pass
    return f"{getattr(exc, 'code', type(exc).__name__)}: {message}"[:300]


def _permanent(exc: Exception) -> bool:
    return getattr(exc, "code", None) in {"AUTH", "NOT_CONFIGURED", "POLICY", "UNSUPPORTED"}


# ---------------------------------------------------------------------------
# Pasarela
# ---------------------------------------------------------------------------
@dataclass
class HumanGateway:
    channels: dict[str, Channel]
    default_channel: str = "terminal"
    default_assignee: str | None = None
    messaging_assignee: str | None = None
    poll_seconds: float = 20.0
    max_wait_seconds: float = 24 * 3600
    max_channel_errors: int = 10
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.time
    log: Callable[[str], None] = field(default=print)

    @classmethod
    def from_config(cls, config: Mapping | None, **overrides) -> "HumanGateway":
        settings = dict(((config or {}).get("configurable", {}) or {}).get("human", {}) or {})
        unknown = set(settings) - _SETTINGS
        if unknown:
            raise ValueError("Opciones desconocidas en configurable.human: " + ", ".join(sorted(unknown)))
        configurable = (config or {}).get("configurable", {}) or {}
        channels: dict[str, Channel] = {}
        try:
            from toolset.mail import MailExecutor
            channels["mail"] = MailChannel(MailExecutor(settings=configurable.get("mail") or {}))
        except Exception:  # sin cuenta de correo: el canal no está disponible
            pass
        try:
            from toolset.messaging import MessagingExecutor
            channels["messaging"] = MessagingChannel(MessagingExecutor(settings=configurable.get("messaging") or {}))
        except Exception:
            pass
        try:
            from toolset.console import ConsoleExecutor
            console = settings.get("robot_console") or {}
            channels["robot_console"] = ConsoleChannel(
                ConsoleExecutor(settings=configurable.get("console") or {}),
                robot_id=console.get("robot_id"), queue_name=console.get("queue_name", "Validaciones humanas"))
        except Exception:
            pass
        values = {key: settings[key] for key in ("default_channel", "default_assignee", "messaging_assignee", "poll_seconds",
                                                 "max_wait_seconds") if key in settings}
        return cls(channels=channels, **{**values, **overrides})

    def _close(self, channel, request, wait, outcome, value=None) -> None:
        try:
            channel.close(request, wait, outcome, value)
        except Exception as exc:  # cerrar el aviso nunca detiene el robot
            self.log(f"No se pudo cerrar la validación en {channel.name}: {_describe(exc)}")

    # -- diario ---------------------------------------------------------------
    @staticmethod
    def _journal_path(executor) -> Path:
        return Path(executor.directory) / "human_requests.json"

    def _journal(self, executor) -> dict:
        path = self._journal_path(executor)
        try:
            return json.loads(path.read_text("utf-8")) if path.exists() else {}
        except (OSError, ValueError):
            return {}

    def _save(self, executor, data: dict) -> None:
        path = self._journal_path(executor)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), "utf-8")
        tmp.replace(path)

    # -- canal --------------------------------------------------------------------
    def resolve_channel(self, wait: Mapping[str, Any]) -> tuple[str, str | None]:
        requested = wait.get("channel") or "auto"
        address = next(iter(_EMAIL.findall(str(wait.get("assignee", "")))), None) or (
            self.default_assignee if self.default_assignee and _EMAIL.fullmatch(self.default_assignee) else None)
        assignee = str(wait.get("assignee", ""))
        if requested == "auto":
            requested = ("mail" if _EMAIL.search(assignee) else "messaging" if _MESSAGING.match(assignee)
                         else self.default_channel)
        if requested == "messaging":
            target = assignee.strip() if _MESSAGING.match(assignee) else (self.messaging_assignee or "")
            if not _MESSAGING.match(target):
                raise ValueError("La validación por mensajería necesita assignee 'telegram', 'telegram:<chat>' o "
                                 "'slack:#canal' (o configurable.human.messaging_assignee).")
            return requested, target.strip()
        if requested == "mail" and not address:
            raise ValueError("La validación por correo necesita la dirección del assignee "
                             "(o configurable.human.default_assignee).")
        return requested, address

    @staticmethod
    def _key(wait: Mapping[str, Any]) -> str:
        return f"{wait.get('task_path')}@{wait.get('started_at')}"

    # -- bucle principal ------------------------------------------------------------
    def drive(self, executor, state: dict | None = None) -> dict:
        """Atiende las esperas humanas hasta terminar, fallar o una espera no atendible."""
        state = state or executor.inspect()
        started = self.clock()
        errors = 0
        while True:
            wait = state.get("wait") or {}
            if state.get("status") != "waiting" or wait.get("kind") != "human":
                return state
            channel_name, address = self.resolve_channel(wait)
            if channel_name == "terminal" or channel_name not in self.channels:
                if channel_name != "terminal":
                    self.log(f"Canal de validación '{channel_name}' no disponible; queda para el terminal.")
                return state
            channel = self.channels[channel_name]
            journal = self._journal(executor)
            key = self._key(wait)
            request = journal.get(key)
            if request is None:
                token = secrets.token_hex(4).upper()
                try:
                    sent = channel.send({**wait, "_address": address}, token)
                except Exception as exc:  # fallo puntual del canal: se reintenta en la siguiente vuelta
                    errors += 1
                    self.log(f"No se pudo enviar la validación por {channel_name}: {_describe(exc)}")
                    if errors >= self.max_channel_errors or _permanent(exc):
                        return state
                    self.sleep(self.poll_seconds)
                    state = executor.inspect()
                    continue
                request = {"channel": channel_name, "token": token, "sent_at": self.clock(), "seen": [], **sent}
                journal[key] = request
                self._save(executor, journal)
                self.log(f"Validación humana enviada por {channel_name} ({token}): {wait.get('title') or wait['task_id']}")
            value, answered = None, False
            try:
                answers = channel.check(request, wait)
                errors = 0
            except Exception as exc:
                errors += 1
                self.log(f"No se pudo consultar la respuesta por {channel_name}: {_describe(exc)}")
                if errors >= self.max_channel_errors or _permanent(exc):
                    return state
                answers = []
            for answer in answers:
                if answer["id"] in request["seen"]:
                    continue
                request["seen"].append(answer["id"])
                try:
                    value = parse_response(answer["text"], wait)
                    answered = True
                    break
                except ValueError as exc:
                    self.log(f"Respuesta no válida ({exc}); se avisa y se sigue esperando.")
                    try:
                        channel.notify_invalid(request, wait, answer, str(exc))
                    except Exception as notify_error:
                        self.log(f"No se pudo avisar de la respuesta no válida: {_describe(notify_error)}")
            journal[key] = request
            self._save(executor, journal)
            if answered:
                request.update(answered_at=self.clock(), response=value, outcome="answered")
                self._save(executor, {**journal, key: request})
                state = executor.respond(value)
                self._close(channel, request, wait, "answered", value)
                self.log(f"Respuesta recibida ({request['token']}); el robot continúa.")
                state = executor.run() if state.get("status") not in {"completed", "failed", "blocked"} else state
                continue
            deadline = wait.get("deadline")
            if deadline is not None and self.clock() >= deadline:
                state = executor.poll()
                request.update(outcome=f"timeout:{wait.get('on_timeout')}")
                self._save(executor, {**journal, key: request})
                self._close(channel, request, wait, request["outcome"])
                if state.get("status") not in {"completed", "failed", "blocked", "waiting"}:
                    state = executor.run()
                continue
            if deadline is None and self.clock() - started >= self.max_wait_seconds:
                self.log("Se alcanzó la espera máxima sin plazo; la validación sigue pendiente.")
                return state
            self.sleep(self.poll_seconds)
            state = executor.inspect()
