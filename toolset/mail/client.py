"""Cliente IMAP/SMTP del agente de correo (solo biblioteca estándar).

Reglas de resiliencia, deterministas y sin depender del modelo:
- Lecturas IMAP (listar, buscar, leer, descargar): se reintentan ante errores de red o
  desconexiones, reconectando, con espera creciente.
- Envíos SMTP: NUNCA se reintentan a ciegas. Si la conexión cae después de entregar los
  datos al servidor, el error lleva ``delivery='uncertain'`` y quien llama comprueba la
  carpeta de enviados antes de repetir.
- La contraseña nunca aparece en errores ni en salidas.
"""
from __future__ import annotations

import imaplib
import re
import smtplib
import socket
import ssl
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, Callable, Literal

Delivery = Literal["not_delivered", "uncertain", "delivered"]

_NEXT = {
    "NOT_CONFIGURED": "Falta la cuenta de correo (servidores, usuario o contraseña). No reintentes: informa del bloqueo.",
    "AUTH": "El servidor rechazó el usuario o la contraseña. No reintentes: informa del bloqueo.",
    "NOT_FOUND": "La carpeta o el mensaje no existe. Comprueba el nombre o el uid; no repitas la misma llamada.",
    "VALIDATION": "Los argumentos no son válidos. Corrígelos según el mensaje.",
    "NETWORK": "El servidor no respondió. Las lecturas ya se reintentaron; un envío NO se repite sin comprobar.",
    "SERVER": "El servidor devolvió un error. Si era un envío, comprueba antes de repetir.",
    "POLICY": "La regla de seguridad del agente impide la operación. No intentes otra vía: informa del bloqueo.",
    "DUPLICATE": "Este mismo correo ya se envió: no se repite. Usa la respuesta anterior como resultado.",
}


class MailError(Exception):
    def __init__(self, code: str, message: str, *, delivery: Delivery = "not_delivered", details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.delivery = delivery
        self.details = details

    def to_dict(self) -> dict:
        error = {"code": self.code, "message": self.message, "delivery": self.delivery,
                 "next": _NEXT.get(self.code, "")}
        if self.details not in (None, "", {}, []):
            error["details"] = self.details
        return error


# ---------------------------------------------------------------------------
# Nombres de carpeta IMAP (UTF-7 modificado, RFC 3501 §5.1.3)
# ---------------------------------------------------------------------------
def encode_folder(name: str) -> str:
    out, buffer = [], []

    def flush():
        if buffer:
            import base64
            raw = "".join(buffer).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode().rstrip("=").replace("/", ",") + "-")
            buffer.clear()

    for char in name:
        if 0x20 <= ord(char) <= 0x7e:
            flush()
            out.append("&-" if char == "&" else char)
        else:
            buffer.append(char)
    flush()
    return "".join(out)


def decode_folder(name: str) -> str:
    import base64

    def repl(match):
        chunk = match.group(1)
        if not chunk:
            return "&"
        data = chunk.replace(",", "/")
        data += "=" * (-len(data) % 4)
        return base64.b64decode(data).decode("utf-16-be")

    return re.sub(r"&([A-Za-z0-9+,]*)-", repl, name)


def quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


_LIST_LINE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.+)$')


def parse_list_line(line: bytes) -> dict | None:
    match = _LIST_LINE.match(line or b"")
    if not match:
        return None
    name = match.group("name").strip()
    if name.startswith(b'"') and name.endswith(b'"'):
        name = name[1:-1].replace(b'\\"', b'"').replace(b"\\\\", b"\\")
    flags = [flag.decode() for flag in match.group("flags").split()]
    return {"name": decode_folder(name.decode("ascii", "replace")), "flags": flags}


@dataclass
class MailClient:
    """Conexión IMAP perezosa y reutilizada; SMTP abierto solo para cada envío."""

    imap_host: str
    smtp_host: str | None
    username: str
    password: str
    imap_port: int = 993
    smtp_port: int = 465
    smtp_security: Literal["ssl", "starttls", "none"] = "ssl"
    timeout: float = 30.0
    max_retries: int = 2
    backoff: float = 1.0
    imap_factory: Callable[..., Any] | None = field(default=None, repr=False)
    smtp_factory: Callable[..., Any] | None = field(default=None, repr=False)

    def __post_init__(self):
        self._imap = None
        self._selected: tuple[str, bool] | None = None

    # -- utilidades -----------------------------------------------------------
    def _scrub(self, text: Any) -> str:
        text = str(text)
        return text.replace(self.password, "[REDACTED]") if self.password else text

    # -- IMAP -------------------------------------------------------------------
    def _connect(self):
        try:
            if self.imap_factory is not None:
                imap = self.imap_factory(self.imap_host, self.imap_port, self.timeout)
            else:
                imap = imaplib.IMAP4_SSL(self.imap_host, self.imap_port, timeout=self.timeout,
                                         ssl_context=ssl.create_default_context())
        except (OSError, imaplib.IMAP4.error) as exc:
            raise MailError("NETWORK", self._scrub(f"No se pudo conectar a {self.imap_host}:{self.imap_port}: "
                                                   f"{type(exc).__name__}: {exc}")[:300]) from exc
        try:
            imap.login(self.username, self.password)
        except imaplib.IMAP4.error as exc:
            raise MailError("AUTH", self._scrub(f"IMAP rechazó el inicio de sesión: {exc}")[:300]) from exc
        return imap

    def imap(self):
        if self._imap is None:
            self._imap = self._connect()
            self._selected = None
        return self._imap

    def _drop(self):
        imap, self._imap, self._selected = self._imap, None, None
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass

    def with_imap(self, operation: Callable[[Any], Any]) -> Any:
        """Ejecuta una operación de lectura/idempotente, reconectando ante caídas."""
        last: MailError | None = None
        for attempt in range(1 + self.max_retries):
            if attempt:
                time.sleep(self.backoff * (2 ** (attempt - 1)))
            try:
                return operation(self.imap())
            except MailError as exc:
                if exc.code != "NETWORK":
                    raise
                last = exc
                self._drop()
            except (imaplib.IMAP4.abort, OSError, socket.timeout, EOFError) as exc:
                last = MailError("NETWORK", self._scrub(f"{type(exc).__name__}: {exc}")[:300])
                self._drop()
            except imaplib.IMAP4.error as exc:
                raise MailError("SERVER", self._scrub(f"IMAP: {exc}")[:300]) from exc
        assert last is not None
        raise last

    def select(self, imap, folder: str, readonly: bool = True) -> int:
        key = (folder, readonly)
        status, data = imap.select(quote(encode_folder(folder)), readonly=readonly)
        if status != "OK":
            self._selected = None
            raise MailError("NOT_FOUND", f"La carpeta '{folder}' no existe o no se puede abrir.",
                            details=self._scrub((data or [b""])[0])[:200])
        self._selected = key
        try:
            return int((data or [b"0"])[0] or 0)
        except (TypeError, ValueError):
            return 0

    def capabilities(self, imap) -> set[str]:
        caps = getattr(imap, "capabilities", ()) or ()
        return {str(cap.decode() if isinstance(cap, bytes) else cap).upper() for cap in caps}

    def close(self):
        self._drop()

    # -- SMTP -------------------------------------------------------------------
    def send(self, message: EmailMessage, recipients: list[str]) -> dict:
        """Envía una vez. delivery='uncertain' si la conexión cae tras entregar los datos."""
        if not self.smtp_host:
            raise MailError("NOT_CONFIGURED", "Falta el servidor SMTP (MAIL_SMTP_HOST).")
        stage = "connect"
        smtp = None
        try:
            if self.smtp_factory is not None:
                smtp = self.smtp_factory(self.smtp_host, self.smtp_port, self.timeout, self.smtp_security)
            elif self.smtp_security == "ssl":
                smtp = smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=self.timeout,
                                        context=ssl.create_default_context())
            else:
                smtp = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=self.timeout)
                if self.smtp_security == "starttls":
                    smtp.starttls(context=ssl.create_default_context())
            stage = "login"
            smtp.login(self.username, self.password)
            stage = "data"
            refused = smtp.send_message(message, to_addrs=recipients) or {}
            stage = "done"
        except smtplib.SMTPAuthenticationError as exc:
            raise MailError("AUTH", self._scrub(f"SMTP rechazó el inicio de sesión: {exc.smtp_code}")) from exc
        except smtplib.SMTPRecipientsRefused as exc:
            raise MailError("VALIDATION", "El servidor rechazó todos los destinatarios.",
                            details={addr: str(err[0]) for addr, err in exc.recipients.items()}) from exc
        except smtplib.SMTPSenderRefused as exc:
            raise MailError("VALIDATION", self._scrub(f"El servidor rechazó el remitente: {exc.smtp_code}")) from exc
        except smtplib.SMTPDataError as exc:
            raise MailError("SERVER", self._scrub(f"El servidor rechazó el mensaje: {exc.smtp_code} "
                                                  f"{exc.smtp_error!r}")[:300]) from exc
        except (smtplib.SMTPException, OSError, socket.timeout) as exc:
            # Antes de los datos no se ha enviado nada; durante los datos no se sabe.
            delivery: Delivery = "uncertain" if stage == "data" else "not_delivered"
            raise MailError("NETWORK", self._scrub(f"SMTP ({stage}): {type(exc).__name__}: {exc}")[:300],
                            delivery=delivery) from exc
        finally:
            if smtp is not None:
                try:
                    smtp.quit()
                except Exception:
                    pass
        return {"refused": {addr: str(err[0]) for addr, err in refused.items()}}
