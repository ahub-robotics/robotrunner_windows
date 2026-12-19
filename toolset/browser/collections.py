"""Keep collected links in tool artifacts and resolve them outside the model.

Only progress and a first sample of at most three URLs are model content. The
ordered URL union is derived from artifacts in this agent invocation, never
from a model-authored array.
"""
from __future__ import annotations

from copy import deepcopy
import json
import re
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from langchain_core.messages import BaseMessage, ToolMessage


COLLECTION_KEY = "__rpa_collection__"
_ARTIFACT_KEY = "__rpa_link_batch__"
_COLLECTION_ID = re.compile(r"links-[0-9a-f]{32}\Z")
_SNAPSHOT_ID = re.compile(r"links-v1-[0-9a-f]{16}\Z")
_SUMMARY_FIELDS = (
    "snapshot_id", "page_url", "base_uri", "scope", "site_exhausted",
    "inspection_complete", "matched_count", "anchor_count", "skipped_count",
    "total_unique", "offset", "next_offset", "has_more",
)


class CollectionError(ValueError):
    """A collection cannot be safely recorded or published."""

    def __init__(self, kind: str, message: str, data: dict | None = None):
        super().__init__(message)
        self.kind = kind
        self.data = data or {}


def _invalid(message: str) -> None:
    raise CollectionError("InvalidCollectionArtifact", message)


def _validate_batch(data: Any) -> None:
    if not isinstance(data, dict):
        _invalid("El artefacto no contiene un lote de enlaces.")
    if (data.get("inspection_complete") is not True
            or data.get("scope") != "main_document_and_open_shadow_roots"
            or "site_exhausted" not in data or data["site_exhausted"] is not None
            or not isinstance(data.get("snapshot_id"), str)
            or not _SNAPSHOT_ID.fullmatch(data["snapshot_id"])
            or not all(isinstance(data.get(key), str) and data[key] for key in ("page_url", "base_uri"))
            or not isinstance(data.get("urls"), list)
            or any(type(data.get(key)) is not int or data[key] < 0 for key in
                   ("matched_count", "anchor_count", "skipped_count", "total_unique", "offset"))):
        _invalid("El artefacto tiene metadatos de observación inválidos.")
    urls = data["urls"]
    try:
        for url in urls:
            parsed = urlsplit(url) if isinstance(url, str) else None
            if (not parsed or parsed.scheme not in {"http", "https"} or not parsed.netloc
                    or parsed.username or parsed.password):
                raise ValueError("Invalid URL")
    except (TypeError, ValueError):
        _invalid("El artefacto contiene una URL no válida.")
    end = data["offset"] + len(urls)
    if (len(set(urls)) != len(urls)
            or not data["matched_count"] >= data["anchor_count"] >= data["total_unique"] >= end
            or data["anchor_count"] - data["skipped_count"] < data["total_unique"]
            or type(data.get("has_more")) is not bool
            or data["has_more"] != (end < data["total_unique"])
            or (data.get("next_offset") is not None and type(data["next_offset"]) is not int)
            or data.get("next_offset") != (end if data["has_more"] else None)
            or data["has_more"] and not urls):
        _invalid("El artefacto tiene recuentos o continuación inconsistentes.")
    marker = data.get("_rpa_output")
    if (data.get("truncated") is True or data.get("output_complete") is False
            or isinstance(marker, dict) and marker.get("complete") is False):
        _invalid("No se puede publicar una observación recortada.")


def _records(messages: Any) -> list[dict]:
    """Only artifacts created by this tool count as observed batches."""
    records = []
    for message in messages if isinstance(messages, (list, tuple)) else []:
        if not isinstance(message, ToolMessage) or message.name != "browser_get_links":
            continue
        artifact = message.artifact
        if artifact is None:
            continue  # Failed calls have public errors but no successful batch.
        if (message.status != "success" or not isinstance(artifact, dict)
                or type(artifact.get(_ARTIFACT_KEY)) is not int or artifact[_ARTIFACT_KEY] != 1
                or not isinstance(artifact.get("collection_id"), str)
                or not _COLLECTION_ID.fullmatch(artifact["collection_id"])
                or not isinstance(artifact.get("selector"), str) or not artifact["selector"].strip()):
            _invalid("La procedencia o el identificador del artefacto no son válidos.")
        _validate_batch(artifact.get("data"))
        records.append(artifact)
    return records


def _snapshots(records: list[dict]) -> list[dict]:
    """Validate contiguous coverage, allowing identical retries/overlaps."""
    snapshots: dict[str, dict] = {}
    for record in records:
        data = record["data"]
        key = data["snapshot_id"]
        context = tuple(data[field] for field in ("page_url", "base_uri", "scope", "total_unique"))
        snapshot = snapshots.setdefault(key, {"context": context, "urls": [], "data": data})
        if snapshot["context"] != context:
            _invalid("El mismo snapshot contiene contextos o recuentos distintos.")
        seen = snapshot["urls"]
        offset, urls = data["offset"], data["urls"]
        if offset > len(seen):
            raise CollectionError("CollectionGap", "Faltan lotes anteriores; continúa desde el offset pendiente o reinicia en cero.")
        overlap = min(len(urls), len(seen) - offset)
        if urls[:overlap] != seen[offset:offset + overlap]:
            _invalid("Dos lecturas del mismo snapshot contienen enlaces incompatibles.")
        seen.extend(urls[overlap:])
        if len(set(seen)) != len(seen):
            _invalid("Un snapshot contiene URLs repetidas entre lotes.")
    return list(snapshots.values())


def _ordered_union(records: list[dict]) -> list[str]:
    return list(dict.fromkeys(url for record in records for url in record["data"]["urls"]))


def _coverage_complete(snapshots: list[dict]) -> bool:
    """Every observed batch range is covered, including safe supersessions.

    This establishes collection coverage only, never the end of a website.
    """
    for index, snapshot in enumerate(snapshots):
        data, urls = snapshot["data"], snapshot["urls"]
        if len(urls) == data["total_unique"]:
            continue
        # A changed, growing DOM can supersede a partial observation. A smaller
        # virtualized replacement cannot prove that its unread URLs were kept.
        if not any(
            candidate["context"][:3] == snapshot["context"][:3]
            and len(candidate["urls"]) == candidate["data"]["total_unique"]
            and candidate["data"]["total_unique"] >= data["total_unique"]
            and set(urls).issubset(candidate["urls"])
            for candidate in snapshots[index + 1:]
        ):
            return False
    return True


def _progress_for_records(records: list[dict]) -> dict:
    """Build URL-free metadata for one nonempty, validated collection."""
    snapshots = _snapshots(records)
    latest = records[-1]
    data = latest["data"]
    current = next(snapshot for snapshot in snapshots
                   if snapshot["data"]["snapshot_id"] == data["snapshot_id"])
    covered = len(current["urls"])
    complete = covered == data["total_unique"]
    return {
        "collection_id": latest["collection_id"], "selector": latest["selector"],
        **{key: data[key] for key in ("snapshot_id", "page_url", "base_uri", "scope", "total_unique")},
        "snapshot_complete": complete, "snapshot_covered_count": covered,
        "next_unread_offset": None if complete else covered,
        "collected_count": len(_ordered_union(records)),
        "collection_complete": _coverage_complete(snapshots),
    }


def collection_progress(messages: Any, collection_id: str) -> dict:
    """Return cumulative coverage metadata without revealing URLs or samples.

    ``snapshot_id`` identifies the latest observation of this collection, even
    if it revisits an older snapshot. ``collection_complete`` means all observed
    snapshots are covered or safely superseded; it does not prove site exhaustion.
    """
    if not isinstance(collection_id, str) or not _COLLECTION_ID.fullmatch(collection_id):
        raise CollectionError("UnknownCollection", "El identificador de colección no es válido.")
    selected = [record for record in _records(messages) if record["collection_id"] == collection_id]
    if not selected:
        raise CollectionError("UnknownCollection", "La colección no pertenece a esta invocación del agente.")
    if len({record["selector"] for record in selected}) != 1:
        _invalid("La colección mezcla selectores distintos.")
    return _progress_for_records(selected)


def record_link_batch(messages: Any, collection_id: str | None, selector: str, data: dict) -> tuple[dict, dict]:
    """Return public progress and a private, serializable batch artifact."""
    _validate_batch(data)
    if not isinstance(selector, str) or not selector.strip():
        raise CollectionError("InvalidCollectionSelector", "La colección necesita un selector observado.")
    selector = selector.strip()
    records = _records(messages)
    if collection_id is None:
        collection_id = "links-" + uuid4().hex
        previous = []
    else:
        if not isinstance(collection_id, str) or not _COLLECTION_ID.fullmatch(collection_id):
            raise CollectionError("UnknownCollection", "El identificador de colección no es válido.")
        previous = [record for record in records if record["collection_id"] == collection_id]
        if not previous:
            raise CollectionError("UnknownCollection", "La colección no pertenece a esta invocación del agente.")
        if any(record["selector"] != selector for record in previous):
            raise CollectionError("CollectionSelectorChanged", "Un selector distinto requiere una colección nueva.")
    artifact = {_ARTIFACT_KEY: 1, "collection_id": collection_id, "selector": selector, "data": deepcopy(data)}
    combined = [*previous, artifact]
    progress = _progress_for_records(combined)
    accumulated = _ordered_union(combined)
    summary = {field: data[field] for field in _SUMMARY_FIELDS}
    summary.update(collection_id=collection_id, batch_count=len(data["urls"]),
                   added_count=len(accumulated) - len(_ordered_union(previous)), collected_count=len(accumulated))
    summary.update({key: progress[key] for key in (
        "snapshot_complete", "snapshot_covered_count", "next_unread_offset", "collection_complete",
    )})
    if data["urls"] and not any(record["data"]["urls"] for record in previous):
        summary.update(sample_urls=data["urls"][:3], sample_count=min(3, len(data["urls"])))
    return summary, artifact


def _public_content(message: Any) -> Any:
    content = message.content if isinstance(message, BaseMessage) else (
        message.get("content", "") if isinstance(message, dict) else message)
    return content


def _parse_public(content: Any) -> Any:
    if isinstance(content, list):
        # Standard multimodal message blocks, not a model-authored JSON array.
        text = [item["text"] for item in content if isinstance(item, dict)
                and item.get("type") in {"text", "output_text"} and isinstance(item.get("text"), str)]
        if text:
            content = "\n".join(text)
    if not isinstance(content, str):
        return content
    text = content.strip()
    fence = chr(96) * 3
    if text.startswith(fence) and text.endswith(fence):
        lines = text.splitlines()
        if lines[0].lower() in {fence, fence + "json"}:
            text = "\n".join(lines[1:-1]).strip()
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return content


def resolve_browser_result(raw: Any) -> Any:
    """Validate batch coverage and materialize the agent's completion reference.

    The agent supplies observed end-of-listing evidence. The optional end-check
    tool can help establish it, but is not a prerequisite for ordinary completion.
    """
    messages = raw.get("messages", []) if isinstance(raw, dict) else []
    if not isinstance(messages, (list, tuple)) or not messages:
        raise CollectionError("MissingAgentResult", "El agente no devolvió mensajes de resultado.")
    final = messages[-1]
    content = _public_content(final)
    parsed = _parse_public(content)
    if isinstance(parsed, dict) and "__rpa_failure__" in parsed:
        return content  # Failure protocol always takes precedence over success.
    if isinstance(final, ToolMessage) and final.status == "error":
        raise CollectionError("AgentToolFailure", "El agente terminó con un error de herramienta.")
    records = _records(messages)
    if isinstance(parsed, dict) and COLLECTION_KEY in parsed:
        if set(parsed) == {COLLECTION_KEY}:
            return _materialize(parsed, records)
        # Referencia junto a otros campos del resultado ({"__rpa_collection__": ..., "filters": ...}):
        # la colección ocupa el campo de URLs del objeto, sin perder el resto de datos.
        rest = {key: _replace_references(value, records) for key, value in parsed.items() if key != COLLECTION_KEY}
        rest["urls"] = _materialize({COLLECTION_KEY: parsed[COLLECTION_KEY]}, records)
        return rest
    if _contains_reference(parsed):
        # A collection inside an object output, e.g. {"page_urls": {"__rpa_collection__": ...}, ...}.
        return _replace_references(parsed, records)
    if records and isinstance(parsed, list):
        raise CollectionError("CollectionReferenceRequired", "Devuelve la referencia de la colección observada; el modelo no debe reconstruir su array.")
    return content


def _contains_reference(value: Any) -> bool:
    if isinstance(value, dict):
        return COLLECTION_KEY in value or any(_contains_reference(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_reference(item) for item in value)
    return False


def _replace_references(value: Any, records) -> Any:
    if isinstance(value, dict):
        if COLLECTION_KEY in value:
            return _materialize(value, records)
        return {key: _replace_references(item, records) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_references(item, records) for item in value]
    return value


def _materialize(parsed: dict, records) -> list:
    """La garantía real es la cobertura que el motor registró lote a lote, no la forma exacta
    de la referencia que escribe el modelo: se toleran campos de más, evidencia vacía,
    complete="true" o un collection_id omitido cuando solo hay una colección."""
    reference = parsed[COLLECTION_KEY]
    if isinstance(reference, str):
        reference = {"collection_id": reference}
    if not isinstance(reference, dict):
        reference = {}
    complete = reference.get("complete", True)
    if complete is False or (isinstance(complete, str) and complete.strip().lower() in {"false", "no", "0"}):
        raise CollectionError("IncompleteCollection",
                              "El agente indicó que la colección no está completa: no se publica como completa.")
    known = list(dict.fromkeys(record["collection_id"] for record in records))
    collection_id = reference.get("collection_id")
    if not isinstance(collection_id, str) or collection_id not in known:
        if len(known) == 1:
            collection_id = known[0]  # una sola colección en la invocación: no hay ambigüedad
        elif not isinstance(collection_id, str):
            raise CollectionError("InvalidCollectionReference",
                                  "Hay varias colecciones y la referencia no indica collection_id.")
    selected = [record for record in records if record["collection_id"] == collection_id]
    if not selected:
        raise CollectionError("UnknownCollection", "La colección solicitada no pertenece a esta invocación.")
    if len({record["selector"] for record in selected}) != 1:
        _invalid("La colección mezcla selectores distintos.")
    if not _coverage_complete(_snapshots(selected)):
        raise CollectionError("IncompleteCollection", "Hay una observación con lotes pendientes; no se puede publicar la colección como completa.")
    return _ordered_union(selected)
