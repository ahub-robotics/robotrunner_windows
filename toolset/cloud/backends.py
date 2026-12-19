"""Backends de almacenamiento remoto: carpeta local, SFTP, FTP/FTPS, Google Drive y Microsoft 365.

Todos ofrecen la misma interfaz mínima sobre rutas tipo POSIX relativas a su raíz
("/Informes/2026/ventas.xlsx"):

- ``stat(path)``  → Entry o None si no existe.
- ``list(path)``  → [Entry] de la carpeta.
- ``download(path, local_path)`` → escribe el archivo local completo.
- ``upload(local_path, path, overwrite)`` → crea o reemplaza el archivo remoto (atómico si el
  protocolo lo permite: SFTP/FTP suben a ``.part`` y renombran).
- ``mkdir(path)`` (crea los padres), ``move(src, dst)``, ``delete(path)`` (papelera si el
  servicio la tiene: Drive y OneDrive/SharePoint).

Los errores se lanzan como ``CloudError(code, message, retryable=...)``. Los códigos estables
son NOT_CONFIGURED, AUTH, NOT_FOUND, EXISTS, POLICY, VALIDATION, UNSUPPORTED, NETWORK y SERVER.
"""
from __future__ import annotations

import base64
import fnmatch
import io
import json
import os
import posixpath
import shutil
import socket
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote

import requests


class CloudError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False, next: str | None = None,
                 details: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.retryable, self.next = code, message, retryable, next
        self.details = details or {}

    def to_dict(self) -> dict:
        data = {"code": self.code, "message": self.message}
        if self.next:
            data["next"] = self.next
        if self.details:
            data["details"] = self.details
        return data


@dataclass
class Entry:
    name: str
    path: str
    type: str  # "file" | "folder"
    size: int | None = None
    modified: str | None = None
    id: str | None = None
    md5: str | None = None
    mime: str | None = None
    url: str | None = None
    extra: dict = field(default_factory=dict)

    def public(self) -> dict:
        data = {k: v for k, v in asdict(self).items() if v not in (None, {}, "") and k != "extra"}
        return data


def norm_path(path: str) -> str:
    path = (path or "/").replace("\\", "/").strip()
    path = posixpath.normpath("/" + path.lstrip("/"))
    if path.startswith("/.."):
        raise CloudError("VALIDATION", f"Ruta remota no válida: {path}")
    return "/" if path in ("/", "//", ".") else path


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _network(exc: Exception, what: str) -> CloudError:
    return CloudError("NETWORK", f"{what}: {type(exc).__name__}: {str(exc)[:200]}", retryable=True)


class Backend:
    kind = "base"
    trash = False

    def __init__(self, name: str, config: dict, timeout: float = 60):
        self.name, self.config, self.timeout = name, config, timeout

    def describe(self) -> dict:
        return {"remote": self.name, "type": self.kind}

    def check(self) -> dict:
        self.list("/")
        return {"ok": True}

    def close(self) -> None:
        return None

    # Interfaz
    def stat(self, path: str) -> Entry | None: raise NotImplementedError
    def list(self, path: str) -> list[Entry]: raise NotImplementedError
    def download(self, path: str, local: Path) -> None: raise NotImplementedError
    def upload(self, local: Path, path: str, overwrite: bool) -> Entry: raise NotImplementedError
    def mkdir(self, path: str) -> Entry: raise NotImplementedError
    def move(self, src: str, dst: str) -> Entry: raise NotImplementedError
    def delete(self, path: str) -> None: raise NotImplementedError


# ---------------------------------------------------------------------------
# Carpeta local (p. ej. la carpeta sincronizada de Google Drive / OneDrive del Mac, o un NAS montado)
# ---------------------------------------------------------------------------
class LocalBackend(Backend):
    kind = "local"

    def __init__(self, name, config, timeout=60):
        super().__init__(name, config, timeout)
        root = config.get("root")
        if not root:
            raise CloudError("NOT_CONFIGURED", f"El remoto local '{name}' necesita root (carpeta).")
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise CloudError("NOT_CONFIGURED", f"La carpeta raíz del remoto '{name}' no existe: {self.root}")

    def _real(self, path: str) -> Path:
        real = (self.root / norm_path(path).lstrip("/")).resolve()
        if real != self.root and self.root not in real.parents:
            raise CloudError("VALIDATION", "La ruta sale de la raíz del remoto.")
        return real

    def _entry(self, real: Path) -> Entry:
        info = real.stat()
        rel = "/" + str(real.relative_to(self.root)).replace(os.sep, "/") if real != self.root else "/"
        return Entry(name=real.name or "/", path=norm_path(rel), type="folder" if real.is_dir() else "file",
                     size=None if real.is_dir() else info.st_size, modified=_iso(info.st_mtime))

    def describe(self):
        return {**super().describe(), "root": str(self.root)}

    def stat(self, path):
        real = self._real(path)
        return self._entry(real) if real.exists() else None

    def list(self, path):
        real = self._real(path)
        if not real.is_dir():
            raise CloudError("NOT_FOUND", f"No existe la carpeta {path}")
        return [self._entry(child) for child in sorted(real.iterdir()) if not child.name.startswith(".")]

    def download(self, path, local):
        real = self._real(path)
        if not real.is_file():
            raise CloudError("NOT_FOUND", f"No existe el archivo {path}")
        shutil.copyfile(real, local)

    def upload(self, local, path, overwrite):
        real = self._real(path)
        if real.exists() and not overwrite:
            raise CloudError("EXISTS", f"Ya existe {path}")
        if not real.parent.is_dir():
            raise CloudError("NOT_FOUND", f"No existe la carpeta {posixpath.dirname(norm_path(path))}")
        tmp = real.with_name(real.name + f".{uuid.uuid4().hex[:6]}.part")
        shutil.copyfile(local, tmp)
        os.replace(tmp, real)
        return self._entry(real)

    def mkdir(self, path):
        real = self._real(path)
        real.mkdir(parents=True, exist_ok=True)
        return self._entry(real)

    def move(self, src, dst):
        source, target = self._real(src), self._real(dst)
        if not source.exists():
            raise CloudError("NOT_FOUND", f"No existe {src}")
        if target.exists():
            raise CloudError("EXISTS", f"Ya existe {dst}")
        os.replace(source, target)
        return self._entry(target)

    def delete(self, path):
        real = self._real(path)
        if not real.exists():
            raise CloudError("NOT_FOUND", f"No existe {path}")
        if real.is_dir():
            real.rmdir()  # solo carpetas vacías
        else:
            real.unlink()


# ---------------------------------------------------------------------------
# SFTP (paramiko)
# ---------------------------------------------------------------------------
class SftpBackend(Backend):
    kind = "sftp"

    def __init__(self, name, config, timeout=60, known_hosts: Path | None = None):
        super().__init__(name, config, timeout)
        for key in ("host", "username"):
            if not config.get(key):
                raise CloudError("NOT_CONFIGURED", f"El remoto SFTP '{name}' necesita {key}.")
        if not config.get("password") and not config.get("key_path"):
            raise CloudError("NOT_CONFIGURED", f"El remoto SFTP '{name}' necesita contraseña o clave privada (key_path).")
        self.root = norm_path(config.get("root") or "/")
        self.known_hosts = known_hosts
        self._ssh = None
        self._sftp = None

    def describe(self):
        return {**super().describe(), "host": self.config["host"], "root": self.root}

    def _connect(self):
        if self._sftp is not None:
            return self._sftp
        try:
            import paramiko
        except ImportError as exc:
            raise CloudError("NOT_CONFIGURED", "SFTP necesita el paquete paramiko (.venv/bin/pip install paramiko).") from exc
        ssh = paramiko.SSHClient()
        host, port = self.config["host"], int(self.config.get("port") or 22)
        expected = (self.config.get("host_key") or "").strip()
        store = self.known_hosts

        class _Policy(paramiko.MissingHostKeyPolicy):
            """Primera conexión: guarda la huella (o comprueba la indicada); después exige la misma."""

            def missing_host_key(self, client, hostname, key):
                fingerprint = "SHA256:" + base64.b64encode(__import__("hashlib").sha256(key.asbytes()).digest()).decode().rstrip("=")
                if expected and expected not in {fingerprint, fingerprint.removeprefix("SHA256:")}:
                    raise CloudError("AUTH", f"La huella del servidor SFTP ({fingerprint}) no coincide con la configurada.",
                                     next="Comprueba con el administrador del servidor la huella correcta.")
                client.get_host_keys().add(hostname, key.get_name(), key)
                if store is not None:
                    store.parent.mkdir(parents=True, exist_ok=True)
                    client.save_host_keys(str(store))

        try:
            if store is not None and store.exists():
                ssh.load_host_keys(str(store))
        except Exception:
            pass
        ssh.set_missing_host_key_policy(_Policy())
        try:
            ssh.connect(host, port=port, username=self.config["username"], password=self.config.get("password") or None,
                        key_filename=str(Path(self.config["key_path"]).expanduser()) if self.config.get("key_path") else None,
                        passphrase=self.config.get("key_passphrase") or None, timeout=self.timeout,
                        banner_timeout=self.timeout, auth_timeout=self.timeout, allow_agent=False,
                        look_for_keys=False)
        except CloudError:
            raise
        except paramiko.BadHostKeyException as exc:
            raise CloudError("AUTH", "La clave del servidor SFTP ha cambiado desde la primera conexión: no se continúa.",
                             next=f"Si el cambio es legítimo, borra la línea de {host} en {store}.") from exc
        except paramiko.AuthenticationException as exc:
            raise CloudError("AUTH", "Usuario o contraseña/clave SFTP rechazados.") from exc
        except (OSError, socket.error, paramiko.SSHException) as exc:
            raise _network(exc, "No se pudo conectar por SFTP") from exc
        self._ssh, self._sftp = ssh, ssh.open_sftp()
        self._sftp.get_channel().settimeout(self.timeout)
        return self._sftp

    def _full(self, path):
        return norm_path(posixpath.join(self.root, norm_path(path).lstrip("/")))

    def _rel(self, full):
        return norm_path("/" + posixpath.relpath(full, self.root)) if full != self.root else "/"

    def _call(self, fn, *args):
        sftp = self._connect()
        try:
            return fn(sftp, *args)
        except FileNotFoundError as exc:
            raise CloudError("NOT_FOUND", f"No existe: {args[0] if args else ''}") from exc
        except PermissionError as exc:
            raise CloudError("POLICY", f"Permiso denegado en el servidor: {exc}") from exc
        except (OSError, EOFError) as exc:
            if isinstance(exc, IOError) and getattr(exc, "errno", None) == 2:
                raise CloudError("NOT_FOUND", f"No existe: {args[0] if args else ''}") from exc
            self.close()
            raise _network(exc, "Fallo de la conexión SFTP") from exc

    def _entry(self, full, attr) -> Entry:
        import stat as st
        is_dir = st.S_ISDIR(attr.st_mode or 0)
        return Entry(name=posixpath.basename(full) or "/", path=self._rel(full), type="folder" if is_dir else "file",
                     size=None if is_dir else attr.st_size, modified=_iso(attr.st_mtime))

    def stat(self, path):
        full = self._full(path)
        try:
            return self._call(lambda s, p: self._entry(p, s.stat(p)), full)
        except CloudError as exc:
            if exc.code == "NOT_FOUND":
                return None
            raise

    def list(self, path):
        full = self._full(path)
        return sorted((self._entry(posixpath.join(full, a.filename), a)
                       for a in self._call(lambda s, p: s.listdir_attr(p), full)
                       if a.filename not in (".", "..")), key=lambda e: e.name)

    def download(self, path, local):
        self._call(lambda s, p: s.get(p, str(local)), self._full(path))

    def upload(self, local, path, overwrite):
        full = self._full(path)
        if self.stat(path) is not None and not overwrite:
            raise CloudError("EXISTS", f"Ya existe {path}")
        part = full + f".{uuid.uuid4().hex[:6]}.part"

        def put(s, p):
            s.put(str(local), part, confirm=True)
            try:
                s.posix_rename(part, p)
            except (OSError, IOError):
                try:
                    s.remove(p)
                except (OSError, IOError):
                    pass
                s.rename(part, p)
            return self._entry(p, s.stat(p))

        return self._call(put, full)

    def mkdir(self, path):
        full = self._full(path)

        def make(s, p):
            current = "/"
            for part in [x for x in p.split("/") if x]:
                current = posixpath.join(current, part)
                try:
                    s.stat(current)
                except (OSError, IOError):
                    s.mkdir(current)
            return self._entry(p, s.stat(p))

        return self._call(make, full)

    def move(self, src, dst):
        if self.stat(dst) is not None:
            raise CloudError("EXISTS", f"Ya existe {dst}")
        source, target = self._full(src), self._full(dst)
        return self._call(lambda s, p: (s.rename(p, target), self._entry(target, s.stat(target)))[1], source)

    def delete(self, path):
        entry = self.stat(path)
        if entry is None:
            raise CloudError("NOT_FOUND", f"No existe {path}")
        full = self._full(path)
        self._call((lambda s, p: s.rmdir(p)) if entry.type == "folder" else (lambda s, p: s.remove(p)), full)

    def close(self):
        for item in (self._sftp, self._ssh):
            try:
                if item is not None:
                    item.close()
            except Exception:
                pass
        self._sftp = self._ssh = None


# ---------------------------------------------------------------------------
# FTP / FTPS (ftplib)
# ---------------------------------------------------------------------------
class FtpBackend(Backend):
    kind = "ftp"

    def __init__(self, name, config, timeout=60):
        super().__init__(name, config, timeout)
        if not config.get("host"):
            raise CloudError("NOT_CONFIGURED", f"El remoto FTP '{name}' necesita host.")
        self.root = norm_path(config.get("root") or "/")
        self.tls = str(config.get("tls", "true")).lower() not in {"0", "false", "no", "off"}
        self._ftp = None

    def describe(self):
        return {**super().describe(), "host": self.config["host"], "root": self.root, "tls": self.tls}

    def _connect(self):
        if self._ftp is not None:
            return self._ftp
        import ftplib
        cls = ftplib.FTP_TLS if self.tls else ftplib.FTP
        ftp = cls(timeout=self.timeout)
        try:
            ftp.connect(self.config["host"], int(self.config.get("port") or 21))
            ftp.login(self.config.get("username") or "anonymous", self.config.get("password") or "")
            if self.tls:
                ftp.prot_p()
        except ftplib.error_perm as exc:
            raise CloudError("AUTH", f"El servidor FTP rechazó el acceso: {str(exc)[:200]}") from exc
        except (OSError, EOFError, ftplib.Error) as exc:
            raise _network(exc, "No se pudo conectar por FTP") from exc
        self._ftp = ftp
        return ftp

    def _full(self, path):
        return norm_path(posixpath.join(self.root, norm_path(path).lstrip("/")))

    def _rel(self, full):
        return norm_path("/" + posixpath.relpath(full, self.root)) if full != self.root else "/"

    def _call(self, fn, *args):
        import ftplib
        ftp = self._connect()
        try:
            return fn(ftp, *args)
        except ftplib.error_perm as exc:
            text = str(exc)
            code = "NOT_FOUND" if text.startswith("550") else "POLICY"
            raise CloudError(code, f"FTP: {text[:200]}") from exc
        except (OSError, EOFError, ftplib.Error) as exc:
            self.close()
            raise _network(exc, "Fallo de la conexión FTP") from exc

    @staticmethod
    def _mlsd_time(value):
        try:
            return datetime.strptime(value[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).astimezone().isoformat(timespec="seconds")
        except (TypeError, ValueError):
            return None

    def list(self, path):
        full = self._full(path)

        def run(ftp, p):
            try:
                rows = list(ftp.mlsd(p, facts=["type", "size", "modify"]))
            except Exception:
                names = ftp.nlst(p)
                rows = []
                for name in names:
                    base = posixpath.basename(name)
                    try:
                        size = ftp.size(posixpath.join(p, base))
                        rows.append((base, {"type": "file", "size": str(size)}))
                    except Exception:
                        rows.append((base, {"type": "dir"}))
            out = []
            for name, facts in rows:
                kind = facts.get("type", "file")
                if kind in {"cdir", "pdir"} or name in {".", ".."}:
                    continue
                child = posixpath.join(p, name)
                out.append(Entry(name=name, path=self._rel(child), type="folder" if kind == "dir" else "file",
                                 size=int(facts["size"]) if kind != "dir" and facts.get("size", "").isdigit() else None,
                                 modified=self._mlsd_time(facts.get("modify"))))
            return sorted(out, key=lambda e: e.name)

        return self._call(run, full)

    def stat(self, path):
        full = self._full(path)
        if full == self.root:
            return Entry(name="/", path="/", type="folder")
        try:
            siblings = self.list(self._rel(posixpath.dirname(full)))
        except CloudError as exc:
            if exc.code == "NOT_FOUND":
                return None
            raise
        return next((e for e in siblings if e.name == posixpath.basename(full)), None)

    def download(self, path, local):
        with open(local, "wb") as handle:
            self._call(lambda f, p: f.retrbinary(f"RETR {p}", handle.write), self._full(path))

    def upload(self, local, path, overwrite):
        full = self._full(path)
        if self.stat(path) is not None and not overwrite:
            raise CloudError("EXISTS", f"Ya existe {path}")
        part = full + f".{uuid.uuid4().hex[:6]}.part"

        def put(ftp, p):
            with open(local, "rb") as handle:
                ftp.storbinary(f"STOR {part}", handle)
            try:
                ftp.rename(part, p)
            except Exception:
                try:
                    ftp.delete(p)
                except Exception:
                    pass
                ftp.rename(part, p)

        self._call(put, full)
        return self.stat(path) or Entry(name=posixpath.basename(full), path=path, type="file")

    def mkdir(self, path):
        full = self._full(path)

        def make(ftp, p):
            current = "/"
            for part in [x for x in p.split("/") if x]:
                current = posixpath.join(current, part)
                try:
                    ftp.mkd(current)
                except Exception:
                    pass  # ya existe

        self._call(make, full)
        return Entry(name=posixpath.basename(full), path=self._rel(full), type="folder")

    def move(self, src, dst):
        if self.stat(dst) is not None:
            raise CloudError("EXISTS", f"Ya existe {dst}")
        self._call(lambda f, p: f.rename(p, self._full(dst)), self._full(src))
        return self.stat(dst) or Entry(name=posixpath.basename(dst), path=dst, type="file")

    def delete(self, path):
        entry = self.stat(path)
        if entry is None:
            raise CloudError("NOT_FOUND", f"No existe {path}")
        self._call((lambda f, p: f.rmd(p)) if entry.type == "folder" else (lambda f, p: f.delete(p)), self._full(path))

    def close(self):
        try:
            if self._ftp is not None:
                self._ftp.quit()
        except Exception:
            pass
        self._ftp = None


# ---------------------------------------------------------------------------
# HTTP común (Drive y Graph)
# ---------------------------------------------------------------------------
class _HttpBackend(Backend):
    def __init__(self, name, config, timeout=60, session: requests.Session | None = None):
        super().__init__(name, config, timeout)
        self.http = session or requests.Session()
        self._token: str | None = None
        self._token_until = 0.0

    def token(self) -> str: raise NotImplementedError

    def request(self, method: str, url: str, *, ok=(200, 201, 202, 204), raw: bool = False, auth: bool = True, **kwargs):
        headers = dict(kwargs.pop("headers", {}) or {})
        if auth:
            headers["Authorization"] = f"Bearer {self.token()}"
        try:
            response = self.http.request(method, url, headers=headers, timeout=self.timeout, **kwargs)
        except requests.RequestException as exc:
            raise _network(exc, f"{method} {url.split('?')[0]}") from exc
        if response.status_code == 401 and auth:
            self._token = None  # token caducado: una vez más con uno nuevo
            headers["Authorization"] = f"Bearer {self.token()}"
            try:
                response = self.http.request(method, url, headers=headers, timeout=self.timeout, **kwargs)
            except requests.RequestException as exc:
                raise _network(exc, f"{method} {url.split('?')[0]}") from exc
        if response.status_code not in ok:
            raise self._error(response)
        if raw:
            return response
        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            return {}

    @staticmethod
    def _error(response) -> CloudError:
        try:
            body = response.json()
            error = body.get("error")
            message = (error.get("message") if isinstance(error, dict) else body.get("error_description") or error) or response.text
        except ValueError:
            message = response.text
        message = str(message)[:300]
        status = response.status_code
        if status in (401, 403):
            return CloudError("AUTH" if status == 401 else "POLICY", f"HTTP {status}: {message}",
                              next="Revisa las credenciales y que la cuenta tenga acceso a esa carpeta.")
        if status == 404:
            return CloudError("NOT_FOUND", f"HTTP 404: {message}")
        if status == 409:
            return CloudError("EXISTS", f"HTTP 409: {message}")
        if status == 429 or status >= 500:
            return CloudError("SERVER", f"HTTP {status}: {message}", retryable=True)
        return CloudError("SERVER", f"HTTP {status}: {message}")


# ---------------------------------------------------------------------------
# Google Drive (API v3 por HTTP; cuenta de servicio o token de refresco OAuth)
# ---------------------------------------------------------------------------
FOLDER_MIME = "application/vnd.google-apps.folder"
GOOGLE_EXPORTS = {
    "application/vnd.google-apps.spreadsheet": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
    "application/vnd.google-apps.document": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    "application/vnd.google-apps.presentation": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", ".pptx"),
    "application/vnd.google-apps.drawing": ("application/pdf", ".pdf"),
}
DRIVE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3"
_FIELDS = "id,name,mimeType,size,modifiedTime,md5Checksum,webViewLink,parents"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


class DriveBackend(_HttpBackend):
    kind = "gdrive"
    trash = True

    def __init__(self, name, config, timeout=60, session=None):
        super().__init__(name, config, timeout, session)
        if not (config.get("service_account_file") or config.get("refresh_token")):
            raise CloudError("NOT_CONFIGURED", f"El remoto Google Drive '{name}' necesita GDRIVE_SERVICE_ACCOUNT_FILE "
                             "(cuenta de servicio) o GDRIVE_CLIENT_ID/SECRET/REFRESH_TOKEN.")
        self.root_id = config.get("root_folder_id") or "root"
        self._ids: dict[str, str] = {"/": self.root_id}

    def describe(self):
        mode = "cuenta de servicio" if self.config.get("service_account_file") else "OAuth"
        return {**super().describe(), "auth": mode, "root_folder_id": self.root_id}

    def token(self) -> str:
        if self._token and time.time() < self._token_until - 60:
            return self._token
        if self.config.get("service_account_file"):
            path = Path(self.config["service_account_file"]).expanduser()
            try:
                info = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError) as exc:
                raise CloudError("NOT_CONFIGURED", f"No se pudo leer el JSON de la cuenta de servicio: {path}") from exc
            try:
                from cryptography.hazmat.primitives import hashes, serialization
                from cryptography.hazmat.primitives.asymmetric import padding
            except ImportError as exc:
                raise CloudError("NOT_CONFIGURED", "La cuenta de servicio de Google necesita el paquete cryptography.") from exc
            now = int(time.time())
            claims = {"iss": info["client_email"], "scope": "https://www.googleapis.com/auth/drive",
                      "aud": info.get("token_uri", "https://oauth2.googleapis.com/token"), "iat": now, "exp": now + 3600}
            if self.config.get("subject"):
                claims["sub"] = self.config["subject"]  # delegación de dominio (Workspace)
            signing = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()) + "." + _b64url(json.dumps(claims).encode())
            key = serialization.load_pem_private_key(info["private_key"].encode(), password=None)
            signature = key.sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256())
            data = {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": signing + "." + _b64url(signature)}
            url = claims["aud"]
        else:
            data = {"grant_type": "refresh_token", "refresh_token": self.config["refresh_token"],
                    "client_id": self.config.get("client_id"), "client_secret": self.config.get("client_secret")}
            url = "https://oauth2.googleapis.com/token"
        try:
            response = self.http.post(url, data=data, timeout=self.timeout)
        except requests.RequestException as exc:
            raise _network(exc, "No se pudo pedir el token de Google") from exc
        if response.status_code != 200:
            raise CloudError("AUTH", f"Google rechazó las credenciales: {response.text[:200]}")
        body = response.json()
        self._token, self._token_until = body["access_token"], time.time() + int(body.get("expires_in", 3600))
        return self._token

    def _entry(self, item: dict, path: str) -> Entry:
        folder = item.get("mimeType") == FOLDER_MIME
        return Entry(name=item.get("name", ""), path=path, type="folder" if folder else "file",
                     size=int(item["size"]) if item.get("size") else None, modified=item.get("modifiedTime"),
                     id=item.get("id"), md5=item.get("md5Checksum"), mime=item.get("mimeType"),
                     url=item.get("webViewLink"))

    def _children(self, parent_id: str, name: str | None = None) -> list[dict]:
        query = f"'{parent_id}' in parents and trashed = false"
        if name is not None:
            query += " and name = '" + name.replace("\\", "\\\\").replace("'", "\\'") + "'"
        items, token = [], None
        while True:
            params = {"q": query, "fields": f"nextPageToken,files({_FIELDS})", "pageSize": 1000,
                      "supportsAllDrives": "true", "includeItemsFromAllDrives": "true", "orderBy": "name"}
            if token:
                params["pageToken"] = token
            body = self.request("GET", f"{DRIVE}/files", params=params)
            items += body.get("files", [])
            token = body.get("nextPageToken")
            if not token:
                return items

    def _resolve(self, path: str) -> dict | None:
        path = norm_path(path)
        if path == "/":
            return {"id": self.root_id, "name": "/", "mimeType": FOLDER_MIME}
        if path.startswith("/id:"):
            try:
                return self.request("GET", f"{DRIVE}/files/{path[4:]}", params={"fields": _FIELDS, "supportsAllDrives": "true"})
            except CloudError as exc:
                if exc.code == "NOT_FOUND":
                    return None
                raise
        parent = self._resolve(posixpath.dirname(path))
        if parent is None or parent.get("mimeType") != FOLDER_MIME:
            return None
        found = self._children(parent["id"], posixpath.basename(path))
        return found[0] if found else None

    def stat(self, path):
        item = self._resolve(path)
        return self._entry(item, norm_path(path)) if item else None

    def list(self, path):
        item = self._resolve(path)
        if item is None or item.get("mimeType") != FOLDER_MIME:
            raise CloudError("NOT_FOUND", f"No existe la carpeta {path}")
        base = norm_path(path)
        return [self._entry(child, posixpath.join(base, child["name"])) for child in self._children(item["id"])]

    def download(self, path, local):
        item = self._resolve(path)
        if item is None or item.get("mimeType") == FOLDER_MIME:
            raise CloudError("NOT_FOUND", f"No existe el archivo {path}")
        if item.get("mimeType", "").startswith("application/vnd.google-apps."):
            export = GOOGLE_EXPORTS.get(item["mimeType"])
            if not export:
                raise CloudError("UNSUPPORTED", f"No se puede descargar un {item['mimeType']} de Google.")
            response = self.request("GET", f"{DRIVE}/files/{item['id']}/export", params={"mimeType": export[0]}, raw=True, stream=True)
        else:
            response = self.request("GET", f"{DRIVE}/files/{item['id']}", params={"alt": "media", "supportsAllDrives": "true"},
                                    raw=True, stream=True)
        with open(local, "wb") as handle:
            for chunk in response.iter_content(1 << 20):
                handle.write(chunk)

    def export_suffix(self, entry: Entry) -> str | None:
        export = GOOGLE_EXPORTS.get(entry.mime or "")
        return export[1] if export else None

    def upload(self, local, path, overwrite):
        path = norm_path(path)
        existing = self._resolve(path)
        if existing is not None and not overwrite:
            raise CloudError("EXISTS", f"Ya existe {path}")
        parent = self._resolve(posixpath.dirname(path))
        if parent is None:
            raise CloudError("NOT_FOUND", f"No existe la carpeta {posixpath.dirname(path)}")
        metadata = {} if existing else {"name": posixpath.basename(path), "parents": [parent["id"]]}
        import mimetypes
        mime = mimetypes.guess_type(str(local))[0] or "application/octet-stream"
        size = Path(local).stat().st_size
        params = {"uploadType": "resumable", "supportsAllDrives": "true", "fields": _FIELDS}
        url = f"{DRIVE_UPLOAD}/files/{existing['id']}" if existing else f"{DRIVE_UPLOAD}/files"
        start = self.request("PATCH" if existing else "POST", url, params=params, json=metadata, raw=True,
                             headers={"X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(size)})
        session_url = start.headers.get("Location")
        if not session_url:
            raise CloudError("SERVER", "Google Drive no devolvió la sesión de subida.", retryable=True)
        with open(local, "rb") as handle:
            body = self.request("PUT", session_url, data=handle, headers={"Content-Type": mime, "Content-Length": str(size)})
        return self._entry(body, path)

    def mkdir(self, path):
        path = norm_path(path)
        current = "/"
        item = self._resolve("/")
        for part in [x for x in path.split("/") if x]:
            current = posixpath.join(current, part)
            found = self._children(item["id"], part)
            if found:
                item = found[0]
                if item.get("mimeType") != FOLDER_MIME:
                    raise CloudError("EXISTS", f"{current} existe y no es una carpeta")
            else:
                item = self.request("POST", f"{DRIVE}/files", params={"supportsAllDrives": "true", "fields": _FIELDS},
                                    json={"name": part, "mimeType": FOLDER_MIME, "parents": [item["id"]]})
        return self._entry(item, path)

    def move(self, src, dst):
        item = self._resolve(src)
        if item is None:
            raise CloudError("NOT_FOUND", f"No existe {src}")
        if self._resolve(dst) is not None:
            raise CloudError("EXISTS", f"Ya existe {dst}")
        parent = self._resolve(posixpath.dirname(norm_path(dst)))
        if parent is None:
            raise CloudError("NOT_FOUND", f"No existe la carpeta {posixpath.dirname(norm_path(dst))}")
        params = {"supportsAllDrives": "true", "fields": _FIELDS, "addParents": parent["id"],
                  "removeParents": ",".join(item.get("parents") or [])}
        body = self.request("PATCH", f"{DRIVE}/files/{item['id']}", params=params, json={"name": posixpath.basename(norm_path(dst))})
        return self._entry(body, norm_path(dst))

    def delete(self, path):
        item = self._resolve(path)
        if item is None:
            raise CloudError("NOT_FOUND", f"No existe {path}")
        self.request("PATCH", f"{DRIVE}/files/{item['id']}", params={"supportsAllDrives": "true"}, json={"trashed": True})


# ---------------------------------------------------------------------------
# Microsoft 365: OneDrive y SharePoint (Graph, credenciales de aplicación)
# ---------------------------------------------------------------------------
GRAPH = "https://graph.microsoft.com/v1.0"
CHUNK = 320 * 1024 * 16  # 5 MiB, múltiplo de 320 KiB como exige Graph


class GraphBackend(_HttpBackend):
    trash = True

    def __init__(self, name, config, timeout=60, session=None, kind="onedrive"):
        super().__init__(name, config, timeout, session)
        self.kind = kind
        for key in ("tenant_id", "client_id", "client_secret"):
            if not config.get(key):
                raise CloudError("NOT_CONFIGURED", f"El remoto {kind} '{name}' necesita MS_TENANT_ID, MS_CLIENT_ID y MS_CLIENT_SECRET.")
        if kind == "onedrive" and not config.get("user"):
            raise CloudError("NOT_CONFIGURED", "OneDrive necesita el usuario dueño de la unidad (MS_ONEDRIVE_USER).")
        if kind == "sharepoint" and not config.get("site"):
            raise CloudError("NOT_CONFIGURED", "SharePoint necesita el sitio (MS_SHAREPOINT_SITE, p. ej. "
                             "empresa.sharepoint.com:/sites/Finanzas).")
        self._drives: dict[str, str] = {}
        self._site_id: str | None = None

    def describe(self):
        extra = {"user": self.config.get("user")} if self.kind == "onedrive" else {"site": self.config.get("site")}
        return {**super().describe(), **extra}

    def token(self):
        if self._token and time.time() < self._token_until - 60:
            return self._token
        url = f"https://login.microsoftonline.com/{self.config['tenant_id']}/oauth2/v2.0/token"
        try:
            response = self.http.post(url, data={"grant_type": "client_credentials", "client_id": self.config["client_id"],
                                                 "client_secret": self.config["client_secret"],
                                                 "scope": "https://graph.microsoft.com/.default"}, timeout=self.timeout)
        except requests.RequestException as exc:
            raise _network(exc, "No se pudo pedir el token de Microsoft") from exc
        if response.status_code != 200:
            raise CloudError("AUTH", f"Microsoft rechazó las credenciales de la aplicación: {response.text[:200]}")
        body = response.json()
        self._token, self._token_until = body["access_token"], time.time() + int(body.get("expires_in", 3600))
        return self._token

    def _split(self, path: str) -> tuple[str, str]:
        """(drive_url, ruta dentro de la unidad). En SharePoint el primer tramo es la biblioteca."""
        path = norm_path(path)
        if self.kind == "onedrive":
            return f"{GRAPH}/users/{quote(self.config['user'])}/drive", path
        parts = [p for p in path.split("/") if p]
        if not parts:
            return "", "/"
        return self._library(parts[0]), "/" + "/".join(parts[1:])

    def _site(self) -> str:
        if self._site_id is None:
            site = self.config["site"].strip().removeprefix("https://")
            if ":" not in site and "/" in site:
                host, rest = site.split("/", 1)
                site = f"{host}:/{rest}"
            self._site_id = self.request("GET", f"{GRAPH}/sites/{site}")["id"]
        return self._site_id

    def _libraries(self) -> list[dict]:
        return self.request("GET", f"{GRAPH}/sites/{self._site()}/drives").get("value", [])

    def _library(self, name: str) -> str:
        if name not in self._drives:
            for drive in self._libraries():
                self._drives[drive["name"]] = f"{GRAPH}/drives/{drive['id']}"
                web = (drive.get("webUrl") or "").rstrip("/").rsplit("/", 1)[-1]
                self._drives.setdefault(requests.utils.unquote(web), f"{GRAPH}/drives/{drive['id']}")
        if name not in self._drives:
            raise CloudError("NOT_FOUND", f"No existe la biblioteca '{name}' en el sitio. Bibliotecas: "
                             + ", ".join(sorted(d["name"] for d in self._libraries()))[:300])
        return self._drives[name]

    @staticmethod
    def _item_url(drive: str, inner: str) -> str:
        return f"{drive}/root" if inner == "/" else f"{drive}/root:{quote(inner)}:"

    def _entry(self, item: dict, path: str) -> Entry:
        folder = "folder" in item
        return Entry(name=item.get("name", ""), path=path, type="folder" if folder else "file",
                     size=None if folder else item.get("size"), modified=item.get("lastModifiedDateTime"),
                     id=item.get("id"), url=item.get("webUrl"),
                     extra={"drive_id": (item.get("parentReference") or {}).get("driveId")})

    def stat(self, path):
        path = norm_path(path)
        drive, inner = self._split(path)
        if not drive:
            return Entry(name="/", path="/", type="folder")
        try:
            return self._entry(self.request("GET", self._item_url(drive, inner)), path)
        except CloudError as exc:
            if exc.code == "NOT_FOUND":
                return None
            raise

    def list(self, path):
        path = norm_path(path)
        drive, inner = self._split(path)
        if not drive:  # raíz de SharePoint: las bibliotecas
            return [Entry(name=d["name"], path="/" + d["name"], type="folder", id=d["id"], url=d.get("webUrl"))
                    for d in self._libraries()]
        url = f"{self._item_url(drive, inner)}/children" if inner != "/" else f"{drive}/root/children"
        out, params = [], {"$top": 999}
        while url:
            body = self.request("GET", url, params=params)
            out += [self._entry(item, posixpath.join(path, item["name"])) for item in body.get("value", [])]
            url, params = body.get("@odata.nextLink"), None
        return out

    def download(self, path, local):
        drive, inner = self._split(path)
        response = self.request("GET", f"{self._item_url(drive, inner)}/content", raw=True, stream=True)
        with open(local, "wb") as handle:
            for chunk in response.iter_content(1 << 20):
                handle.write(chunk)

    def upload(self, local, path, overwrite):
        path = norm_path(path)
        drive, inner = self._split(path)
        if not drive or inner == "/":
            raise CloudError("VALIDATION", "Indica la ruta completa del archivo de destino.")
        behavior = "replace" if overwrite else "fail"
        size = Path(local).stat().st_size
        if size <= 4 * 1024 * 1024:
            with open(local, "rb") as handle:
                body = self.request("PUT", f"{self._item_url(drive, inner)}/content",
                                    params={"@microsoft.graph.conflictBehavior": behavior}, data=handle.read())
            return self._entry(body, path)
        session = self.request("POST", f"{self._item_url(drive, inner)}/createUploadSession",
                               json={"item": {"@microsoft.graph.conflictBehavior": behavior}})
        url, body = session["uploadUrl"], {}
        with open(local, "rb") as handle:
            offset = 0
            while offset < size:
                chunk = handle.read(CHUNK)
                end = offset + len(chunk) - 1
                body = self.request("PUT", url, auth=False, data=chunk, ok=(200, 201, 202),
                                    headers={"Content-Range": f"bytes {offset}-{end}/{size}", "Content-Length": str(len(chunk))})
                offset = end + 1
        return self._entry(body, path)

    def mkdir(self, path):
        path = norm_path(path)
        drive, inner = self._split(path)
        current, parent_url = "", f"{drive}/root"
        item = None
        for part in [x for x in inner.split("/") if x]:
            current += "/" + part
            try:
                item = self.request("GET", self._item_url(drive, current))
            except CloudError as exc:
                if exc.code != "NOT_FOUND":
                    raise
                item = self.request("POST", f"{parent_url}/children",
                                    json={"name": part, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"})
            parent_url = f"{drive}/items/{item['id']}"
        return self._entry(item or {"name": "/", "folder": {}}, path)

    def move(self, src, dst):
        source = self.stat(src)
        if source is None:
            raise CloudError("NOT_FOUND", f"No existe {src}")
        if self.stat(dst) is not None:
            raise CloudError("EXISTS", f"Ya existe {dst}")
        drive, inner = self._split(src)
        target_drive, target_inner = self._split(dst)
        if target_drive != drive:
            raise CloudError("UNSUPPORTED", "Mover entre bibliotecas distintas: descarga y vuelve a subir.")
        parent = self.request("GET", self._item_url(drive, posixpath.dirname(target_inner) or "/"))
        body = self.request("PATCH", f"{drive}/items/{source.id}",
                            json={"parentReference": {"id": parent["id"]}, "name": posixpath.basename(target_inner)})
        return self._entry(body, norm_path(dst))

    def delete(self, path):
        entry = self.stat(path)
        if entry is None:
            raise CloudError("NOT_FOUND", f"No existe {path}")
        drive, _ = self._split(path)
        self.request("DELETE", f"{drive}/items/{entry.id}")


def match(entry: Entry, pattern: str | None) -> bool:
    return not pattern or fnmatch.fnmatch(entry.name.casefold(), pattern.casefold())
