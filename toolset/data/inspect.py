"""Inspección de solo lectura de tablas, bases SQLite y plantillas de documento.

La usa el reconocimiento previo para que el planificador conozca columnas (con el nombre que
dará normalize_columns), esquemas y variables de plantilla sin abrir aplicaciones ni adivinar.
Los nombres llevan prefijo system_ para que el guardián del reconocimiento compruebe ``path``.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from . import tables as T


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PreviewArgs(_Args):
    path: str = Field(description="CSV, XLSX, JSON o JSONL")
    sheet: str | None = None
    delimiter: str | None = None
    rows: int = Field(5, ge=1, le=20)


class PathArgs(_Args):
    path: str


def preview_table(path: str, sheet: str | None = None, delimiter: str | None = None, rows: int = 5) -> dict:
    target = Path(path).expanduser()
    table = T.read_table(target, None, sheet, delimiter)
    frame = T.to_frame(table)
    normalized = list(T.normalize_columns(frame.head(0)).columns)
    info: dict[str, Any] = {"path": str(target), "columns": table["columns"],
                            "normalized_columns": dict(zip(table["columns"], normalized)),
                            "count": table["count"], "sample": table["records"][:rows]}
    if target.suffix.lower() in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        workbook = load_workbook(target, read_only=True)
        info["sheets"] = workbook.sheetnames
        workbook.close()
    return info


def describe_sqlite(path: str) -> dict:
    from toolset.database import client

    target = Path(path).expanduser().resolve()
    connection = f"sqlite:///{target}"
    listing = client.list_tables(connection)
    tables = {}
    for name in listing["tables"][:30]:
        described = client.describe_table(connection, name, sample_rows=2)
        count = client.query(connection, f'SELECT count(*) AS n FROM "{name}"')["records"][0]["n"]
        tables[name] = {"columns": [f"{c['name']} {c['type']}" for c in described["columns"]],
                        "primary_key": described["primary_key"], "foreign_keys": described["foreign_keys"],
                        "rows": count, "sample": described["sample"]}
    return {"connection": connection, "dialect": listing["dialect"], "tables": tables, "views": listing["views"]}


_LOOP = re.compile(r"{%-?\s*(?:tr\s+|tc\s+|p\s+)?for\s+(\w+)\s+in\s+([\w.]+)")
_ATTR = re.compile(r"\b(\w+)\.(\w+)\b")


def inspect_template(path: str) -> dict:
    """Variables que espera una plantilla .docx o .html (Jinja) y los campos de cada lista recorrida."""
    from jinja2 import meta

    from toolset.reports.render import environment

    target = Path(path).expanduser()
    suffix = target.suffix.lower()
    if suffix == ".docx":
        from docxtpl import DocxTemplate
        document = DocxTemplate(str(target))
        variables = sorted(document.get_undeclared_template_variables(environment(autoescape=True)))
        document.init_docx()
        source = document.patch_xml(document.get_xml())
        source = re.sub(r"<[^>]+>", "", source)  # solo el texto con las marcas Jinja
    elif suffix in (".html", ".htm", ".j2", ".jinja", ".jinja2"):
        source = target.read_text(encoding="utf-8")
        env = environment(autoescape=True)
        variables = sorted(meta.find_undeclared_variables(env.parse(source)))
    else:
        raise ValueError("plantilla .docx o .html")
    loops = {}
    for alias, collection in _LOOP.findall(source):
        fields = sorted({attr for name, attr in _ATTR.findall(source) if name == alias})
        loops[collection] = fields
    filters = sorted(set(re.findall(r"\|\s*(\w+)", "".join(re.findall(r"{{.*?}}", source, flags=re.S)))))
    variables = [v for v in variables if v != "today"]
    return {"path": str(target), "format": suffix.lstrip("."), "variables": variables,
            "lists": {name: {"item_fields": fields} for name, fields in loops.items()}, "filters": filters,
            "usage": "render_document data = {" + ", ".join(
                f"{v}: lista de objetos con {loops[v]}" if v in loops else f"{v}: valor" for v in variables) + "}"}


def _tool(name: str, description: str, args, function) -> StructuredTool:
    def run(**values):
        try:
            return json.dumps({"ok": True, "data": function(**values)}, ensure_ascii=False, default=str)
        except Exception as exc:  # noqa: BLE001 - la herramienta informa, no rompe el reconocimiento
            return json.dumps({"ok": False, "error": {"code": type(exc).__name__, "message": str(exc)[:600]}},
                              ensure_ascii=False)
    return StructuredTool.from_function(func=run, name=name, description=description, args_schema=args)


def inspection_tools() -> list[StructuredTool]:
    return [
        _tool("system_preview_table", "Columnas (y el nombre que les dará normalize_columns), número de filas, "
              "hojas y primeras filas de un CSV/XLSX/JSON. Solo lectura.", PreviewArgs, preview_table),
        _tool("system_describe_sqlite", "Tablas, columnas con tipo, claves, número de filas y ejemplos de una base "
              "SQLite local. Solo lectura.", PathArgs, describe_sqlite),
        _tool("system_inspect_template", "Variables que espera una plantilla de documento (.docx o .html con marcas "
              "Jinja) y los campos de cada lista que recorre. Solo lectura.", PathArgs, inspect_template),
    ]
