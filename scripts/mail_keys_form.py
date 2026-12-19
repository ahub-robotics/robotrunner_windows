"""Formulario local (127.0.0.1) para guardar en .env la cuenta de correo del agente mail.

Los valores van del navegador al fichero .env; nunca se imprimen ni se registran.
Uso: .venv/bin/python scripts/mail_keys_form.py  (abre el navegador y se apaga al guardar
o a los 30 minutos).
"""
from __future__ import annotations

import html
import os
import re
import secrets
import socket
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ENV = Path(__file__).resolve().parents[1] / ".env"
FIELDS = [
    ("MAIL_ADDRESS", "Dirección de la cuenta de PRUEBA (remitente de los envíos)", True, False),
    ("MAIL_USERNAME", "Usuario IMAP/SMTP si no es la dirección", False, False),
    ("MAIL_PASSWORD", "Contraseña de aplicación de la cuenta (Gmail/Outlook: 'contraseña de aplicación')", True, True),
    ("MAIL_IMAP_HOST", "Servidor IMAP (Gmail: imap.gmail.com · Outlook: outlook.office365.com)", True, False),
    ("MAIL_IMAP_PORT", "Puerto IMAP con SSL (por defecto 993)", False, False),
    ("MAIL_SMTP_HOST", "Servidor SMTP (Gmail: smtp.gmail.com · Outlook: smtp.office365.com)", True, False),
    ("MAIL_SMTP_PORT", "Puerto SMTP: 465 (SSL) o 587 (STARTTLS); por defecto 465", False, False),
]
VALID = re.compile(r"^[\x21-\x7e](?:[\x20-\x7e]{0,2046}[\x21-\x7e])?$")
TOKEN = secrets.token_urlsafe(24)


def _read() -> list[str]:
    return ENV.read_text("utf-8").splitlines() if ENV.exists() else []


def _present() -> set[str]:
    return {line.split("=", 1)[0].strip() for line in _read() if "=" in line and not line.lstrip().startswith("#")}


def _write(values: dict[str, str]) -> None:
    lines, done = [], set()
    for line in _read():
        key = line.split("=", 1)[0].strip() if "=" in line else None
        if key in values:
            lines.append(f'{key}="{values[key]}"')
            done.add(key)
        else:
            lines.append(line)
    lines += [f'{key}="{value}"' for key, value in values.items() if key not in done]
    tmp = ENV.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", "utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, ENV)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # sin registros: podrían contener valores
        pass

    def _allowed(self) -> bool:
        host = self.headers.get("Host", "")
        query = parse_qs(urlsplit(self.path).query)
        return host == f"127.0.0.1:{PORT}" and secrets.compare_digest(query.get("t", [""])[0], TOKEN)

    def _page(self, body: str, status: int = 200):
        data = ("<!doctype html><meta charset=utf-8><title>Cuenta de correo</title>"
                "<style>body{font:15px system-ui;max-width:560px;margin:40px auto}label{display:block;margin:18px 0 4px}"
                "input{width:100%;padding:8px}small{color:#666}button{margin-top:20px;padding:8px 16px}</style>"
                + body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._allowed():
            return self._page("No autorizado", 403)
        present = _present()
        rows = "".join(
            f"<label>{name} {'(necesaria)' if required else '(opcional)'}</label>"
            f"<input name={name} type={'password' if secret else 'text'} autocomplete=off>"
            f"<small>{html.escape(help_)}{' · ya guardada: déjala vacía para conservarla' if name in present else ''}</small>"
            for name, help_, required, secret in FIELDS)
        self._page(f"<h2>Cuenta de correo de prueba del agente RPA</h2><p><small>Usa una cuenta de prueba, no tu correo personal. Los valores se guardan solo en el .env de tu Mac.</small></p><form method=post action='/?t={TOKEN}'>"
                   f"{rows}<button>Guardar en .env</button></form>")

    def do_POST(self):
        if not self._allowed():
            return self._page("No autorizado", 403)
        length = min(int(self.headers.get("Content-Length", 0)), 20000)
        form = parse_qs(self.rfile.read(length).decode())
        values = {}
        for name, _help, _required, _secret in FIELDS:
            value = form.get(name, [""])[0].strip()
            if not value:
                continue
            if not VALID.match(value) or '"' in value or '\\' in value:
                return self._page(f"Valor no válido en {name}: sin comillas, barras invertidas ni saltos de línea.", 400)
            values[name] = value
        if values:
            _write(values)
        saved = ", ".join(values) or "ninguna (se conservan las anteriores)"
        self._page(f"<h2>Guardado</h2><p>Claves guardadas: {html.escape(saved)}.</p><p>Ya puedes cerrar esta pestaña.</p>")
        threading.Thread(target=SERVER.shutdown, daemon=True).start()


with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    PORT = probe.getsockname()[1]
SERVER = HTTPServer(("127.0.0.1", PORT), Handler)
threading.Timer(1800, SERVER.shutdown).start()
webbrowser.open(f"http://127.0.0.1:{PORT}/?t={TOKEN}")
print("Formulario abierto en el navegador; se cierra al guardar o en 30 minutos.", flush=True)
SERVER.serve_forever()
os._exit(0)
