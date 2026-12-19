"""Bounded link batches from the current Vercel browser document."""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Annotated
from urllib.parse import urlsplit

from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from toolset.browser.collections import CollectionError, record_link_batch
from toolset.browser.collection_storage import save_collection_checkpoint


_SCRIPT = Path(__file__).with_name("link_extraction.js").read_text()
_SNAPSHOT = re.compile(r"links-v1-[0-9a-f]{16}\Z")


class GetLinksArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selector: Annotated[str, Field(strict=True, min_length=1, max_length=8192,
        description="Observed CSS selector matching the desired a elements, not their container. No @e references.")]
    offset: Annotated[int, Field(strict=True, ge=0)] = 0
    limit: Annotated[int, Field(strict=True, ge=1, le=200)] = 100
    expected_snapshot_id: Annotated[str | None, Field(strict=True,
        description="Previous batch snapshot_id; required when offset > 0. Reset offset=0 after changing the DOM.")] = None
    collection_id: Annotated[str | None, Field(strict=True, pattern=r"^links-[0-9a-f]{32}$",
        description="Reuse the returned collection_id for every batch and page of this collection. Omit only for a new collection.")] = None
    timeout_seconds: Annotated[float, Field(strict=True, gt=0, le=60, allow_inf_nan=False)] = 30

    @model_validator(mode="before")
    @classmethod
    def permit_injected_runtime(cls, value):
        # LangChain validates the injected argument against this explicit schema
        # before reinserting it from the original input. Keep it out of the public
        # schema and accept only its real runtime object, never a model-supplied dict.
        if isinstance(value, dict) and isinstance(value.get("runtime"), ToolRuntime):
            return {key: item for key, item in value.items() if key != "runtime"}
        return value

    @field_validator("selector")
    @classmethod
    def validate_selector(cls, value):
        value = value.strip()
        if not value or value.startswith("@"):
            raise ValueError("Usa un selector CSS observado de enlaces, no una referencia @e.")
        return value

    @field_validator("expected_snapshot_id")
    @classmethod
    def validate_snapshot(cls, value):
        if value is not None and not _SNAPSHOT.fullmatch(value):
            raise ValueError("expected_snapshot_id debe ser el snapshot_id de un lote anterior.")
        return value

    @model_validator(mode="after")
    def require_snapshot_for_offset(self):
        if self.offset and self.expected_snapshot_id is None:
            raise ValueError("offset > 0 requiere expected_snapshot_id para detectar cambios entre lotes.")
        return self


class LinkError(Exception):
    def __init__(self, kind, message, data=None):
        super().__init__(message)
        self.kind = kind
        self.data = data or {}


def _incomplete(payload):
    marker = payload.get("_rpa_output")
    return (payload.get("truncated") is True or payload.get("output_truncated") is True
            or payload.get("output_complete") is False
            or isinstance(marker, dict) and marker.get("complete") is False)


def _decode(raw):
    try:
        outer = json.loads(raw)
    except (TypeError, ValueError):
        raise LinkError("ToolProtocolError", "El ejecutor no devolvió JSON válido.") from None
    if not isinstance(outer, dict):
        raise LinkError("ToolProtocolError", "El ejecutor no devolvió un objeto.")
    if _incomplete(outer):
        raise LinkError("IncompleteOutput", "La respuesta de enlaces está incompleta; no se acepta un lote parcial.")
    try:
        inner = json.loads(outer.get("stdout", ""))
    except (TypeError, ValueError):
        inner = None
    if outer.get("ok") is not True or outer.get("exit_code", 0) != 0:
        detail = inner.get("error") if isinstance(inner, dict) else None
        raise LinkError("BrowserCommandError", str(outer.get("error") or detail or outer.get("stderr") or "Falló el comando de navegador."))
    if not isinstance(inner, dict):
        raise LinkError("ToolProtocolError", "La respuesta del CLI no es JSON completo.")
    if _incomplete(inner):
        raise LinkError("IncompleteOutput", "El CLI recortó la respuesta; no se acepta un lote parcial.")
    if inner.get("success") is not True or inner.get("error"):
        raise LinkError("BrowserCommandError", str(inner.get("error") or "El CLI no confirmó la lectura."))
    data = inner.get("data")
    if not isinstance(data, dict) or _incomplete(data):
        raise LinkError("ToolProtocolError", "Falta una respuesta data completa.")
    result = data.get("result")
    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
        raise LinkError("ToolProtocolError", "La lectura no devolvió un resultado estructurado.")
    if not result["ok"]:
        raise LinkError(result.get("error_type", "LinkExtractionError"),
                        result.get("error", "No se pudieron consultar los enlaces."), result.get("data"))
    return result.get("data")


def _validate_result(data, args):
    if not isinstance(data, dict) or _incomplete(data):
        raise LinkError("ToolProtocolError", "El lote no es un objeto completo.")
    valid = (data.get("inspection_complete") is True
        and data.get("scope") == "main_document_and_open_shadow_roots"
        and "site_exhausted" in data and data["site_exhausted"] is None
        and isinstance(data.get("page_url"), str) and bool(data["page_url"])
        and isinstance(data.get("base_uri"), str) and bool(data["base_uri"])
        and isinstance(data.get("snapshot_id"), str) and _SNAPSHOT.fullmatch(data["snapshot_id"])
        and isinstance(data.get("urls"), list) and len(data["urls"]) <= args.limit
        and all(type(data.get(key)) is int and data[key] >= 0 for key in
                ("matched_count", "anchor_count", "skipped_count", "total_unique", "offset")))
    if not valid:
        raise LinkError("ToolProtocolError", "El lote contiene metadatos inválidos.")
    urls = data["urls"]
    try:
        for url in urls:
            parts = urlsplit(url) if isinstance(url, str) else None
            if not parts or parts.scheme not in {"http", "https"} or not parts.netloc or parts.username or parts.password:
                raise ValueError("Invalid observed URL")
    except (TypeError, ValueError):
        raise LinkError("ToolProtocolError", "El lote contiene una URL inválida o no HTTP(S).") from None
    next_offset = args.offset + len(urls)
    if (len(set(urls)) != len(urls) or data["offset"] != args.offset
            or not data["matched_count"] >= data["anchor_count"] >= data["total_unique"] >= next_offset
            or data["anchor_count"] - data["skipped_count"] < data["total_unique"]
            or type(data.get("has_more")) is not bool
            or data["has_more"] != (next_offset < data["total_unique"])
            or (data.get("next_offset") is not None and type(data["next_offset"]) is not int)
            or data.get("next_offset") != (next_offset if data["has_more"] else None)
            or data["has_more"] and not urls
            or args.expected_snapshot_id and data["snapshot_id"] != args.expected_snapshot_id):
        raise LinkError("ToolProtocolError", "El lote tiene conteos, snapshot o continuación inconsistentes.")
    return data


def make_link_tools(executor):
    def get_links(selector, offset=0, limit=100, expected_snapshot_id=None, collection_id=None,
                  timeout_seconds=30, runtime: ToolRuntime = None):
        args = GetLinksArgs(selector=selector, offset=offset, limit=limit,
                           expected_snapshot_id=expected_snapshot_id, collection_id=collection_id,
                           timeout_seconds=timeout_seconds)
        artifact = None
        try:
            # Reserve room for the CLI envelope; URL strings are never sliced.
            budget = min(int(getattr(executor, "max_output", 24000)) - 2048, 20000)
            if budget < 512:
                raise LinkError("OutputBudgetExceeded", "max_output es demasiado pequeño para un lote de enlaces completo.")
            query = {**args.model_dump(exclude={"timeout_seconds", "collection_id"}), "max_result_chars": budget}
            script = _SCRIPT.replace("__LINK_QUERY__", json.dumps(query, ensure_ascii=True))
            with executor.transaction(timeout_seconds=args.timeout_seconds):
                data = _validate_result(_decode(executor.run(["eval", script])), args)
            state = runtime.state if runtime is not None else {}
            messages = state.get("messages", []) if isinstance(state, dict) else getattr(state, "messages", [])
            summary, artifact = record_link_batch(messages, args.collection_id, args.selector, data)
            if runtime is not None:
                current = ToolMessage(content="", name="browser_get_links",
                                      tool_call_id=runtime.tool_call_id or "link-checkpoint", artifact=artifact)
                save_collection_checkpoint([*messages, current], summary["collection_id"], runtime.config)
            result = {"ok": True, "data": summary}
        except (LinkError, CollectionError) as exc:
            result = {"ok": False, "error_type": exc.kind, "error": str(exc), "data": exc.data}
        except TimeoutError as exc:
            result = {"ok": False, "error_type": "LinkReadTimeout", "error": str(exc), "data": {}}
        return json.dumps(result, ensure_ascii=False, allow_nan=False), artifact

    return [StructuredTool.from_function(get_links, name="browser_get_links", args_schema=GetLinksArgs,
        infer_schema=False, response_format="content_and_artifact", description=(
            "Collect a bounded batch of absolute, deduplicated HTTP(S) URLs from observed a elements in the "
            "current main document/open shadow roots, through Vercel. No navigation, page edits or iframe switching. "
            "URLs are stored in internal artifacts. The first nonempty batch includes at most three sample URLs for inspection; "
            "later responses contain only counts, collection_id and continuation metadata. "
            "Use an observed CSS selector scoped to the desired listing. Reuse collection_id across every batch and page. "
            "Follow next_unread_offset with expected_snapshot_id until snapshot_complete=true. "
            "snapshot_covered_count includes prior batches: has_more/next_offset describe this batch only, "
            "not URLs still unread. collection_complete verifies coverage of all observed snapshots, never site exhaustion. "
            "After covering the current DOM, verify the observed end through page observations or the optional "
            "browser_check_collection_end tool; otherwise "
            "scroll or use an observed load-more/next-page control, wait for concrete progress and read again from "
            "offset=0 with the same collection_id. URLs are accumulated and deduplicated automatically across loads. "
            "SnapshotChanged requires restarting offset=0 with the same collection_id. "
            "An empty batch alone does not establish no results. Prefer this tool to one get_attr per link or full HTML."
        ))]
