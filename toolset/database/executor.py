"""Herramientas SQL del agente ``database`` (el paso transform usa client.py directamente).

Herramienta → efecto:
- db_connections, db_list_tables, db_describe_table, db_query → "observe" (solo lectura)
- db_execute                                                  → "effect" (modifica la base)

db_query devuelve al modelo como mucho ``preview_rows`` filas; con ``save_to`` escribe el
resultado completo en CSV/XLSX/JSON (recibo con ruta y sha256) para pasarlo a otras tareas
sin que los datos atraviesen el contexto del modelo.
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Callable

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from toolset import secret_refs

from . import client
from .client import DatabaseError, DatabaseSettings

ROOT = Path(__file__).resolve().parents[2]
PREVIEW_ROWS = 50


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListTablesArgs(_Args):
    connection: str = Field(description="Nombre configurado, 'secret:env/DB_...' o 'sqlite:///archivo.db'")
    db_schema: str | None = Field(None, description="Esquema (opcional)")


class DescribeArgs(_Args):
    connection: str
    table: str
    db_schema: str | None = None
    sample_rows: int = Field(3, ge=0, le=20)


class QueryArgs(_Args):
    connection: str
    sql: str = Field(description="Una sola sentencia SELECT/WITH. Valores como :parametro, nunca concatenados")
    params: dict[str, Any] = Field(default_factory=dict)
    max_rows: int = Field(10_000, ge=1, le=200_000)
    preview_rows: int = Field(PREVIEW_ROWS, ge=0, le=200)
    save_to: str | None = Field(None, description="Ruta .csv/.xlsx/.json/.jsonl donde guardar el resultado completo")
    overwrite: bool = False


class ExecuteArgs(_Args):
    connection: str
    sql: str = Field(description="Una sola sentencia INSERT/UPDATE/DELETE/MERGE con :parametros")
    params: dict[str, Any] | list[dict[str, Any]] = Field(default_factory=dict,
                                                          description="Objeto o lista (una ejecución por elemento)")
    expect_rows: int | None = Field(None, description="Filas que debe afectar; si no coincide, se deshace")


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


class DatabaseExecutor:
    def __init__(self, settings: dict | DatabaseSettings | None = None):
        if isinstance(settings, dict):
            unknown = set(settings) - set(DatabaseSettings.__dataclass_fields__)
            if unknown:
                raise ValueError(f"configurable.database: opciones desconocidas {sorted(unknown)}")
            settings = DatabaseSettings(**settings)
        self.settings = settings or DatabaseSettings()
        if not self.settings.base_dir:
            self.settings.base_dir = str(ROOT)
        self._effects: list[dict] = []
        self._lock = threading.RLock()
        self._closed = False
        self.tools = self._build_tools()

    # ----------------------------------------------------------------- ciclo de tarea
    def begin_task(self, *_args) -> None:
        with self._lock:
            self._effects = []

    def delivered_effects(self) -> list[dict]:
        with self._lock:
            return list(self._effects)

    def close(self) -> None:
        self._closed = True

    # ----------------------------------------------------------------- herramientas
    def connections(self) -> dict:
        env = sorted(name for name in os.environ if client.ENV_NAME.match(name))
        return {"configured": sorted(self.settings.connections), "env": [f"secret:env/{n}" for n in env],
                "allow_write": self.settings.allow_write}

    def list_tables(self, connection: str, db_schema: str | None = None) -> dict:
        return client.list_tables(connection, db_schema, settings=self.settings)

    def describe_table(self, connection: str, table: str, db_schema: str | None = None, sample_rows: int = 3) -> dict:
        return client.describe_table(connection, table, db_schema, settings=self.settings, sample_rows=sample_rows)

    def query(self, connection: str, sql: str, params: dict | None = None, max_rows: int = 10_000,
              preview_rows: int = PREVIEW_ROWS, save_to: str | None = None, overwrite: bool = False) -> dict:
        result = client.query(connection, sql, params, max_rows=max_rows, settings=self.settings)
        out: dict[str, Any] = {"columns": result["columns"], "count": result["count"], "truncated": result["truncated"]}
        if save_to:
            out["saved"] = save_table(result, save_to, overwrite, self.settings.base_dir)
        out["records"] = result["records"][:preview_rows]
        out["preview_complete"] = result["count"] <= preview_rows
        return out

    def execute(self, connection: str, sql: str, params: Any = None, expect_rows: int | None = None) -> dict:
        result = client.execute(connection, sql, params, expect_rows=expect_rows, settings=self.settings)
        with self._lock:
            self._effects.append({"tool": "db_execute", "rowcount": result["rowcount"],
                                  "statement": re.sub(r"\s+", " ", sql)[:120]})
        return result

    def _build_tools(self) -> list[StructuredTool]:
        return [
            self._tool("db_connections", "Lista las conexiones disponibles (nombres, nunca valores) y si se permite "
                       "escribir.", _Args, self.connections),
            self._tool("db_list_tables", "Tablas, vistas y esquemas de una base de datos.", ListTablesArgs,
                       self.list_tables),
            self._tool("db_describe_table", "Columnas (tipo, nulos), clave primaria, claves foráneas y unas filas "
                       "de ejemplo de una tabla.", DescribeArgs, self.describe_table),
            self._tool("db_query", "Consulta de SOLO LECTURA (una SELECT/WITH) con parámetros :nombre. Devuelve "
                       "columnas, recuento y una vista previa; con save_to guarda el resultado completo en un archivo "
                       "y devuelve su ruta y sha256.", QueryArgs, self.query),
            self._tool("db_execute", "Modifica datos (INSERT/UPDATE/DELETE/MERGE) en una transacción. Solo si la "
                       "petición lo pide y la configuración lo permite; expect_rows deshace si no coincide. Efecto "
                       "externo: no lo repitas si no sabes si se aplicó.", ExecuteArgs, self.execute),
        ]

    def _tool(self, name: str, description: str, args: type[BaseModel], function: Callable) -> StructuredTool:
        def run(**values):
            try:
                data = function(**values)
            except DatabaseError as exc:
                return secret_refs.redact(_encode({"ok": False, "error": {"code": exc.code, "message": str(exc)}}))
            except (FileExistsError, OSError, ValueError) as exc:
                return secret_refs.redact(_encode({"ok": False, "error": {"code": type(exc).__name__,
                                                                          "message": str(exc)[:500]}}))
            return secret_refs.redact(_encode({"ok": True, "data": data}))
        return StructuredTool.from_function(func=run, name=name, description=description, args_schema=args)

    def invoke(self, name: str, values: dict | None = None) -> dict:
        tool = next(t for t in self.tools if t.name == name)
        return json.loads(tool.invoke(values or {}))


def resolve_output(path: str, base_dir: str | None) -> Path:
    target = Path(os.path.expanduser(str(path)))
    if not target.is_absolute():
        target = Path(base_dir or ROOT) / target
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def save_table(table: dict, path: str, overwrite: bool, base_dir: str | None) -> dict:
    from toolset.data import tables
    from toolset.system.common import atomic_output

    target = resolve_output(path, base_dir)
    frame = tables.to_frame(table)
    return tables.write_table(frame, target, None, None, lambda p: atomic_output(p, overwrite=overwrite))
