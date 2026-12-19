"""Cliente HTTP de Robot Console (API REST de la consola iBott / robot-manager).

Reglas de resiliencia, deterministas y sin depender del modelo:
- Las peticiones idempotentes (GET, PUT de estado) se reintentan ante errores de red,
  tiempos de espera y respuestas 429/5xx, con espera creciente.
- Las peticiones que crean cosas (POST de colas, items) NO se reintentan a ciegas: si la
  entrega queda incierta se informa con ``delivery='uncertain'`` para que quien llama
  compruebe antes de repetir.
- El token nunca aparece en errores ni en salidas.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

import requests

Delivery = Literal["not_delivered", "uncertain", "delivered"]

_NEXT = {
    "NOT_CONFIGURED": "Falta la conexión con la consola (URL y token). No reintentes: informa del bloqueo.",
    "AUTH": "La consola rechazó el token. No reintentes: informa del bloqueo.",
    "NOT_FOUND": "El recurso o el endpoint no existe. Comprueba el id/nombre; no repitas la misma llamada.",
    "VALIDATION": "La consola rechazó los datos. Corrige los argumentos según el mensaje.",
    "SERVER": "Error interno de la consola. Si la operación crea datos, comprueba antes de repetir.",
    "NETWORK": "La consola no respondió. Si la operación crea datos, comprueba antes de repetir.",
    "RATE_LIMIT": "La consola limita las peticiones; espera y vuelve a intentarlo más tarde.",
}


class ConsoleError(Exception):
    def __init__(self, code: str, message: str, *, status: int | None = None,
                 delivery: Delivery = "not_delivered", details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.delivery = delivery
        self.details = details

    def to_dict(self) -> dict:
        error = {"code": self.code, "message": self.message, "delivery": self.delivery,
                 "next": _NEXT.get(self.code, "")}
        if self.status is not None:
            error["status"] = self.status
        if self.details not in (None, "", {}, []):
            error["details"] = self.details
        return error


@dataclass
class ConsoleClient:
    url: str
    token: str
    timeout: float = 20.0
    max_retries: int = 2
    backoff: float = 1.0
    session: Any = field(default=None, repr=False)

    def __post_init__(self):
        parts = urlsplit(self.url.strip())
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ConsoleError("NOT_CONFIGURED", "La URL de la consola debe empezar por http:// o https://")
        self.base = f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"
        self.session = self.session or requests.Session()

    @property
    def host(self) -> str:
        return urlsplit(self.base).netloc

    def _headers(self) -> dict:
        return {"Authorization": f"Token {self.token}", "Accept": "application/json"}

    def _scrub(self, text: str) -> str:
        return text.replace(self.token, "[REDACTED]") if self.token else text

    def request(self, method: str, path: str, *, params: dict | None = None, data: dict | None = None,
                idempotent: bool | None = None) -> Any:
        """Devuelve el JSON (o el texto) de una respuesta 2xx; si no, lanza ConsoleError."""
        method = method.upper()
        idempotent = method in {"GET", "PUT", "OPTIONS", "HEAD", "DELETE"} if idempotent is None else idempotent
        url = self.base + path
        attempts = 1 + (self.max_retries if idempotent else 0)
        last: ConsoleError | None = None
        for attempt in range(attempts):
            if attempt:
                time.sleep(self.backoff * (2 ** (attempt - 1)))
            try:
                response = self.session.request(method, url, params=params, data=data,
                                                headers=self._headers(), timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout) as exc:
                sent = isinstance(exc, requests.ReadTimeout)
                last = ConsoleError("NETWORK", f"{type(exc).__name__}: sin respuesta de {self.host}",
                                    delivery="uncertain" if sent else "not_delivered")
                continue
            except requests.RequestException as exc:
                raise ConsoleError("NETWORK", self._scrub(f"{type(exc).__name__}: {exc}")[:300]) from exc
            status = response.status_code
            if 200 <= status < 300:
                if not response.content:
                    return None
                try:
                    return response.json()
                except ValueError:
                    return response.text
            body = self._body(response)
            if status in (401, 403):
                raise ConsoleError("AUTH", "Token no válido o sin permisos", status=status, details=body)
            if status in (404, 405):
                raise ConsoleError("NOT_FOUND", f"{method} {path} no existe en la consola",
                                   status=status, details=body)
            if status == 429:
                last = ConsoleError("RATE_LIMIT", "Demasiadas peticiones", status=status)
                continue
            if 400 <= status < 500:
                raise ConsoleError("VALIDATION", f"La consola rechazó {method} {path}",
                                   status=status, details=body)
            last = ConsoleError("SERVER", f"Error {status} de la consola en {method} {path}", status=status,
                                delivery="not_delivered" if idempotent else "uncertain", details=body)
        assert last is not None
        raise last

    def _body(self, response) -> Any:
        ctype = response.headers.get("content-type", "")
        if "json" in ctype:
            try:
                return json.loads(self._scrub(response.text))
            except ValueError:
                pass
        if "html" in ctype:
            return None  # páginas de error genéricas: no aportan nada al modelo
        return self._scrub(response.text)[:500]
