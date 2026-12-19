"""Conexiones de la web: qué credenciales hay (solo nombres), abrir su formulario local y comprobarlas.

Los valores nunca pasan por la web: el formulario (scripts/keys_form.py) los escribe en .env y aquí solo
se leen para probar la conexión en el propio Mac, sin devolverlos.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from webapp.common import ROOT

ENV = ROOT / ".env"
KINDS = {"telegram": "messaging", "slack": "messaging", "teams": "messaging", "whatsapp": "messaging",
         "gdrive": "cloud", "microsoft": "cloud", "sftp": "cloud", "ftp": "cloud"}


def _groups():
    from scripts.keys_form import GROUPS
    return GROUPS


def environ() -> dict[str, str]:
    """Variables de .env (frescas, sin reiniciar el servidor) sobre las del proceso."""
    import os
    from dotenv import dotenv_values
    values = {k: v for k, v in dotenv_values(ENV).items() if v is not None} if ENV.exists() else {}
    return {**os.environ, **values}


def listing() -> list[dict]:
    env = environ()
    out = []
    for group, (title, help_text, fields) in _groups().items():
        rows = [{"name": name, "help": help_, "required": required, "saved": bool((env.get(name) or "").strip())}
                for name, help_, required, _secret in fields]
        configured = all(r["saved"] for r in rows if r["required"]) and any(r["saved"] for r in rows)
        if group == "gdrive":
            configured = bool(env.get("GDRIVE_SERVICE_ACCOUNT_FILE") or env.get("GDRIVE_REFRESH_TOKEN"))
        out.append({"id": group, "title": title, "kind": KINDS[group], "help": help_text, "fields": rows,
                    "configured": configured})
    return out


def open_form(group: str) -> None:
    if group not in _groups():
        raise ValueError("Conexión desconocida.")
    subprocess.Popen([sys.executable, str(ROOT / "scripts" / "keys_form.py"), group], cwd=str(ROOT),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def check(group: str) -> dict:
    """Comprueba la conexión sin enviar mensajes ni cambiar nada."""
    if group not in KINDS:
        raise ValueError("Conexión desconocida.")
    env = environ()
    if KINDS[group] == "messaging":
        from toolset.messaging import MessagingExecutor
        executor = MessagingExecutor(environ=env, settings={"max_retries": 0})
        try:
            rows = executor.status(group)["providers"]
        finally:
            executor.close()
        return rows[0] if rows else {"provider": group, "configured": False}
    from toolset.cloud import CloudExecutor
    remotes = {"microsoft": ["onedrive", "sharepoint"]}.get(group, [group])
    executor = CloudExecutor(environ=env, settings={"max_retries": 0, "timeout_seconds": 20})
    try:
        known = executor.configured()
        rows = [row for name in remotes if name in known for row in executor.status(name)["remotes"]]
    finally:
        executor.close()
    return {"remotes": rows} if rows else {"remotes": [], "configured": False}


def set_telegram_chat(chat_id: str) -> None:
    chat_id = str(chat_id).strip()
    if not re.fullmatch(r"-?\d{1,20}", chat_id):
        raise ValueError("El chat de Telegram es un número.")
    from scripts.keys_form import write_env
    write_env({"TELEGRAM_DEFAULT_CHAT_ID": chat_id})
