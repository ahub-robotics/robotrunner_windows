"""Operaciones de tabla, SQL y documentos del paso transform (sin modelo).

Cada operación del programa transform con ``"op": <nombre>`` de esta lista se valida
estáticamente al planificar (claves, valores enumerados) y se ejecuta con pandas,
SQLAlchemy o el generador de documentos. Las tablas viajan entre operaciones como
``{"columns", "records", "rows", "count"}``; las referencias ``{"$op": ...}`` y
``{"$input": ...}`` ya llegan resueltas.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import tables as T

ROOT = Path(__file__).resolve().parents[2]

TABLE = {"columns": "array", "records": "array", "rows": "array", "count": "integer"}
FILE = {"path": "string", "format": "string", "bytes": "integer", "sha256": "string"}

# op -> (obligatorias, opcionales, tipos del resultado)
OPS: dict[str, tuple[set, set, dict]] = {
    "read_table": ({"path"}, {"format", "sheet", "delimiter", "encoding", "header_row", "as_text"},
                   {**TABLE, "path": "string"}),
    "write_table": ({"from", "path"}, {"format", "sheet", "overwrite", "columns"},
                    {**FILE, "count": "integer", "columns": "array"}),
    "select": ({"from", "columns"}, set(), TABLE),
    "rename": ({"from", "columns"}, set(), TABLE),
    "filter": ({"from", "where"}, {"mode"}, TABLE),
    "sort": ({"from", "by"}, set(), TABLE),
    "limit": ({"from", "n"}, {"offset"}, TABLE),
    "join": ({"left", "right"}, {"on", "left_on", "right_on", "how", "suffixes", "validate", "match_text"}, TABLE),
    "group": ({"from", "aggregations"}, {"by"}, TABLE),
    "dedupe": ({"from"}, {"subset", "keep"}, TABLE),
    "pivot": ({"from", "index", "columns", "values"}, {"func", "fill_value"}, TABLE),
    "unpivot": ({"from", "id_columns"}, {"value_columns", "variable_name", "value_name"}, TABLE),
    "normalize_columns": ({"from"}, {"case", "strip_accents", "rename"}, TABLE),
    "cast": ({"from", "columns"}, {"date_formats", "decimal_separator", "group_separator", "currency_symbols",
                                   "errors", "true_values", "false_values"}, TABLE),
    "compute": ({"from", "column", "op_type"}, {"columns", "value", "separator", "template", "digits", "old", "new"},
                TABLE),
    "fill_nulls": ({"from", "values"}, set(), TABLE),
    "date_series": (set(), {"start", "count", "end", "step_days", "span_days", "align_weekday", "align", "from",
                            "start_column", "start_name", "end_name", "index_name", "format", "fixed_start"}, TABLE),
    "concat": ({"tables"}, {"strict"}, TABLE),
    "summary": ({"from"}, set(), {"columns": "array", "count": "integer", "profile": "object"}),
    "sql_query": ({"connection", "sql"}, {"params", "max_rows"}, {**TABLE, "truncated": "boolean"}),
    "sql_execute": ({"connection", "sql", "allow_write"}, {"params", "expect_rows"},
                    {"rowcount": "integer", "statements": "integer", "committed": "boolean"}),
    "render_document": ({"output"}, {"template", "data", "content", "title", "format", "css", "overwrite"},
                        {**FILE, "pages": "any", "converter": "any"}),
}

ENUMS = {
    ("filter", "mode"): ("all", "any"),
    ("join", "how"): T.JOIN_KINDS,
    ("join", "validate"): ("one_to_one", "one_to_many", "many_to_one", "many_to_many", "1:1", "1:m", "m:1", "m:m"),
    ("dedupe", "keep"): ("first", "last", "none"),
    ("pivot", "func"): tuple(f for f in T.AGG_FUNCS if f not in ("list", "join")),
    ("normalize_columns", "case"): ("snake", "lower", "upper", "title", "keep"),
    ("cast", "errors"): ("fail", "null"),
    ("compute", "op_type"): T.COMPUTE_OPS,
    ("date_series", "align"): ("next", "on_or_after"),
    ("read_table", "format"): T.FORMATS,
    ("write_table", "format"): T.FORMATS,
}

EXAMPLES = {
    "filter": '{"name":"f","op":"filter","from":{"$op":"t"},"where":[{"column":"estado","op":"eq","value":"pagado"},'
              '{"column":"importe","op":"gt","value":100}]}',
    "join": '{"name":"j","op":"join","left":{"$op":"a"},"right":{"$op":"b"},"on":"id","how":"left"}',
    "group": '{"name":"g","op":"group","from":{"$op":"t"},"by":["cliente"],"aggregations":{"total":{"column":"importe",'
             '"func":"sum"},"n":{"func":"size"}}}',
    "compute": '{"name":"c","op":"compute","from":{"$op":"t"},"column":"total","op_type":"multiply",'
               '"columns":["cantidad","precio"]}',
    "date_series": '{"name":"semanas","op":"date_series","start":"today","align_weekday":"monday","align":"next",'
                   '"end":"+1y","step_days":7,"span_days":7}  (o por fila: "from":{"$op":"t"},"start_column":"inicio",'
                   '"count":7,"step_days":1,"span_days":1)',
    "render_document": '{"name":"doc","op":"render_document","output":"outputs/informe.pdf","title":"Informe",'
                       '"content":[{"type":"heading","text":"Ventas"},{"type":"table","table":{"$op":"g"}}]}',
}


class OperationError(Exception):
    pass


def is_operation(name: Any) -> bool:
    return isinstance(name, str) and name in OPS


def result_types(name: str) -> dict:
    return OPS[name][2]


def _is_ref(value: Any) -> bool:
    return isinstance(value, dict) and ("$input" in value or "$op" in value)


def _near_today(text: str, days: int = 45) -> bool:
    import datetime as dt
    try:
        date = dt.date.fromisoformat(text.strip()[:10])
    except ValueError:
        return False
    return abs((date - dt.date.today()).days) <= days


def validate(operation: dict) -> None:
    """Comprobación estática (al planificar). Lanza ValueError con la forma correcta."""
    op = operation["op"]
    name = operation.get("name")
    required, optional, _types = OPS[op]
    keys = set(operation) - {"name", "op"}
    unknown, missing = keys - required - optional, required - keys
    if unknown or missing:
        example = f" Ejemplo: {EXAMPLES[op]}" if op in EXAMPLES else ""
        raise ValueError(f"{name}: op {op} admite {sorted(required)} (obligatorias) y {sorted(optional)}; "
                         f"desconocidas {sorted(unknown)}, faltan {sorted(missing)}.{example}")
    for (enum_op, key), allowed in ENUMS.items():
        value = operation.get(key)
        if enum_op == op and key in operation and not _is_ref(value) and value not in allowed:
            raise ValueError(f"{name}: {key}={value!r} no válido en {op}; usa {list(allowed)}")
    if op == "render_document" and "content" in operation:
        from toolset.reports.render import ReportError, check_content
        try:
            check_content(operation["content"])
        except ReportError as exc:
            raise ValueError(f"{name}: render_document: {exc}") from None
    if op == "filter" and not _is_ref(operation["where"]):
        where = operation["where"]
        if not isinstance(where, list) or not where:
            raise ValueError(f"{name}: where es una lista de {{column, op, value}}")
        for condition in where:
            if not isinstance(condition, dict) or "column" not in condition or condition.get("op") not in T._COMPARATORS:
                raise ValueError(f"{name}: cada condición es {{column, op, value}} con op en {list(T._COMPARATORS)} "
                                 f"(no {condition!r})")
    if op == "group" and not _is_ref(operation["aggregations"]):
        aggregations = operation["aggregations"]
        if not isinstance(aggregations, dict) or not aggregations:
            raise ValueError(f"{name}: aggregations es {{resultado: {{column, func}}}}")
        for out, spec in aggregations.items():
            if not isinstance(spec, dict) or spec.get("func") not in T.AGG_FUNCS:
                raise ValueError(f"{name}: aggregations.{out} necesita func en {list(T.AGG_FUNCS)}")
            if spec["func"] != "size" and "column" not in spec:
                raise ValueError(f"{name}: aggregations.{out} necesita column (salvo func=size)")
    if op == "cast" and not _is_ref(operation["columns"]):
        columns = operation["columns"]
        if not isinstance(columns, dict) or any(kind not in T.CAST_TYPES for kind in columns.values()):
            raise ValueError(f"{name}: columns es {{columna: tipo}} con tipo en {list(T.CAST_TYPES)}")
    if op == "sort" and not _is_ref(operation["by"]):
        by = operation["by"] if isinstance(operation["by"], list) else [operation["by"]]
        for entry in by:
            if not (isinstance(entry, str) or (isinstance(entry, dict) and isinstance(entry.get("column"), str)
                                               and not set(entry) - {"column", "descending", "ascending"})):
                raise ValueError(f"{name}: sort.by es una lista de columnas o de {{column, descending: true|false}}")
    if op == "compute" and not _is_ref(operation.get("op_type")):
        kind = operation["op_type"]
        needs = {"template": "template", "replace": "old", "constant": "value", "add_days": "value",
                 "date_format": "value", "url_params": "value"}.get(kind)
        if needs and needs not in operation:
            raise ValueError(f"{name}: compute {kind} necesita {needs}")
        if kind not in ("template", "constant") and not operation.get("columns"):
            raise ValueError(f"{name}: compute {kind} necesita columns (lista de columnas de origen). "
                             f"Ejemplo: {EXAMPLES['compute']}")
        if kind in ("round", "abs", "upper", "lower", "strip", "replace", "copy", "add_days", "date_format",
                    "url_params") and isinstance(
                operation.get("columns"), list) and len(operation["columns"]) != 1:
            raise ValueError(f"{name}: compute {kind} usa una sola columna en columns")
    if op == "cast" and "date_formats" in operation and not _is_ref(operation["date_formats"]):
        formats = operation["date_formats"]
        lists = list(formats.values()) if isinstance(formats, dict) else [formats]
        if not all(isinstance(f, list) and f and all(isinstance(x, str) and "%" in x for x in f) for f in lists):
            raise ValueError(f"{name}: date_formats es una lista de formatos strptime (['%d/%m/%Y']) o "
                             "{columna: [formatos]}")
        from toolset.system.tools.tabular import _date_pattern
        for fmt in (x for f in lists for x in f):
            try:
                _date_pattern(fmt)
            except ValueError:
                if not re.fullmatch(r"(%[YmdbBHMSyjIp]|[^%])+", fmt):
                    raise ValueError(f"{name}: formato de fecha {fmt!r} no válido") from None
    if op == "join" and operation.get("how") != "cross" and not (
            "on" in operation or {"left_on", "right_on"} <= set(operation)):
        raise ValueError(f"{name}: join necesita on o left_on + right_on (o how='cross' para combinar todas las filas)")
    if op == "join" and operation.get("how") == "cross" and {"on", "left_on", "right_on"} & set(operation):
        raise ValueError(f"{name}: join cross no usa on/left_on/right_on (combina todas las filas)")
    if op == "date_series":
        keys = set(operation)
        if "from" in keys and not {"start_column", "count"} <= keys:
            raise ValueError(f"{name}: date_series con from necesita start_column y count. Ejemplo: {EXAMPLES[op]}")
        if "from" not in keys and ("start" not in keys or not ({"count", "end"} & keys)):
            raise ValueError(f"{name}: date_series necesita start y count o end (o from + start_column + count). "
                             f"Ejemplo: {EXAMPLES[op]}")
        start = operation.get("start")
        if isinstance(start, str) and not operation.get("fixed_start") and _near_today(start):
            raise ValueError(f"{name}: date_series start={start!r} es una fecha cercana a hoy escrita en el plan; "
                             "el robot se repetirá otros días. Si depende del día de ejecución («próximo lunes», "
                             "«desde hoy») usa start='today' con align_weekday/align. Solo si el usuario dio esa "
                             "fecha exacta, añade fixed_start=true.")
    if op == "concat" and not _is_ref(operation["tables"]) and (
            not isinstance(operation["tables"], list) or not operation["tables"]):
        raise ValueError(f"{name}: tables es una lista de tablas")
    if op == "sql_query":
        _check_sql(name, operation, "read")
    if op == "sql_execute":
        if operation.get("allow_write") is not True:
            raise ValueError(f"{name}: sql_execute modifica la base de datos: ponlo solo si la petición lo pide, "
                             "con allow_write=true")
        _check_sql(name, operation, "write")
    if op == "render_document":
        if ("template" in operation) == ("content" in operation):
            raise ValueError(f"{name}: render_document necesita template (ruta .docx/.html) o content (bloques), "
                             f"uno de los dos. Ejemplo: {EXAMPLES['render_document']}")
        content = operation.get("content")
        if isinstance(content, list):
            from toolset.reports.render import BLOCK_TYPES
            for block in content:
                if not isinstance(block, dict) or block.get("type") not in BLOCK_TYPES:
                    raise ValueError(f"{name}: cada bloque de content tiene type en {list(BLOCK_TYPES)}")
                if block["type"] == "table" and "table" not in block:
                    raise ValueError(f"{name}: un bloque table necesita table (p. ej. {{\"$op\": \"...\"}})")
        output = operation.get("output")
        if isinstance(output, str) and Path(output).suffix.lower().lstrip(".") not in ("docx", "pdf", "html") \
                and "format" not in operation:
            raise ValueError(f"{name}: output debe acabar en .docx, .pdf o .html")
        template = operation.get("template")
        if isinstance(template, str) and Path(template).suffix.lower() not in (".docx", ".html", ".htm", ".j2",
                                                                                 ".jinja", ".jinja2"):
            raise ValueError(f"{name}: template debe ser .docx o .html")


def _check_sql(name: str, operation: dict, expected: str) -> None:
    from toolset.database.client import DatabaseError, statement_kind

    sql = operation.get("sql")
    if _is_ref(sql):
        return
    try:
        kind = statement_kind(sql)
    except DatabaseError as exc:
        raise ValueError(f"{name}: {exc}") from None
    if kind != expected:
        raise ValueError(f"{name}: {operation['op']} es para {'consultas SELECT/WITH' if expected == 'read' else 'INSERT/UPDATE/DELETE/MERGE'}")
    connection = operation.get("connection")
    if isinstance(connection, str) and "://" in connection and not connection.startswith("sqlite"):
        raise ValueError(f"{name}: no escribas la URL de la base de datos; usa 'secret:env/DB_...' o un nombre configurado")


def _settings(config: Any) -> dict:
    return ((config or {}).get("configurable") or {})


def base_dir(config: Any) -> Path:
    system = _settings(config).get("system") or {}
    return Path(system.get("base_dir") or ROOT).expanduser().resolve()


def _path(value: Any, config: Any) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise OperationError("path debe ser una ruta de archivo")
    target = Path(value).expanduser()
    return target if target.is_absolute() else base_dir(config) / target


# Archivos que publicó cada tarea (owner = ejecución + ruta de la tarea) con su sha256. Si el motor
# reintenta la tarea, puede reemplazar SU propio resultado anterior (mismo archivo, sin cambios por
# terceros); cualquier otro archivo existente sigue protegido.
_WRITTEN: dict[tuple[str, str], str] = {}


def _owned_overwrite(owner: str | None, target: Path, overwrite: bool) -> bool:
    if overwrite or owner is None or not target.is_file():
        return overwrite
    import hashlib
    recorded = _WRITTEN.get((owner, str(target)))
    return recorded is not None and recorded == hashlib.sha256(target.read_bytes()).hexdigest()


def _remember(owner: str | None, receipt: dict) -> dict:
    if owner is not None and isinstance(receipt, dict) and receipt.get("path") and receipt.get("sha256"):
        _WRITTEN[(owner, str(receipt["path"]))] = receipt["sha256"]
    return receipt


def run(operation: dict, config: Any, owner: str | None = None) -> Any:
    """``operation`` llega con referencias ya resueltas."""
    from toolset.database.client import DatabaseError
    from toolset.reports.render import ReportError

    try:
        return _run(operation, config, owner)
    except (T.TableError, DatabaseError, ReportError, OperationError) as exc:
        raise OperationError(str(exc)) from None
    except FileExistsError as exc:
        raise OperationError(f"el destino ya existe: {exc}. Usa otra ruta u overwrite=true si es un resultado "
                             "anterior de este mismo proceso") from None
    except (KeyError, ValueError, TypeError, AttributeError, IndexError) as exc:
        raise OperationError(f"{type(exc).__name__}: {exc}") from None


def _frame(value: Any, what: str):
    return T.to_frame(value, what)


def _run(o: dict, config: Any, owner: str | None = None) -> Any:
    from toolset.system.common import atomic_output

    op = o["op"]
    if op == "read_table":
        return T.read_table(_path(o["path"], config), o.get("format"), o.get("sheet"), o.get("delimiter"),
                            o.get("encoding", "utf-8-sig"), o.get("header_row", 1), o.get("as_text", True))
    if op == "write_table":
        target = _path(o["path"], config)
        target.parent.mkdir(parents=True, exist_ok=True)
        overwrite = _owned_overwrite(owner, target, bool(o.get("overwrite", False)))
        frame = _frame(o["from"], "from")
        if o.get("columns"):  # columnas (y orden) que pide la petición; {nuevo: original} renombra
            frame = T.select(frame, o["columns"])
        return _remember(owner, T.write_table(frame, target, o.get("format"), o.get("sheet"),
                                              lambda p: atomic_output(p, overwrite=overwrite)))
    if op == "summary":
        return T.summary(_frame(o["from"], "from"))
    if op == "sql_query":
        from toolset.database import client
        settings = client.settings_from(config)
        settings.base_dir = settings.base_dir or str(base_dir(config))
        return client.query(o["connection"], o["sql"], o.get("params"), max_rows=o.get("max_rows"), settings=settings)
    if op == "sql_execute":
        from toolset.database import client
        settings = client.settings_from(config)
        settings.base_dir = settings.base_dir or str(base_dir(config))
        return client.execute(o["connection"], o["sql"], o.get("params"), expect_rows=o.get("expect_rows"),
                              settings=settings, allow_write=o.get("allow_write") is True)
    if op == "render_document":
        from toolset.reports.render import render_document
        reports = _settings(config).get("reports") or {}
        output = Path(str(o["output"])).expanduser()
        output = output if output.is_absolute() else base_dir(config) / output
        overwrite = _owned_overwrite(owner, output, bool(o.get("overwrite", False)))
        return _remember(owner, render_document(output=o["output"], writer=lambda p: atomic_output(p, overwrite=overwrite),
                               base_dir=base_dir(config), template=o.get("template"), data=o.get("data"),
                               content=o.get("content"), title=o.get("title"), format=o.get("format"),
                               css=o.get("css"), docx_pdf_converter=reports.get("docx_pdf_converter", "auto")))
    if op == "join":
        frame = T.join(_frame(o["left"], "left"), _frame(o["right"], "right"), on=o.get("on"),
                       left_on=o.get("left_on"), right_on=o.get("right_on"), how=o.get("how", "inner"),
                       suffixes=o.get("suffixes", ("", "_right")), validate=o.get("validate"),
                       match_text=o.get("match_text", True))
    elif op == "date_series":
        frame = T.date_series(start=o.get("start"), count=o.get("count"), end=o.get("end"),
                              step_days=o.get("step_days"), span_days=o.get("span_days"),
                              align_weekday=o.get("align_weekday"), align=o.get("align", "on_or_after"),
                              source=_frame(o["from"], "from") if "from" in o else None,
                              start_column=o.get("start_column"), start_name=o.get("start_name", "start"),
                              end_name=o.get("end_name", "end"), index_name=o.get("index_name", "index"),
                              date_format=o.get("format"))
    elif op == "concat":
        frame = T.concat([_frame(t, f"tables[{i}]") for i, t in enumerate(o["tables"])], o.get("strict", True))
    else:
        source = _frame(o["from"], "from")
        if op == "select":
            frame = T.select(source, o["columns"])
        elif op == "rename":
            frame = T.rename(source, o["columns"])
        elif op == "filter":
            frame = T.filter_rows(source, o["where"], o.get("mode", "all"))
        elif op == "sort":
            frame = T.sort(source, o["by"])
        elif op == "limit":
            frame = T.limit(source, o["n"], o.get("offset", 0))
        elif op == "group":
            frame = T.group(source, o.get("by"), o["aggregations"])
        elif op == "dedupe":
            frame = T.dedupe(source, o.get("subset"), o.get("keep", "first"))
        elif op == "pivot":
            frame = T.pivot(source, o["index"], o["columns"], o["values"], o.get("func", "sum"), o.get("fill_value"))
        elif op == "unpivot":
            frame = T.unpivot(source, o["id_columns"], o.get("value_columns"), o.get("variable_name", "variable"),
                              o.get("value_name", "value"))
        elif op == "normalize_columns":
            frame = T.normalize_columns(source, o.get("case", "snake"), o.get("strip_accents", True), o.get("rename"))
        elif op == "cast":
            frame = T.cast(source, o["columns"], date_formats=o.get("date_formats"),
                           decimal_separator=o.get("decimal_separator", "."), group_separator=o.get("group_separator"),
                           currency_symbols=o.get("currency_symbols"), errors=o.get("errors", "fail"),
                           true_values=o.get("true_values"), false_values=o.get("false_values"))
        elif op == "compute":
            frame = T.compute(source, o["column"], o["op_type"], o.get("columns"), o.get("value"),
                              o.get("separator", " "), o.get("template"), o.get("digits", 2), o.get("old"),
                              o.get("new", ""))
        elif op == "fill_nulls":
            frame = T.fill_nulls(source, o["values"])
        else:
            raise OperationError(f"op {op!r} desconocida")
    return T.from_frame(frame)


def catalog_lines() -> list[str]:
    """Firmas para el catálogo del planificador."""
    lines = []
    for op, (required, optional, types) in OPS.items():
        args = ", ".join(sorted(required) + [f"{k}?" for k in sorted(optional)])
        result = ", ".join(f"{k}:{v}" for k, v in types.items())
        lines.append(f"op {op}({args}) -> {{{result}}}")
    return lines
