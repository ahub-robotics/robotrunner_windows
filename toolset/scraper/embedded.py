"""Datos JSON incrustados en la página (estado de hidratación, JSON-LD, __NEXT_DATA__...).

Muchas webs modernas solo pintan en HTML una parte del listado y envían el resto
en un JSON dentro de un <script>. Leerlo evita depender del renderizado.
"""
from __future__ import annotations

import json
import re
from typing import Any

_ASSIGN_PARSE = re.compile(r"(?:window\.|self\.|globalThis\.|var\s+|let\s+|const\s+)?([A-Za-z_$][\w$.]*)\s*=\s*JSON\.parse\(\s*")
_ASSIGN_LITERAL = re.compile(r"(?:window\.|self\.|globalThis\.|var\s+|let\s+|const\s+)?([A-Za-z_$][\w$.]*)\s*=\s*(?=[{\[])")
_TOKEN = re.compile(r'\[\*\]|\[-?\d+\]|\["[^"]*"\]|[^.\[\]]+')


def _js_string(text: str, start: int) -> str | None:
    """Devuelve el contenido de un literal de cadena JS que empieza en start."""
    quote = text[start] if start < len(text) else ""
    if quote not in "\"'`":
        return None
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == quote:
            literal = text[start:index + 1]
            if quote != '"':
                literal = '"' + literal[1:-1].replace('\\' + quote, quote).replace('"', '\\"') + '"'
            try:
                return json.loads(literal)
            except ValueError:
                return None
        index += 1
    return None


def embedded_json(root) -> dict[str, Any]:
    """Nombre → datos de cada bloque JSON válido encontrado en los <script>."""
    blobs: dict[str, Any] = {}
    decoder = json.JSONDecoder()

    def add(name: str, data: Any):
        base, counter = name, 2
        while name in blobs:
            name = f"{base}#{counter}"
            counter += 1
        blobs[name] = data

    for index, script in enumerate(root.iter("script")):
        text = (script.text or "").strip()
        if not text:
            continue
        kind = (script.get("type") or "").lower()
        if "json" in kind:
            try:
                add(script.get("id") or kind.split("/")[-1], json.loads(text))
            except ValueError:
                pass
            continue
        if kind and "javascript" not in kind and kind != "module":
            continue
        for match in _ASSIGN_PARSE.finditer(text):
            inner = _js_string(text, match.end())
            if inner is None:
                continue
            try:
                add(match.group(1).removeprefix("window."), json.loads(inner))
            except ValueError:
                continue
        for match in _ASSIGN_LITERAL.finditer(text):
            try:
                data, _end = decoder.raw_decode(text, match.end())
            except ValueError:
                continue
            if isinstance(data, (dict, list)) and len(json.dumps(data)) > 200:
                add(match.group(1).removeprefix("window."), data)
    return blobs


def json_path(data: Any, path: str) -> list[Any]:
    """Ruta con puntos: a.b[*].c, *.items[0], ["clave.con.puntos"]. Devuelve coincidencias."""
    path = path.strip()
    if path in ("", "$", "."):
        return [data]
    current = [data]
    for token in _TOKEN.findall(path.removeprefix("$.").removeprefix("$")):
        following: list[Any] = []
        for value in current:
            if token == "[*]" or token == "*":
                if isinstance(value, list):
                    following.extend(value)
                elif isinstance(value, dict):
                    following.extend(value.values())
            elif token.startswith("[\""):
                if isinstance(value, dict) and token[2:-2] in value:
                    following.append(value[token[2:-2]])
            elif token.startswith("["):
                position = int(token[1:-1])
                if isinstance(value, list) and -len(value) <= position < len(value):
                    following.append(value[position])
            elif isinstance(value, dict) and token in value:
                following.append(value[token])
            elif isinstance(value, list) and token.lstrip("-").isdigit():
                position = int(token)
                if -len(value) <= position < len(value):
                    following.append(value[position])
        current = following
    return current


def _preview(value: Any, limit: int = 70) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


def json_outline(data: Any, max_chars: int = 5000) -> str:
    """Rutas de las colecciones de objetos (con [*]) y un ejemplo de sus claves."""
    lines: list[str] = []
    used = 0

    def emit(line: str) -> bool:
        nonlocal used
        if used + len(line) > max_chars:
            return False
        lines.append(line)
        used += len(line) + 1
        return True

    def key_path(path: str, key: str) -> str:
        safe = re.fullmatch(r"[^.\[\]\"]+", key) is not None
        return (f"{path}.{key}" if path else key) if safe else f'{path}["{key}"]'

    def walk(value: Any, path: str, depth: int) -> bool:
        if depth > 8:
            return True
        if isinstance(value, list):
            objects = [item for item in value if isinstance(item, dict)]
            if len(objects) >= 2:
                sample = objects[0]
                fields = ", ".join(f"{key}={_preview(item)}" for key, item in list(sample.items())[:18])
                if not emit(f"{path}[*]  ({len(value)} elementos) · {fields}"):
                    return False
                return walk(sample, f"{path}[*]", depth + 1)
            return True
        if isinstance(value, dict):
            for key, item in value.items():
                if isinstance(item, (dict, list)) and not walk(item, key_path(path, key), depth + 1):
                    return False
        return True

    if isinstance(data, dict):
        emit("claves raíz: " + ", ".join(list(data)[:30]))
    complete = walk(data, "", 0)
    if not complete:
        lines.append("… [esquema truncado; usa scraper_probe con selector_type='json' para explorar]")
    return "\n".join(lines)
