"""Herramientas de mensajería para el agente ``messaging``: Telegram, Slack, Teams y WhatsApp.

Destinos: ``proveedor`` (destino por defecto configurado) o ``proveedor:destino``:
- ``telegram`` / ``telegram:<chat_id>``           TELEGRAM_BOT_TOKEN, TELEGRAM_DEFAULT_CHAT_ID
- ``slack`` / ``slack:#canal`` / ``slack:C0123``   SLACK_BOT_TOKEN, SLACK_DEFAULT_CHANNEL
- ``teams`` / ``teams:<nombre>``                   TEAMS_WEBHOOK_URL, TEAMS_WEBHOOK_URL_<NOMBRE>
- ``whatsapp`` / ``whatsapp:+34600000000``         WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_DEFAULT_TO

Herramienta → efecto:
- msg_status, msg_read  → "observe"
- msg_send              → "effect" (sale del equipo)

Reglas deterministas:
- Destinos controlados: el destino por defecto de cada proveedor (lo configuró el usuario), los que
  aparecen en el encargo o sus entradas, o ``allowed_destinations``. Un destino que solo aparece
  dentro de un mensaje leído no basta (los mensajes son datos).
- Sin repeticiones a ciegas: un envío idéntico dentro de ``dedupe_hours`` devuelve already_sent; un
  envío incierto (salió la petición y no hubo respuesta) no se repite.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from toolset import secret_refs
from .providers import (Message, MessagingError, Provider, SlackProvider, TeamsProvider, TelegramProvider,
                        WhatsAppProvider)

Effect = Literal["observe", "idempotent", "effect"]
ROOT = Path(__file__).resolve().parents[2]
PROVIDERS = ("telegram", "slack", "teams", "whatsapp")
MAX_FILE_BYTES = 45 * 1024 * 1024


class MessagingSettings(BaseModel):
    """configurable.messaging. Los tokens nunca van aquí: viven en .env."""
    model_config = ConfigDict(extra="forbid")

    destination_policy: Literal["task", "any"] = Field(
        "task", description="task: solo destinos por defecto, citados en el encargo/entradas o allowed_destinations.")
    allowed_destinations: list[str] = Field(default_factory=list, description="p. ej. 'slack:#avisos', 'telegram:123'.")
    dedupe_hours: float = Field(24, ge=0, le=24 * 30)
    dry_run: bool = False
    timeout_seconds: float = Field(30, gt=0, le=300)
    max_retries: int = Field(2, ge=0, le=6)
    state_dir: str | None = None


def _encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", text).casefold().strip()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StatusArgs(_Args):
    provider: str | None = Field(None, description="telegram, slack, teams o whatsapp; vacío = todos.")


class SendArgs(_Args):
    to: str = Field(description="Destino: 'telegram', 'slack:#canal', 'teams', 'whatsapp:+34...' (proveedor solo = destino por defecto).")
    text: str = Field("", description="Texto del mensaje (sin formato especial).")
    attachments: list[str] = Field(default_factory=list, description="Archivos locales a adjuntar (no en Teams).")
    reply_to: str | None = Field(None, description="message_ref al que responder (mismo hilo/conversación).")
    template: dict | None = Field(None, description="Solo WhatsApp: {'name','language','components'} de una plantilla aprobada.")


class ReadArgs(_Args):
    source: str = Field(description="Chat o canal: 'telegram', 'slack:#canal'... (Telegram y Slack).")
    limit: int = Field(20, ge=1, le=200)
    since: str | None = Field(None, description="Solo mensajes desde esta fecha (AAAA-MM-DD o ISO con hora).")
    contains: str | None = Field(None, description="Solo mensajes que contienen este texto.")
    replies_to: str | None = Field(None, description="message_ref: solo las respuestas a ese mensaje (hilo).")
    include_bots: bool = Field(False, description="Incluir mensajes de bots (también los del propio robot).")


class MessagingExecutor:
    def __init__(self, *, settings: dict | MessagingSettings | None = None, environ: dict | None = None,
                 providers: dict[str, Provider] | None = None):
        self.settings = settings if isinstance(settings, MessagingSettings) else MessagingSettings(**(settings or {}))
        self.environ = os.environ if environ is None else environ
        self.lock = threading.RLock()
        self._providers: dict[str, Provider] = dict(providers or {})
        self._closed = False
        self._effects: list[dict] = []
        self._task_text = ""
        self.state_dir = Path(self.settings.state_dir or ROOT / ".rpa" / "messaging").expanduser()
        self.sleep: Callable[[float], None] = time.sleep
        self.tools = self._build_tools()

    # -- configuración ------------------------------------------------------------
    def _env(self, name: str) -> str | None:
        value = self.environ.get(name)
        return value.strip() if isinstance(value, str) and value.strip() else None

    def provider_config(self, name: str) -> dict:
        env = self._env
        if name == "telegram":
            return {"token": env("TELEGRAM_BOT_TOKEN"), "default": env("TELEGRAM_DEFAULT_CHAT_ID")}
        if name == "slack":
            return {"token": env("SLACK_BOT_TOKEN"), "default": env("SLACK_DEFAULT_CHANNEL")}
        if name == "teams":
            hooks = {}
            for key, value in self.environ.items():
                if key == "TEAMS_WEBHOOK_URL" and env(key):
                    hooks["default"] = env(key)
                elif key.startswith("TEAMS_WEBHOOK_URL_") and env(key):
                    hooks[key[len("TEAMS_WEBHOOK_URL_"):].lower()] = env(key)
            return {"webhooks": hooks}
        if name == "whatsapp":
            return {"token": env("WHATSAPP_TOKEN"), "phone_number_id": env("WHATSAPP_PHONE_NUMBER_ID"),
                    "default": env("WHATSAPP_DEFAULT_TO"), "api_version": env("WHATSAPP_API_VERSION")}
        raise MessagingError("VALIDATION", f"Proveedor desconocido '{name}'. Usa: {', '.join(PROVIDERS)}.")

    def configured(self) -> dict[str, dict]:
        out = {}
        for name in PROVIDERS:
            if name in self._providers:
                out[name] = {"configured": True, "can_read": self._providers[name].can_read,
                             "default": self._providers[name].default_destination()}
                continue
            config = self.provider_config(name)
            ready = bool(config.get("webhooks")) if name == "teams" else bool(config.get("token")) and (
                name != "whatsapp" or bool(config.get("phone_number_id")))
            if not ready and not any(v for k, v in config.items() if k != "api_version"):
                continue
            out[name] = {"configured": ready, "can_read": name in {"telegram", "slack"},
                         "default": (sorted(config["webhooks"]) if name == "teams" else config.get("default")) or None}
        return out

    def provider(self, name: str) -> Provider:
        with self.lock:
            if name not in self._providers:
                config = self.provider_config(name)
                cls = {"telegram": TelegramProvider, "slack": SlackProvider, "teams": TeamsProvider,
                       "whatsapp": WhatsAppProvider}[name]
                self._providers[name] = cls(config, self.settings.timeout_seconds, state_dir=self.state_dir)
            return self._providers[name]

    def parse(self, target: str) -> tuple[Provider, str]:
        target = (target or "").strip()
        name, _, dest = target.partition(":")
        name = name.strip().lower()
        if name not in PROVIDERS:
            raise MessagingError("VALIDATION", f"Destino no válido '{target}': empieza por {', '.join(PROVIDERS)} "
                                 "(p. ej. 'telegram' o 'slack:#avisos').")
        provider = self.provider(name)
        dest = dest.strip() or provider.default_destination()
        if not dest:
            raise MessagingError("NOT_CONFIGURED", f"{name} no tiene destino por defecto: indica 'proveedor:destino'.",
                                 next="Pide al usuario el destino o que configure el destino por defecto en la web.")
        return provider, dest

    # -- tareas y efectos ---------------------------------------------------------
    def begin_task(self, task_text: str = "", inputs: Any = None) -> None:
        with self.lock:
            self._effects = []
            self._task_text = (task_text or "") + "\n" + (_encode(inputs) if inputs not in (None, {}, []) else "")

    def delivered_effects(self) -> list[dict]:
        with self.lock:
            return list(self._effects)

    def _effect(self, tool: str, summary: dict) -> None:
        with self.lock:
            self._effects.append({"tool": tool, **summary})

    def close(self) -> None:
        with self.lock:
            self._closed = True
            for provider in self._providers.values():
                provider.close()

    def _allowed(self, provider: Provider, dest: str) -> bool:
        if self.settings.destination_policy == "any" or provider.name == "teams":
            return True  # los webhooks de Teams los configuró el usuario: todos son suyos
        if dest == provider.default_destination():
            return True
        allowed = {_norm(item) for item in self.settings.allowed_destinations}
        if _norm(f"{provider.name}:{dest}") in allowed:
            return True
        text = _norm(self._task_text)
        candidates = {dest, dest.lstrip("#+"), dest.replace(" ", "")}
        return any(len(c) >= 3 and _norm(c) in text for c in candidates)

    # -- diario de envíos -------------------------------------------------------------
    def _journal_path(self) -> Path:
        return self.state_dir / "sent.json"

    def _journal(self) -> dict:
        try:
            data = json.loads(self._journal_path().read_text("utf-8"))
        except (OSError, ValueError):
            data = {}
        return data if isinstance(data, dict) else {}

    def _record(self, key: str, entry: dict) -> None:
        with self.lock:
            data = self._journal()
            data[key] = entry
            cutoff = time.time() - 60 * 24 * 3600
            data = {k: v for k, v in data.items() if v.get("ts", 0) >= cutoff}
            path = self._journal_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
            os.replace(tmp, path)

    def _retry(self, fn: Callable[[], Any]) -> Any:
        for attempt in range(self.settings.max_retries + 1):
            try:
                return fn()
            except MessagingError as exc:
                if not exc.retryable or attempt >= self.settings.max_retries:
                    raise
                wait = exc.details.get("retry_after") if exc.details else None
                self.sleep(min(60.0, float(wait or 2.0 * (2 ** attempt))))

    # -- herramientas -------------------------------------------------------------------
    def status(self, provider: str | None = None) -> dict:
        known = self.configured()
        names = [provider.lower()] if provider else list(known)
        rows = []
        for name in names:
            info = known.get(name, {"configured": False})
            row = {"provider": name, **info}
            if info.get("configured"):
                try:
                    row.update(self._retry(lambda n=name: self.provider(n).check()))
                    row["connected"] = True
                except MessagingError as exc:
                    row.update(connected=False, error=exc.to_dict())
            rows.append(row)
        return {"providers": rows, "destination_format": "proveedor o proveedor:destino"}

    def send(self, to: str, text: str = "", attachments: list[str] | None = None, reply_to: str | None = None,
             template: dict | None = None) -> dict:
        provider, dest = self.parse(to)
        if not self._allowed(provider, dest):
            raise MessagingError("POLICY", f"Destino que no aparece en el encargo ni está autorizado: {provider.name}:{dest}.",
                                 next="Solo se escribe al destino por defecto, a los del encargo o a "
                                      "configurable.messaging.allowed_destinations. No lo intentes por otra vía.")
        if not (text or "").strip() and not attachments and not template:
            raise MessagingError("VALIDATION", "El mensaje está vacío.")
        files = []
        for item in attachments or []:
            path = Path(item).expanduser()
            path = path if path.is_absolute() else ROOT / path
            if not path.is_file():
                raise MessagingError("VALIDATION", f"El adjunto no existe: {item}")
            if path.stat().st_size > MAX_FILE_BYTES:
                raise MessagingError("VALIDATION", f"El adjunto supera 45 MB: {path.name}",
                                     next="Súbelo con cloud y envía el enlace.")
            files.append(path)
        thread = None
        if reply_to:
            parts = reply_to.split(":")
            if len(parts) < 3 or parts[0] != provider.name:
                raise MessagingError("VALIDATION", f"reply_to debe ser un message_ref de {provider.name}: {reply_to}")
            thread = parts[-1]
        fingerprint = {"to": f"{provider.name}:{dest}", "text": text, "files": [_sha256(p) for p in files],
                       "reply_to": reply_to, "template": template}
        key = hashlib.sha256(_encode(fingerprint).encode()).hexdigest()
        previous = self._journal().get(key)
        if previous and time.time() - previous.get("ts", 0) <= self.settings.dedupe_hours * 3600:
            if previous.get("status") == "sent":
                return {"status": "already_sent", "message_ref": previous.get("message_ref"), "sent_at": previous.get("sent_at"),
                        "note": "Mensaje idéntico ya enviado: no se repite."}
            if previous.get("status") == "uncertain":
                raise MessagingError("DUPLICATE", "Un envío idéntico anterior quedó incierto (no se sabe si llegó): "
                                     "no se repite a ciegas.", delivery="uncertain")
        if self.settings.dry_run:
            return {"status": "dry_run", "to": f"{provider.name}:{dest}", "note": "dry_run=true: no se ha enviado."}
        entry = {"ts": time.time(), "sent_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                 "to": f"{provider.name}:{dest}", "status": "sending"}
        try:
            result = self._retry(lambda: provider.send(dest, text or "", files, thread, template=template))
        except MessagingError as exc:
            if exc.delivery == "uncertain":
                self._record(key, {**entry, "status": "uncertain"})
                self._effect("msg_send", {"to": entry["to"], "delivery": "uncertain"})
            raise
        self._record(key, {**entry, "status": "sent", "message_ref": result.get("message_ref")})
        self._effect("msg_send", {"to": entry["to"], "message_ref": result.get("message_ref")})
        return {"status": "sent", "to": entry["to"], "sent_at": entry["sent_at"], **result,
                "attachments": [p.name for p in files]}

    def read(self, source: str, limit: int = 20, since: str | None = None, contains: str | None = None,
             replies_to: str | None = None, include_bots: bool = False) -> dict:
        provider, dest = self.parse(source)
        thread = replies_to.split(":")[-1] if replies_to else None
        messages = self._retry(lambda: provider.read(dest, limit=200 if (since or contains) else limit, thread=thread))
        if since:
            try:
                limit_dt = datetime.fromisoformat(since.strip()) if "T" in since or " " in since.strip() else \
                    datetime.combine(date.fromisoformat(since.strip()[:10]), datetime.min.time())
            except ValueError as exc:
                raise MessagingError("VALIDATION", f"Fecha no válida '{since}'.") from exc
            limit_ts = limit_dt.timestamp() if limit_dt.tzinfo is None else limit_dt.timestamp()
            messages = [m for m in messages if datetime.fromisoformat(m.date).timestamp() >= limit_ts]
        if contains:
            messages = [m for m in messages if _norm(contains) in _norm(m.text)]
        if not include_bots:
            messages = [m for m in messages if not m.is_bot]
        messages = messages[-limit:]
        return {"source": f"{provider.name}:{dest}", "matched": len(messages),
                "messages": [m.public() for m in messages]}

    # -- validación humana (lo usa orchestration/executor/human.py) -----------------------
    def replies(self, message_ref: str, token: str, sent_at: float) -> list[Message]:
        """Respuestas de personas a un mensaje: en su hilo, citándolo o con el token; en un chat privado
        de Telegram vale también un mensaje suelto posterior."""
        name, dest, ident = message_ref.split(":", 2)
        provider = self.provider(name)
        if not provider.can_read:
            raise MessagingError("UNSUPPORTED", f"{name} no permite leer respuestas.")
        out = []
        if name == "slack":
            out = [m for m in self._retry(lambda: provider.read(dest, limit=50, thread=ident)) if not m.is_bot]
        else:
            for message in self._retry(lambda: provider.read(dest, limit=200)):
                if message.is_bot or datetime.fromisoformat(message.date).timestamp() < sent_at - 1:
                    continue
                if message.reply_to == message_ref or token.lower() in message.text.lower() or not dest.startswith("-"):
                    out.append(message)
        return out

    # -- registro LangChain -------------------------------------------------------------
    def _build_tools(self) -> list[StructuredTool]:
        specs: list[tuple[str, str, type[BaseModel], Callable, Effect]] = [
            ("msg_status", "Lista los proveedores de mensajería configurados (telegram, slack, teams, whatsapp), su "
             "destino por defecto y si permiten leer, y comprueba la cuenta sin enviar nada.", StatusArgs,
             self.status, "observe"),
            ("msg_send", "Envía un mensaje (texto y archivos adjuntos) a un chat, canal o número: 'telegram', "
             "'slack:#canal', 'teams', 'whatsapp:+34...'. Solo al destino por defecto o a los del encargo. Un "
             "mensaje idéntico reciente no se repite (already_sent).", SendArgs, self.send, "effect"),
            ("msg_read", "Lee los mensajes recientes de un chat o canal de Telegram o Slack (o las respuestas a un "
             "mensaje con replies_to), filtrando por fecha y texto. No marca nada.", ReadArgs, self.read, "observe"),
        ]
        self.effects = {name: effect for name, _d, _a, _f, effect in specs}
        return [self._tool(name, description, args, function) for name, description, args, function, _e in specs]

    def _tool(self, name: str, description: str, args: type[BaseModel], function: Callable) -> StructuredTool:
        def run(**values):
            try:
                data = function(**values)
            except MessagingError as exc:
                return secret_refs.redact_env(_encode({"ok": False, "error": exc.to_dict()}), self.environ)
            except OSError as exc:
                return secret_refs.redact_env(_encode({"ok": False, "error": {"code": "FILESYSTEM",
                                                                               "message": str(exc)[:300]}}), self.environ)
            except Exception as exc:  # un fallo inesperado nunca tumba al agente
                return secret_refs.redact_env(_encode({"ok": False, "error": {
                    "code": "INTERNAL", "message": f"{type(exc).__name__}: {str(exc)[:300]}"}}), self.environ)
            return secret_refs.redact_env(_encode({"ok": True, "data": data}), self.environ)
        return StructuredTool.from_function(func=run, name=name, description=description, args_schema=args)

    def invoke(self, name: str, values: dict | None = None) -> dict:
        tool = next(tool for tool in self.tools if tool.name == name)
        return json.loads(tool.invoke(values or {}))
