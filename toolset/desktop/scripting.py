"""Guardar y cerrar documentos por el diccionario de scripting de la app (macOS).

Sin foco ni teclado: funciona con la app en segundo plano, que es como trabaja
este robot. Solo apps con scripting estándar de documentos (TextEdit, Pages,
Numbers, Keynote, Preview...). Devuelve errores explícitos, nunca adivina.
"""
from __future__ import annotations

import json
import subprocess
import sys

from langchain_core.tools import tool


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _run(script: str, timeout: int = 15) -> tuple[bool, str]:
    if sys.platform != "darwin":
        return False, "Solo disponible en macOS"
    try:
        process = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, ("La app no responde a órdenes: puede estar bloqueada (un diálogo abierto o una "
                       "instancia anterior colgada) o macOS espera el permiso de Automatización. Cierra la app "
                       "con desktop_close_app, vuelve a abrir el documento y repite; si persiste, usa otra vía.")
    return process.returncode == 0, (process.stdout or process.stderr).strip()


def _document(app: str, document: str) -> str:
    return f"(first document of application {_quote(app)} whose name is {_quote(document)})"


@tool("desktop_save_document")
def save_document(app: str, document: str) -> str:
    """Guarda un documento abierto (por su nombre de ventana, p. ej. notas.txt) sin foco ni teclado.
    Úsalo tras editar con desktop_set_value; verifica después el archivo en disco."""
    ok, output = _run(f"tell application {_quote(app)} to save {_document(app, document)}")
    return json.dumps({"ok": ok, "app": app, "document": document, **({} if ok else {"error": output[:300]})},
                      ensure_ascii=False)


@tool("desktop_close_document")
def close_document(app: str, document: str, save: bool = True) -> str:
    """Cierra un documento abierto sin foco; save=true lo guarda antes (sin diálogo)."""
    saving = "yes" if save else "no"
    ok, output = _run(f"tell application {_quote(app)} to close {_document(app, document)} saving {saving}")
    return json.dumps({"ok": ok, "app": app, "document": document, "saved": ok and save,
                       **({} if ok else {"error": output[:300]})}, ensure_ascii=False)


@tool("desktop_list_documents")
def list_documents(app: str) -> str:
    """Lista los documentos abiertos en la app con su nombre y ruta en disco, sin foco.
    Úsalo para confirmar que un documento abierto es el archivo que te piden antes de editarlo."""
    script = (f'tell application {_quote(app)}\n set out to ""\n repeat with d in documents\n'
              ' set p to ""\n try\n set p to path of d\n end try\n'
              ' set out to out & name of d & tab & p & linefeed\n end repeat\n return out\nend tell')
    ok, output = _run(script)
    if not ok:
        return json.dumps({"ok": False, "app": app, "error": output[:300]}, ensure_ascii=False)
    documents = [dict(zip(("name", "path"), (line.split("\t") + [""])[:2]))
                 for line in output.splitlines() if line.strip()]
    return json.dumps({"ok": True, "app": app, "documents": documents}, ensure_ascii=False)


DOCUMENT_TOOLS = [save_document, close_document, list_documents]
