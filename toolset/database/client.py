"""Consultas SQL directas (PostgreSQL, MySQL/MariaDB, SQL Server, SQLite) con SQLAlchemy.

Reglas:
- Las credenciales nunca van en el plan ni pasan por el modelo. Una conexión se indica con:
  * un nombre configurado (``configurable.database.connections = {"ventas": "secret:env/VENTAS_DB_URL"}``),
  * ``secret:env/NOMBRE``: la URL está en la variable de entorno NOMBRE (.env); por seguridad
    solo variables cuyo nombre empieza por ``DB_`` o acaba en ``_DB_URL``/``_DATABASE_URL``,
  * cualquier otra referencia ``secret:...`` registrada en el proceso (p. ej. un asset de la consola),
  * o una URL SQLite de archivo local (``sqlite:///ruta.db``), que no lleva credenciales.
  Una URL escrita con usuario/contraseña se rechaza.
- ``query`` es de solo lectura: una única sentencia SELECT/WITH/SHOW/DESCRIBE/EXPLAIN/PRAGMA, en una
  transacción de solo lectura cuando el motor lo permite y siempre deshecha al terminar.
- ``execute`` (INSERT/UPDATE/DELETE/MERGE...) exige ``allow_write`` y confirma en una transacción;
  si ``expect_rows`` se indica y no coincide, deshace y falla.
- Los valores van siempre como parámetros enlazados (``:nombre``), nunca concatenados.
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from toolset import secret_refs

ENV_NAME = re.compile(r"^(DB_[A-Z0-9_]+|[A-Z0-9_]+_(DB|DATABASE)_URL)$")
READ_KEYWORDS = ("select", "with", "show", "describe", "desc", "explain", "pragma", "values", "table")
WRITE_KEYWORDS = ("insert", "update", "delete", "merge", "upsert", "replace")
FORBIDDEN_IN_QUERY = re.compile(r"\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|"
                                r"attach|detach|vacuum|copy|call|exec|execute|into)\b", re.I)
DEFAULT_MAX_ROWS = 10_000
DEFAULT_TIMEOUT = 60
DIALECT_HINTS = {
    "postgresql": "psycopg (pip install 'psycopg[binary]')",
    "mysql": "pymysql (pip install pymysql) y URL mysql+pymysql://",
    "mariadb": "pymysql (pip install pymysql) y URL mariadb+pymysql://",
    "mssql": "pyodbc + ODBC Driver 18 (URL mssql+pyodbc://...?driver=ODBC+Driver+18+for+SQL+Server) "
             "o pymssql (mssql+pymssql://)",
}


class DatabaseError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class DatabaseSettings:
    connections: dict[str, str] = field(default_factory=dict)
    allow_write: bool = False
    max_rows: int = DEFAULT_MAX_ROWS
    timeout: int = DEFAULT_TIMEOUT
    base_dir: str | None = None


def settings_from(config: Any) -> DatabaseSettings:
    raw = ((config or {}).get("configurable") or {}).get("database") or {}
    if not isinstance(raw, dict):
        raise DatabaseError("InvalidSettings", "configurable.database debe ser un objeto")
    unknown = set(raw) - set(DatabaseSettings.__dataclass_fields__)
    if unknown:
        raise DatabaseError("InvalidSettings", f"configurable.database: opciones desconocidas {sorted(unknown)}")
    return DatabaseSettings(**raw)


def _strip_comments(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    return re.sub(r"--[^\n]*", " ", sql)


def _without_literals(sql: str) -> str:
    return re.sub(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`[^`]*`|\[[^\]]*\]", "''", sql)


def statement_kind(sql: str) -> str:
    """'read' o 'write'; falla con varias sentencias o DDL."""
    if not isinstance(sql, str) or not sql.strip():
        raise DatabaseError("InvalidSQL", "la consulta está vacía")
    code = _without_literals(_strip_comments(sql)).strip().rstrip(";").strip()
    if ";" in code:
        raise DatabaseError("InvalidSQL", "solo se admite UNA sentencia por llamada")
    first = code.split(None, 1)[0].lower() if code else ""
    if first in READ_KEYWORDS:
        if first in ("select", "with", "values", "table") and FORBIDDEN_IN_QUERY.search(code):
            word = FORBIDDEN_IN_QUERY.search(code).group(1)
            raise DatabaseError("WriteInQuery", f"la consulta contiene {word.upper()}: para escribir usa execute")
        return "read"
    if first in WRITE_KEYWORDS:
        return "write"
    raise DatabaseError("UnsupportedStatement", f"sentencia {first.upper() or '?'} no admitida: solo consultas "
                        "(SELECT/WITH...) o escrituras de datos (INSERT/UPDATE/DELETE/MERGE); nada de DDL")


def resolve_url(connection: str, settings: DatabaseSettings) -> str:
    if not isinstance(connection, str) or not connection.strip():
        raise DatabaseError("InvalidConnection", "connection es obligatorio")
    connection = connection.strip()
    if connection in settings.connections:
        connection = settings.connections[connection]
    if connection.startswith("secret:env/"):
        name = connection.split("/", 1)[1]
        if not ENV_NAME.match(name):
            raise DatabaseError("SecretNotAllowed", f"la variable {name!r} no es de base de datos: usa un nombre que "
                                "empiece por DB_ o acabe en _DB_URL / _DATABASE_URL")
        if not os.environ.get(name):
            try:
                from dotenv import load_dotenv
                load_dotenv()
            except ImportError:
                pass
        value = os.environ.get(name)
        if not value:
            raise DatabaseError("MissingSecret", f"la variable {name} no está definida (añádela a .env)")
        secret_refs.register("env", name, value)
        return value
    if secret_refs.is_reference(connection):
        try:
            return secret_refs.resolve(connection)
        except KeyError as exc:
            raise DatabaseError("MissingSecret", str(exc)) from None
    if connection.startswith("sqlite"):
        if re.search(r"//[^/]*:[^@/]*@", connection):
            raise DatabaseError("InlineCredentials", "no escribas credenciales en la conexión")
        return connection
    if re.search(r"://[^/]*@", connection) or "password" in connection.lower():
        raise DatabaseError("InlineCredentials", "la conexión lleva credenciales escritas: guarda la URL en .env "
                            "(p. ej. DB_VENTAS_URL) y usa connection='secret:env/DB_VENTAS_URL'")
    raise DatabaseError("UnknownConnection", f"conexión {connection!r} desconocida: usa un nombre configurado "
                        f"{sorted(settings.connections)}, 'secret:env/DB_...' o 'sqlite:///archivo.db'")


def _sqlite_path(url: str, settings: DatabaseSettings, read_only: bool) -> str:
    """sqlite:///relativa se resuelve contra base_dir; en lectura se abre en modo ro."""
    match = re.match(r"^sqlite(\+pysqlite)?:///(.*)$", url)
    if not match:
        return url
    raw = match.group(2).split("?", 1)[0]
    if raw in ("", ":memory:"):
        return url
    path = Path(raw).expanduser()
    if not path.is_absolute():
        relative = Path(settings.base_dir or Path.cwd()) / path
        # sqlite:///Users/x/db.sqlite suele querer decir la ruta absoluta /Users/x/db.sqlite.
        absolute = Path("/" + raw)
        path = absolute if not relative.exists() and absolute.is_file() else relative
    if read_only and not path.is_file():
        raise DatabaseError("NotFound", f"no existe la base SQLite {str(path)!r}")
    mode = "ro" if read_only else "rw"
    return f"sqlite:///file:{path}?mode={mode}&uri=true"


_engines: dict[str, Any] = {}
_lock = threading.RLock()


def _engine(url: str, settings: DatabaseSettings, read_only: bool):
    try:
        from sqlalchemy import create_engine
        from sqlalchemy.engine import make_url
    except ImportError:
        raise DatabaseError("MissingDependency", "falta SQLAlchemy: pip install sqlalchemy") from None
    url = _sqlite_path(url, settings, read_only)
    key = f"{url}|{read_only}"
    with _lock:
        if key in _engines:
            return _engines[key]
        try:
            parsed = make_url(url)
        except Exception as exc:
            raise DatabaseError("InvalidConnection", f"URL de conexión no válida ({type(exc).__name__})") from None
        backend = parsed.get_backend_name()
        connect_args: dict[str, Any] = {}
        if backend == "sqlite":
            connect_args = {"timeout": settings.timeout}
        elif backend == "postgresql":
            connect_args = {"connect_timeout": min(settings.timeout, 30),
                            "options": f"-c statement_timeout={settings.timeout * 1000}"}
        elif backend in ("mysql", "mariadb"):
            connect_args = {"connect_timeout": min(settings.timeout, 30)}
        elif backend == "mssql":
            connect_args = {"timeout": settings.timeout} if "pyodbc" in (parsed.drivername or "") else {}
        try:
            engine = create_engine(url, connect_args=connect_args, pool_pre_ping=True)
        except ModuleNotFoundError as exc:
            hint = DIALECT_HINTS.get(backend, "el driver de ese motor")
            raise DatabaseError("MissingDriver", f"falta el driver de {backend}: {hint} ({exc.name})") from None
        _engines[key] = engine
        return engine


def _redact(text: str) -> str:
    return secret_refs.redact(re.sub(r"://[^/\s@]*@", "://***@", str(text)))


def _fail(exc: Exception) -> DatabaseError:
    if isinstance(exc, DatabaseError):
        return exc
    origin = getattr(exc, "orig", None) or exc
    message = _redact(f"{type(origin).__name__}: {origin}")[:1500]
    lowered = message.lower()
    code = ("ConnectionFailed" if any(w in lowered for w in ("connect", "timeout expired", "could not translate",
                                                              "unable to open", "login failed", "authentication"))
            else "SQLError")
    return DatabaseError(code, message)


def _begin_read_only(connection, backend: str) -> None:
    from sqlalchemy import text

    statement = {"postgresql": "SET TRANSACTION READ ONLY", "mysql": "SET TRANSACTION READ ONLY",
                 "mariadb": "SET TRANSACTION READ ONLY"}.get(backend)
    if statement:
        connection.execute(text(statement))


def query(connection: str, sql: str, params: dict | None = None, *, max_rows: int | None = None,
          settings: DatabaseSettings | None = None) -> dict[str, Any]:
    """Ejecuta una consulta de lectura y devuelve {columns, records, count, truncated}."""
    from sqlalchemy import text

    from toolset.data.tables import _plain

    settings = settings or DatabaseSettings()
    if statement_kind(sql) != "read":
        raise DatabaseError("WriteInQuery", "query es solo de lectura: para modificar datos usa execute")
    limit = int(max_rows or settings.max_rows)
    url = resolve_url(connection, settings)
    engine = _engine(url, settings, read_only=True)
    try:
        with engine.connect() as conn:
            if conn.in_transaction():
                conn.rollback()
            with conn.begin() as transaction:
                _begin_read_only(conn, engine.dialect.name)
                result = conn.execute(text(sql), params or {})
                columns = list(result.keys())
                fetched = result.fetchmany(limit + 1)
                transaction.rollback()
    except Exception as exc:
        raise _fail(exc) from None
    truncated = len(fetched) > limit
    rows = [[_plain(v) for v in row] for row in fetched[:limit]]
    return {"columns": columns, "records": [dict(zip(columns, r)) for r in rows], "rows": rows,
            "count": len(rows), "truncated": truncated}


def execute(connection: str, sql: str, params: dict | list | None = None, *, expect_rows: int | None = None,
            settings: DatabaseSettings | None = None, allow_write: bool = False) -> dict[str, Any]:
    """INSERT/UPDATE/DELETE/MERGE en una transacción. params lista = una ejecución por elemento."""
    from sqlalchemy import text

    settings = settings or DatabaseSettings()
    if statement_kind(sql) != "write":
        raise DatabaseError("NotAWrite", "execute es para INSERT/UPDATE/DELETE/MERGE; para leer usa query")
    if not (allow_write or settings.allow_write):
        raise DatabaseError("WriteNotAllowed", "escritura no autorizada: la operación necesita allow_write=true "
                            "(solo si la petición pide modificar la base de datos)")
    url = resolve_url(connection, settings)
    engine = _engine(url, settings, read_only=False)
    batches = params if isinstance(params, list) else [params or {}]
    try:
        with engine.connect() as conn:
            if conn.in_transaction():
                conn.rollback()
            with conn.begin() as transaction:
                total = 0
                for batch in batches:
                    total += max(conn.execute(text(sql), batch).rowcount or 0, 0)
                if expect_rows is not None and total != int(expect_rows):
                    transaction.rollback()
                    raise DatabaseError("UnexpectedRowCount", f"la sentencia afectaría a {total} filas y se esperaban "
                                        f"{expect_rows}: deshecha, no se ha modificado nada")
    except Exception as exc:
        raise _fail(exc) from None
    return {"rowcount": total, "statements": len(batches), "committed": True}


def list_tables(connection: str, schema: str | None = None, settings: DatabaseSettings | None = None) -> dict:
    from sqlalchemy import inspect

    settings = settings or DatabaseSettings()
    engine = _engine(resolve_url(connection, settings), settings, read_only=True)
    try:
        inspector = inspect(engine)
        tables = inspector.get_table_names(schema=schema)
        views = inspector.get_view_names(schema=schema)
        schemas = [s for s in inspector.get_schema_names() if s not in ("information_schema", "pg_catalog")]
    except Exception as exc:
        raise _fail(exc) from None
    return {"dialect": engine.dialect.name, "schema": schema, "schemas": schemas[:50], "tables": tables[:500],
            "views": views[:500]}


def describe_table(connection: str, table: str, schema: str | None = None,
                   settings: DatabaseSettings | None = None, sample_rows: int = 3) -> dict:
    from sqlalchemy import MetaData, Table, inspect, select

    from toolset.data.tables import _plain

    settings = settings or DatabaseSettings()
    engine = _engine(resolve_url(connection, settings), settings, read_only=True)
    try:
        inspector = inspect(engine)
        columns = [{"name": c["name"], "type": str(c["type"]), "nullable": bool(c.get("nullable", True))}
                   for c in inspector.get_columns(table, schema=schema)]
        primary = inspector.get_pk_constraint(table, schema=schema).get("constrained_columns") or []
        foreign = [{"columns": fk["constrained_columns"], "references": f"{fk['referred_table']}"
                    f"({', '.join(fk['referred_columns'])})"} for fk in inspector.get_foreign_keys(table, schema=schema)]
        sample = []
        if sample_rows:
            reflected = Table(table, MetaData(), schema=schema, autoload_with=engine)
            with engine.connect() as conn:
                result = conn.execute(select(reflected).limit(int(sample_rows)))
                names = list(result.keys())
                sample = [dict(zip(names, (_plain(v) for v in row))) for row in result]
    except Exception as exc:
        raise _fail(exc) from None
    return {"table": table, "schema": schema, "columns": columns, "primary_key": primary, "foreign_keys": foreign,
            "sample": sample}


def dispose_all() -> None:
    with _lock:
        for engine in _engines.values():
            engine.dispose()
        _engines.clear()
