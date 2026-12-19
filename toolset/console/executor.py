"""Herramientas de Robot Console: reproducen las funciones de robot-manager para el agente.

Mapa robot-manager → herramienta:
- OrchestratorAPI (url, token, RobotId, ExecutionId, params) → configuración + console_status
- Log.log/debug/trace/system_exception/business_exception    → console_log, console_report_exception
- Bot.create_queue / find_queue_by_id / find_queues_by_name    → console_create_queue, console_get_queue,
                                                                 console_find_queues
- Queue.create_item / get_next_item / set_retry_times          → console_add_items, console_take_items
- Item.set_item_as_working/ok/fail/pending                     → console_set_item_status
- Asset.get_assets / get_asset_by_name / get_asset_by_id       → console_list_assets, console_get_asset
- Bot.save_file_from_console (parámetros "nombre,base64")      → console_get_params, console_save_param_file
- runner set_status (fin de ejecución)                          → console_set_execution_status
- API de robots (RobotId, formulario de parámetros)            → console_list_robots, console_get_robot

Cada herramienta declara su efecto ("observe", "idempotent", "effect", "log"). Si una tarea
falla después de entregar acciones "effect" (crear colas o items, reservar items), el agente
marca el fallo con external_effect=true para que el motor no la repita a ciegas.
Los secretos de los assets nunca llegan al modelo: se entregan como referencias secret:...
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import random
import re
import string
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from toolset import secret_refs
from .client import ConsoleClient, ConsoleError

Effect = Literal["observe", "idempotent", "effect", "log"]
ROOT = Path(__file__).resolve().parents[2]
LOG_TYPES = {"log": "log", "info": "log", "warning": "log", "debug": "debug", "trace": "trace",
             "syex": "syex", "system_exception": "syex", "byex": "byex", "business_exception": "byex"}
ITEM_STATUSES = ("pending", "working", "ok", "fail")
EXECUTION_STATUSES = ("working", "ok", "fail", "paused", "stopped", "pending")
_ID_CHARS = string.ascii_uppercase + string.digits
_BASE64_FILE = re.compile(r"^\s*([^,\s][^,]*?)\s*,\s*(?:data:[^;,]*;base64,)?([A-Za-z0-9+/=\s]{8,})\s*$", re.S)


class ConsoleSettings(BaseModel):
    """configurable.console. El token nunca va aquí: se indica dónde leerlo (token_ref)."""
    model_config = ConfigDict(extra="forbid")

    url: str | None = None
    token_ref: str = Field("env:ROBOT_CONSOLE_TOKEN", description="env:NOMBRE, keyring:servicio/usuario o secret:...")
    robot_id: str | None = None
    execution_id: str | None = None
    params: dict[str, Any] | None = None
    timeout_seconds: float = Field(20, gt=0, le=300)
    max_retries: int = Field(2, ge=0, le=6)
    files_dir: str | None = None
    state_dir: str | None = None
    secret_asset_types: list[str] = Field(default_factory=lambda: [
        "credential", "credentials", "secret", "password", "token", "api_key", "apikey", "key"])


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _new_id(size: int) -> str:
    return "".join(random.SystemRandom().choice(_ID_CHARS) for _ in range(size))


def _encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def to_console_data(data: dict) -> dict[str, list[str]]:
    """La consola guarda cada clave como lista de textos ({"KEY": [v1, v2]})."""
    result: dict[str, list[str]] = {}
    for key, value in data.items():
        values = value if isinstance(value, list) else [value]
        texts = []
        for item in values:
            if item is None or item == "":
                continue
            texts.append(item if isinstance(item, str) else
                         json.dumps(item, ensure_ascii=False) if isinstance(item, (dict, list)) else str(item))
        if texts:
            result[str(key)[:255]] = texts
    return result


def from_console_data(data: Any) -> Any:
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return data
    if not isinstance(data, dict):
        return data
    return {key: value[0] if isinstance(value, list) and len(value) == 1 else value
            for key, value in data.items()}


def _norm(value: Any) -> str:
    """Comparación robusta: sin mayúsculas, acentos, espacios ni separadores."""
    import unicodedata
    text = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode()
    return re.sub(r"[\s_\-.]+", "", text).casefold()


def _identity(data: dict, fields: list[str]) -> str:
    """Clave de duplicado: busca cada campo sin distinguir mayúsculas ni separadores."""
    by_name = {_norm(key): value for key, value in data.items()}
    return _encode([_norm(by_name.get(_norm(field), "")) for field in fields])


# ---------------------------------------------------------------------------
# Esquemas de argumentos
# ---------------------------------------------------------------------------
class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoArgs(_Args):
    pass


class LogArgs(_Args):
    message: str = Field(min_length=1, description="Texto del log (hasta 10000 caracteres).")
    level: Literal["log", "info", "warning", "debug", "trace", "system_exception", "business_exception"] = "log"
    execution_id: str | None = Field(None, description="Solo si es otra ejecución distinta de la actual.")


class ExceptionArgs(_Args):
    kind: Literal["business", "system"] = Field(description="business: regla de negocio (dato inválido, "
                                                "cliente inexistente); system: fallo técnico.")
    message: str = Field(min_length=1)
    details: list[str] = Field(default_factory=list, max_length=50, description="Líneas extra (traza, contexto).")
    execution_failed: bool = Field(False, description="True si la ejecución termina por este error "
                                   "(añade la marca [Execution Failed] como robot-manager).")


class CreateQueueArgs(_Args):
    name: str = Field(min_length=1, max_length=50)
    robot_id: str | None = Field(None, description="Robot dueño de la cola; por defecto el de la ejecución.")
    reuse_existing: bool = Field(True, description="Reutilizar una cola con el mismo nombre y robot ya creada.")


class QueueIdArgs(_Args):
    queue_id: str = Field(min_length=1, max_length=16)


class FindQueuesArgs(_Args):
    name: str = Field(min_length=1)


class AddItemsArgs(_Args):
    queue_id: str = Field(min_length=1, max_length=16)
    items: list[dict[str, Any]] = Field(min_length=1, max_length=1000, description="Un objeto por item. Para "
                                        "listas grandes de entradas usa {\"$input\": nombre}.")
    unique_by: list[str] = Field(default_factory=list, description="Campos que identifican un item; los que "
                                 "ya estén en la cola con esos valores no se vuelven a añadir.")


class ListItemsArgs(_Args):
    queue_id: str = Field(min_length=1, max_length=16)
    status: Literal["pending", "working", "ok", "fail"] | None = None
    limit: int = Field(50, ge=1, le=500)
    offset: int = Field(0, ge=0)


class TakeItemsArgs(_Args):
    queue_id: str = Field(min_length=1, max_length=16)
    max_items: int = Field(1, ge=1, le=500, description="Cuántos items pendientes reservar (pasan a working).")
    retry_failed_times: int = Field(0, ge=0, le=10, description="Volver a tomar items en fail hasta este "
                                    "número de reintentos por item (set_retry_times de robot-manager).")


class SetItemStatusArgs(_Args):
    item_ids: list[str] = Field(min_length=1, max_length=500)
    status: Literal["pending", "working", "ok", "fail"]
    reason: str | None = Field(None, description="Motivo; con fail se registra como excepción de negocio.")


class ItemIdArgs(_Args):
    item_id: str = Field(min_length=1, max_length=24)


class AssetArgs(_Args):
    name: str | None = Field(None, description="Nombre del asset.")
    asset_id: str | None = Field(None, description="Id del asset (si no hay nombre).")


class RobotArgs(_Args):
    robot_id: str | None = Field(None, description="Por defecto, el robot de la ejecución.")


class ExecutionStatusArgs(_Args):
    status: Literal["working", "ok", "fail", "paused", "stopped", "pending"]
    execution_id: str | None = None


class SaveParamFileArgs(_Args):
    name: str = Field(min_length=1, description="Nombre del parámetro que contiene el archivo.")
    folder: str | None = Field(None, description="Carpeta destino; por defecto la de archivos de la consola.")
    overwrite: bool = False


# ---------------------------------------------------------------------------
class ConsoleExecutor:
    """Estado por ejecución: conexión, diario local y acciones con efecto entregadas."""

    def __init__(self, *, settings: dict | ConsoleSettings | None = None, client: ConsoleClient | None = None,
                 environ: dict | None = None):
        self.settings = settings if isinstance(settings, ConsoleSettings) else ConsoleSettings(**(settings or {}))
        self.environ = os.environ if environ is None else environ
        self._client = client
        self.lock = threading.RLock()
        self._closed = False
        self._effects: list[dict] = []
        self._listing_down_until = 0.0
        self.state_dir = Path(self.settings.state_dir or ROOT / ".rpa" / "console").expanduser()
        self.tools = self._build_tools()

    # -- configuración ------------------------------------------------------
    def _env(self, *names: str) -> str | None:
        for name in names:
            value = self.environ.get(name)
            if value:
                return value
        return None

    @property
    def url(self) -> str | None:
        return self.settings.url or self._env("ROBOT_CONSOLE_URL", "IBOTT_URL")

    @property
    def robot_id(self) -> str | None:
        return self.settings.robot_id or self._env("ROBOT_CONSOLE_ROBOT_ID")

    @property
    def execution_id(self) -> str | None:
        return self.settings.execution_id or self._env("ROBOT_CONSOLE_EXECUTION_ID")

    @property
    def params(self) -> dict:
        if self.settings.params is not None:
            return dict(self.settings.params)
        raw = self._env("ROBOT_CONSOLE_PARAMS")
        if not raw:
            return {}
        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    def _token(self) -> str | None:
        reference = self.settings.token_ref
        if reference.startswith("env:"):
            names = [reference[4:]] + (["IBOTT_TOKEN"] if reference == "env:ROBOT_CONSOLE_TOKEN" else [])
            return self._env(*names)
        if reference.startswith("secret:"):
            return secret_refs.resolve(reference)
        if reference.startswith("keyring:"):
            try:
                import keyring
            except ImportError as exc:
                raise ConsoleError("NOT_CONFIGURED", "token_ref keyring: requiere el paquete keyring") from exc
            service, _, user = reference[8:].partition("/")
            return keyring.get_password(service, user)
        raise ConsoleError("NOT_CONFIGURED", "token_ref debe empezar por env:, keyring: o secret:")

    def client(self) -> ConsoleClient:
        with self.lock:
            if self._client is None:
                url, token = self.url, self._token()
                if not url or not token:
                    missing = [name for name, value in (("URL", url), ("token", token)) if not value]
                    raise ConsoleError("NOT_CONFIGURED", f"Falta {' y '.join(missing)} de Robot Console "
                                       "(ROBOT_CONSOLE_URL / ROBOT_CONSOLE_TOKEN o configurable.console)")
                self._client = ConsoleClient(url, token, timeout=self.settings.timeout_seconds,
                                             max_retries=self.settings.max_retries)
            return self._client

    # -- diario local -------------------------------------------------------
    def _journal_path(self) -> Path:
        return self.state_dir / "journal.json"

    def _journal(self) -> dict:
        path = self._journal_path()
        try:
            data = json.loads(path.read_text("utf-8")) if path.exists() else {}
        except (OSError, ValueError):
            data = {}
        for key in ("queues", "items", "attempts"):
            data.setdefault(key, {})
        return data

    def _save_journal(self, data: dict) -> None:
        path = self._journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, path)

    def _update_journal(self, update: Callable[[dict], None]) -> None:
        with self.lock:
            data = self._journal()
            update(data)
            self._save_journal(data)

    # -- seguimiento de efectos --------------------------------------------
    def begin_task(self) -> None:
        with self.lock:
            self._effects = []

    def delivered_effects(self) -> list[dict]:
        with self.lock:
            return list(self._effects)

    def _effect(self, tool: str, summary: dict) -> None:
        with self.lock:
            self._effects.append({"tool": tool, **summary})

    def close(self) -> None:
        self._closed = True

    # -- utilidades ---------------------------------------------------------
    def _require(self, value: str | None, what: str) -> str:
        if not value:
            raise ConsoleError("NOT_CONFIGURED", f"Falta {what}: indícalo en la llamada o configúralo "
                               "(ROBOT_CONSOLE_ROBOT_ID / ROBOT_CONSOLE_EXECUTION_ID o configurable.console)")
        return value

    def _item_view(self, raw: dict) -> dict:
        return {"item_id": raw.get("ItemId"), "status": raw.get("Status"), "data": from_console_data(raw.get("Data")),
                "queue_id": raw.get("QueueId"), "created": raw.get("CreationTime"),
                "resolved": raw.get("ResolutionTime")}

    def _fetch_items(self, queue_id: str, status: str | None) -> tuple[list[dict], list[str]]:
        """Items de la consola; si el listado falla, los del diario local con aviso."""
        params = {"QueueId": queue_id, **({"Status": status} if status else {})}
        try:
            if time.monotonic() < self._listing_down_until:
                raise ConsoleError("SERVER", "listado de items no disponible (fallo reciente)", status=500)
            raw = self.client().request("GET", "/api/items/", params=params)
        except ConsoleError as exc:
            if exc.code not in {"SERVER", "NOT_FOUND", "NETWORK"}:
                raise
            # Evita repetir reintentos lentos contra un listado que acaba de fallar.
            self._listing_down_until = max(self._listing_down_until, time.monotonic() + 300)
            journal = self._journal()
            items = [{"item_id": item_id, "queue_id": entry["queue_id"], "status": entry.get("status"),
                      "data": entry.get("data"), "created": entry.get("created")}
                     for item_id, entry in journal["items"].items()
                     if entry.get("queue_id") == queue_id and (status is None or entry.get("status") == status)]
            return items, [f"La consola no permite listar items ({exc.code} {exc.status or ''}). Se usan solo "
                           "los items que este agente creó o tocó (diario local): el listado puede estar "
                           "incompleto."]
        if not isinstance(raw, list):
            raise ConsoleError("SERVER", "Respuesta inesperada al listar items")
        items = [self._item_view(entry) for entry in raw if isinstance(entry, dict)]
        return [item for item in items if status is None or item["status"] == status], []

    def _put_status(self, item_id: str, status: str) -> dict:
        data = {"Status": status}
        if status in {"ok", "fail"}:
            data["ResolutionTime"] = _now()
        raw = self.client().request("PUT", f"/api/items/{item_id}/set_item/", data=data)
        # La consola devuelve los errores de validación con código 200.
        if not isinstance(raw, dict) or raw.get("Status") != status:
            raise ConsoleError("VALIDATION", f"La consola no aplicó el estado {status} al item {item_id}",
                               details=raw)
        view = self._item_view(raw)

        def update(journal):
            entry = journal["items"].setdefault(item_id, {"queue_id": view["queue_id"], "data": view["data"],
                                                          "created": view["created"]})
            entry["status"] = status
        self._update_journal(update)
        return view

    # -- herramientas -------------------------------------------------------
    def status(self) -> dict:
        info = {"configured": bool(self.url and self._token()), "console_host": None,
                "robot_id": self.robot_id, "execution_id": self.execution_id,
                "params": sorted(self.params), "logs_go_to_console": bool(self.execution_id)}
        if not info["configured"]:
            return info
        client = self.client()
        info["console_host"] = client.host
        robots = client.request("GET", "/api/robots/")
        info["reachable"] = True
        info["robots_visible"] = len(robots) if isinstance(robots, list) else None
        if self.robot_id and isinstance(robots, list):
            info["robot_found"] = any(robot.get("RobotId") == self.robot_id for robot in robots)
        return info

    def get_params(self) -> dict:
        result = {}
        for key, value in self.params.items():
            match = _BASE64_FILE.match(value) if isinstance(value, str) else None
            if match and ("base64" in value[:300] or len(value) > 200):
                result[key] = {"file_name": match.group(1), "approx_bytes": len(match.group(2)) * 3 // 4,
                               "note": "archivo enviado por la consola: guárdalo con console_save_param_file"}
            elif isinstance(value, str) and len(value) < 1024 and Path(value).expanduser().is_file():
                result[key] = {"file_path": str(Path(value).expanduser())}
            elif isinstance(value, str) and len(value) > 2000:
                result[key] = value[:2000] + f"… ({len(value)} caracteres)"
            else:
                result[key] = value
        return {"execution_id": self.execution_id, "robot_id": self.robot_id, "params": result}

    def save_param_file(self, name: str, folder: str | None = None, overwrite: bool = False) -> dict:
        params = self.params
        if name not in params:
            raise ConsoleError("NOT_FOUND", f"No hay parámetro '{name}'. Disponibles: {sorted(params)}")
        value = params[name]
        if isinstance(value, str) and len(value) < 1024 and Path(value).expanduser().is_file():
            path = Path(value).expanduser()
            return {"path": str(path), "bytes": path.stat().st_size, "already_saved": True}
        match = _BASE64_FILE.match(value) if isinstance(value, str) else None
        if not match:
            raise ConsoleError("VALIDATION", f"El parámetro '{name}' no es un archivo 'nombre,base64'")
        try:
            content = base64.b64decode(re.sub(r"\s+", "", match.group(2)), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ConsoleError("VALIDATION", f"Base64 no válido en '{name}': {exc}") from exc
        filename = Path(match.group(1)).name
        if not filename or filename in {".", ".."}:
            raise ConsoleError("VALIDATION", "Nombre de archivo no válido en el parámetro")
        base = Path(folder or self.settings.files_dir or ROOT / "runs" / "console_files" /
                    (self.execution_id or "local")).expanduser()
        base.mkdir(parents=True, exist_ok=True)
        path = base / filename
        digest = hashlib.sha256(content).hexdigest()
        if path.exists() and not overwrite:
            if hashlib.sha256(path.read_bytes()).hexdigest() == digest:
                return {"path": str(path), "bytes": len(content), "sha256": digest, "already_saved": True}
            raise ConsoleError("VALIDATION", f"Ya existe otro archivo en {path}; usa overwrite=true u otra carpeta")
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_bytes(content)
        os.replace(tmp, path)
        return {"path": str(path), "bytes": len(content), "sha256": digest}

    def log(self, message: str, level: str = "log", execution_id: str | None = None) -> dict:
        log_type = LOG_TYPES[level]
        execution = execution_id or self.execution_id
        text = secret_refs.redact(message)[:10000]
        if not execution:
            path = self.state_dir / "local_logs.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(_encode({"time": _now(), "type": log_type, "message": text}) + "\n")
            return {"delivered": False, "log_type": log_type, "local_file": str(path),
                    "note": "No hay ExecutionId (el robot no lo lanzó la consola): el log quedó en local."}
        # Repetir un log no hace daño: se permite reintentar ante errores de red.
        self.client().request("POST", "/api/logs/", idempotent=True, data={
            "LogId": _new_id(64), "LogType": log_type, "LogData": text, "DateTime": _now(),
            "ExecutionId": execution})
        return {"delivered": True, "log_type": log_type, "execution_id": execution}

    def report_exception(self, kind: str, message: str, details: list[str] | None = None,
                         execution_failed: bool = False) -> dict:
        level = "business_exception" if kind == "business" else "system_exception"
        sent = [self.log(message, level)]
        sent += [self.log(line, level) for line in (details or []) if line.strip()]
        if execution_failed:
            sent.append(self.log("[Execution Failed]", "system_exception"))
        return {"kind": kind, "lines": len(sent), "delivered": all(item["delivered"] for item in sent)}

    def create_queue(self, name: str, robot_id: str | None = None, reuse_existing: bool = True) -> dict:
        robot = self._require(robot_id or self.robot_id, "robot_id")
        if reuse_existing:
            # Primero la consola (cualquier cola con ese nombre del robot); el diario es el respaldo.
            for queue in self._legacy_queues({"QueueName": name}) or []:
                robots = queue.get("robots") or []
                if queue.get("name") == name and queue.get("queue_id") and (not robots or robot in robots):
                    return {"queue_id": queue["queue_id"], "name": name, "robot_id": robot, "reused": True,
                            "source": "console"}
            for queue_id, entry in self._journal()["queues"].items():
                if entry.get("name") == name and entry.get("robot_id") == robot:
                    return {"queue_id": queue_id, "name": name, "robot_id": robot, "reused": True}
        raw = self.client().request("POST", f"/api/robots/{robot}/add_queue/", data={"QueueName": name})
        if not isinstance(raw, dict) or not raw.get("QueueId"):
            raise ConsoleError("VALIDATION", "La consola no devolvió el QueueId de la cola creada", details=raw)
        queue_id = raw["QueueId"]
        self._update_journal(lambda journal: journal["queues"].__setitem__(
            queue_id, {"name": name, "robot_id": robot, "created": _now()}))
        self._effect("console_create_queue", {"queue_id": queue_id, "name": name})
        return {"queue_id": queue_id, "name": raw.get("QueueName", name), "robot_id": robot, "reused": False}

    def _legacy_queues(self, params: dict) -> list[dict] | None:
        """El endpoint /api/queues/ de robot-manager; None si la consola ya no lo ofrece."""
        try:
            raw = self.client().request("GET", "/api/queues/", params=params)
        except ConsoleError as exc:
            if exc.code in {"NOT_FOUND", "SERVER"}:
                return None
            raise
        return [{"queue_id": entry.get("QueueId"), "name": entry.get("QueueName"),
                 "status": entry.get("status"), "item_count": entry.get("item_count"),
                 "robots": entry.get("robots")} for entry in raw or [] if isinstance(entry, dict)]

    def find_queues(self, name: str) -> dict:
        found = self._legacy_queues({"QueueName": name})
        if found is not None:
            return {"queues": found, "source": "console"}
        known = [{"queue_id": queue_id, **entry} for queue_id, entry in self._journal()["queues"].items()
                 if entry.get("name") == name]
        return {"queues": known, "source": "local_journal",
                "warning": "La API de la consola no permite buscar colas; solo se ven las que creó este "
                           "agente. Si la cola la creó otra persona, pide su QueueId."}

    def get_queue(self, queue_id: str) -> dict:
        found = self._legacy_queues({"QueueId": queue_id})
        if found:
            items, warnings = self._fetch_items(queue_id, None)
            counts = {status: sum(item["status"] == status for item in items) for status in ITEM_STATUSES}
            return {**found[0], "item_counts": counts, "source": "console",
                    **({"warnings": warnings} if warnings else {})}
        items, warnings = self._fetch_items(queue_id, None)
        counts = {status: sum(item["status"] == status for item in items) for status in ITEM_STATUSES}
        entry = self._journal()["queues"].get(queue_id, {})
        result = {"queue_id": queue_id, "name": entry.get("name"), "robot_id": entry.get("robot_id"),
                  "item_counts": counts, "item_count": len(items)}
        if warnings:
            result["warnings"] = warnings
        return result

    def add_items(self, queue_id: str, items: list[dict], unique_by: list[str] | None = None) -> dict:
        unique_by = list(unique_by or [])
        warnings: list[str] = []
        seen: set[str] = set()
        existing_fields: set[str] = set()
        if unique_by:
            existing, warnings = self._fetch_items(queue_id, None)
            for item in existing:
                data = item.get("data") if isinstance(item.get("data"), dict) else {}
                existing_fields.update(data)
                seen.add(_identity(data, unique_by))
        added, skipped = [], []
        for index, data in enumerate(items):
            if not isinstance(data, dict):
                raise ConsoleError("VALIDATION", f"El item {index} no es un objeto")
            if unique_by:
                key = _identity(from_console_data(to_console_data(data)), unique_by)
                if key in seen:
                    skipped.append(index)
                    continue
                seen.add(key)
            item_id = _new_id(24)
            payload = {"QueueId": queue_id, "ItemId": item_id, "Status": "pending", "CreationTime": _now(),
                       "Data": json.dumps(to_console_data(data), ensure_ascii=False)}
            try:
                raw = self.client().request("POST", "/api/items/", data=payload)
            except ConsoleError as exc:
                failure = exc.to_dict()
                failure.update(failed_index=index, added=added, skipped_duplicates=skipped,
                               not_attempted=list(range(index + 1, len(items))))
                if exc.delivery == "uncertain":
                    failure["uncertain_item_id"] = item_id
                    failure["next"] = ("No se sabe si el item quedó creado. Repite con unique_by para no "
                                       "duplicarlo, o compruébalo antes.")
                raise ConsoleError(exc.code, f"Fallo al añadir el item {index}: {exc.message}",
                                   status=exc.status, delivery=exc.delivery, details=failure) from exc
            stored_id = raw.get("ItemId", item_id) if isinstance(raw, dict) else item_id
            added.append({"index": index, "item_id": stored_id})
            self._update_journal(lambda journal, sid=stored_id, d=data: journal["items"].__setitem__(
                sid, {"queue_id": queue_id, "status": "pending", "data": from_console_data(to_console_data(d)),
                      "created": _now()}))
            self._effect("console_add_items", {"queue_id": queue_id, "item_id": stored_id})
        result = {"queue_id": queue_id, "added": len(added), "items": added, "skipped_duplicates": skipped}
        new_fields = {field for data in items if isinstance(data, dict) for field in data}
        if existing_fields and {_norm(f) for f in new_fields} != {_norm(f) for f in existing_fields}:
            warnings.append(f"Los items ya existentes usan los campos {sorted(existing_fields)} y los nuevos "
                            f"{sorted(new_fields)}; conviene usar los mismos nombres.")
        if warnings:
            result["warnings"] = warnings
        return result

    def list_items(self, queue_id: str, status: str | None = None, limit: int = 50, offset: int = 0) -> dict:
        items, warnings = self._fetch_items(queue_id, status)
        result = {"queue_id": queue_id, "total": len(items), "offset": offset, "items": items[offset:offset + limit]}
        if offset + limit < len(items):
            result["next_offset"] = offset + limit
        if warnings:
            result["warnings"] = warnings
        return result

    def take_items(self, queue_id: str, max_items: int = 1, retry_failed_times: int = 0) -> dict:
        pending, warnings = self._fetch_items(queue_id, "pending")
        candidates = list(pending)
        if retry_failed_times and len(candidates) < max_items:
            failed, more = self._fetch_items(queue_id, "fail")
            warnings += [w for w in more if w not in warnings]
            attempts = self._journal()["attempts"]
            candidates += [item for item in failed if attempts.get(item["item_id"], 0) < retry_failed_times]
        taken, errors = [], []
        for item in candidates:
            if len(taken) >= max_items:
                break
            retried = item["status"] == "fail"
            try:
                view = self._put_status(item["item_id"], "working")
            except ConsoleError as exc:
                errors.append({"item_id": item["item_id"], **exc.to_dict()})
                if exc.code in {"AUTH", "NOT_CONFIGURED"}:
                    raise
                continue
            if retried:
                self._update_journal(lambda journal, iid=item["item_id"]: journal["attempts"].__setitem__(
                    iid, journal["attempts"].get(iid, 0) + 1))
            taken.append({"item_id": view["item_id"], "data": view["data"] or item.get("data"), "retry": retried})
            self._effect("console_take_items", {"queue_id": queue_id, "item_id": view["item_id"]})
        result = {"queue_id": queue_id, "taken": taken, "count": len(taken),
                  "queue_empty": not taken and not errors}
        if errors:
            result["errors"] = errors
        if warnings:
            result["warnings"] = warnings
        return result

    def set_item_status(self, item_ids: list[str], status: str, reason: str | None = None) -> dict:
        done, errors = [], []
        for item_id in dict.fromkeys(item_ids):
            try:
                self._put_status(item_id, status)
                done.append(item_id)
            except ConsoleError as exc:
                errors.append({"item_id": item_id, **exc.to_dict()})
                if exc.code in {"AUTH", "NOT_CONFIGURED"}:
                    raise
        logged = None
        if reason and self.execution_id:
            level = "business_exception" if status == "fail" else "log"
            logged = self.log(f"Items {', '.join(done)} → {status}: {reason}", level)["delivered"]
        result = {"status": status, "updated": done, "failed": errors}
        if logged is not None:
            result["reason_logged"] = logged
        if errors and not done:
            raise ConsoleError(errors[0]["code"], "No se pudo actualizar ningún item", details=result)
        return result

    def get_item(self, item_id: str) -> dict:
        try:
            raw = self.client().request("GET", "/api/items/", params={"ItemId": item_id})
        except ConsoleError as exc:
            if exc.code not in {"SERVER", "NOT_FOUND", "NETWORK"}:
                raise
            entry = self._journal()["items"].get(item_id)
            if entry is None:
                raise ConsoleError(exc.code, f"La consola no devuelve el item y no está en el diario local: "
                                   f"{exc.message}", status=exc.status) from exc
            return {"item_id": item_id, **entry, "source": "local_journal",
                    "warning": "La consola no permite leer items; datos del diario local."}
        if not raw:
            raise ConsoleError("NOT_FOUND", f"No existe el item {item_id}")
        return self._item_view(raw[0])

    def _asset_view(self, raw: dict) -> dict:
        kind = str(raw.get("asset_type") or "").strip()
        name = raw.get("asset_name") or raw.get("asset_id")
        view = {"asset_id": raw.get("asset_id"), "name": raw.get("asset_name"), "type": kind}
        if kind.lower() in {value.lower() for value in self.settings.secret_asset_types}:
            if kind.lower().startswith("credential"):
                view["username"] = raw.get("data_1")
                if raw.get("data_2"):
                    view["password_ref"] = secret_refs.register("console", f"{name}.password", raw["data_2"])
            else:
                if raw.get("data_1"):
                    view["value_ref"] = secret_refs.register("console", f"{name}.value", raw["data_1"])
                if raw.get("data_2"):
                    view["value_2_ref"] = secret_refs.register("console", f"{name}.value_2", raw["data_2"])
            view["note"] = ("Los secretos se entregan como referencias secret:...; pásalas tal cual a "
                            "quien las use (browser, desktop, system). Nunca pidas ni escribas el valor.")
        else:
            view["value"] = raw.get("data_1")
            if raw.get("data_2"):
                view["value_2"] = raw.get("data_2")
        return view

    def list_assets(self) -> dict:
        raw = self.client().request("GET", "/api/assets/")
        return {"assets": [{"asset_id": a.get("asset_id"), "name": a.get("asset_name"), "type": a.get("asset_type")}
                           for a in raw or [] if isinstance(a, dict)]}

    def get_asset(self, name: str | None = None, asset_id: str | None = None) -> dict:
        if not name and not asset_id:
            raise ConsoleError("VALIDATION", "Indica name o asset_id")
        params = {"asset_name": name} if name else {"asset_id": asset_id}
        raw = self.client().request("GET", "/api/assets/", params=params)
        # El filtro de la consola es exacto; se comprueba igualmente por si la consola lo ignora.
        matches = [a for a in raw or [] if isinstance(a, dict) and
                   (a.get("asset_name") == name if name else a.get("asset_id") == asset_id)]
        if not matches:
            raise ConsoleError("NOT_FOUND", f"No existe el asset {name or asset_id}")
        return self._asset_view(matches[0])

    def list_robots(self) -> dict:
        raw = self.client().request("GET", "/api/robots/")
        return {"robots": [{"robot_id": r.get("RobotId"), "name": r.get("Name"), "description": r.get("description")}
                           for r in raw or [] if isinstance(r, dict)]}

    def get_robot(self, robot_id: str | None = None) -> dict:
        robot = self._require(robot_id or self.robot_id, "robot_id")
        raw = self.client().request("GET", f"/api/robots/{robot}/")
        return {"robot_id": raw.get("RobotId"), "name": raw.get("Name"), "description": raw.get("description"),
                "framework": raw.get("framework"), "private": raw.get("private"),
                "parameters_form": _form_fields(raw.get("formModel"))}

    def set_execution_status(self, status: str, execution_id: str | None = None) -> dict:
        execution = self._require(execution_id or self.execution_id, "execution_id")
        self.client().request("PUT", f"/api/executions/{execution}/set_status/", data={"status": status})
        return {"execution_id": execution, "status": status}

    # -- registro LangChain -------------------------------------------------
    def _build_tools(self) -> list[StructuredTool]:
        specs: list[tuple[str, str, type[BaseModel], Callable, Effect]] = [
            ("console_status", "Comprueba la conexión con Robot Console y muestra robot, ejecución y nombres de "
             "parámetros de la ejecución actual.", NoArgs, self.status, "observe"),
            ("console_get_params", "Parámetros con los que la consola lanzó esta ejecución (los archivos se "
             "muestran como nombre y tamaño).", NoArgs, self.get_params, "observe"),
            ("console_save_param_file", "Guarda en disco un archivo recibido como parámetro (formato "
             "nombre,base64) y devuelve su ruta.", SaveParamFileArgs, self.save_param_file, "idempotent"),
            ("console_log", "Envía un log a la ejecución en la consola (log, info, debug, trace, "
             "system_exception, business_exception).", LogArgs, self.log, "log"),
            ("console_report_exception", "Registra una excepción de negocio o de sistema en la consola; "
             "execution_failed=true marca la ejecución como fallida.", ExceptionArgs, self.report_exception, "log"),
            ("console_create_queue", "Crea una cola de items para un robot (reutiliza la del mismo nombre que "
             "ya creó este agente).", CreateQueueArgs, self.create_queue, "effect"),
            ("console_find_queues", "Busca colas por nombre.", FindQueuesArgs, self.find_queues, "observe"),
            ("console_get_queue", "Datos y recuento de items por estado de una cola.", QueueIdArgs,
             self.get_queue, "observe"),
            ("console_add_items", "Añade items (objetos clave→valor) a una cola, en estado pending. unique_by "
             "evita duplicados.", AddItemsArgs, self.add_items, "effect"),
            ("console_list_items", "Lista items de una cola, opcionalmente por estado, sin cambiarlos.",
             ListItemsArgs, self.list_items, "observe"),
            ("console_take_items", "Reserva los siguientes items pendientes (pasan a working) y devuelve sus "
             "datos para procesarlos; retry_failed_times recupera los fallidos.", TakeItemsArgs,
             self.take_items, "effect"),
            ("console_set_item_status", "Marca items como ok, fail, pending o working (con motivo opcional).",
             SetItemStatusArgs, self.set_item_status, "idempotent"),
            ("console_get_item", "Lee un item por su id.", ItemIdArgs, self.get_item, "observe"),
            ("console_list_assets", "Lista los assets (variables y credenciales) sin sus valores.", NoArgs,
             self.list_assets, "observe"),
            ("console_get_asset", "Lee un asset por nombre o id. Las credenciales devuelven el usuario y una "
             "referencia secret: a la contraseña, nunca su valor.", AssetArgs, self.get_asset, "observe"),
            ("console_list_robots", "Lista los robots visibles en la consola.", NoArgs, self.list_robots, "observe"),
            ("console_get_robot", "Datos de un robot y los campos de su formulario de parámetros.", RobotArgs,
             self.get_robot, "observe"),
            ("console_set_execution_status", "Cambia el estado de la ejecución (working, ok, fail, paused, "
             "stopped, pending).", ExecutionStatusArgs, self.set_execution_status, "idempotent"),
        ]
        self.effects = {name: effect for name, _d, _a, _f, effect in specs}
        return [self._tool(name, description, args, function) for name, description, args, function, _e in specs]

    def _tool(self, name: str, description: str, args: type[BaseModel], function: Callable) -> StructuredTool:
        def run(**values):
            try:
                data = function(**values)
            except ConsoleError as exc:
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


def _form_fields(form_model: Any) -> list[dict]:
    """Campos del formulario de parámetros (XML de formBuilder) del robot."""
    if not isinstance(form_model, str) or "<" not in form_model:
        return []
    try:
        root = ET.fromstring(form_model)
    except ET.ParseError:
        return [{"raw": form_model[:500]}]
    fields = []
    for field in root.iter("field"):
        entry = {"name": field.get("name"), "label": field.get("label"), "type": field.get("type"),
                 "required": field.get("required") == "true"}
        options = [option.get("value") or (option.text or "").strip() for option in field.iter("option")]
        if options:
            entry["options"] = options
        fields.append(entry)
    return fields
