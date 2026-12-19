"""Referencias a secretos compartidas por todos los agentes del proceso.

Un agente que obtiene un secreto (p. ej. la contraseña de un asset de Robot Console) lo
registra aquí y entrega al modelo solo la referencia ``secret:<ámbito>/<nombre>``. Los
ejecutores de herramientas (browser, desktop, system) sustituyen la referencia por el valor
justo antes de ejecutar y tachan el valor de cualquier salida. Así el secreto nunca pasa por
el contexto del modelo, por el plan ni por los registros.
"""
from __future__ import annotations

import re
import threading
from typing import Any

PREFIX = "secret:"
_REF = re.compile(r"^secret:[A-Za-z0-9_.\-]+(/[^\s/]+)+$")
_values: dict[str, str] = {}
_lock = threading.RLock()


def _segment(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.\-]+", "_", str(value).strip()) or "_"
    return cleaned[:80]


def register(scope: str, name: str, value: str) -> str:
    """Guarda el valor en memoria del proceso y devuelve su referencia estable."""
    if not isinstance(value, str) or not value:
        raise ValueError("El secreto debe ser un texto no vacío")
    reference = f"{PREFIX}{_segment(scope)}/{_segment(name)}"
    with _lock:
        _values[reference] = value
    return reference


def is_reference(value: Any) -> bool:
    return isinstance(value, str) and bool(_REF.match(value))


def has(reference: str) -> bool:
    with _lock:
        return reference in _values


def resolve(reference: str) -> str:
    with _lock:
        if reference not in _values:
            raise KeyError(f"Referencia de secreto desconocida en este proceso: {reference}. "
                           "Vuelve a pedir el asset al agente que la generó.")
        return _values[reference]


def resolve_refs(value: Any) -> Any:
    """Copia de ``value`` con cada texto que sea exactamente una referencia sustituido."""
    if isinstance(value, str):
        return resolve(value) if is_reference(value) else value
    if isinstance(value, dict):
        return {key: resolve_refs(item) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_refs(item) for item in value]
    if isinstance(value, tuple):
        return tuple(resolve_refs(item) for item in value)
    return value


def contains_reference(value: Any) -> bool:
    if isinstance(value, str):
        return is_reference(value)
    if isinstance(value, dict):
        return any(contains_reference(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(contains_reference(item) for item in value)
    return False


def redact(text: Any) -> Any:
    """Tacha cualquier secreto registrado que aparezca en una salida de texto."""
    if not isinstance(text, str):
        return text
    with _lock:
        secrets = sorted((value for value in _values.values() if len(value) >= 3), key=len, reverse=True)
    for secret in secrets:
        if secret in text:
            text = text.replace(secret, "[REDACTED]")
    return text


def clear() -> None:
    with _lock:
        _values.clear()


_SECRET_ENV = re.compile(r"(TOKEN|PASSWORD|SECRET|WEBHOOK|PASSPHRASE|API_KEY)", re.I)


def redact_env(text: Any, environ: Any = None) -> Any:
    """Tacha también los valores de variables de entorno con nombre de secreto (tokens, contraseñas,
    webhooks): p. ej. el token de un bot que una librería de red incluye en la URL de un error."""
    text = redact(text)
    if not isinstance(text, str):
        return text
    import os
    source = os.environ if environ is None else environ
    values = sorted((str(v).strip() for k, v in source.items()
                     if _SECRET_ENV.search(str(k)) and isinstance(v, str) and len(v.strip()) >= 8),
                    key=len, reverse=True)
    for value in values:
        if value in text:
            text = text.replace(value, "[REDACTED]")
    return text
