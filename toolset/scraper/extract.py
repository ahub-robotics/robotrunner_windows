"""Aplicación determinista de recetas y resumen compacto del DOM para el LLM."""
from __future__ import annotations

from functools import lru_cache
import json
import math
import re
from typing import Any
from urllib.parse import urljoin

from lxml import etree, html as lxml_html
from lxml.cssselect import CSSSelector

from .embedded import embedded_json, json_path
from .recipe import FieldSpec, Recipe

_PSEUDO = re.compile(r"::(text|attr\(([^)]+)\))\s*$")
_FALSE = {"", "0", "false", "no", "none", "null", "n/a", "out of stock", "agotado"}


class SelectorError(ValueError):
    """Selector inválido para la sintaxis indicada."""


def parse_html(text: str, base_url: str | None = None):
    if not text or not text.strip():
        raise ValueError("Documento HTML vacío.")
    try:
        root = lxml_html.document_fromstring(text)
    except (etree.ParserError, ValueError):
        root = lxml_html.fromstring(text.encode("utf-8", "replace"))
    if base_url:
        try:
            root.make_links_absolute(base_url, resolve_base_href=True, handle_failures="ignore")
        except (TypeError, ValueError):
            root.make_links_absolute(base_url, resolve_base_href=True)
    return root


def _split_pseudo(selector: str, attribute: str) -> tuple[str, str]:
    """Admite la notación de Scrapy/parsel: a::attr(href), h1::text."""
    match = _PSEUDO.search(selector)
    if not match:
        return selector, attribute
    base = selector[:match.start()].strip() or "*"
    return base, ("text" if match.group(1) == "text" else match.group(2).strip())


@lru_cache(maxsize=512)
def _compile(selector: str, selector_type: str):
    try:
        if selector_type == "css":
            return CSSSelector(selector)
        return etree.XPath(selector)
    except Exception as exc:  # cssselect y lxml usan excepciones propias.
        raise SelectorError(f"Selector {selector_type} inválido {selector!r}: {exc}") from exc


def select(node, selector: str, selector_type: str = "css") -> list:
    return list(_compile(selector, selector_type)(node))


def clean_text(value: str) -> str:
    return " ".join(value.split())


def node_value(match, attribute: str) -> str | None:
    if isinstance(match, str):  # XPath @attr o text()
        return clean_text(str(match))
    if not isinstance(match, etree._Element):
        return clean_text(str(match))
    if attribute == "text":
        return clean_text(match.text_content())
    if attribute == "html":
        return etree.tostring(match, encoding="unicode", with_tail=False)
    value = match.get(attribute)
    return None if value is None else clean_text(value)


def parse_number(text: str) -> float | None:
    """Interpreta 1,234.56 · 1.234,56 · £51.77 · 12 500 € · -3."""
    match = re.search(r"-?\d[\d\s.,'  ]*", text)
    if not match:
        return None
    raw = re.sub(r"[\s'  ]", "", match.group(0)).rstrip(".,")
    if "," in raw and "." in raw:
        decimal = "," if raw.rfind(",") > raw.rfind(".") else "."
        raw = raw.replace("." if decimal == "," else ",", "").replace(",", ".")
    elif "," in raw:
        parts = raw.split(",")
        raw = raw.replace(",", "") if len(parts) > 2 or len(parts[-1]) == 3 else raw.replace(",", ".")
    elif raw.count(".") > 1 or (raw.count(".") == 1 and len(raw.split(".")[-1]) == 3
                                and raw.split(".")[0].lstrip("-") not in ("", "0")):
        raw = raw.replace(".", "")
    try:
        number = float(raw)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def convert(value: Any, spec: FieldSpec, base_url: str) -> Any:
    """Convierte al tipo declarado; lanza ValueError si el texto no encaja."""
    if value is None:
        return None
    if isinstance(value, list):
        return [convert(item, spec, base_url) for item in value]
    if isinstance(value, bool) and spec.type == "boolean":
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if spec.type == "integer":
            if value != int(value):
                raise ValueError(f"{value} no es un entero")
            return int(value)
        if spec.type == "number":
            return value
        value = str(value)
    if not isinstance(value, str):
        return value
    if spec.type == "string":
        return value
    if spec.type == "url":
        return urljoin(base_url, value)
    if spec.type == "boolean":
        return value.strip().lower() not in _FALSE
    number = parse_number(value)
    if number is None:
        raise ValueError(f"'{value[:60]}' no es un número")
    if spec.type == "integer":
        if number != int(number):
            raise ValueError(f"'{value[:60]}' no es un entero")
        return int(number)
    return number


def _post(text: str, spec: FieldSpec) -> Any:
    if spec.regex:
        match = re.search(spec.regex, text, flags=re.S)
        if not match:
            return None
        text = clean_text(match.group(1) if match.groups() else match.group(0))
    if spec.value_map is not None:
        if text in spec.value_map:
            return spec.value_map[text]
        # Las clases suelen venir juntas: "star-rating Three".
        for token in text.split():
            if token in spec.value_map:
                return spec.value_map[token]
        return None
    return text


def _json_values(scope, spec: FieldSpec) -> list:
    values = []
    for value in json_path(scope, spec.selector):
        if isinstance(value, list):
            values.extend(value)
        else:
            values.append(value)
    result = []
    for value in values:
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        if isinstance(value, str):
            value = clean_text(value)
        if spec.regex or spec.value_map is not None:
            value = _post(str(value), spec) if value is not None else None
        result.append(value)
    return result


def extract_field(scope, spec: FieldSpec, base_url: str) -> tuple[Any, str | None]:
    """Devuelve (valor, error). error es None, 'missing' o el detalle de conversión."""
    if spec.selector_type == "json":
        values = _json_values(scope, spec) if not isinstance(scope, etree._Element) else []
    else:
        if not isinstance(scope, etree._Element):
            raise SelectorError(f"El campo {spec.name!r} usa {spec.selector_type} sobre un elemento JSON.")
        selector, attribute = _split_pseudo(spec.selector, spec.attribute)
        matches = select(scope, selector, spec.selector_type)
        values = [node_value(match, attribute) for match in matches]
        values = [_post(value, spec) for value in values if value not in (None, "")]
    values = [value for value in values if value not in (None, "")]
    if not values:
        return spec.default, ("missing" if spec.required and spec.default is None else None)
    raw = values if spec.many else values[0]
    try:
        converted = convert(raw, spec, base_url)
    except ValueError as exc:
        return None, f"type: {exc}"
    if spec.many and spec.join is not None:
        converted = spec.join.join(str(item) for item in converted)
    return converted, None


def _fill_down(recipe: Recipe, items: list[dict], errors: list[dict]) -> None:
    """Campos fill_down: un elemento sin valor hereda el del anterior (filas agrupadas)."""
    names = [spec.name for spec in recipe.fields if spec.fill_down]
    if not names or recipe.page_type != "list":
        return
    filled = set()
    for name in names:
        previous = None
        for index, row in enumerate(items):
            if row.get(name) in (None, "", []):
                if previous is not None:
                    row[name] = previous
                    filled.add((index, name))
            else:
                previous = row[name]
    errors[:] = [error for error in errors
                 if not (error.get("error") == "missing" and (error["item_index"], error["field"]) in filled)]


def page_is_empty(root, url: str, marker) -> bool:
    """True si la página muestra la señal de 'sin resultados' de la receta."""
    if marker.url_pattern and re.search(marker.url_pattern, url or ""):
        return True
    if marker.selector and select(root, marker.selector, marker.selector_type):
        return True
    if marker.text:
        body = root.find(".//body")
        text = clean_text((body if body is not None else root).text_content()).casefold()
        if clean_text(marker.text).casefold() in text:
            return True
    return False


def extract_page(document: str, url: str, recipe: Recipe) -> dict[str, Any]:
    """Aplica la receta a una página: filas, errores por campo y siguiente URL."""
    root = parse_html(document, url)
    blob = None
    if recipe.json_blob:
        blobs = embedded_json(root)
        if recipe.json_blob not in blobs:
            raise SelectorError(f"No hay bloque JSON {recipe.json_blob!r}; disponibles: {sorted(blobs)}")
        blob = blobs[recipe.json_blob]
    if recipe.page_type == "list" and recipe.item_selector_type == "json":
        scopes = json_path(blob, recipe.item_selector)
    elif recipe.page_type == "list":
        scopes = select(root, recipe.item_selector, recipe.item_selector_type)
        scopes = [scope for scope in scopes if isinstance(scope, etree._Element)]
    else:
        scopes = [root]
    if recipe.page_type == "detail" and blob is not None:
        # En fichas, los campos json se leen del bloque y el resto del HTML.
        scopes = [(root, blob)]
    items, errors = [], []
    for index, scope in enumerate(scopes):
        row = {}
        for spec in recipe.fields:
            target = scope
            if isinstance(scope, tuple):
                target = scope[1] if spec.selector_type == "json" else scope[0]
            value, error = extract_field(target, spec, url)
            row[spec.name] = value
            if error:
                errors.append({"item_index": index, "field": spec.name, "error": error})
        items.append(row)
    _fill_down(recipe, items, errors)
    empty = False
    if recipe.empty_marker is not None and (recipe.page_type == "detail" or not items):
        empty = page_is_empty(root, url, recipe.empty_marker)
        if empty:
            items, errors = [], []
    next_url = None
    pagination = recipe.pagination
    if pagination and pagination.next_selector:
        selector, attribute = _split_pseudo(pagination.next_selector, "href")
        for match in select(root, selector, pagination.next_selector_type):
            value = node_value(match, attribute)
            if value:
                next_url = urljoin(url, value)
                break
    title = select(root, "//title", "xpath")
    return {"items": items, "errors": errors, "next_url": next_url, "empty": empty,
            "title": clean_text(title[0].text_content())[:200] if title else ""}


def _short(value):
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    return value if not isinstance(value, str) or len(value) <= 300 else value[:300] + "…"


def probe(document: str, url: str, selector: str, selector_type: str = "css",
          attribute: str = "text", item_selector: str | None = None,
          item_selector_type: str = "css", limit: int = 10, json_blob: str | None = None) -> dict[str, Any]:
    """Prueba un selector y devuelve número de coincidencias y primeros valores."""
    root = parse_html(document, url)
    blob = None
    if selector_type == "json" or item_selector_type == "json":
        blobs = embedded_json(root)
        if json_blob not in blobs:
            raise SelectorError(f"Indica json_blob; bloques disponibles: {sorted(blobs)}")
        blob = blobs[json_blob]
    scopes = [blob if selector_type == "json" else root]
    if item_selector:
        if item_selector_type == "json":
            scopes = json_path(blob, item_selector)
        else:
            scopes = [scope for scope in select(root, item_selector, item_selector_type)
                      if isinstance(scope, etree._Element)]
    total, values = 0, []
    if selector_type == "json":
        for scope in scopes:
            matches = json_path(scope, selector)
            total += len(matches)
            values.extend(_short(match) for match in matches[:max(0, limit - len(values))])
        return {"scopes": len(scopes), "matches": total, "values": values}
    selector, attribute = _split_pseudo(selector, attribute)
    for scope in scopes:
        matches = select(scope, selector, selector_type)
        total += len(matches)
        for match in matches:
            if len(values) >= limit:
                break
            values.append(_short(node_value(match, attribute)))
    return {"scopes": len(scopes), "matches": total, "values": values}


# ---------------------------------------------------------------------------
# Resumen del DOM: estructura y atributos estables, sin scripts ni repeticiones.
# ---------------------------------------------------------------------------
_DROP = {"script", "style", "noscript", "svg", "iframe", "template", "link", "meta", "head", "path"}
_KEEP_ATTRS = ("id", "class", "href", "src", "alt", "title", "name", "type", "value", "content",
               "itemprop", "itemtype", "role", "aria-label", "datetime", "rel", "for")


def _signature(node) -> tuple:
    return node.tag, (node.get("class") or "").strip()


def _describe(node) -> str:
    parts = [str(node.tag)]
    if node.get("id"):
        parts.append("#" + node.get("id"))
    classes = (node.get("class") or "").split()
    if classes:
        parts.append("." + ".".join(classes[:6]))
    attrs = []
    for name, value in node.attrib.items():
        if name in ("id", "class"):
            continue
        if name in _KEEP_ATTRS or name.startswith("data-"):
            value = clean_text(value)
            attrs.append(f'{name}="{value[:90]}{"…" if len(value) > 90 else ""}"')
    return "<" + "".join(parts) + (" " + " ".join(attrs[:6]) if attrs else "") + ">"


def _own_text(node) -> str:
    chunks = [node.text or ""] + [child.tail or "" for child in node]
    return clean_text(" ".join(chunks))


def sketch_html(document: str, url: str, max_chars: int = 12000, repeat_keep: int = 2) -> str:
    """Árbol indentado con etiquetas, clases y textos; colapsa hermanos repetidos."""
    root = parse_html(document, url)
    body = root.find("body")
    start = body if body is not None else root
    lines: list[str] = []
    used = 0

    def emit(line: str) -> bool:
        nonlocal used
        if used + len(line) + 1 > max_chars:
            return False
        lines.append(line)
        used += len(line) + 1
        return True

    def walk(node, depth: int) -> bool:
        if not isinstance(node.tag, str) or node.tag in _DROP:
            return True
        text = _own_text(node)
        children = [child for child in node if isinstance(child.tag, str) and child.tag not in _DROP]
        # Contenedores sin texto ni atributos útiles con un único hijo: se aplanan.
        if (not text and len(children) == 1 and not node.attrib and node.tag in ("div", "span")):
            return walk(children[0], depth)
        line = "  " * min(depth, 30) + _describe(node)
        if text:
            line += " " + (text[:120] + "…" if len(text) > 120 else text)
        if not emit(line):
            return False
        index = 0
        while index < len(children):
            child = children[index]
            run = index + 1
            while run < len(children) and _signature(children[run]) == _signature(child):
                run += 1
            for item in children[index:min(run, index + repeat_keep)]:
                if not walk(item, depth + 1):
                    return False
            hidden = run - index - repeat_keep
            if hidden > 0:
                if not emit("  " * min(depth + 1, 30) + f"… +{hidden} hermanos más como {_describe(child)}"):
                    return False
            index = run
        return True

    complete = walk(start, 0)
    if not complete:
        lines.append(f"… [resumen truncado en {max_chars} caracteres; usa scraper_probe para el resto]")
    return "\n".join(lines)


class FormError(ValueError):
    """The page has no matching form, or it cannot be expressed as a URL."""


def form_get_url(html: str, base_url: str, fields: dict[str, str],
                 form_selector: str | None = None) -> dict[str, Any]:
    """URL that a GET form would load when submitted with ``fields``.

    A search form whose method is GET only encodes its fields in the URL, so the
    scraper can request that URL directly instead of typing and clicking. Fields
    are matched by the control's name, id or associated label text (case and
    surrounding spaces ignored). Hidden inputs and default values are kept, as a
    browser would send them. POST forms, file inputs or unmatched fields raise
    FormError: those need the browser agent.
    """
    from urllib.parse import urlencode
    root = lxml_html.fromstring(html)
    forms = root.cssselect(form_selector) if form_selector else root.xpath("//form")
    forms = [form for form in forms if form.tag == "form"]
    if not forms:
        raise FormError("No se encontró ningún formulario" + (f" con {form_selector!r}." if form_selector else "."))

    def norm(text: str | None) -> str:
        return " ".join((text or "").split()).lower()

    def label_of(form, control) -> str:
        control_id = control.get("id")
        if control_id:
            labels = form.getroottree().xpath("//label[@for=$id]", id=control_id)
            if labels:
                return norm(labels[0].text_content())
        parent = control.getparent()
        while parent is not None and parent.tag != "form":
            if parent.tag == "label":
                return norm(parent.text_content())
            parent = parent.getparent()
        return ""

    candidates = []
    for form in forms:
        controls = [c for c in form.xpath(".//input|.//select|.//textarea") if c.get("name")]
        mapping, missing = {}, []
        for key in fields:
            wanted = norm(key).lstrip("#")
            match = next((c for c in controls if wanted in {norm(c.get("name")), norm(c.get("id")),
                                                            label_of(form, c),
                                                            norm(c.get("placeholder"))}), None)
            if match is None:
                missing.append(key)
            else:
                mapping[key] = match
        candidates.append((form, mapping, missing))
    form, mapping, missing = min(candidates, key=lambda item: len(item[2]))
    if missing:
        raise FormError(f"El formulario no tiene campos que coincidan con {missing}.")
    method = (form.get("method") or "get").strip().lower()
    if method != "get":
        raise FormError(f"El formulario usa method={method.upper()}: su envío no se refleja en la URL; "
                        "debe hacerlo el agente de navegador.")
    if form.xpath(".//input[@type='file']"):
        raise FormError("El formulario sube archivos; debe hacerlo el agente de navegador.")
    chosen = {id(control): value for value, control in ((fields[k], c) for k, c in mapping.items())}
    pairs = []
    for control in form.xpath(".//input|.//select|.//textarea"):
        name = control.get("name")
        if not name or control.get("disabled") is not None:
            continue
        kind = (control.get("type") or "text").lower()
        if kind in {"submit", "button", "image", "reset", "file"}:
            continue
        if id(control) in chosen:
            pairs.append((name, str(chosen[id(control)])))
        elif kind in {"checkbox", "radio"}:
            if control.get("checked") is not None:
                pairs.append((name, control.get("value", "on")))
        elif control.tag == "select":
            selected = control.xpath(".//option[@selected]") or control.xpath(".//option")[:1]
            if selected:
                pairs.append((name, selected[0].get("value", selected[0].text_content())))
        elif control.tag == "textarea":
            pairs.append((name, control.text_content()))
        else:
            pairs.append((name, control.get("value", "")))
    action = urljoin(base_url, form.get("action") or base_url).split("#")[0].split("?")[0]
    url = f"{action}?{urlencode(pairs)}" if pairs else action
    return {"url": url, "method": "GET", "fields": {k: c.get("name") for k, c in mapping.items()}}
