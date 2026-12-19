"""Formulario local (127.0.0.1) para guardar en .env las credenciales de un grupo de conexiones.

Uso: .venv/bin/python scripts/keys_form.py <grupo>   (abre el navegador; se apaga al guardar o a los 30 min)
Grupos: ver GROUPS (telegram, slack, teams, whatsapp, gdrive, microsoft, sftp, ftp).

Los valores van del navegador al fichero .env; nunca se imprimen ni se registran.
"""
from __future__ import annotations

import html
import os
import re
import secrets
import socket
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ENV = Path(__file__).resolve().parents[1] / ".env"

# grupo → (título, ayuda, [(variable, explicación, necesaria, secreta)])
GROUPS: dict[str, tuple[str, str, list[tuple[str, str, bool, bool]]]] = {
    "telegram": ("Telegram", "Crea un bot con @BotFather (/newbot) y copia su token. Después escribe cualquier mensaje "
                 "a tu bot desde tu Telegram: en la web podrás elegir ese chat como destino por defecto.", [
        ("TELEGRAM_BOT_TOKEN", "Token del bot (lo da @BotFather)", True, True),
        ("TELEGRAM_DEFAULT_CHAT_ID", "Chat por defecto (opcional: se puede elegir luego en la web)", False, False),
    ]),
    "slack": ("Slack", "Crea una app en api.slack.com/apps con permisos de bot chat:write, files:write, "
              "channels:read, channels:history, groups:read, groups:history; instálala en tu espacio e invita al bot "
              "al canal (/invite @bot).", [
        ("SLACK_BOT_TOKEN", "Bot User OAuth Token (empieza por xoxb-)", True, True),
        ("SLACK_DEFAULT_CHANNEL", "Canal por defecto, p. ej. #avisos-robot o su ID", False, False),
    ]),
    "teams": ("Microsoft Teams", "En el canal: ⋯ › Flujos de trabajo › «Publicar en un canal cuando se recibe una "
              "solicitud de webhook» y copia la URL. Teams por webhook solo envía (no lee respuestas).", [
        ("TEAMS_WEBHOOK_URL", "URL del webhook del canal", True, True),
    ]),
    "whatsapp": ("WhatsApp (Cloud API de Meta)", "En developers.facebook.com › tu app › WhatsApp › Configuración de "
                 "la API: token permanente de un usuario del sistema e identificador del número. Solo envía; fuera "
                 "de las 24 h desde el último mensaje del destinatario hace falta una plantilla aprobada.", [
        ("WHATSAPP_TOKEN", "Token de acceso", True, True),
        ("WHATSAPP_PHONE_NUMBER_ID", "Identificador del número de teléfono (no el número)", True, False),
        ("WHATSAPP_DEFAULT_TO", "Número de destino por defecto con prefijo, p. ej. +34600000000", False, False),
    ]),
    "gdrive": ("Google Drive", "Recomendado: una cuenta de servicio (Google Cloud › IAM › Cuentas de servicio › Claves "
               "› JSON) con la API de Drive activada; comparte con su correo la carpeta que usará el robot. Guarda el "
               "JSON en tu Mac e indica aquí su ruta.", [
        ("GDRIVE_SERVICE_ACCOUNT_FILE", "Ruta del JSON de la cuenta de servicio en tu Mac", False, False),
        ("GDRIVE_ROOT_FOLDER_ID", "ID de la carpeta compartida (lo que va tras /folders/ en su URL)", False, False),
        ("GDRIVE_CLIENT_ID", "Alternativa OAuth: client id", False, False),
        ("GDRIVE_CLIENT_SECRET", "Alternativa OAuth: client secret", False, True),
        ("GDRIVE_REFRESH_TOKEN", "Alternativa OAuth: refresh token", False, True),
    ]),
    "microsoft": ("OneDrive y SharePoint (Microsoft 365)", "Registra una aplicación en Entra ID (portal.azure.com › "
                  "Registros de aplicaciones) con permiso de aplicación Files.ReadWrite.All o Sites.ReadWrite.All "
                  "(consentimiento de administrador) y crea un secreto de cliente.", [
        ("MS_TENANT_ID", "Id. de directorio (inquilino)", True, False),
        ("MS_CLIENT_ID", "Id. de aplicación (cliente)", True, False),
        ("MS_CLIENT_SECRET", "Valor del secreto de cliente", True, True),
        ("MS_ONEDRIVE_USER", "OneDrive: correo del usuario dueño de la unidad", False, False),
        ("MS_SHAREPOINT_SITE", "SharePoint: sitio, p. ej. empresa.sharepoint.com/sites/Finanzas", False, False),
    ]),
    "sftp": ("Servidor SFTP", "Datos del servidor SFTP. La huella del servidor se guarda en la primera conexión y se "
             "exige la misma después.", [
        ("CLOUD_SFTP_HOST", "Servidor (nombre o IP)", True, False),
        ("CLOUD_SFTP_PORT", "Puerto (por defecto 22)", False, False),
        ("CLOUD_SFTP_USERNAME", "Usuario", True, False),
        ("CLOUD_SFTP_PASSWORD", "Contraseña (o deja vacío y usa clave privada)", False, True),
        ("CLOUD_SFTP_KEY_PATH", "Ruta de la clave privada en tu Mac (opcional)", False, False),
        ("CLOUD_SFTP_ROOT", "Carpeta raíz del robot en el servidor (opcional)", False, False),
    ]),
    "ftp": ("Servidor FTP / FTPS", "Datos del servidor FTP. Por defecto se usa FTPS (cifrado).", [
        ("CLOUD_FTP_HOST", "Servidor", True, False),
        ("CLOUD_FTP_PORT", "Puerto (por defecto 21)", False, False),
        ("CLOUD_FTP_USERNAME", "Usuario", True, False),
        ("CLOUD_FTP_PASSWORD", "Contraseña", True, True),
        ("CLOUD_FTP_TLS", "FTPS: true (recomendado) o false para FTP sin cifrar", False, False),
        ("CLOUD_FTP_ROOT", "Carpeta raíz del robot (opcional)", False, False),
    ]),
}
VALID = re.compile(r"^[\x21-\x7e -￿](?:[\x20-\x7e -￿]{0,4094}[\x21-\x7e -￿])?$")


def _read() -> list[str]:
    return ENV.read_text("utf-8").splitlines() if ENV.exists() else []


def present() -> set[str]:
    return {line.split("=", 1)[0].strip() for line in _read()
            if "=" in line and not line.lstrip().startswith("#") and line.split("=", 1)[1].strip().strip('"')}


def write_env(values: dict[str, str]) -> None:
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


def valid(value: str) -> bool:
    return bool(VALID.match(value)) and '"' not in value and "\\" not in value


def serve(group: str) -> None:
    title, help_text, fields = GROUPS[group]
    token = secrets.token_urlsafe(24)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # sin registros: podrían contener valores
            pass

        def _allowed(self) -> bool:
            query = parse_qs(urlsplit(self.path).query)
            return (self.headers.get("Host", "") == f"127.0.0.1:{port}"
                    and secrets.compare_digest(query.get("t", [""])[0], token))

        def _page(self, body: str, status: int = 200):
            data = ("<!doctype html><meta charset=utf-8><title>" + html.escape(title) + "</title>"
                    "<style>body{font:15px system-ui;max-width:600px;margin:40px auto;padding:0 16px}"
                    "label{display:block;margin:18px 0 4px;font-weight:600}input{width:100%;padding:8px;box-sizing:border-box}"
                    "small{color:#666}button{margin-top:22px;padding:9px 18px}.help{background:#f4f6fb;padding:12px;"
                    "border-radius:8px}</style>" + body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self._allowed():
                return self._page("No autorizado", 403)
            saved = present()
            rows = "".join(
                f"<label>{html.escape(name)} {'(necesaria)' if required else '(opcional)'}</label>"
                f"<input name={name} type={'password' if secret else 'text'} autocomplete=off spellcheck=false>"
                f"<small>{html.escape(help_)}{' · ya guardada: déjala vacía para conservarla' if name in saved else ''}</small>"
                for name, help_, required, secret in fields)
            self._page(f"<h2>Conexión: {html.escape(title)}</h2><p class=help><small>{html.escape(help_text)}</small></p>"
                       "<p><small>Los valores se guardan solo en el .env de tu Mac. Usa cuentas, canales o carpetas "
                       f"tuyos o de prueba.</small></p><form method=post action='/?t={token}'>{rows}"
                       "<button>Guardar en .env</button></form>")

        def do_POST(self):
            if not self._allowed():
                return self._page("No autorizado", 403)
            length = min(int(self.headers.get("Content-Length", 0)), 40000)
            form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            values = {}
            for name, _help, _required, _secret in fields:
                value = form.get(name, [""])[0].strip()
                if not value:
                    continue
                if not valid(value):
                    return self._page(f"Valor no válido en {html.escape(name)}: sin comillas, barras invertidas ni "
                                      "saltos de línea.", 400)
                values[name] = value
            if values:
                write_env(values)
            saved = ", ".join(values) or "ninguna (se conservan las anteriores)"
            self._page(f"<h2>Guardado</h2><p>Claves guardadas: {html.escape(saved)}.</p><p>Vuelve a la web del robot "
                       "y pulsa «Comprobar». Ya puedes cerrar esta pestaña.</p>")
            threading.Thread(target=server.shutdown, daemon=True).start()

    server = HTTPServer(("127.0.0.1", port), Handler)
    threading.Timer(1800, server.shutdown).start()
    webbrowser.open(f"http://127.0.0.1:{port}/?t={token}")
    print(f"Formulario «{title}» abierto en el navegador; se cierra al guardar o en 30 minutos.", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in GROUPS:
        print("Uso: keys_form.py <" + "|".join(GROUPS) + ">", file=sys.stderr)
        sys.exit(2)
    serve(sys.argv[1])
    os._exit(0)
