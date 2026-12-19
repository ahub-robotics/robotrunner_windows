"""Proveedores de mensajería por HTTP: Telegram, Slack, Microsoft Teams (webhook) y WhatsApp Cloud API.

Cada proveedor ofrece:
- ``check()``                          → identidad de la cuenta (sin enviar nada).
- ``send(dest, text, files, thread)``  → {"message_ref", ...}; ``message_ref`` = "proveedor:destino:id".
- ``read(dest, limit, thread)``        → [Message] (solo Telegram y Slack; Teams/WhatsApp por webhook no leen).

Errores: ``MessagingError(code, message, retryable, delivery)``. ``delivery="uncertain"`` cuando la
petición de envío salió pero no hubo respuesta: el ejecutor no la repite a ciegas.
"""
from __future__ import annotations

from toolset.file_lock import lock_file, unlock_file
import json
import mimetypes
import os
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests


class MessagingError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False, delivery: str | None = None,
                 next: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.retryable, self.delivery = code, message, retryable, delivery
        self.next, self.details = next, details or {}

    def to_dict(self) -> dict:
        data = {"code": self.code, "message": self.message}
        for key in ("delivery", "next"):
            if getattr(self, key):
                data[key] = getattr(self, key)
        if self.details:
            data["details"] = self.details
        return data


@dataclass
class Message:
    ref: str
    text: str
    sender: str
    date: str
    is_bot: bool = False
    reply_to: str | None = None
    thread: str | None = None
    files: list[str] = field(default_factory=list)

    def public(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v not in (None, [], "")}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _split(text: str, size: int) -> list[str]:
    """Trocea en partes de como mucho ``size`` caracteres, cortando por líneas si se puede."""
    text = text or ""
    parts = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return parts + [text]


class Provider:
    name = "base"
    can_read = False
    max_text = 4000

    def __init__(self, config: dict, timeout: float = 30, session: requests.Session | None = None,
                 state_dir: Path | None = None):
        self.config, self.timeout = config, timeout
        self.http = session or requests.Session()
        self.state_dir = state_dir

    def default_destination(self) -> str | None:
        return self.config.get("default")

    def _post(self, url: str, *, sending: bool, **kwargs) -> requests.Response:
        try:
            return self.http.post(url, timeout=self.timeout, **kwargs)
        except (requests.ConnectTimeout, requests.ConnectionError) as exc:
            # Sin conexión: la petición no llegó a salir.
            if isinstance(exc, requests.ConnectTimeout) or "Connection refused" in str(exc) or "resolve" in str(exc).lower():
                raise MessagingError("NETWORK", f"Sin conexión con {self.name}: {str(exc)[:200]}", retryable=True) from exc
            raise MessagingError("NETWORK", f"Conexión cortada con {self.name}: {str(exc)[:200]}",
                                 retryable=not sending, delivery="uncertain" if sending else None) from exc
        except requests.RequestException as exc:
            raise MessagingError("NETWORK", f"{self.name}: {type(exc).__name__}: {str(exc)[:200]}",
                                 retryable=not sending, delivery="uncertain" if sending else None) from exc

    def check(self) -> dict: raise NotImplementedError
    def send(self, dest: str, text: str, files: list[Path], thread: str | None = None, **extra) -> dict: raise NotImplementedError

    def read(self, dest: str, limit: int = 20, thread: str | None = None) -> list[Message]:
        raise MessagingError("UNSUPPORTED", f"{self.name} no permite leer mensajes con esta configuración.",
                             next="Para recibir respuestas usa Telegram o Slack.")

    def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# Telegram (Bot API)
# ---------------------------------------------------------------------------
class TelegramProvider(Provider):
    name = "telegram"
    can_read = True
    max_text = 4000

    def __init__(self, config, timeout=30, session=None, state_dir=None):
        super().__init__(config, timeout, session, state_dir)
        if not config.get("token"):
            raise MessagingError("NOT_CONFIGURED", "Falta TELEGRAM_BOT_TOKEN.")
        self.base = f"https://api.telegram.org/bot{config['token']}"
        self._me: dict | None = None

    def _call(self, method: str, *, sending: bool = False, files=None, **params) -> Any:
        response = self._post(f"{self.base}/{method}", sending=sending, data=params if files else None,
                              json=None if files else params, files=files)
        try:
            body = response.json()
        except ValueError:
            body = {"ok": False, "description": response.text[:200]}
        if body.get("ok"):
            return body["result"]
        code, text = body.get("error_code", response.status_code), str(body.get("description", ""))[:300]
        if code == 401:
            raise MessagingError("AUTH", "Telegram rechazó el token del bot.")
        if code == 409:
            raise MessagingError("CONFLICT", f"Telegram: {text}",
                                 next="El bot tiene un webhook o lo usa otro programa: desactívalo para leer respuestas.")
        if code == 429:
            wait = (body.get("parameters") or {}).get("retry_after", 5)
            raise MessagingError("RATE_LIMIT", f"Telegram pide esperar {wait} s.", retryable=True,
                                 details={"retry_after": wait})
        if code in (400, 403):
            raise MessagingError("VALIDATION" if code == 400 else "POLICY", f"Telegram: {text}",
                                 next="Comprueba el chat: la persona debe haber escrito antes al bot." if code == 403 else None)
        raise MessagingError("SERVER", f"Telegram {code}: {text}", retryable=code >= 500)

    def me(self) -> dict:
        if self._me is None:
            self._me = self._call("getMe")
        return self._me

    def check(self) -> dict:
        me = self.me()
        chats = {}
        for update in self._updates():
            msg = update.get("message") or update.get("channel_post") or {}
            chat = msg.get("chat") or {}
            if chat.get("id") is not None:
                chats[str(chat["id"])] = {"chat_id": str(chat["id"]), "type": chat.get("type"),
                                          "name": chat.get("title") or " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
                                          or chat.get("username")}
        return {"account": "@" + str(me.get("username")), "recent_chats": list(chats.values())[-10:]}

    # Bandeja local: getUpdates solo entrega cada mensaje una vez, así que se guardan todos.
    def _inbox(self) -> Path:
        return (self.state_dir or Path(".")) / "telegram_updates.json"

    @contextmanager
    def _locked(self):
        path = self._inbox()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "w") as handle:
            lock_file(handle)
            try:
                yield
            finally:
                unlock_file(handle)

    def _updates(self) -> list[dict]:
        with self._locked():
            path = self._inbox()
            try:
                data = json.loads(path.read_text("utf-8")) if path.exists() else {}
            except (OSError, ValueError):
                data = {}
            stored, offset = data.get("updates", []), data.get("offset")
            fresh = self._call("getUpdates", offset=offset, timeout=0, allowed_updates=["message", "channel_post"])
            if fresh:
                stored += fresh
                offset = fresh[-1]["update_id"] + 1
                cutoff = time.time() - 14 * 24 * 3600
                stored = [u for u in stored if ((u.get("message") or u.get("channel_post") or {}).get("date") or 0) >= cutoff]
                tmp = path.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps({"offset": offset, "updates": stored[-5000:]}, ensure_ascii=False), "utf-8")
                os.replace(tmp, path)
            return stored

    def _message(self, chat: str, msg: dict) -> Message:
        sender = msg.get("from") or {}
        reply = msg.get("reply_to_message") or {}
        files = [d.get("file_name") or "archivo" for d in [msg.get("document")] if d]
        if msg.get("photo"):
            files.append("foto")
        return Message(ref=f"telegram:{chat}:{msg['message_id']}", text=msg.get("text") or msg.get("caption") or "",
                       sender=sender.get("username") or " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")]))
                       or str(sender.get("id", "")), date=_iso(msg.get("date", 0)), is_bot=bool(sender.get("is_bot")),
                       reply_to=f"telegram:{chat}:{reply['message_id']}" if reply.get("message_id") else None, files=files)

    def send(self, dest, text, files, thread=None, **extra):
        reply = {"reply_to_message_id": int(thread), "allow_sending_without_reply": True} if thread else {}
        refs = []
        for part in _split(text, self.max_text) if text else []:
            result = self._call("sendMessage", sending=True, chat_id=dest, text=part, disable_web_page_preview=True, **reply)
            refs.append(result["message_id"])
        for path in files:
            with open(path, "rb") as handle:
                result = self._call("sendDocument", sending=True, files={"document": (path.name, handle)},
                                    chat_id=dest, **{k: str(v) for k, v in reply.items()})
            refs.append(result["message_id"])
        return {"message_ref": f"telegram:{dest}:{refs[0]}", "parts": len(refs)}

    def read(self, dest, limit=20, thread=None):
        rows = []
        for update in self._updates():
            msg = update.get("message") or update.get("channel_post") or {}
            if str((msg.get("chat") or {}).get("id")) == str(dest):
                rows.append(self._message(str(dest), msg))
        if thread:
            rows = [m for m in rows if m.reply_to == f"telegram:{dest}:{thread}"]
        return rows[-limit:]


# ---------------------------------------------------------------------------
# Slack (Web API con token de bot)
# ---------------------------------------------------------------------------
class SlackProvider(Provider):
    name = "slack"
    can_read = True
    max_text = 35000
    API = "https://slack.com/api"

    def __init__(self, config, timeout=30, session=None, state_dir=None):
        super().__init__(config, timeout, session, state_dir)
        if not config.get("token"):
            raise MessagingError("NOT_CONFIGURED", "Falta SLACK_BOT_TOKEN.")
        self.headers = {"Authorization": f"Bearer {config['token']}"}
        self._channels: dict[str, str] = {}
        self._me: dict | None = None

    def _call(self, method: str, *, sending: bool = False, get: bool = False, **params) -> dict:
        if get:
            try:
                response = self.http.get(f"{self.API}/{method}", params=params, headers=self.headers, timeout=self.timeout)
            except requests.RequestException as exc:
                raise MessagingError("NETWORK", f"slack: {str(exc)[:200]}", retryable=True) from exc
        else:
            response = self._post(f"{self.API}/{method}", sending=sending, json=params, headers=self.headers)
        if response.status_code == 429:
            raise MessagingError("RATE_LIMIT", "Slack pide esperar.", retryable=True,
                                 details={"retry_after": int(response.headers.get("Retry-After", 5))})
        try:
            body = response.json()
        except ValueError:
            raise MessagingError("SERVER", f"Slack {response.status_code}", retryable=response.status_code >= 500)
        if body.get("ok"):
            return body
        error = body.get("error", "error")
        if error in {"invalid_auth", "not_authed", "account_inactive", "token_revoked"}:
            raise MessagingError("AUTH", f"Slack rechazó el token: {error}")
        if error in {"missing_scope", "not_in_channel", "channel_not_found", "restricted_action"}:
            raise MessagingError("POLICY", f"Slack: {error} {body.get('needed', '')}".strip(),
                                 next="Invita al bot al canal (/invite @bot) o añade el permiso que falta a la app.")
        raise MessagingError("SERVER", f"Slack: {error}", retryable=error in {"internal_error", "service_unavailable"})

    def check(self):
        self._me = self._call("auth.test")
        return {"account": self._me.get("user"), "team": self._me.get("team")}

    def channel_id(self, dest: str) -> str:
        dest = dest.strip()
        if not dest.startswith("#"):
            return dest  # ya es un ID (C…, G…, D…) o un usuario U… (mensaje directo)
        name = dest[1:].lower()
        if name not in self._channels:
            cursor = None
            while True:
                params = {"types": "public_channel,private_channel", "limit": 1000, "exclude_archived": "true"}
                if cursor:
                    params["cursor"] = cursor
                body = self._call("conversations.list", get=True, **params)
                for channel in body.get("channels", []):
                    self._channels[channel["name"].lower()] = channel["id"]
                cursor = (body.get("response_metadata") or {}).get("next_cursor")
                if not cursor or name in self._channels:
                    break
        if name not in self._channels:
            raise MessagingError("NOT_FOUND", f"No existe el canal {dest} o el bot no lo ve.",
                                 next="Invita al bot al canal o usa el ID del canal.")
        return self._channels[name]

    def send(self, dest, text, files, thread=None, **extra):
        channel = self.channel_id(dest)
        first = None
        if text:
            for part in _split(text, self.max_text):
                body = self._call("chat.postMessage", sending=True, channel=channel, text=part,
                                  unfurl_links=False, **({"thread_ts": thread} if thread else {}))
                first = first or body["ts"]
                channel = body.get("channel", channel)
        for path in files:
            size = path.stat().st_size
            start = self._call("files.getUploadURLExternal", get=True, filename=path.name, length=size)
            with open(path, "rb") as handle:
                response = self._post(start["upload_url"], sending=True, data=handle.read())
            if response.status_code != 200:
                raise MessagingError("SERVER", f"Slack no aceptó el archivo {path.name}: HTTP {response.status_code}")
            done = self._call("files.completeUploadExternal", sending=True, files=[{"id": start["file_id"], "title": path.name}],
                              channel_id=channel, **({"thread_ts": thread or first} if (thread or first) else {}))
            first = first or (done.get("files") or [{}])[0].get("id")
        return {"message_ref": f"slack:{channel}:{first}", "channel_id": channel}

    def _message(self, channel: str, item: dict) -> Message:
        return Message(ref=f"slack:{channel}:{item['ts']}", text=item.get("text", ""), sender=item.get("user") or item.get("username")
                       or item.get("bot_id", ""), date=_iso(float(item["ts"])), is_bot=bool(item.get("bot_id")),
                       thread=item.get("thread_ts") if item.get("thread_ts") != item["ts"] else None,
                       reply_to=f"slack:{channel}:{item['thread_ts']}" if item.get("thread_ts") and item.get("thread_ts") != item["ts"] else None,
                       files=[f.get("name", "archivo") for f in item.get("files", [])])

    def read(self, dest, limit=20, thread=None):
        channel = self.channel_id(dest)
        if thread:
            body = self._call("conversations.replies", get=True, channel=channel, ts=thread, limit=min(200, limit + 1))
            items = [m for m in body.get("messages", []) if m.get("ts") != thread]
        else:
            body = self._call("conversations.history", get=True, channel=channel, limit=min(200, limit))
            items = list(reversed(body.get("messages", [])))
        return [self._message(channel, item) for item in items][-limit:]


# ---------------------------------------------------------------------------
# Microsoft Teams (webhook de un canal: flujo de Workflows o webhook entrante)
# ---------------------------------------------------------------------------
class TeamsProvider(Provider):
    name = "teams"
    max_text = 20000

    def __init__(self, config, timeout=30, session=None, state_dir=None):
        super().__init__(config, timeout, session, state_dir)
        if not config.get("webhooks"):
            raise MessagingError("NOT_CONFIGURED", "Falta TEAMS_WEBHOOK_URL (webhook del canal de Teams).")

    def default_destination(self):
        return "default" if "default" in self.config["webhooks"] else next(iter(self.config["webhooks"]))

    def check(self):
        return {"channels": sorted(self.config["webhooks"]), "note": "Teams por webhook solo envía; no se comprueba "
                "sin publicar un mensaje."}

    def send(self, dest, text, files, thread=None, **extra):
        if files:
            raise MessagingError("UNSUPPORTED", "El webhook de Teams no admite adjuntos.",
                                 next="Sube el archivo con cloud (SharePoint/OneDrive) y envía el enlace en el texto.")
        url = self.config["webhooks"].get(dest or "default")
        if not url:
            raise MessagingError("NOT_FOUND", f"No hay webhook de Teams '{dest}'. Disponibles: {', '.join(self.config['webhooks'])}")
        card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.4",
                "body": [{"type": "TextBlock", "text": part, "wrap": True} for part in _split(text, 4000)]}
        payload = {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                                                       "contentUrl": None, "content": card}]}
        response = self._post(url, sending=True, json=payload)
        if response.status_code in (200, 201, 202):
            return {"message_ref": f"teams:{dest or 'default'}:{int(time.time())}"}
        if response.status_code in (401, 403, 404):
            raise MessagingError("AUTH", f"Teams rechazó el webhook (HTTP {response.status_code}).",
                                 next="El webhook puede haber caducado: crea uno nuevo en el canal.")
        raise MessagingError("SERVER", f"Teams HTTP {response.status_code}: {response.text[:200]}",
                             retryable=response.status_code == 429)


# ---------------------------------------------------------------------------
# WhatsApp Cloud API (Meta)
# ---------------------------------------------------------------------------
class WhatsAppProvider(Provider):
    name = "whatsapp"
    max_text = 4000

    def __init__(self, config, timeout=30, session=None, state_dir=None):
        super().__init__(config, timeout, session, state_dir)
        if not (config.get("token") and config.get("phone_number_id")):
            raise MessagingError("NOT_CONFIGURED", "Faltan WHATSAPP_TOKEN y WHATSAPP_PHONE_NUMBER_ID.")
        version = config.get("api_version") or "v21.0"
        self.base = f"https://graph.facebook.com/{version}/{config['phone_number_id']}"
        self.headers = {"Authorization": f"Bearer {config['token']}"}

    def _check(self, response) -> dict:
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code in (200, 201):
            return body
        error = body.get("error") or {}
        code, message = error.get("code"), str(error.get("message") or response.text)[:300]
        if response.status_code == 401 or code == 190:
            raise MessagingError("AUTH", f"WhatsApp rechazó el token: {message}")
        if code in (131047, 131026, 470):
            raise MessagingError("POLICY", f"WhatsApp: {message}",
                                 next="Fuera de la ventana de 24 h solo se puede enviar una plantilla aprobada (template).")
        raise MessagingError("SERVER", f"WhatsApp {response.status_code}: {message}",
                             retryable=response.status_code == 429 or response.status_code >= 500)

    def check(self):
        try:
            response = self.http.get(self.base, headers=self.headers, timeout=self.timeout,
                                     params={"fields": "display_phone_number,verified_name"})
        except requests.RequestException as exc:
            raise MessagingError("NETWORK", f"whatsapp: {str(exc)[:200]}", retryable=True) from exc
        body = self._check(response)
        return {"account": body.get("display_phone_number"), "name": body.get("verified_name")}

    def send(self, dest, text, files, thread=None, template: dict | None = None, **extra):
        to = dest.lstrip("+").replace(" ", "")
        base = {"messaging_product": "whatsapp", "to": to}
        ids = []
        if template:
            payload = {**base, "type": "template", "template": {"name": template["name"],
                       "language": {"code": template.get("language", "es")},
                       **({"components": template["components"]} if template.get("components") else {})}}
            ids.append(self._check(self._post(f"{self.base}/messages", sending=True, json=payload, headers=self.headers)))
        for part in (_split(text, self.max_text) if text and not template else []):
            payload = {**base, "type": "text", "text": {"body": part, "preview_url": False}}
            ids.append(self._check(self._post(f"{self.base}/messages", sending=True, json=payload, headers=self.headers)))
        for path in files:
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            with open(path, "rb") as handle:
                media = self._check(self._post(f"{self.base}/media", sending=False, headers=self.headers,
                                               data={"messaging_product": "whatsapp", "type": mime},
                                               files={"file": (path.name, handle, mime)}))
            payload = {**base, "type": "document", "document": {"id": media["id"], "filename": path.name}}
            ids.append(self._check(self._post(f"{self.base}/messages", sending=True, json=payload, headers=self.headers)))
        first = ((ids[0].get("messages") or [{}])[0].get("id")) if ids else None
        return {"message_ref": f"whatsapp:{to}:{first}"}
