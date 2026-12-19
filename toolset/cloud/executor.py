"""Herramientas de archivos remotos para el agente ``cloud``.

Remotos y rutas
---------------
Cada herramienta recibe rutas ``remoto:/carpeta/archivo``. Los remotos por defecto salen de .env:

- ``sftp``       CLOUD_SFTP_HOST, CLOUD_SFTP_USERNAME, CLOUD_SFTP_PASSWORD o CLOUD_SFTP_KEY_PATH, ...
- ``ftp``        CLOUD_FTP_HOST, CLOUD_FTP_USERNAME, CLOUD_FTP_PASSWORD, CLOUD_FTP_TLS (FTPS por defecto)
- ``gdrive``     GDRIVE_SERVICE_ACCOUNT_FILE (JSON) o GDRIVE_CLIENT_ID/SECRET/REFRESH_TOKEN; GDRIVE_ROOT_FOLDER_ID
- ``onedrive``   MS_TENANT_ID, MS_CLIENT_ID, MS_CLIENT_SECRET, MS_ONEDRIVE_USER
- ``sharepoint`` las mismas MS_* y MS_SHAREPOINT_SITE (el primer tramo de la ruta es la biblioteca)

``configurable.cloud.remotes`` añade otros con nombre propio, p. ej.
``{"nas": {"type": "sftp", "env_prefix": "NAS"}}`` (lee NAS_HOST, NAS_PASSWORD...) o
``{"drive_sync": {"type": "local", "root": "~/Library/CloudStorage/GoogleDrive-.../Mi unidad"}}``.
Los secretos nunca van en la configuración: solo nombres de variables (``*_ref: env:NOMBRE``).

Herramienta → efecto:
- cloud_status, cloud_list                     → "observe"
- cloud_download, cloud_mkdir                  → "idempotent" (descargar a disco local; crear carpeta)
- cloud_upload, cloud_move, cloud_delete       → "effect" (cambian el almacenamiento remoto)

Reglas deterministas:
- Subir un archivo que ya está igual en el destino no lo vuelve a subir (already_present); si existe
  y es distinto, solo se reemplaza con overwrite=true.
- Descargar no pisa un archivo local distinto: usa un nombre libre (x_2.ext).
- Borrar exige que la ruta aparezca en el encargo (o configurable.cloud.allow_delete=true) y va a la
  papelera cuando el servicio la tiene.
- Fallos de red puntuales se reintentan reconectando (max_retries).
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import posixpath
import re
import tempfile
import threading
import time
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from toolset import secret_refs
from .backends import (Backend, CloudError, DriveBackend, Entry, FtpBackend, GraphBackend, LocalBackend,
                       SftpBackend, match, norm_path)

Effect = Literal["observe", "idempotent", "effect"]
ROOT = Path(__file__).resolve().parents[2]
TYPES = ("local", "sftp", "ftp", "gdrive", "onedrive", "sharepoint")
COMPARE_LIMIT = 50 * 1024 * 1024

# Campos de cada tipo y variable de entorno por defecto (prefijo + campo en mayúsculas si no se indica).
FIELDS: dict[str, tuple[str, ...]] = {
    "local": ("root",),
    "sftp": ("host", "port", "username", "password", "key_path", "key_passphrase", "host_key", "root"),
    "ftp": ("host", "port", "username", "password", "tls", "root"),
    "gdrive": ("service_account_file", "subject", "client_id", "client_secret", "refresh_token", "root_folder_id"),
    "onedrive": ("tenant_id", "client_id", "client_secret", "user"),
    "sharepoint": ("tenant_id", "client_id", "client_secret", "site"),
}
SECRET_FIELDS = {"password", "key_passphrase", "client_secret", "refresh_token"}
DEFAULT_REMOTES: dict[str, dict] = {
    "sftp": {"type": "sftp", "env_prefix": "CLOUD_SFTP"},
    "ftp": {"type": "ftp", "env_prefix": "CLOUD_FTP"},
    "gdrive": {"type": "gdrive", "env_prefix": "GDRIVE"},
    "onedrive": {"type": "onedrive", "env_prefix": "MS", "env": {"user": "MS_ONEDRIVE_USER"}},
    "sharepoint": {"type": "sharepoint", "env_prefix": "MS", "env": {"site": "MS_SHAREPOINT_SITE"}},
}
# Lo mínimo para considerar un remoto por defecto «configurado».
REQUIRED = {"sftp": ("host",), "ftp": ("host",), "gdrive": (), "onedrive": ("tenant_id", "user"),
            "sharepoint": ("tenant_id", "site"), "local": ("root",)}


class CloudSettings(BaseModel):
    """configurable.cloud."""
    model_config = ConfigDict(extra="forbid")

    remotes: dict[str, dict] = Field(default_factory=dict, description="Remotos adicionales por nombre.")
    default_remote: str | None = None
    download_dir: str | None = None
    state_dir: str | None = None
    timeout_seconds: float = Field(60, gt=0, le=600)
    max_retries: int = Field(2, ge=0, le=6)
    allow_delete: bool = Field(False, description="Permite borrar aunque la ruta no aparezca en el encargo.")
    max_list: int = Field(2000, ge=1, le=20000)


def _encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _md5(path: Path) -> str:
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _norm_text(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", text).casefold()


def free_name(path: Path) -> Path:
    if not path.exists():
        return path
    for n in range(2, 10000):
        candidate = path.with_name(f"{path.stem}_{n}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise CloudError("FILESYSTEM", f"No hay nombre libre para {path}")


# ---------------------------------------------------------------------------
# Argumentos
# ---------------------------------------------------------------------------
class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StatusArgs(_Args):
    remote: str | None = Field(None, description="Remoto a comprobar; vacío = todos los configurados.")


class ListArgs(_Args):
    path: str = Field(description="remoto:/carpeta (p. ej. 'gdrive:/Facturas/2026' o 'sftp:/entrada').")
    recursive: bool = False
    pattern: str | None = Field(None, description="Filtro por nombre con comodines: '*.xlsx', 'factura_*'.")
    modified_since: str | None = Field(None, description="Solo modificados desde esta fecha (AAAA-MM-DD).")
    files_only: bool = False
    limit: int = Field(200, ge=1, le=5000)


class DownloadArgs(_Args):
    path: str = Field(description="remoto:/archivo, o remoto:/carpeta para bajar sus archivos (con pattern).")
    dest_dir: str | None = Field(None, description="Carpeta local de destino; vacío = outputs/cloud.")
    pattern: str | None = Field(None, description="Con una carpeta: filtro por nombre ('*.pdf').")
    recursive: bool = Field(False, description="Con una carpeta: incluir subcarpetas (conserva la estructura).")
    modified_since: str | None = Field(None, description="Con una carpeta: solo modificados desde AAAA-MM-DD.")
    overwrite: bool = Field(False, description="Reemplazar un archivo local distinto con el mismo nombre.")


class UploadArgs(_Args):
    local_paths: list[str] = Field(min_length=1, description="Archivos locales (admite comodines: '/ruta/*.pdf').")
    remote_path: str = Field(description="remoto:/carpeta/ (termina en /) o remoto:/carpeta/nombre.ext con un solo archivo.")
    overwrite: bool = Field(False, description="Reemplazar el archivo remoto si existe y es distinto.")
    create_folders: bool = Field(True, description="Crear la carpeta de destino si no existe.")


class PathArgs(_Args):
    path: str = Field(description="remoto:/ruta")


class MoveArgs(_Args):
    source: str = Field(description="remoto:/ruta de origen")
    destination: str = Field(description="remoto:/ruta de destino (mismo remoto; incluye el nombre final).")


# ---------------------------------------------------------------------------
# Ejecutor
# ---------------------------------------------------------------------------
class CloudExecutor:
    def __init__(self, *, settings: dict | CloudSettings | None = None, environ: dict | None = None,
                 backends: dict[str, Backend] | None = None):
        self.settings = settings if isinstance(settings, CloudSettings) else CloudSettings(**(settings or {}))
        self.environ = os.environ if environ is None else environ
        self.lock = threading.RLock()
        self._backends: dict[str, Backend] = dict(backends or {})
        self._injected = set(self._backends)
        self._closed = False
        self._effects: list[dict] = []
        self._task_text = ""
        self.state_dir = Path(self.settings.state_dir or ROOT / ".rpa" / "cloud").expanduser()
        self.sleep: Callable[[float], None] = time.sleep
        self.tools = self._build_tools()

    # -- remotos ---------------------------------------------------------------
    def _env(self, name: str) -> str | None:
        value = self.environ.get(name)
        return value.strip() if isinstance(value, str) and value.strip() else None

    def _resolve_ref(self, value: str) -> str | None:
        if value.startswith("env:"):
            return self._env(value[4:])
        if value.startswith("secret:"):
            return secret_refs.resolve(value)
        raise CloudError("NOT_CONFIGURED", "Las referencias de secretos deben empezar por env: o secret:")

    def remote_definitions(self) -> dict[str, dict]:
        definitions = {name: dict(spec) for name, spec in DEFAULT_REMOTES.items()}
        for name, spec in self.settings.remotes.items():
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_\-]{0,40}", name):
                raise CloudError("NOT_CONFIGURED", f"Nombre de remoto no válido: {name}")
            if spec.get("type") not in TYPES:
                raise CloudError("NOT_CONFIGURED", f"El remoto '{name}' necesita type: {', '.join(TYPES)}")
            definitions[name] = dict(spec)
        return definitions

    def remote_config(self, name: str, spec: dict) -> dict:
        kind = spec["type"]
        config: dict[str, Any] = {}
        prefix = spec.get("env_prefix")
        env_names = dict(spec.get("env") or {})
        for field in FIELDS[kind]:
            if field in spec and field not in SECRET_FIELDS:
                config[field] = spec[field]
            elif f"{field}_ref" in spec:
                config[field] = self._resolve_ref(str(spec[f"{field}_ref"]))
            elif field in spec and field in SECRET_FIELDS:
                raise CloudError("NOT_CONFIGURED", f"El remoto '{name}': {field} no puede ir en la configuración; "
                                 f"usa {field}_ref: 'env:NOMBRE' y guarda el valor en .env.")
            else:
                env_name = env_names.get(field) or (f"{prefix}_{field.upper()}" if prefix else None)
                if env_name and self._env(env_name):
                    config[field] = self._env(env_name)
        return config

    def configured(self) -> dict[str, dict]:
        """{nombre: {type, configured, missing}} sin conectar."""
        out = {}
        for name, spec in self.remote_definitions().items():
            config = self.remote_config(name, spec)
            kind = spec["type"]
            missing = [f for f in REQUIRED.get(kind, ()) if not config.get(f)]
            if kind == "gdrive" and not (config.get("service_account_file") or config.get("refresh_token")):
                missing.append("service_account_file o refresh_token")
            if kind in {"onedrive", "sharepoint"} and not (config.get("client_id") and config.get("client_secret")):
                missing.append("client_id y client_secret")
            if kind == "sftp" and not (config.get("password") or config.get("key_path")):
                missing.append("password o key_path")
            explicit = name in self.settings.remotes or name in self._injected
            if missing and not explicit and not any(config.values()):
                continue  # remoto por defecto sin nada en .env: no se lista
            out[name] = {"type": kind, "configured": not missing, "missing": missing}
        for name, backend in self._backends.items():
            out.setdefault(name, {"type": backend.kind, "configured": True, "missing": []})
        return out

    def backend(self, name: str) -> Backend:
        with self.lock:
            if name in self._backends:
                return self._backends[name]
            definitions = self.remote_definitions()
            if name not in definitions:
                known = ", ".join(sorted(self.configured())) or "ninguno"
                raise CloudError("NOT_CONFIGURED", f"Remoto desconocido '{name}'. Configurados: {known}.",
                                 next="Usa uno de los remotos configurados o pide al usuario que lo configure "
                                      "en la web (Conexiones).")
            spec = definitions[name]
            config = self.remote_config(name, spec)
            kind, timeout = spec["type"], self.settings.timeout_seconds
            if kind == "local":
                backend = LocalBackend(name, config, timeout)
            elif kind == "sftp":
                backend = SftpBackend(name, config, timeout, known_hosts=self.state_dir / "known_hosts")
            elif kind == "ftp":
                backend = FtpBackend(name, config, timeout)
            elif kind == "gdrive":
                backend = DriveBackend(name, config, timeout)
            else:
                backend = GraphBackend(name, config, timeout, kind=kind)
            self._backends[name] = backend
            return backend

    def split(self, target: str) -> tuple[Backend, str]:
        target = (target or "").strip()
        match_ = re.match(r"^([A-Za-z][A-Za-z0-9_\-]{0,40}):(.*)$", target)
        if match_ and not re.match(r"^[A-Za-z]:[\\/]", target):
            name, path = match_.group(1), match_.group(2) or "/"
        else:
            configured = [n for n, info in self.configured().items() if info["configured"]]
            name = self.settings.default_remote or (configured[0] if len(configured) == 1 else None)
            if not name:
                raise CloudError("VALIDATION", f"Indica el remoto en la ruta ('remoto:/carpeta'): {target!r}. "
                                 f"Remotos: {', '.join(configured) or 'ninguno configurado'}.")
            path = target
        return self.backend(name), norm_path(path)

    @staticmethod
    def _label(backend: Backend, path: str) -> str:
        return f"{backend.name}:{path}"

    def _retry(self, backend: Backend, fn: Callable[[], Any]) -> Any:
        for attempt in range(self.settings.max_retries + 1):
            try:
                return fn()
            except CloudError as exc:
                if not exc.retryable or attempt >= self.settings.max_retries:
                    raise
                backend.close()
                self.sleep(min(30.0, 2.0 * (2 ** attempt)))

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
            for backend in self._backends.values():
                try:
                    backend.close()
                except Exception:
                    pass

    def download_dir(self) -> Path:
        configured = self.settings.download_dir or self._env("CLOUD_DOWNLOAD_DIR")
        return Path(configured).expanduser() if configured else ROOT / "outputs" / "cloud"

    # -- herramientas ---------------------------------------------------------------
    def status(self, remote: str | None = None) -> dict:
        known = self.configured()
        names = [remote] if remote else [n for n, info in known.items() if info["configured"]]
        results = []
        for name in names:
            info = known.get(name, {"type": None, "configured": False, "missing": ["remoto desconocido"]})
            row = {"remote": name, **info}
            if info.get("configured"):
                try:
                    backend = self.backend(name)
                    row.update(backend.describe())
                    self._retry(backend, backend.check)
                    row["connected"] = True
                except CloudError as exc:
                    row.update(connected=False, error=exc.to_dict())
            results.append(row)
        listed = {r["remote"] for r in results}
        results += [{"remote": n, **i} for n, i in known.items() if n not in listed]
        return {"remotes": results, "download_dir": str(self.download_dir()),
                "path_format": "remoto:/carpeta/archivo"}

    def _walk(self, backend: Backend, path: str, recursive: bool, limit: int) -> list[Entry]:
        out, queue, depth = [], [(path, 0)], 0
        while queue and len(out) < limit:
            folder, depth = queue.pop(0)
            for entry in self._retry(backend, lambda f=folder: backend.list(f)):
                out.append(entry)
                if recursive and entry.type == "folder" and depth < 12:
                    queue.append((entry.path, depth + 1))
        return out

    @staticmethod
    def _since(entry: Entry, since: str | None) -> bool:
        if not since:
            return True
        try:
            limit = date.fromisoformat(since.strip()[:10])
        except ValueError as exc:
            raise CloudError("VALIDATION", f"Fecha no válida '{since}': usa AAAA-MM-DD.") from exc
        if not entry.modified:
            return True
        try:
            return datetime.fromisoformat(entry.modified.replace("Z", "+00:00")).date() >= limit
        except ValueError:
            return True

    def list(self, path: str, recursive: bool = False, pattern: str | None = None, modified_since: str | None = None,
             files_only: bool = False, limit: int = 200) -> dict:
        backend, folder = self.split(path)
        entry = self._retry(backend, lambda: backend.stat(folder))
        if entry is None:
            raise CloudError("NOT_FOUND", f"No existe {self._label(backend, folder)}",
                             next="Lista la carpeta superior para ver los nombres exactos.")
        if entry.type == "file":
            return {"path": self._label(backend, folder), "entries": [entry.public()], "matched": 1, "truncated": False}
        found = self._walk(backend, folder, recursive, self.settings.max_list)
        rows = [e for e in found if match(e, pattern) and self._since(e, modified_since)
                and (not files_only or e.type == "file")]
        return {"path": self._label(backend, folder), "matched": len(rows), "truncated": len(rows) > limit
                or len(found) >= self.settings.max_list,
                "entries": [{**e.public(), "remote_path": self._label(backend, e.path)} for e in rows[:limit]]}

    def _fetch(self, backend: Backend, entry: Entry, dest: Path, overwrite: bool) -> dict:
        suffix = backend.export_suffix(entry) if isinstance(backend, DriveBackend) else None
        target = dest / (entry.name + (suffix if suffix and not entry.name.lower().endswith(suffix) else ""))
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, tmp_name = tempfile.mkstemp(prefix=".cloud-", dir=str(target.parent))
        os.close(handle)
        tmp = Path(tmp_name)
        try:
            self._retry(backend, lambda: backend.download(entry.path, tmp))
            digest = _sha256(tmp)
            status = "downloaded"
            if target.exists():
                if _sha256(target) == digest:
                    tmp.unlink()
                    return {"remote": self._label(backend, entry.path), "path": str(target), "size": target.stat().st_size,
                            "sha256": digest, "status": "already_present"}
                if not overwrite:
                    target = free_name(target)
                    status = "downloaded_new_name"
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                tmp.unlink()
        return {"remote": self._label(backend, entry.path), "path": str(target), "size": target.stat().st_size,
                "sha256": digest, "status": status}

    def download(self, path: str, dest_dir: str | None = None, pattern: str | None = None, recursive: bool = False,
                 modified_since: str | None = None, overwrite: bool = False) -> dict:
        backend, remote = self.split(path)
        entry = self._retry(backend, lambda: backend.stat(remote))
        if entry is None:
            raise CloudError("NOT_FOUND", f"No existe {self._label(backend, remote)}",
                             next="Usa cloud_list en la carpeta superior para ver los nombres exactos.")
        dest = Path(dest_dir).expanduser() if dest_dir else self.download_dir()
        dest = dest if dest.is_absolute() else ROOT / dest
        if entry.type == "file":
            return {"files": [self._fetch(backend, entry, dest, overwrite)], "count": 1}
        entries = [e for e in self._walk(backend, remote, recursive, self.settings.max_list)
                   if e.type == "file" and match(e, pattern) and self._since(e, modified_since)]
        files, errors = [], []
        for item in entries:
            relative = posixpath.relpath(posixpath.dirname(item.path), remote)
            folder = dest if relative in (".", "") else dest / relative
            try:
                files.append(self._fetch(backend, item, folder, overwrite))
            except CloudError as exc:
                errors.append({"remote": self._label(backend, item.path), **exc.to_dict()})
        result = {"files": files, "count": len(files)}
        if errors:
            result["errors"] = errors
        return result

    def _same(self, backend: Backend, entry: Entry, local: Path) -> bool:
        size = local.stat().st_size
        if entry.size is not None and entry.size != size:
            return False
        if entry.md5:
            return entry.md5 == _md5(local)
        if size > COMPARE_LIMIT:
            return entry.size == size
        handle, tmp_name = tempfile.mkstemp(prefix=".cloud-cmp-")
        os.close(handle)
        tmp = Path(tmp_name)
        try:
            self._retry(backend, lambda: backend.download(entry.path, tmp))
            return _sha256(tmp) == _sha256(local)
        finally:
            tmp.unlink(missing_ok=True)

    def _local_files(self, items: list[str]) -> list[Path]:
        files: list[Path] = []
        for item in items:
            raw = os.path.expanduser(str(item))
            raw = raw if os.path.isabs(raw) else str(ROOT / raw)
            found = sorted(glob.glob(raw)) if any(ch in raw for ch in "*?[") else [raw]
            if not found:
                raise CloudError("VALIDATION", f"Ningún archivo local coincide con {item}")
            for path in map(Path, found):
                if not path.is_file():
                    raise CloudError("VALIDATION", f"No existe el archivo local {path}")
                files.append(path)
        return list(dict.fromkeys(files))

    def upload(self, local_paths: list[str], remote_path: str, overwrite: bool = False,
               create_folders: bool = True) -> dict:
        files = self._local_files(local_paths)
        backend, target = self.split(remote_path)
        as_folder = remote_path.rstrip().endswith("/") or len(files) > 1
        if not as_folder:
            existing = self._retry(backend, lambda: backend.stat(target))
            as_folder = existing is not None and existing.type == "folder"
        folder = target if as_folder else posixpath.dirname(target)
        if self._retry(backend, lambda: backend.stat(folder)) is None:
            if not create_folders:
                raise CloudError("NOT_FOUND", f"No existe la carpeta {self._label(backend, folder)}")
            self._retry(backend, lambda: backend.mkdir(folder))
        results, errors = [], []
        for local in files:
            dest = posixpath.join(folder, local.name) if as_folder else target
            label = self._label(backend, dest)
            try:
                current = self._retry(backend, lambda d=dest: backend.stat(d))
                if current is not None and current.type == "folder":
                    raise CloudError("EXISTS", f"{label} es una carpeta")
                if current is not None and self._same(backend, current, local):
                    results.append({"local": str(local), "remote": label, "status": "already_present",
                                    "size": local.stat().st_size, **({"url": current.url} if current.url else {})})
                    continue
                if current is not None and not overwrite:
                    raise CloudError("EXISTS", f"Ya existe {label} con otro contenido.",
                                     next="Usa overwrite=true solo si el encargo pide reemplazarlo; si no, súbelo con "
                                          "otro nombre.")
                entry = self._retry(backend, lambda d=dest, l=local, o=current is not None: backend.upload(l, d, o))
                row = {"local": str(local), "remote": label, "status": "replaced" if current else "uploaded",
                       "size": local.stat().st_size, "sha256": _sha256(local), **({"url": entry.url} if entry.url else {})}
                self._effect("cloud_upload", {"remote": label, "status": row["status"]})
                results.append(row)
            except CloudError as exc:
                errors.append({"local": str(local), "remote": label, **exc.to_dict()})
        if errors and not results:
            first = errors[0]
            raise CloudError(first["code"], first["message"], next=first.get("next"), details={"errors": errors})
        output = {"files": results, "count": len(results)}
        if errors:
            output["errors"] = errors
        return output

    def mkdir(self, path: str) -> dict:
        backend, folder = self.split(path)
        entry = self._retry(backend, lambda: backend.mkdir(folder))
        return {**entry.public(), "remote_path": self._label(backend, folder)}

    def _mentioned(self, backend: Backend, path: str) -> bool:
        text = _norm_text(self._task_text)
        candidates = {self._label(backend, path), path, path.lstrip("/"), posixpath.basename(path)}
        return any(_norm_text(c) in text for c in candidates if len(c) > 2)

    def move(self, source: str, destination: str) -> dict:
        backend, src = self.split(source)
        other, dst = self.split(destination)
        if other is not backend:
            raise CloudError("UNSUPPORTED", "Mover entre remotos distintos: descarga y vuelve a subir.")
        entry = self._retry(backend, lambda: backend.move(src, dst))
        self._effect("cloud_move", {"from": self._label(backend, src), "to": self._label(backend, dst)})
        return {**entry.public(), "remote_path": self._label(backend, dst), "from": self._label(backend, src)}

    def delete(self, path: str) -> dict:
        backend, target = self.split(path)
        if target == "/":
            raise CloudError("POLICY", "No se borra la raíz de un remoto.")
        if not (self.settings.allow_delete or self._mentioned(backend, target)):
            raise CloudError("POLICY", "Solo se borran archivos o carpetas que el encargo nombra expresamente.",
                             next="No lo borres por otra vía; informa de ello.")
        self._retry(backend, lambda: backend.delete(target))
        self._effect("cloud_delete", {"remote": self._label(backend, target)})
        return {"deleted": self._label(backend, target), "to_trash": backend.trash}

    # -- registro LangChain ---------------------------------------------------------
    def _build_tools(self) -> list[StructuredTool]:
        specs: list[tuple[str, str, type[BaseModel], Callable, Effect]] = [
            ("cloud_status", "Lista los remotos configurados (sftp, ftp, gdrive, onedrive, sharepoint u otros con "
             "nombre) y comprueba la conexión. Las rutas se escriben 'remoto:/carpeta/archivo'.", StatusArgs,
             self.status, "observe"),
            ("cloud_list", "Lista una carpeta remota (o comprueba un archivo): nombre, tipo, tamaño, fecha y ruta. "
             "Filtra por comodín (pattern), fecha (modified_since) y solo archivos; recursive recorre subcarpetas.",
             ListArgs, self.list, "observe"),
            ("cloud_download", "Descarga un archivo remoto, o los archivos de una carpeta que cumplan el filtro, a una "
             "carpeta local. Devuelve rutas locales, tamaño y sha256. Los documentos nativos de Google se exportan "
             "a .xlsx/.docx/.pptx. No pisa archivos locales distintos (usa nombre libre).", DownloadArgs,
             self.download, "idempotent"),
            ("cloud_upload", "Sube archivos locales a una carpeta remota (o a una ruta con nombre si es uno solo). Si "
             "el archivo ya está igual en destino no se repite (already_present); si existe distinto solo se "
             "reemplaza con overwrite=true.", UploadArgs, self.upload, "effect"),
            ("cloud_mkdir", "Crea una carpeta remota (y sus carpetas superiores). Si ya existe no hace nada.",
             PathArgs, self.mkdir, "idempotent"),
            ("cloud_move", "Mueve o renombra un archivo o carpeta dentro del mismo remoto.", MoveArgs, self.move,
             "effect"),
            ("cloud_delete", "Borra un archivo o una carpeta vacía (a la papelera en Drive/OneDrive/SharePoint). Solo "
             "si el encargo pide borrar esa ruta.", PathArgs, self.delete, "effect"),
        ]
        self.effects = {name: effect for name, _d, _a, _f, effect in specs}
        return [self._tool(name, description, args, function) for name, description, args, function, _e in specs]

    def _tool(self, name: str, description: str, args: type[BaseModel], function: Callable) -> StructuredTool:
        def run(**values):
            try:
                data = function(**values)
            except CloudError as exc:
                return secret_refs.redact_env(_encode({"ok": False, "error": exc.to_dict()}), self.environ)
            except KeyError as exc:
                return _encode({"ok": False, "error": {"code": "SECRET_REF", "message": str(exc)}})
            except OSError as exc:
                return secret_refs.redact_env(_encode({"ok": False, "error": {"code": "FILESYSTEM",
                                                                               "message": str(exc)[:300]}}), self.environ)
            except Exception as exc:  # un fallo inesperado nunca tumba al agente: se devuelve como error
                return secret_refs.redact_env(_encode({"ok": False, "error": {
                    "code": "INTERNAL", "message": f"{type(exc).__name__}: {str(exc)[:300]}"}}), self.environ)
            return secret_refs.redact_env(_encode({"ok": True, "data": data}), self.environ)
        return StructuredTool.from_function(func=run, name=name, description=description, args_schema=args)

    def invoke(self, name: str, values: dict | None = None) -> dict:
        tool = next(tool for tool in self.tools if tool.name == name)
        return json.loads(tool.invoke(values or {}))
