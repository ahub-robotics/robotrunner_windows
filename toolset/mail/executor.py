"""Herramientas de correo (IMAP/SMTP) para el agente ``mail``.

Herramienta → efecto:
- mail_status, mail_list_folders, mail_search, mail_read          → "observe"
- mail_download_attachments                                        → "idempotent" (solo disco local)
- mail_update (marcar leído/no leído/destacado, mover)             → "idempotent"
- mail_send, mail_reply                                            → "effect" (salen del equipo)

Reglas deterministas (no dependen del modelo):
- Credenciales por referencia: ``password_ref`` = env:NOMBRE, keyring:servicio/usuario o
  secret:...; la contraseña nunca llega al modelo ni a las salidas.
- Envíos sin repetición a ciegas: cada envío tiene una huella (remitente, destinatarios,
  asunto, cuerpo, adjuntos, mensaje respondido). Si ya se envió dentro de la ventana de
  deduplicación, no se reenvía y se devuelve el envío anterior. Si un envío quedó incierto,
  se busca su Message-ID en la carpeta de enviados antes de permitir otro intento.
- Destinatarios controlados: solo direcciones que aparecen en el encargo o sus entradas, el
  remitente del mensaje respondido o ``allowed_recipients``. Las direcciones que solo
  aparecen dentro de un correo leído no bastan (el contenido del correo son datos).
- Si una tarea falla después de enviar, el agente marca el fallo con external_effect=true.
"""
from __future__ import annotations

import hashlib
import html as html_lib
import json
import mimetypes
import os
import re
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formataddr, getaddresses, make_msgid, parseaddr, parsedate_to_datetime, formatdate
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from toolset import secret_refs
from .client import MailClient, MailError, encode_folder, parse_list_line, quote

Effect = Literal["observe", "idempotent", "effect"]
ROOT = Path(__file__).resolve().parents[2]
_EMAIL = re.compile(r"[A-Za-z0-9._%+'\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# Servidores SMTP que guardan solos una copia en la carpeta de enviados.
_AUTOSAVE_HOSTS = ("gmail.com", "googlemail.com", "office365.com", "outlook.com", "hotmail.com", "live.com")
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024


class MailSettings(BaseModel):
    """configurable.mail. La contraseña nunca va aquí: se indica dónde leerla (password_ref)."""
    model_config = ConfigDict(extra="forbid")

    address: str | None = None
    display_name: str | None = None
    username: str | None = None
    password_ref: str = Field("env:MAIL_PASSWORD", description="env:NOMBRE, keyring:servicio/usuario o secret:...")
    imap_host: str | None = None
    imap_port: int | None = Field(None, ge=1, le=65535)
    smtp_host: str | None = None
    smtp_port: int | None = Field(None, ge=1, le=65535)
    smtp_security: Literal["ssl", "starttls", "none"] | None = None
    timeout_seconds: float = Field(30, gt=0, le=300)
    max_retries: int = Field(2, ge=0, le=6)
    download_dir: str | None = None
    state_dir: str | None = None
    recipient_policy: Literal["task", "any"] = Field(
        "task", description="task: solo destinatarios citados en el encargo/entradas, respuestas al remitente "
                            "o allowed_recipients; any: cualquiera.")
    allowed_recipients: list[str] = Field(default_factory=list, description="Direcciones o @dominios permitidos.")
    dedupe_hours: float = Field(24, ge=0, le=24 * 30, description="Ventana en la que un envío idéntico no se repite.")
    dry_run: bool = Field(False, description="Construye y valida los envíos sin mandarlos.")
    save_sent_copy: Literal["auto", "always", "never"] = Field(
        "auto", description="Guardar copia del envío en la carpeta de enviados por IMAP. auto: salvo en "
                            "servidores que ya la guardan solos (Gmail, Microsoft 365/Outlook).")


def _encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _header(value: Any) -> str:
    if value is None:
        return ""
    try:
        return str(make_header(decode_header(str(value)))).strip()
    except Exception:
        return str(value).strip()


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", text).casefold().strip()


def _addresses(value: Any) -> list[str]:
    return [addr.lower() for _name, addr in getaddresses([str(value or "")]) if "@" in addr]


def _imap_date(value: str) -> str:
    try:
        day = date.fromisoformat(value.strip()[:10])
    except ValueError as exc:
        raise MailError("VALIDATION", f"Fecha no válida '{value}': usa AAAA-MM-DD.") from exc
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self._skip += 1
        elif tag in {"br", "p", "div", "tr", "li", "h1", "h2", "h3", "table"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"} and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(markup)
    except Exception:
        return re.sub(r"<[^>]+>", " ", markup)
    text = html_lib.unescape("".join(parser.parts))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t\r\f\v]+", " ", text)).strip()


def safe_filename(name: str, fallback: str = "adjunto") -> str:
    name = Path(str(name or "").replace("\\", "/")).name
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', "_", name).strip(" .")
    return (name or fallback)[:180]


# ---------------------------------------------------------------------------
# Parseo de respuestas FETCH
# ---------------------------------------------------------------------------
def _fetch_records(data: list) -> list[tuple[bytes, bytes | None]]:
    """[(metadatos, literal)] a partir de la respuesta cruda de imaplib."""
    records: list[list] = []
    for part in data or []:
        if isinstance(part, tuple):
            records.append([part[0] or b"", part[1]])
        elif isinstance(part, bytes) and part.strip() not in (b"", b")"):
            if records and part.startswith(b" "):
                records[-1][0] += part
            else:
                records.append([part, None])
        elif isinstance(part, bytes) and records:
            records[-1][0] += part
    return [(meta, literal) for meta, literal in records]


def _meta_value(meta: bytes, key: bytes) -> bytes | None:
    match = re.search(rb"\b" + key + rb"\s+(\d+)", meta, re.I)
    return match.group(1) if match else None


def _flags(meta: bytes) -> list[str]:
    match = re.search(rb"FLAGS\s+\(([^)]*)\)", meta, re.I)
    return [flag.decode() for flag in match.group(1).split()] if match else []


def _structure_attachments(meta: bytes) -> tuple[bool, list[str]]:
    names = [_header(raw.decode("utf-8", "replace"))
             for raw in re.findall(rb'"(?:FILENAME|NAME)\*?"\s+"((?:[^"\\]|\\.)*)"', meta, re.I)]
    has = bool(re.search(rb'"ATTACHMENT"', meta, re.I)) or bool(names)
    return has, list(dict.fromkeys(name for name in names if name))


# ---------------------------------------------------------------------------
# Esquemas de argumentos
# ---------------------------------------------------------------------------
class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoArgs(_Args):
    pass


class SearchArgs(_Args):
    folder: str = Field("INBOX", description="Carpeta (INBOX por defecto). Usa mail_list_folders para ver otras.")
    from_contains: str | None = Field(None, description="Texto del remitente (dirección o nombre).")
    to_contains: str | None = Field(None, description="Texto del destinatario.")
    subject_contains: str | None = None
    text_contains: str | None = Field(None, description="Texto en cualquier parte del mensaje.")
    since: str | None = Field(None, description="Desde esta fecha incluida (AAAA-MM-DD).")
    before: str | None = Field(None, description="Antes de esta fecha, excluida (AAAA-MM-DD).")
    unread_only: bool = False
    has_attachments: bool | None = Field(None, description="true: solo con adjuntos; false: solo sin adjuntos.")
    attachment_extension: str | None = Field(None, description="Solo mensajes con adjuntos de esta extensión (pdf, xlsx...).")
    limit: int = Field(20, ge=1, le=200)
    newest_first: bool = True
    wait_seconds: int = Field(0, ge=0, le=300, description="Si no hay coincidencias, volver a buscar hasta este "
                              "tiempo (p. ej. esperar a que llegue un correo recién enviado).")


class ReadArgs(_Args):
    uid: str = Field(min_length=1, description="uid devuelto por mail_search.")
    folder: str = "INBOX"
    max_chars: int = Field(8000, ge=200, le=100000, description="Máximo de caracteres del cuerpo.")
    mark_seen: bool = Field(False, description="Marcar como leído al leerlo.")


class DownloadArgs(_Args):
    uid: str = Field(min_length=1)
    folder: str = "INBOX"
    dest_dir: str | None = Field(None, description="Carpeta destino; por defecto la de descargas del agente.")
    name_contains: str | None = Field(None, description="Solo adjuntos cuyo nombre contenga este texto.")
    extensions: list[str] = Field(default_factory=list, description="Solo estas extensiones (pdf, xlsx...).")
    include_inline: bool = Field(False, description="Incluir imágenes incrustadas (logos, firmas).")


class UpdateArgs(_Args):
    uids: list[str] = Field(min_length=1, max_length=500)
    folder: str = "INBOX"
    action: Literal["mark_read", "mark_unread", "flag", "unflag", "move"]
    target_folder: str | None = Field(None, description="Destino para move (se crea si no existe).")


class SendArgs(_Args):
    to: list[str] = Field(min_length=1, max_length=100)
    cc: list[str] = Field(default_factory=list, max_length=100)
    bcc: list[str] = Field(default_factory=list, max_length=100)
    subject: str = Field(min_length=1, max_length=998)
    body: str = Field(description="Texto del mensaje. Para datos largos usa {\"$input\": nombre}.")
    html_body: str | None = Field(None, description="Versión HTML opcional (el texto se envía también).")
    attachments: list[str] = Field(default_factory=list, max_length=50, description="Rutas locales de archivos.")


class ReplyArgs(_Args):
    uid: str = Field(min_length=1, description="uid del mensaje al que se responde.")
    folder: str = "INBOX"
    body: str
    reply_all: bool = False
    cc: list[str] = Field(default_factory=list, max_length=100)
    attachments: list[str] = Field(default_factory=list, max_length=50)
    quote_original: bool = Field(True, description="Citar el mensaje original bajo la respuesta.")


# ---------------------------------------------------------------------------
class MailExecutor:
    """Estado por proceso: conexión, diario de envíos y acciones con efecto entregadas."""

    def __init__(self, *, settings: dict | MailSettings | None = None, client: MailClient | None = None,
                 environ: dict | None = None):
        self.settings = settings if isinstance(settings, MailSettings) else MailSettings(**(settings or {}))
        self.environ = os.environ if environ is None else environ
        self._client = client
        self.lock = threading.RLock()
        self._closed = False
        self._effects: list[dict] = []
        self._task_addresses: set[str] = set()
        self.state_dir = Path(self.settings.state_dir or ROOT / ".rpa" / "mail").expanduser()
        self.tools = self._build_tools()

    # -- configuración ------------------------------------------------------
    def _env(self, *names: str) -> str | None:
        for name in names:
            value = self.environ.get(name)
            if value:
                return value.strip()
        return None

    @property
    def address(self) -> str | None:
        return self.settings.address or self._env("MAIL_ADDRESS")

    @property
    def mailbox_address(self) -> str | None:
        """Dirección del buzón que se lee por IMAP (el usuario de acceso, si es una dirección de correo)."""
        username = self.settings.username or self._env("MAIL_USERNAME") or self.address
        return username if username and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", username) else None

    def _password(self) -> str | None:
        reference = self.settings.password_ref
        if reference.startswith("env:"):
            return self._env(reference[4:])
        if reference.startswith("secret:"):
            return secret_refs.resolve(reference)
        if reference.startswith("keyring:"):
            try:
                import keyring
            except ImportError as exc:
                raise MailError("NOT_CONFIGURED", "password_ref keyring: requiere el paquete keyring") from exc
            service, _, user = reference[8:].partition("/")
            return keyring.get_password(service, user)
        raise MailError("NOT_CONFIGURED", "password_ref debe empezar por env:, keyring: o secret:")

    def _port(self, setting: int | None, env: str, default: int) -> int:
        if setting:
            return setting
        raw = self._env(env)
        try:
            return int(raw) if raw else default
        except ValueError as exc:
            raise MailError("NOT_CONFIGURED", f"{env} debe ser un número de puerto") from exc

    def client(self) -> MailClient:
        with self.lock:
            if self._client is None:
                imap_host = self.settings.imap_host or self._env("MAIL_IMAP_HOST")
                smtp_host = self.settings.smtp_host or self._env("MAIL_SMTP_HOST")
                username = self.settings.username or self._env("MAIL_USERNAME") or self.address
                password = self._password()
                missing = [name for name, value in (("MAIL_IMAP_HOST", imap_host), ("MAIL_ADDRESS/MAIL_USERNAME",
                           username), ("contraseña (password_ref)", password)) if not value]
                if missing:
                    raise MailError("NOT_CONFIGURED", "Falta " + ", ".join(missing)
                                    + " (variables MAIL_* en .env o configurable.mail)")
                smtp_port = self._port(self.settings.smtp_port, "MAIL_SMTP_PORT", 465)
                security = self.settings.smtp_security or self._env("MAIL_SMTP_SECURITY") or (
                    "ssl" if smtp_port == 465 else "starttls")
                if security not in {"ssl", "starttls", "none"}:
                    raise MailError("NOT_CONFIGURED", "MAIL_SMTP_SECURITY debe ser ssl, starttls o none")
                self._client = MailClient(imap_host=imap_host, smtp_host=smtp_host, username=username,
                                          password=password,
                                          imap_port=self._port(self.settings.imap_port, "MAIL_IMAP_PORT", 993),
                                          smtp_port=smtp_port, smtp_security=security,
                                          timeout=self.settings.timeout_seconds,
                                          max_retries=self.settings.max_retries)
            return self._client

    def download_dir(self) -> Path:
        configured = self.settings.download_dir or self._env("MAIL_DOWNLOAD_DIR")
        return Path(configured).expanduser() if configured else ROOT / "outputs" / "mail"

    # -- seguimiento de efectos y destinatarios ---------------------------------
    def begin_task(self, task_text: str = "", inputs: Any = None) -> None:
        """Nueva tarea: reinicia efectos y fija las direcciones que el encargo autoriza."""
        source = (task_text or "") + "\n" + (_encode(inputs) if inputs not in (None, {}, []) else "")
        with self.lock:
            self._effects = []
            self._task_addresses = {address.lower() for address in _EMAIL.findall(source)}

    def delivered_effects(self) -> list[dict]:
        with self.lock:
            return list(self._effects)

    def _effect(self, tool: str, summary: dict) -> None:
        with self.lock:
            self._effects.append({"tool": tool, **summary})

    def close(self) -> None:
        with self.lock:
            self._closed = True
            if self._client is not None:
                self._client.close()

    # -- diario de envíos -------------------------------------------------------
    def _journal_path(self) -> Path:
        return self.state_dir / "sent.json"

    def _journal(self) -> dict:
        path = self._journal_path()
        try:
            data = json.loads(path.read_text("utf-8")) if path.exists() else {}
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

    # -- IMAP: carpetas -------------------------------------------------------------
    def _folders(self, imap) -> list[dict]:
        status, data = imap.list()
        if status != "OK":
            raise MailError("SERVER", "No se pudo listar las carpetas.")
        return [entry for entry in (parse_list_line(line) for line in data or [] if isinstance(line, bytes)) if entry]

    def _special_folder(self, imap, flag: str, names: tuple[str, ...]) -> str | None:
        folders = self._folders(imap)
        for entry in folders:
            if flag.lower() in (item.lower() for item in entry["flags"]):
                return entry["name"]
        wanted = {_norm(name) for name in names}
        for entry in folders:
            if _norm(entry["name"].split("/")[-1]) in wanted or _norm(entry["name"]) in wanted:
                return entry["name"]
        return None

    # -- herramientas -------------------------------------------------------------
    def status(self) -> dict:
        client = self.client()

        def run(imap):
            count = client.select(imap, "INBOX")
            return {"inbox_messages": count, "folders": len(self._folders(imap))}

        info = client.with_imap(run)
        return {"address": self.address, "imap": f"{client.imap_host}:{client.imap_port}",
                "smtp": f"{client.smtp_host}:{client.smtp_port} ({client.smtp_security})" if client.smtp_host else None,
                "download_dir": str(self.download_dir()), "recipient_policy": self.settings.recipient_policy,
                "dry_run": self.settings.dry_run, **info}

    def list_folders(self) -> dict:
        return {"folders": self.client().with_imap(self._folders)}

    def search(self, folder: str = "INBOX", from_contains: str | None = None, to_contains: str | None = None,
               subject_contains: str | None = None, text_contains: str | None = None, since: str | None = None,
               before: str | None = None, unread_only: bool = False, has_attachments: bool | None = None,
               attachment_extension: str | None = None, limit: int = 20, newest_first: bool = True,
               wait_seconds: int = 0) -> dict:
        deadline = time.monotonic() + wait_seconds
        while True:
            result = self._search_once(folder, from_contains, to_contains, subject_contains, text_contains, since,
                                       before, unread_only, has_attachments, attachment_extension, limit,
                                       newest_first)
            if result["messages"] or time.monotonic() >= deadline:
                if wait_seconds and not result["messages"]:
                    result["waited_seconds"] = wait_seconds
                return result
            time.sleep(min(10.0, max(0.5, deadline - time.monotonic())))

    def _search_once(self, folder, from_contains, to_contains, subject_contains, text_contains, since, before,
                     unread_only, has_attachments, attachment_extension, limit, newest_first) -> dict:
        client = self.client()
        criteria: list[str] = []
        literal: bytes | None = None
        local: list[tuple[str, str]] = []  # filtros no ASCII aplicados sobre las cabeceras
        for key, value in (("FROM", from_contains), ("TO", to_contains), ("SUBJECT", subject_contains),
                           ("TEXT", text_contains)):
            if not value or not value.strip():
                continue
            value = value.strip()
            if value.isascii():
                criteria += [key, quote(value)]
            elif key == "TEXT":
                literal = value.encode("utf-8")  # imaplib envía el literal al final del comando
            else:
                local.append((key, value))
        if since:
            criteria += ["SINCE", _imap_date(since)]
        if before:
            criteria += ["BEFORE", _imap_date(before)]
        if unread_only:
            criteria.append("UNSEEN")
        if literal is not None:
            criteria.append("TEXT")
        extension = (attachment_extension or "").lower().lstrip(".") or None
        if extension:
            has_attachments = True

        def run(imap):
            client.select(imap, folder)
            if literal is not None:
                imap.literal = literal
                status, data = imap.uid("SEARCH", "CHARSET", "UTF-8", *(criteria or ["ALL"]))
            else:
                status, data = imap.uid("SEARCH", *(criteria or ["ALL"]))
            if status != "OK":
                raise MailError("SERVER", "La búsqueda IMAP falló.", details=str(data)[:200])
            uids = [uid.decode() for uid in (data[0] or b"").split()] if data else []
            uids.sort(key=int, reverse=newest_first)
            total = len(uids)
            results: list[dict] = []
            # Se piden lotes hasta llenar el límite tras los filtros locales.
            for start in range(0, len(uids), 50):
                if len(results) >= limit:
                    break
                batch = uids[start:start + 50]
                status, fetched = imap.uid("FETCH", ",".join(batch),
                                           "(UID FLAGS RFC822.SIZE BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS "
                                           "(FROM TO CC SUBJECT DATE MESSAGE-ID)])")
                if status != "OK":
                    raise MailError("SERVER", "No se pudieron leer las cabeceras.")
                by_uid = {}
                for meta, literal_bytes in _fetch_records(fetched):
                    uid = _meta_value(meta, b"UID")
                    if uid is None:
                        continue
                    by_uid[uid.decode()] = (meta, literal_bytes or b"")
                for uid in batch:
                    if uid not in by_uid:
                        continue
                    meta, raw = by_uid[uid]
                    headers = BytesParser(policy=policy.compat32).parsebytes(raw, headersonly=True)
                    attached, names = _structure_attachments(meta)
                    entry = {"uid": uid, "folder": folder, "date": _header(headers.get("Date")),
                             "from": _header(headers.get("From")), "to": _header(headers.get("To")),
                             "cc": _header(headers.get("Cc")) or None,
                             "subject": _header(headers.get("Subject")),
                             "message_id": (headers.get("Message-ID") or "").strip() or None,
                             "seen": "\\Seen" in _flags(meta), "has_attachments": attached,
                             "attachment_names": names, "size": int(_meta_value(meta, b"RFC822.SIZE") or 0)}
                    if any(_norm(value) not in _norm(entry[{"FROM": "from", "TO": "to", "SUBJECT": "subject"}[key]])
                           for key, value in local):
                        continue
                    if has_attachments is not None and attached != has_attachments:
                        continue
                    if extension and not any(name.lower().endswith("." + extension) for name in names):
                        continue
                    results.append({key: value for key, value in entry.items() if value is not None})
                    if len(results) >= limit:
                        break
            return {"folder": folder, "matched": total, "returned": len(results),
                    "truncated": len(results) >= limit and total > len(results), "messages": results}

        return client.with_imap(run)

    def _fetch_message(self, uid: str, folder: str, *, mark_seen: bool = False) -> EmailMessage:
        client = self.client()
        if not uid.isdigit():
            raise MailError("VALIDATION", "uid debe ser el número devuelto por mail_search.")

        def run(imap):
            client.select(imap, folder, readonly=not mark_seen)
            status, data = imap.uid("FETCH", uid, "(BODY[])" if mark_seen else "(BODY.PEEK[])")
            records = [literal for _meta, literal in _fetch_records(data) if literal] if status == "OK" else []
            if not records:
                raise MailError("NOT_FOUND", f"No existe el mensaje uid={uid} en '{folder}'.")
            return records[0]

        raw = client.with_imap(run)
        return BytesParser(policy=policy.default).parsebytes(raw)

    @staticmethod
    def _attachments(message: EmailMessage, include_inline: bool = True) -> list:
        parts = []
        for part in message.walk():
            if part.is_multipart():
                continue
            disposition = (part.get_content_disposition() or "").lower()
            filename = part.get_filename()
            if disposition == "attachment" or (filename and disposition != "inline"):
                parts.append(part)
            elif include_inline and disposition == "inline" and filename:
                parts.append(part)
        return parts

    @staticmethod
    def _body_text(message: EmailMessage) -> str:
        body = message.get_body(preferencelist=("plain", "html"))
        if body is None:
            return ""
        try:
            content = body.get_content()
        except Exception:
            payload = body.get_payload(decode=True) or b""
            content = payload.decode(body.get_content_charset() or "utf-8", "replace")
        return html_to_text(content) if body.get_content_type() == "text/html" else content.strip()

    def read(self, uid: str, folder: str = "INBOX", max_chars: int = 8000, mark_seen: bool = False) -> dict:
        message = self._fetch_message(uid, folder, mark_seen=mark_seen)
        text = self._body_text(message)
        attachments = []
        for index, part in enumerate(self._attachments(message)):
            payload = part.get_payload(decode=True) or b""
            attachments.append({"index": index, "filename": _header(part.get_filename()) or f"adjunto_{index}",
                                "content_type": part.get_content_type(), "size": len(payload),
                                "inline": (part.get_content_disposition() or "") == "inline"})
        return {"uid": uid, "folder": folder, "message_id": message.get("Message-ID"),
                "date": _header(message.get("Date")), "from": _header(message.get("From")),
                "reply_to": _header(message.get("Reply-To")) or None, "to": _header(message.get("To")),
                "cc": _header(message.get("Cc")) or None, "subject": _header(message.get("Subject")),
                "body": text[:max_chars], "body_truncated": len(text) > max_chars, "body_chars": len(text),
                "attachments": attachments}

    def download_attachments(self, uid: str, folder: str = "INBOX", dest_dir: str | None = None,
                             name_contains: str | None = None, extensions: list[str] | None = None,
                             include_inline: bool = False) -> dict:
        message = self._fetch_message(uid, folder)
        target = Path(dest_dir).expanduser() if dest_dir else self.download_dir()
        if not target.is_absolute():
            target = ROOT / target
        wanted = {item.lower().lstrip(".") for item in (extensions or []) if item.strip()}
        saved, skipped = [], []
        for index, part in enumerate(self._attachments(message, include_inline=include_inline)):
            name = safe_filename(_header(part.get_filename()), f"adjunto_{uid}_{index}")
            if name_contains and _norm(name_contains) not in _norm(name):
                skipped.append(name)
                continue
            if wanted and Path(name).suffix.lower().lstrip(".") not in wanted:
                skipped.append(name)
                continue
            payload = part.get_payload(decode=True) or b""
            digest = hashlib.sha256(payload).hexdigest()
            target.mkdir(parents=True, exist_ok=True)
            path, counter = target / name, 1
            reused = False
            # Reejecutar la descarga no duplica: mismo nombre y mismo contenido se reutiliza.
            while path.exists():
                if hashlib.sha256(path.read_bytes()).hexdigest() == digest:
                    reused = True
                    break
                path = target / f"{Path(name).stem} ({counter}){Path(name).suffix}"
                counter += 1
            if not reused:
                tmp = path.with_name(path.name + f".{os.getpid()}.part")
                tmp.write_bytes(payload)
                os.replace(tmp, path)
            saved.append({"filename": name, "path": str(path.resolve()), "size": len(payload), "sha256": digest,
                          "content_type": part.get_content_type(), "reused_existing": reused})
        result = {"uid": uid, "folder": folder, "saved": saved, "count": len(saved)}
        if skipped:
            result["skipped"] = skipped
        if not saved:
            result["note"] = "El mensaje no tiene adjuntos que cumplan el filtro."
        return result

    def update(self, uids: list[str], action: str, folder: str = "INBOX", target_folder: str | None = None) -> dict:
        client = self.client()
        if not all(uid.isdigit() for uid in uids):
            raise MailError("VALIDATION", "Los uids deben ser los números devueltos por mail_search.")
        if action == "move" and not (target_folder or "").strip():
            raise MailError("VALIDATION", "move necesita target_folder.")
        sequence = ",".join(uids)

        def run(imap):
            client.select(imap, folder, readonly=False)
            flags = {"mark_read": ("+FLAGS", "(\\Seen)"), "mark_unread": ("-FLAGS", "(\\Seen)"),
                     "flag": ("+FLAGS", "(\\Flagged)"), "unflag": ("-FLAGS", "(\\Flagged)")}
            if action in flags:
                status, _ = imap.uid("STORE", sequence, *flags[action])
                if status != "OK":
                    raise MailError("SERVER", f"No se pudo aplicar {action}.")
                return {"action": action, "uids": uids, "folder": folder}
            target = quote(encode_folder(target_folder))
            if target_folder not in {entry["name"] for entry in self._folders(imap)}:
                imap.create(target)
            caps = client.capabilities(imap)
            if "MOVE" in caps:
                status, data = imap.uid("MOVE", sequence, target)
                if status != "OK":
                    raise MailError("SERVER", "No se pudo mover.", details=str(data)[:200])
                return {"action": "move", "uids": uids, "from": folder, "to": target_folder}
            status, _ = imap.uid("COPY", sequence, target)
            if status != "OK":
                raise MailError("SERVER", "No se pudo copiar a la carpeta destino.")
            imap.uid("STORE", sequence, "+FLAGS", "(\\Deleted)")
            if "UIDPLUS" in caps:
                imap.uid("EXPUNGE", sequence)
                return {"action": "move", "uids": uids, "from": folder, "to": target_folder}
            return {"action": "move", "uids": uids, "from": folder, "to": target_folder,
                    "warning": "El servidor no admite MOVE ni UIDPLUS: los originales quedan marcados como "
                               "borrados en la carpeta origen hasta que el cliente de correo los purgue."}

        return client.with_imap(run)

    # -- envío ----------------------------------------------------------------------
    def _check_recipients(self, recipients: list[str], extra_allowed: set[str] = frozenset()) -> None:
        bad = [item for item in recipients if not _EMAIL.fullmatch(item)]
        if bad:
            raise MailError("VALIDATION", "Direcciones no válidas: " + ", ".join(bad[:10]))
        if self.settings.recipient_policy == "any":
            return
        allowed = {item.lower() for item in self.settings.allowed_recipients}
        with self.lock:
            from_task = set(self._task_addresses)
        denied = [address for address in recipients
                  if address.lower() not in from_task | extra_allowed | allowed
                  and "@" + address.lower().split("@", 1)[1] not in allowed]
        if denied:
            raise MailError("POLICY", "Destinatarios que no aparecen en el encargo ni en sus entradas: "
                            + ", ".join(denied[:10]) + ". El agente solo envía a direcciones que el encargo "
                            "indica, al remitente del correo respondido o a configurable.mail.allowed_recipients.")

    def _attach(self, message: EmailMessage, paths: list[str]) -> list[dict]:
        total, listed = 0, []
        for item in paths:
            path = Path(item).expanduser()
            path = path if path.is_absolute() else ROOT / path
            if not path.is_file():
                raise MailError("VALIDATION", f"El adjunto no existe: {item}")
            data = path.read_bytes()
            total += len(data)
            if total > MAX_ATTACHMENT_BYTES:
                raise MailError("VALIDATION", "Los adjuntos superan 25 MB.")
            ctype, _ = mimetypes.guess_type(path.name)
            maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
            message.add_attachment(data, maintype=maintype, subtype=subtype, filename=path.name)
            listed.append({"path": str(path.resolve()), "sha256": hashlib.sha256(data).hexdigest()})
        return listed

    def _server_autosaves(self) -> bool:
        host = (self.client().smtp_host or "").lower()
        return any(host == item or host.endswith("." + item) for item in _AUTOSAVE_HOSTS)

    def _save_sent_copy(self, message: EmailMessage) -> str | None:
        """Copia en enviados por IMAP APPEND; devuelve un aviso si no se pudo (el envío ya salió)."""
        mode = self.settings.save_sent_copy
        if mode == "never" or (mode == "auto" and self._server_autosaves()):
            return None
        client = self.client()

        def run(imap):
            sent = self._special_folder(imap, "\\Sent", ("Sent", "Sent Mail", "Sent Items", "Enviados",
                                                         "Elementos enviados", "Correo enviado"))
            if not sent:
                return "No hay carpeta de enviados: no se guardó copia."
            status, _ = imap.append(quote(encode_folder(sent)), "(\\Seen)", None, message.as_bytes())
            return None if status == "OK" else "El servidor no aceptó la copia en enviados."

        try:
            return client.with_imap(run)
        except MailError as exc:
            return f"No se guardó copia en enviados: {exc.message}"

    def _find_sent(self, message_id: str) -> bool | None:
        """True/False si se pudo comprobar en enviados; None si no es comprobable.

        Solo es comprobable en servidores que guardan la copia por sí mismos: si la copia la
        guarda el agente tras el envío, un envío incierto nunca tiene copia y no prueba nada.
        """
        if not self._server_autosaves():
            return None
        client = self.client()

        def run(imap):
            sent = self._special_folder(imap, "\\Sent", ("Sent", "Sent Mail", "Sent Items", "Enviados",
                                                         "Elementos enviados", "Correo enviado"))
            if not sent:
                return None
            client.select(imap, sent)
            status, data = imap.uid("SEARCH", "HEADER", "Message-ID", quote(message_id.strip("<>")))
            return bool(status == "OK" and data and (data[0] or b"").split())

        return client.with_imap(run)

    def _deliver(self, tool: str, message: EmailMessage, recipients: list[str], fingerprint: dict) -> dict:
        key = hashlib.sha256(_encode(fingerprint).encode()).hexdigest()
        previous = self._journal().get(key)
        window = self.settings.dedupe_hours * 3600
        if previous and time.time() - previous.get("ts", 0) <= window:
            if previous.get("status") == "sent":
                return {"status": "already_sent", "message_id": previous["message_id"],
                        "sent_at": previous["sent_at"], "to": previous.get("to"),
                        "note": "Envío idéntico ya realizado: no se repite."}
            if previous.get("status") == "uncertain":
                found = self._find_sent(previous["message_id"])
                if found:
                    previous.update(status="sent", ts=time.time())
                    self._record(key, previous)
                    return {"status": "already_sent", "message_id": previous["message_id"],
                            "sent_at": previous["sent_at"], "note": "El envío incierto anterior sí llegó "
                            "(está en enviados): no se repite."}
                if found is None:
                    raise MailError("DUPLICATE", "Un envío idéntico anterior quedó incierto y el servidor no "
                                    "permite comprobar si salió: no se repite a ciegas.",
                                    delivery="uncertain", details={"message_id": previous["message_id"]})
        if self.settings.dry_run:
            return {"status": "dry_run", "message_id": message["Message-ID"], "to": recipients,
                    "subject": message["Subject"], "note": "dry_run=true: no se ha enviado."}
        entry = {"message_id": message["Message-ID"], "sent_at": _now(), "ts": time.time(), "tool": tool,
                 "to": recipients, "subject": message["Subject"], "status": "sending"}
        try:
            result = self.client().send(message, recipients)
        except MailError as exc:
            if exc.delivery == "uncertain":
                self._record(key, {**entry, "status": "uncertain"})
                self._effect(tool, {"message_id": entry["message_id"], "delivery": "uncertain"})
                exc.details = {"message_id": entry["message_id"]}
            raise
        self._record(key, {**entry, "status": "sent"})
        self._effect(tool, {"message_id": entry["message_id"], "to": recipients, "subject": entry["subject"]})
        output = {"status": "sent", "message_id": entry["message_id"], "sent_at": entry["sent_at"],
                  "to": recipients, "subject": entry["subject"]}
        # Bcc no viaja en la cabecera; la copia de enviados es la misma que recibieron.
        warning = self._save_sent_copy(message)
        if warning:
            output["warning"] = warning
        if result.get("refused"):
            output["refused"] = result["refused"]
        return output

    def _new_message(self, subject: str, body: str, html_body: str | None, to: list[str], cc: list[str]) -> EmailMessage:
        sender = self.address
        if not sender:
            raise MailError("NOT_CONFIGURED", "Falta la dirección del remitente (MAIL_ADDRESS).")
        message = EmailMessage()
        message["From"] = formataddr((self.settings.display_name or "", sender)) if self.settings.display_name else sender
        message["To"] = ", ".join(to)
        if cc:
            message["Cc"] = ", ".join(cc)
        mailbox = self.mailbox_address
        if mailbox and mailbox.lower() != sender.lower():
            # El remitente es un alias distinto del buzón que el robot lee: las respuestas deben volver a ese buzón.
            message["Reply-To"] = mailbox
        message["Subject"] = subject
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid(domain=sender.split("@", 1)[1])
        message.set_content(body or "")
        if html_body:
            message.add_alternative(html_body, subtype="html")
        return message

    def send(self, to: list[str], subject: str, body: str, cc: list[str] | None = None, bcc: list[str] | None = None,
             html_body: str | None = None, attachments: list[str] | None = None) -> dict:
        to, cc, bcc = [a.strip() for a in to], [a.strip() for a in cc or []], [a.strip() for a in bcc or []]
        recipients = list(dict.fromkeys(to + cc + bcc))
        self._check_recipients(recipients)
        message = self._new_message(subject, body, html_body, to, cc)
        files = self._attach(message, attachments or [])
        fingerprint = {"from": self.address, "to": sorted(map(str.lower, to)), "cc": sorted(map(str.lower, cc)),
                       "bcc": sorted(map(str.lower, bcc)), "subject": subject, "body": body, "html": html_body,
                       "files": [item["sha256"] for item in files]}
        return self._deliver("mail_send", message, recipients, fingerprint)

    def reply(self, uid: str, body: str, folder: str = "INBOX", reply_all: bool = False, cc: list[str] | None = None,
              attachments: list[str] | None = None, quote_original: bool = True) -> dict:
        original = self._fetch_message(uid, folder)
        me = (self.address or "").lower()
        reply_to = _addresses(original.get("Reply-To")) or _addresses(original.get("From"))
        to = [address for address in reply_to if address != me] or reply_to
        extra_cc = [a.strip() for a in cc or []]
        if reply_all:
            others = _addresses(original.get("To")) + _addresses(original.get("Cc"))
            extra_cc += [address for address in others if address != me and address not in to]
        extra_cc = list(dict.fromkeys(extra_cc))
        # Responder al remitente (y, con reply_all, a quien ya estaba en la conversación) está autorizado.
        thread = set(reply_to) | (set(_addresses(original.get("To")) + _addresses(original.get("Cc"))) if reply_all else set())
        recipients = list(dict.fromkeys(to + extra_cc))
        if not recipients:
            raise MailError("VALIDATION", "El mensaje original no tiene remitente al que responder.")
        self._check_recipients(recipients, extra_allowed=thread)
        subject = _header(original.get("Subject"))
        if not re.match(r"^\s*(re|rv|aw)\s*:", subject, re.I):
            subject = f"Re: {subject}".strip()
        text = body
        if quote_original:
            quoted = "\n".join("> " + line for line in self._body_text(original).splitlines()[:200])
            text = f"{body}\n\nEl {_header(original.get('Date'))}, {_header(original.get('From'))} escribió:\n{quoted}"
        message = self._new_message(subject, text, None, to, extra_cc)
        original_id = (original.get("Message-ID") or "").strip()
        if original_id:
            message["In-Reply-To"] = original_id
            message["References"] = " ".join(filter(None, [(original.get("References") or "").strip(), original_id]))
        files = self._attach(message, attachments or [])
        fingerprint = {"from": self.address, "reply_to": original_id or f"{folder}/{uid}", "to": sorted(to),
                       "cc": sorted(extra_cc), "body": body, "files": [item["sha256"] for item in files]}
        output = self._deliver("mail_reply", message, recipients, fingerprint)
        output["in_reply_to"] = original_id or None
        return output

    # -- registro LangChain -------------------------------------------------
    def _build_tools(self) -> list[StructuredTool]:
        specs: list[tuple[str, str, type[BaseModel], Callable, Effect]] = [
            ("mail_status", "Comprueba la conexión con la cuenta de correo (IMAP/SMTP) y muestra dirección, "
             "carpeta de descargas y número de mensajes de la bandeja de entrada.", NoArgs, self.status, "observe"),
            ("mail_list_folders", "Lista las carpetas del buzón (con sus marcas, p. ej. \\Sent).", NoArgs,
             self.list_folders, "observe"),
            ("mail_search", "Busca y filtra mensajes de una carpeta por remitente, destinatario, asunto, texto, "
             "fechas, no leídos y adjuntos. Devuelve uid, fecha, remitente, asunto y nombres de adjuntos, de más "
             "reciente a más antiguo. No cambia el estado de los mensajes.", SearchArgs, self.search, "observe"),
            ("mail_read", "Lee un mensaje por uid: cabeceras, cuerpo en texto y lista de adjuntos. No lo marca "
             "como leído salvo mark_seen=true.", ReadArgs, self.read, "observe"),
            ("mail_download_attachments", "Guarda en disco los adjuntos de un mensaje (filtrables por nombre o "
             "extensión) y devuelve rutas, tamaños y sha256. Repetirla no duplica archivos.", DownloadArgs,
             self.download_attachments, "idempotent"),
            ("mail_update", "Marca mensajes como leídos/no leídos, destacados o los mueve a otra carpeta "
             "(la crea si no existe).", UpdateArgs, self.update, "idempotent"),
            ("mail_send", "Envía un correo nuevo (texto, HTML opcional y adjuntos locales). Solo a direcciones "
             "indicadas en el encargo. Un envío idéntico reciente no se repite (devuelve already_sent).",
             SendArgs, self.send, "effect"),
            ("mail_reply", "Responde a un mensaje por uid (al remitente o a todos con reply_all), en el mismo hilo "
             "y citando el original. Una respuesta idéntica reciente no se repite.", ReplyArgs, self.reply, "effect"),
        ]
        self.effects = {name: effect for name, _d, _a, _f, effect in specs}
        return [self._tool(name, description, args, function) for name, description, args, function, _e in specs]

    def _tool(self, name: str, description: str, args: type[BaseModel], function: Callable) -> StructuredTool:
        def run(**values):
            try:
                data = function(**values)
            except MailError as exc:
                return secret_refs.redact(_encode({"ok": False, "error": exc.to_dict()}))
            except KeyError as exc:
                return _encode({"ok": False, "error": {"code": "SECRET_REF", "message": str(exc)}})
            except OSError as exc:
                return _encode({"ok": False, "error": {"code": "FILESYSTEM", "message": str(exc)[:300]}})
            return secret_refs.redact(_encode({"ok": True, "data": data}))
        return StructuredTool.from_function(func=run, name=name, description=description, args_schema=args)

    def invoke(self, name: str, values: dict | None = None) -> dict:
        tool = next(tool for tool in self.tools if tool.name == name)
        return json.loads(tool.invoke(values or {}))
