"""Documentos de salida (Word, PDF, HTML) a partir de plantillas o de bloques, sin modelo.

Tres formas, todas deterministas:
- Plantilla Word (.docx) con marcas Jinja ({{ cliente }}, {% for f in filas %}...): docxtpl.
  Salida .docx; .pdf si hay un convertidor (LibreOffice, o Microsoft Word si se habilita).
- Plantilla HTML (.html/.htm/.j2) con Jinja → .html o .pdf (xhtml2pdf, sin programas externos).
- Sin plantilla, ``content``: lista de bloques {type: heading|paragraph|table|list|key_values|page_break}
  → .docx (python-docx) o .pdf/.html.

Las plantillas se evalúan en un entorno Jinja aislado (sandbox) y con variables estrictas: una
marca sin dato falla diciendo cuál, en vez de dejar un hueco en el documento.
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime as _dt
import hashlib
import html
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

FORMATS = ("docx", "pdf", "html")
BLOCK_TYPES = ("heading", "paragraph", "table", "list", "key_values", "page_break")
# Claves de cada bloque: (obligatorias, opcionales). "type" va siempre.
BLOCK_KEYS = {
    "heading": ({"text"}, {"level"}),
    "paragraph": ({"text"}, set()),
    "table": ({"table"}, {"columns", "headers", "number_format"}),
    "list": ({"items"}, {"ordered"}),
    "key_values": ({"items"}, set()),
    "page_break": (set(), set()),
}
# Confusiones habituales: clave usada -> clave correcta, para que el error diga qué escribir.
_KEY_HINTS = {"values": "items", "data": "items", "rows": "table", "content": "text", "title": "text",
              "elements": "items", "pairs": "items", "body": "text"}
DEFAULT_CSS = """
@page { size: a4 portrait; margin: 2cm; }
body { font-family: Helvetica; font-size: 10pt; color: #222; }
h1 { font-size: 18pt; margin: 0 0 8pt 0; } h2 { font-size: 14pt; margin: 12pt 0 6pt 0; }
h3 { font-size: 12pt; margin: 10pt 0 4pt 0; } p { margin: 0 0 6pt 0; }
table { width: 100%; margin: 6pt 0 10pt 0; }
th { background-color: #e8e8e8; font-weight: bold; text-align: left; border: 0.5pt solid #999; padding: 3pt; }
td { border: 0.5pt solid #bbb; padding: 3pt; } td.num { text-align: right; }
"""


class ReportError(Exception):
    pass


# --------------------------------------------------------------------------- Jinja

def _number(value: Any, decimals: int = 2, decimal: str = ",", thousands: str = ".") -> str:
    if value is None or value == "":
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    text = f"{number:,.{int(decimals)}f}"
    return text.replace(",", "\x00").replace(".", decimal).replace("\x00", thousands)


def _date(value: Any, fmt: str = "%d/%m/%Y") -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.strftime(fmt)
    try:
        return _dt.datetime.fromisoformat(str(value)).strftime(fmt)
    except ValueError:
        return str(value)


def environment(autoescape: bool):
    try:
        from jinja2 import StrictUndefined
        from jinja2.sandbox import SandboxedEnvironment
    except ImportError:
        raise ReportError("falta jinja2: pip install jinja2") from None
    env = SandboxedEnvironment(undefined=StrictUndefined, autoescape=autoescape, trim_blocks=True, lstrip_blocks=True)
    env.filters.update({"num": _number, "fecha": _date, "date": _date})
    env.globals["today"] = _dt.date.today().isoformat()
    return env


def _jinja_error(exc: Exception, template: str) -> ReportError:
    message = str(exc)
    if type(exc).__name__ == "UndefinedError":
        return ReportError(f"la plantilla {template!r} usa un dato que no se ha pasado: {message}. "
                           "Pásalo en data con ese nombre")
    return ReportError(f"plantilla {template!r}: {type(exc).__name__}: {message}")


# --------------------------------------------------------------------------- bloques

def readable_header(column: Any) -> str:
    """Título legible por defecto para un nombre técnico: precio_medio -> «Precio medio»."""
    text = str(column).replace("_", " ").replace("-", " ").strip()
    text = " ".join(text.split())
    return text[:1].upper() + text[1:] if text else str(column)


def readable_value(value: Any) -> Any:
    """Sin formato explícito, un decimal se muestra con 2 decimales; enteros y textos, tal cual."""
    if isinstance(value, float) and value == value and value not in (float("inf"), float("-inf")):
        return _number(value, 2) if not value.is_integer() else _number(value, 0)
    return value


def _table_headers(given: Any, columns: list[str]) -> list[str]:
    """Títulos de columna: diccionario {columna: título} o lista por posición; sin ellos, legibles."""
    if given is None or given == {} or given == []:
        return [readable_header(c) for c in columns]
    if isinstance(given, dict):
        return [str(given[c]) if c in given else readable_header(c) for c in columns]
    if isinstance(given, (list, tuple)):
        if len(given) != len(columns):
            raise ReportError(f"bloque table: headers trae {len(given)} títulos para {len(columns)} columnas "
                              f"{columns}; usa una lista con uno por columna o un objeto {{columna: título}}")
        return [str(h) for h in given]
    raise ReportError(f"bloque table: headers debe ser un objeto {{columna: título}} o una lista de títulos, "
                      f"no {type(given).__name__}")


def _table_parts(block: dict) -> tuple[list[str], list[str], list[list[Any]]]:
    from toolset.data.tables import from_frame, to_frame

    table = from_frame(to_frame(block.get("table"), "bloque table"))
    columns = block.get("columns") or table["columns"]
    missing = [c for c in columns if c not in table["columns"]]
    if missing:
        raise ReportError(f"bloque table: columnas {missing} no existen; disponibles {table['columns']}")
    headers = _table_headers(block.get("headers"), columns)
    formats = block.get("number_format") or {}
    rows = []
    for record in table["records"]:
        row = []
        for column in columns:
            value = record.get(column)
            if column in formats and value not in (None, ""):
                spec = formats[column] if isinstance(formats[column], dict) else {"decimals": formats[column]}
                value = _number(value, **spec)
            else:
                value = readable_value(value)
            row.append("" if value is None else value)
        rows.append(row)
    return columns, headers, rows


@contextmanager
def _block_errors(position: int, block: dict):
    """Un bloque mal formado es un error de contenido corregible, no un fallo interno."""
    try:
        yield
    except ReportError as exc:
        raise ReportError(f"bloque {position} ({block.get('type')}): {exc}") from None
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ReportError(f"bloque {position} ({block.get('type')}) mal formado: {type(exc).__name__}: {exc}. "
                          f"Claves recibidas: {sorted(map(str, block))}") from None


def _is_reference(value: Any) -> bool:
    return isinstance(value, dict) and ("$input" in value or "$op" in value or "$template" in value)


def check_block_shape(position: int, block: Any, *, resolved: bool = True) -> None:
    """Claves de un bloque y que no esté vacío. Con resolved=False (al planificar) los valores que
    son referencias ($input/$op) no se juzgan: solo las claves y los valores literales."""
    if not isinstance(block, dict) or block.get("type") not in BLOCK_TYPES:
        raise ReportError(f"bloque {position}: type debe ser uno de {list(BLOCK_TYPES)}")
    kind = block["type"]
    required, optional = BLOCK_KEYS[kind]
    keys = set(block) - {"type"}
    unknown, missing = sorted(keys - required - optional), sorted(required - keys)
    if unknown or missing:
        hints = [f"usa {_KEY_HINTS[k]}, no {k}" for k in unknown if _KEY_HINTS.get(k) in required | optional]
        raise ReportError(f"bloque {position} ({kind}): admite {sorted(required)} (obligatorias) y "
                          f"{sorted(optional)}; desconocidas {unknown}, faltan {missing}"
                          + (f" ({'; '.join(hints)})" if hints else ""))

    def literal(key: str) -> bool:
        return key in block and (resolved or not _is_reference(block[key]))

    if kind in ("heading", "paragraph") and literal("text") and not str(block["text"] or "").strip():
        raise ReportError(f"bloque {position} ({kind}): text está vacío")
    if kind == "list" and literal("items"):
        items = block["items"]
        if not isinstance(items, list) or not items:
            raise ReportError(f"bloque {position} (list): items es una lista no vacía de textos")
    if kind == "key_values" and literal("items"):
        items = block["items"]
        if not isinstance(items, dict) or not items:
            raise ReportError(f"bloque {position} (key_values): items es un objeto no vacío {{etiqueta: valor}}")


def _check_blocks(content: Any) -> list[dict]:
    if not isinstance(content, list) or not content:
        raise ReportError("content es una lista de bloques {type: ...}")
    for position, block in enumerate(content):
        check_block_shape(position, block)
    return content


def check_content(content: Any) -> None:
    """Comprobación al planificar: content literal (los valores pueden ser referencias)."""
    if _is_reference(content):
        return
    if not isinstance(content, list) or not content:
        raise ReportError("content es una lista no vacía de bloques {type: ...}")
    for position, block in enumerate(content):
        check_block_shape(position, block, resolved=False)


def blocks_to_html(content: list[dict], title: str | None = None, css: str | None = None) -> str:
    parts = [f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(title or '')}</title>"
             f"<style>{DEFAULT_CSS}{css or ''}</style></head><body>"]
    for position, block in enumerate(_check_blocks(content)):
        with _block_errors(position, block):
            _html_block(parts, block)
    parts.append("</body></html>")
    return "".join(parts)


def _html_block(parts: list[str], block: dict) -> None:
    kind = block["type"]
    if kind == "heading":
        level = min(max(int(block.get("level", 1)), 1), 3)
        parts.append(f"<h{level}>{html.escape(str(block.get('text', '')))}</h{level}>")
    elif kind == "paragraph":
        parts.append("<p>" + html.escape(str(block.get("text", ""))).replace("\n", "<br/>") + "</p>")
    elif kind == "list":
        items = "".join(f"<li>{html.escape(str(i))}</li>" for i in block.get("items") or [])
        parts.append(f"<{'ol' if block.get('ordered') else 'ul'}>{items}</{'ol' if block.get('ordered') else 'ul'}>")
    elif kind == "key_values":
        rows = "".join(f"<tr><th>{html.escape(str(k))}</th><td>{html.escape(str(readable_value(v)))}</td></tr>"
                       for k, v in (block.get("items") or {}).items())
        parts.append(f"<table>{rows}</table>")
    elif kind == "table":
        _columns, headers, rows = _table_parts(block)
        head = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
        body = "".join("<tr>" + "".join(
            f"<td class='{'num' if isinstance(v, (int, float)) or _looks_numeric(v) else ''}'>"
            f"{html.escape(str(v))}</td>" for v in row) + "</tr>" for row in rows)
        parts.append(f"<table repeat='1'><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>")
    elif kind == "page_break":
        parts.append("<pdf:nextpage />")


def _looks_numeric(value: Any) -> bool:
    text = str(value).replace(".", "").replace(",", "").replace("-", "").replace(" ", "")
    return bool(text) and text.isdigit()


def blocks_to_docx(content: list[dict], path: Path, title: str | None = None) -> None:
    try:
        from docx import Document
        from docx.enum.text import WD_BREAK
    except ImportError:
        raise ReportError("falta python-docx: pip install python-docx") from None
    document = Document()
    if title:
        document.core_properties.title = title
    for position, block in enumerate(_check_blocks(content)):
        with _block_errors(position, block):
            _docx_block(document, block, WD_BREAK)
    document.save(str(path))


def _docx_block(document: Any, block: dict, WD_BREAK: Any) -> None:
    kind = block["type"]
    if kind == "heading":
        document.add_heading(str(block.get("text", "")), level=min(max(int(block.get("level", 1)), 1), 3))
    elif kind == "paragraph":
        document.add_paragraph(str(block.get("text", "")))
    elif kind == "list":
        style = "List Number" if block.get("ordered") else "List Bullet"
        for item in block.get("items") or []:
            document.add_paragraph(str(item), style=style)
    elif kind == "key_values":
        items = list((block.get("items") or {}).items())
        table = document.add_table(rows=len(items), cols=2)
        table.style = "Table Grid"
        for row, (key, value) in zip(table.rows, items):
            row.cells[0].text, row.cells[1].text = str(key), str(readable_value(value))
            row.cells[0].paragraphs[0].runs[0].bold = True
    elif kind == "table":
        _columns, headers, rows = _table_parts(block)
        table = document.add_table(rows=1, cols=len(headers))
        table.style = "Table Grid"
        for cell, header in zip(table.rows[0].cells, headers):
            cell.text = header
            cell.paragraphs[0].runs[0].bold = True
        for values in rows:
            cells = table.add_row().cells
            for cell, value in zip(cells, values):
                cell.text = str(value)
        document.add_paragraph()
    elif kind == "page_break":
        document.add_paragraph().add_run().add_break(WD_BREAK.PAGE)


# --------------------------------------------------------------------------- conversores

def html_to_pdf(markup: str, path: Path, base_dir: Path) -> None:
    try:
        from xhtml2pdf import pisa
    except ImportError:
        raise ReportError("falta xhtml2pdf: pip install xhtml2pdf") from None
    if "<style" not in markup.lower():
        markup = markup.replace("<head>", f"<head><style>{DEFAULT_CSS}</style>", 1) if "<head>" in markup \
            else f"<html><head><meta charset='utf-8'><style>{DEFAULT_CSS}</style></head><body>{markup}</body></html>"

    def link_callback(uri: str, _rel: str) -> str:  # imágenes/CSS locales relativos a la plantilla
        if "://" in uri:
            raise ReportError(f"la plantilla enlaza un recurso remoto ({uri}); usa archivos locales")
        candidate = (base_dir / uri).resolve()
        return str(candidate)

    with open(path, "wb") as stream:
        status = pisa.CreatePDF(markup, dest=stream, encoding="utf-8", link_callback=link_callback)
    if status.err:
        raise ReportError(f"no se pudo generar el PDF ({status.err} errores en el HTML)")


def docx_to_pdf(source: Path, target: Path, converter: str = "auto", timeout: int = 180) -> str:
    """Convierte con LibreOffice (soffice) o, si converter='word', con Microsoft Word (macOS)."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice") or next(
        (p for p in ("/Applications/LibreOffice.app/Contents/MacOS/soffice",) if os.path.exists(p)), None)
    if converter in ("auto", "libreoffice") and soffice:
        with tempfile.TemporaryDirectory() as outdir:
            run = subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", outdir, str(source)],
                                 capture_output=True, text=True, timeout=timeout)
            produced = Path(outdir) / (source.stem + ".pdf")
            if run.returncode != 0 or not produced.exists():
                raise ReportError(f"LibreOffice no convirtió el documento: {(run.stderr or run.stdout)[-400:]}")
            shutil.copyfile(produced, target)
        return "libreoffice"
    if converter == "word":
        script = ('on run argv\n tell application "Microsoft Word"\n'
                  '  set d to open file name (item 1 of argv)\n'
                  '  save as d file name (item 2 of argv) file format format PDF\n'
                  '  close d saving no\n end tell\nend run')
        run = subprocess.run(["osascript", "-e", script, str(source), str(target)], capture_output=True, text=True,
                             timeout=timeout)
        if run.returncode != 0 or not target.exists():
            raise ReportError(f"Microsoft Word no convirtió el documento: {run.stderr[-400:]}")
        return "word"
    raise ReportError("no hay convertidor de Word a PDF (instala LibreOffice o configura "
                      "configurable.reports.docx_pdf_converter='word'); para PDF usa una plantilla HTML o content")


# --------------------------------------------------------------------------- entrada principal

def _format(output: Path, fmt: str | None) -> str:
    fmt = (fmt or output.suffix.lstrip(".")).lower()
    if fmt not in FORMATS:
        raise ReportError(f"formato {fmt!r} no admitido; usa {list(FORMATS)} (por la extensión de output o format)")
    return fmt


def _resolve(path: str, base_dir: Path) -> Path:
    target = Path(os.path.expanduser(str(path)))
    return target if target.is_absolute() else base_dir / target


def render_document(*, output: str, writer: Callable[[Path], Any], base_dir: Path, template: str | None = None,
                    data: dict | None = None, content: list | None = None, title: str | None = None,
                    format: str | None = None, css: str | None = None,
                    docx_pdf_converter: str = "auto") -> dict[str, Any]:
    """``writer(path)`` es un context manager de publicación atómica (no sobrescribe salvo que se pida)."""
    base_dir = Path(base_dir)
    target = _resolve(output, base_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    fmt = _format(target, format)
    if (template is None) == (content is None):
        raise ReportError("indica template (plantilla .docx/.html) o content (bloques), no ambos")
    if data is not None and not isinstance(data, dict):
        raise ReportError("data es un objeto {nombre: valor} con los datos de la plantilla")
    data = data or {}
    converter = None
    with writer(target) as temporary:
        temporary = Path(temporary)
        if template is not None:
            source = _resolve(template, base_dir)
            if not source.is_file():
                raise ReportError(f"no existe la plantilla {str(source)!r}")
            kind = source.suffix.lower()
            if kind == ".docx":
                if fmt == "html":
                    raise ReportError("una plantilla .docx produce .docx o .pdf, no .html")
                try:
                    from docxtpl import DocxTemplate
                except ImportError:
                    raise ReportError("falta docxtpl: pip install docxtpl") from None
                document = DocxTemplate(str(source))
                try:
                    document.render(data, jinja_env=environment(autoescape=True))
                except Exception as exc:
                    raise _jinja_error(exc, source.name) from None
                if fmt == "docx":
                    document.save(str(temporary))
                else:
                    with tempfile.TemporaryDirectory() as work:
                        middle = Path(work) / (target.stem + ".docx")
                        document.save(str(middle))
                        converter = docx_to_pdf(middle, temporary, docx_pdf_converter)
            elif kind in (".html", ".htm", ".j2", ".jinja", ".jinja2"):
                if fmt == "docx":
                    raise ReportError("una plantilla HTML produce .html o .pdf; para Word usa plantilla .docx o content")
                env = environment(autoescape=True)
                try:
                    markup = env.from_string(source.read_text(encoding="utf-8")).render(**data)
                except Exception as exc:
                    raise _jinja_error(exc, source.name) from None
                if fmt == "html":
                    temporary.write_text(markup, encoding="utf-8")
                else:
                    html_to_pdf(markup, temporary, source.parent)
            else:
                raise ReportError(f"tipo de plantilla {kind!r} no admitido: usa .docx o .html")
        else:
            if fmt == "docx":
                blocks_to_docx(content, temporary, title)
            else:
                markup = blocks_to_html(content, title, css)
                if fmt == "html":
                    temporary.write_text(markup, encoding="utf-8")
                else:
                    html_to_pdf(markup, temporary, base_dir)
    from toolset.data.tables import _readable
    _readable(target)
    payload = target.read_bytes()
    receipt: dict[str, Any] = {"path": str(target), "format": fmt, "bytes": len(payload),
                               "sha256": hashlib.sha256(payload).hexdigest(), "pages": None}
    if fmt == "pdf":
        try:
            from pypdf import PdfReader
            receipt["pages"] = len(PdfReader(str(target)).pages)
        except Exception:
            receipt["pages"] = None
    receipt["converter"] = converter  # None si no hubo conversión de Word a PDF
    return receipt


def read_document_text(path: Path, max_chars: int = 4000) -> str:
    """Texto de un .docx/.pdf/.html generado (para comprobar el resultado en pruebas o por un agente)."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader
        text = "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
    elif suffix == ".docx":
        from docx import Document
        document = Document(str(path))
        text = "\n".join([p.text for p in document.paragraphs] + [
            " | ".join(c.text for c in row.cells) for table in document.tables for row in table.rows])
    else:
        text = path.read_text(encoding="utf-8", errors="replace")
    return text[:max_chars]
