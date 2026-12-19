"""Strict, bounded structured data and literal template operations."""
from __future__ import annotations

import configparser
import copy
import csv
import hashlib
import importlib.util
import io
import json
import math
import re
import string
import tomllib
import xml.etree.ElementTree as ET
from datetime import date, datetime, time
from typing import Any, Literal

from pydantic import Field

from ..catalog import register
from ..common import ToolError, page
from ..schemas import PathArgs, SystemArgs
from .content import _read, _write, append_text


class JsonReadArgs(PathArgs):
    encoding: str = "utf-8-sig"


class JsonWriteArgs(PathArgs):
    data: Any
    indent: int | None = Field(default=2, ge=0, le=8)
    overwrite: bool = False
    expected_hash: str | None = None


class QueryJsonArgs(JsonReadArgs):
    pointer: str = Field(default="", description="JSON Pointer; empty selects the complete document, /items/0 selects the first item")


class JsonOperation(SystemArgs):
    op: Literal["add", "remove", "replace", "test"]
    path: str
    value: Any = None


class PatchJsonArgs(PathArgs):
    operations: list[JsonOperation] = Field(min_length=1)
    expected_hash: str | None = None
    indent: int | None = Field(default=2, ge=0, le=8)


class JsonLinesReadArgs(PathArgs):
    offset: int = Field(default=0, ge=0, description="Zero-based nonblank record offset")
    limit: int = Field(default=100, ge=1)
    encoding: str = "utf-8-sig"


class JsonLinesWriteArgs(PathArgs):
    records: list[Any]
    overwrite: bool = False
    expected_hash: str | None = None


class JsonLinesAppendArgs(PathArgs):
    records: list[Any] = Field(min_length=1, description="Records as JSON values (objects, not JSON text); each becomes one line")
    create: bool = True
    expected_hash: str | None = None


class CsvReadArgs(PathArgs):
    delimiter: str = Field(default=",", min_length=1, max_length=1)
    quotechar: str = Field(default='"', min_length=1, max_length=1)
    encoding: str = "utf-8-sig"
    header: bool = True
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1)


class CsvWriteArgs(PathArgs):
    rows: list[list[Any]]
    columns: list[str] | None = None
    delimiter: str = Field(default=",", min_length=1, max_length=1)
    quotechar: str = Field(default='"', min_length=1, max_length=1)
    encoding: str = "utf-8"
    line_terminator: Literal["\n", "\r\n", "\r"] = "\n"
    overwrite: bool = False
    expected_hash: str | None = None


class XmlReadArgs(PathArgs):
    xpath: str | None = Field(default=None, description="Optional ElementTree XPath subset; no external resource resolution")
    namespaces: dict[str, str] | None = None


class XmlWriteArgs(PathArgs):
    tree: dict[str, Any] = Field(description="Node: {tag, attributes?, text?, tail?, children?}; children are nodes")
    overwrite: bool = False
    expected_hash: str | None = None


class ConfigReadArgs(PathArgs):
    format: Literal["ini", "toml", "json", "yaml"]
    encoding: str = "utf-8-sig"


class ConfigWriteArgs(PathArgs):
    format: Literal["ini", "json", "toml", "yaml"]
    data: dict[str, Any]
    overwrite: bool = False
    expected_hash: str | None = None


class TemplateArgs(PathArgs):
    destination: str
    values: dict[str, str | int | float | bool | None]
    encoding: str = "utf-8"
    overwrite: bool = False
    expected_hash: str | None = None


def _reject_constant(value):
    raise ValueError(f"Non-finite JSON number: {value}")


def _load_json(text):
    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Non-finite JSON number")
        return number
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result
    return json.loads(text, parse_constant=_reject_constant, parse_float=finite_float, object_pairs_hook=pairs)


def _dump_json(data, indent=2):
    return (json.dumps(data, ensure_ascii=False, allow_nan=False, indent=indent) + "\n").encode("utf-8")


def _tokens(pointer):
    if pointer == "":
        return []
    if not pointer.startswith("/"):
        raise ValueError("JSON Pointer must be empty or begin with /")
    result = []
    for part in pointer[1:].split("/"):
        if re.search(r"~(?![01])", part):
            raise ValueError("JSON Pointer contains an invalid ~ escape")
        result.append(part.replace("~1", "/").replace("~0", "~"))
    return result


def _index(token, length, *, add=False):
    if add and token == "-":
        return length
    if not re.fullmatch(r"0|[1-9][0-9]*", token):
        raise ValueError("Array pointer must use a nonnegative canonical index")
    index = int(token)
    if index >= length + int(add):
        raise IndexError("JSON array index is out of bounds")
    return index


def _select(data, tokens):
    for token in tokens:
        if isinstance(data, dict):
            data = data[token]
        elif isinstance(data, list):
            data = data[_index(token, len(data))]
        else:
            raise ValueError("JSON Pointer traverses a scalar")
    return data


def _json_equal(first, second):
    # JSON booleans are not numbers, despite bool being an int subclass in Python.
    if isinstance(first, bool) or isinstance(second, bool):
        return type(first) is type(second) and first == second
    if isinstance(first, dict) and isinstance(second, dict):
        return first.keys() == second.keys() and all(_json_equal(first[key], second[key]) for key in first)
    if isinstance(first, list) and isinstance(second, list):
        return len(first) == len(second) and all(_json_equal(a, b) for a, b in zip(first, second))
    return first == second


@register("Structured data", "system_read_json", JsonReadArgs)
def read_json(executor, path, encoding="utf-8-sig"):
    """Read bounded JSON, rejecting duplicate keys and non-finite numbers."""
    target, data = _read(executor, path)
    return {"path": str(target), "value": _load_json(data.decode(encoding)), "complete": True}


@register("Structured data", "system_write_json", JsonWriteArgs, mutates=True)
def write_json(executor, path, data, indent=2, overwrite=False, expected_hash=None):
    """Atomically serialize finite JSON values as UTF-8."""
    return _write(executor, path, _dump_json(data, indent), overwrite=overwrite, expected_hash=expected_hash)


@register("Structured data", "system_query_json", QueryJsonArgs)
def query_json(executor, path, encoding="utf-8-sig", pointer=""):
    """Select a JSON value with JSON Pointer, preserving escaped slash and tilde keys."""
    target, data = _read(executor, path)
    return {"path": str(target), "pointer": pointer, "value": _select(_load_json(data.decode(encoding)), _tokens(pointer))}


@register("Structured data", "system_patch_json", PatchJsonArgs, mutates=True)
def patch_json(executor, path, operations, expected_hash=None, indent=2):
    """Atomically apply JSON Patch add/remove/replace/test; copy/move and removing the document root are unsupported."""
    if len(operations) > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "Too many JSON patch operations")
    target, raw = _read(executor, path)
    document = _load_json(raw.decode("utf-8-sig"))
    for item in operations:
        item = item if isinstance(item, JsonOperation) else JsonOperation.model_validate(item)
        if item.op != "remove" and "value" not in item.model_fields_set:
            raise ValueError(f"{item.op} requires an explicit value, including null")
        tokens = _tokens(item.path)
        if item.op == "test":
            if not _json_equal(_select(document, tokens), item.value):
                raise ToolError("PreconditionFailed", f"JSON test failed at {item.path}")
            continue
        if not tokens:
            if item.op == "remove":
                raise ValueError("Removing the complete JSON document is unsupported")
            document = copy.deepcopy(item.value)
            continue
        parent, key = _select(document, tokens[:-1]), tokens[-1]
        if isinstance(parent, dict):
            if item.op in {"replace", "remove"} and key not in parent:
                raise KeyError(key)
            if item.op == "remove":
                del parent[key]
            else:
                parent[key] = copy.deepcopy(item.value)
        elif isinstance(parent, list):
            index = _index(key, len(parent), add=item.op == "add")
            if item.op == "add":
                parent.insert(index, copy.deepcopy(item.value))
            elif item.op == "remove":
                parent.pop(index)
            else:
                parent[index] = copy.deepcopy(item.value)
        else:
            raise ValueError("JSON patch parent is a scalar")
    result = _write(executor, target, _dump_json(document, indent), overwrite=True, expected_hash=expected_hash or hashlib.sha256(raw).hexdigest())
    result["operations"] = len(operations)
    return result


@register("Structured data", "system_read_jsonl", JsonLinesReadArgs)
def read_jsonl(executor, path, offset=0, limit=100, encoding="utf-8-sig"):
    """Read a page of nonblank JSONL records from a bounded file; invalid lines fail with their line number."""
    target, raw = _read(executor, path)
    if limit > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "limit exceeds max_entries")
    records = []
    for number, line in enumerate(raw.decode(encoding).splitlines(), 1):
        if not line.strip():
            continue
        if len(records) >= executor.limits.max_entries:
            raise ToolError("EntryLimitExceeded", "JSONL has more records than max_entries")
        try:
            records.append(_load_json(line))
        except ValueError as error:
            raise ValueError(f"Invalid JSONL line {number}: {error}") from error
    return {"path": str(target), **page(records, offset, limit)}


@register("Structured data", "system_write_jsonl", JsonLinesWriteArgs, mutates=True)
def write_jsonl(executor, path, records, overwrite=False, expected_hash=None):
    """Atomically write JSONL records; each record occupies one line."""
    if len(records) > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "records exceeds max_entries")
    output = bytearray()
    for record in records:
        output.extend(_dump_json(record, None))
        if len(output) > executor.limits.max_write_bytes:
            raise ToolError("WriteLimitExceeded", "JSONL exceeds max_write_bytes")
    return _write(executor, path, bytes(output), overwrite=overwrite, expected_hash=expected_hash)


def _wrapper_key(record):
    """Key of a one-key object whose value is an object ({"record": {...}}), else None."""
    if isinstance(record, dict) and len(record) == 1:
        key, value = next(iter(record.items()))
        if isinstance(value, dict):
            return key
    return None


def _check_wrapper_consistency(records, first_existing):
    """Refuse records whose outer shape differs from the file's (a wrapper added or lost).

    A model sometimes passes {"record": {...}} (the input's name around the object)
    and sometimes the object itself. Mixed shapes make the file unreadable as one
    collection, so an inconsistent append is refused before anything is written.
    """
    shapes = []
    if isinstance(first_existing, dict):
        shapes.append(("existing first line", _wrapper_key(first_existing)))
    shapes.extend((f"records[{index}]", _wrapper_key(record)) for index, record in enumerate(records)
                  if isinstance(record, dict))
    wrapped = {key for _, key in shapes if key is not None}
    if len(shapes) > 1 and (len(wrapped) > 1 or (wrapped and any(key is None for _, key in shapes))):
        detail = ", ".join(f"{where}: {'wrapped in ' + repr(key) if key else 'plain object'}" for where, key in shapes[:6])
        raise ToolError("InconsistentRecordShape",
                        "Records must have the same outer shape as the file's existing lines. Pass each record "
                        "object itself, not wrapped in the name of an input (e.g. {\"record\": {...}}). "
                        f"Observed: {detail}")


@register("Structured data", "system_append_jsonl", JsonLinesAppendArgs, mutates=True)
def append_jsonl(executor, path, records, create=True, expected_hash=None):
    """Atomically append records to a JSONL file, serialized by the tool (one valid line each); never hand-write JSON text. Each record is the object itself: do not wrap it in the name of a task input (e.g. pass {...}, not {"record": {...}}); records must keep the file's existing outer shape."""
    if len(records) > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "records exceeds max_entries")
    target = executor.resolve_path(path)
    first_existing = None
    if target.exists() and target.stat().st_size:
        _, raw = _read(executor, path)
        if not raw.endswith(b"\n"):
            raise ToolError("InvalidJSONL", "Existing JSONL does not end with a newline; its last line may be incomplete")
        line = next((item for item in raw.decode("utf-8", "replace").splitlines() if item.strip()), None)
        try:
            first_existing = json.loads(line) if line else None
        except ValueError:
            first_existing = None
    _check_wrapper_consistency(records, first_existing)
    text = b"".join(_dump_json(record, None) for record in records).decode("utf-8")
    result = append_text(executor, path, text, encoding="utf-8", create=create, expected_hash=expected_hash)
    result["appended_records"] = len(records)
    return result


@register("Structured data", "system_read_csv", CsvReadArgs)
def read_csv(executor, path, delimiter=",", quotechar='"', encoding="utf-8-sig", header=True, offset=0, limit=100):
    """Read a bounded CSV page as strings; preserve empty cells, leading zeros and duplicate headers."""
    target, raw = _read(executor, path)
    if limit > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "limit exceeds max_entries")
    reader = csv.reader(io.StringIO(raw.decode(encoding), newline=""), delimiter=delimiter, quotechar=quotechar, strict=True)
    columns = next(reader, []) if header else None
    rows = []
    for row in reader:
        if len(rows) >= executor.limits.max_entries:
            raise ToolError("EntryLimitExceeded", "CSV exceeds max_entries")
        rows.append(row)
    return {"path": str(target), "columns": columns, **page(rows, offset, limit)}


@register("Structured data", "system_write_csv", CsvWriteArgs, mutates=True)
def write_csv(executor, path, rows, columns=None, delimiter=",", quotechar='"', encoding="utf-8", overwrite=False, expected_hash=None, line_terminator="\n"):
    """Write scalar CSV rows with explicit encoding and record separators, preserving identifier strings literally."""
    if len(rows) > executor.limits.max_entries:
        raise ToolError("EntryLimitExceeded", "rows exceeds max_entries")
    output = io.StringIO(newline="")
    if line_terminator not in {"\n", "\r\n", "\r"}:
        raise ValueError("line_terminator must be LF, CRLF or CR")
    writer = csv.writer(output, delimiter=delimiter, quotechar=quotechar, lineterminator=line_terminator)
    if columns is not None:
        writer.writerow(columns)
    for row in rows:
        if any(value is not None and not isinstance(value, (str, bool, int, float)) for value in row):
            raise ValueError("CSV cells must be scalar values or null")
        if columns is not None and len(row) != len(columns):
            raise ValueError("Each row must have the same width as columns")
        writer.writerow(row)
        if output.tell() > executor.limits.max_write_bytes:
            raise ToolError("WriteLimitExceeded", "CSV exceeds max_write_bytes")
    return _write(executor, path, output.getvalue().encode(encoding), overwrite=overwrite, expected_hash=expected_hash)


def _xml_node(element, counter, maximum, depth=0):
    counter[0] += 1
    if depth > 64 or counter[0] > maximum:
        raise ToolError("EntryLimitExceeded", "XML exceeds element or nesting limits")
    return {"tag": element.tag, "attributes": dict(element.attrib), "text": element.text, "tail": element.tail, "children": [_xml_node(child, counter, maximum, depth + 1) for child in element]}


@register("Structured data", "system_read_xml", XmlReadArgs)
def read_xml(executor, path, xpath=None, namespaces=None):
    """Read bounded XML as a node tree or ElementTree XPath matches; DTDs and entity declarations are rejected."""
    target, raw = _read(executor, path)
    # Remove NULs only for declaration detection so UTF-16/32 encodings cannot bypass it.
    declarations = raw.replace(b"\x00", b"").upper()
    if b"<!DOCTYPE" in declarations or b"<!ENTITY" in declarations:
        raise ToolError("UnsafeXml", "DTD and entity declarations are not supported")
    root = ET.fromstring(raw)
    counter = [0]
    _xml_node(root, counter, executor.limits.max_entries)
    matches = [root] if xpath is None else root.findall(xpath, namespaces or {})
    counter = [0]
    return {"path": str(target), "nodes": [_xml_node(node, counter, executor.limits.max_entries) for node in matches], "complete": True}


@register("Structured data", "system_write_xml", XmlWriteArgs, mutates=True)
def write_xml(executor, path, tree, overwrite=False, expected_hash=None):
    """Serialize an explicit XML node tree with escaped text and attribute values."""
    count = [0]
    def build(node, depth=0):
        count[0] += 1
        if depth > 64 or count[0] > executor.limits.max_entries:
            raise ToolError("EntryLimitExceeded", "XML exceeds element or nesting limits")
        if not isinstance(node, dict) or set(node) - {"tag", "attributes", "text", "tail", "children"}:
            raise ValueError("Invalid XML node structure")
        tag = node.get("tag")
        if not isinstance(tag, str) or not tag or any(char in tag for char in '<>\"\' \t\r\n'):
            raise ValueError("Invalid XML tag")
        attrs = node.get("attributes", {})
        if not isinstance(attrs, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in attrs.items()):
            raise ValueError("XML attributes must map strings to strings")
        element = ET.Element(tag, attrs)
        for key in ("text", "tail"):
            value = node.get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError("XML text and tail must be strings or null")
            setattr(element, key, value)
        children = node.get("children", [])
        if not isinstance(children, list):
            raise ValueError("XML children must be a list")
        for child in children:
            element.append(build(child, depth + 1))
        return element
    data = ET.tostring(build(tree), encoding="utf-8", xml_declaration=True)
    ET.fromstring(data)  # Validate names and control characters before publication.
    return _write(executor, path, data, overwrite=overwrite, expected_hash=expected_hash)


def _format_capabilities():
    yaml = importlib.util.find_spec("yaml") is not None
    toml_write = importlib.util.find_spec("tomli_w") is not None
    return {"ini": {"read": True, "write": True}, "json": {"read": True, "write": True},
            "toml": {"read": True, "write": toml_write, "write_dependency": "tomli_w"},
            "yaml": {"read": yaml, "write": yaml, "dependency": "PyYAML"}}


def _normalize_config(executor, data):
    count, ancestors = [0], set()
    def normalize(value, depth=0):
        count[0] += 1
        if depth > 64 or count[0] > executor.limits.max_entries:
            raise ToolError("EntryLimitExceeded", "Configuration exceeds nesting or value limits")
        if isinstance(value, (date, datetime, time)):
            return value.isoformat()
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("Non-finite configuration numbers cannot be returned as JSON")
        if value is None or isinstance(value, (str, bool, int, float)):
            return value
        if isinstance(value, (dict, list)):
            if id(value) in ancestors:
                raise ValueError("Recursive configuration aliases are unsupported")
            ancestors.add(id(value))
            try:
                if isinstance(value, dict):
                    if any(not isinstance(key, str) for key in value):
                        raise ValueError("Configuration object keys must be strings")
                    return {key: normalize(item, depth + 1) for key, item in value.items()}
                return [normalize(item, depth + 1) for item in value]
            finally:
                ancestors.remove(id(value))
        raise ValueError(f"Unsupported configuration value: {type(value).__name__}")
    return normalize(data)


@register("Structured data", "system_read_config", ConfigReadArgs)
def read_config(executor, path, format, encoding="utf-8-sig"):
    """Read INI, TOML, strict JSON or safe YAML (optional PyYAML); report format availability and reject recursive aliases."""
    target, raw = _read(executor, path)
    text = raw.decode(encoding)
    if format == "json":
        data = _load_json(text)
    elif format == "toml":
        data = tomllib.loads(text)
    elif format == "yaml":
        try:
            import yaml
        except ImportError as error:
            raise ToolError("Unavailable", "YAML requires the optional PyYAML dependency", details={"format_capabilities": _format_capabilities()}) from error
        data = yaml.safe_load(text)
    else:
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str
        parser.read_string(text)
        data = {"DEFAULT": dict(parser.defaults()), **{section: dict(parser.items(section, raw=True)) for section in parser.sections()}}
    return {"path": str(target), "format": format, "value": _normalize_config(executor, data), "format_capabilities": _format_capabilities()}


@register("Structured data", "system_write_config", ConfigWriteArgs, mutates=True)
def write_config(executor, path, format, data, overwrite=False, expected_hash=None):
    """Write INI/JSON, or optional YAML/TOML atomically; comments and original formatting are not preserved."""
    data = _normalize_config(executor, data)
    if format == "json":
        raw = _dump_json(data)
    elif format == "yaml":
        try:
            import yaml
        except ImportError as error:
            raise ToolError("Unavailable", "YAML requires the optional PyYAML dependency", details={"format_capabilities": _format_capabilities()}) from error
        raw = yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode("utf-8")
    elif format == "toml":
        try:
            import tomli_w
        except ImportError as error:
            raise ToolError("Unavailable", "Writing TOML requires the optional tomli_w dependency", details={"format_capabilities": _format_capabilities()}) from error
        raw = tomli_w.dumps(data).encode("utf-8")
    else:
        if any(not isinstance(values, dict) for values in data.values()):
            raise ValueError("INI data must map section names to key/value objects")
        if any(value is not None and not isinstance(value, (str, int, float, bool)) for values in data.values() for value in values.values()):
            raise ValueError("INI values must be scalar")
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str
        parser.read_dict(data)
        stream = io.StringIO()
        parser.write(stream)
        raw = stream.getvalue().encode("utf-8")
    return {**_write(executor, path, raw, overwrite=overwrite, expected_hash=expected_hash), "format_capabilities": _format_capabilities()}


@register("Structured data", "system_render_template", TemplateArgs, mutates=True)
def render_template(executor, path, destination, values, encoding="utf-8", overwrite=False, expected_hash=None):
    """Render $name/${name} placeholders with string.Template; missing names fail and no code is evaluated."""
    _, raw = _read(executor, path)
    template = string.Template(raw.decode(encoding))
    rendered = template.substitute({key: "" if value is None else str(value) for key, value in values.items()})
    return _write(executor, destination, rendered.encode(encoding), overwrite=overwrite, expected_hash=expected_hash)
