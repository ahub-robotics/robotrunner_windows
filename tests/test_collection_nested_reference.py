"""A collection reference inside an object output is materialized like a top-level one."""
import json

from langchain_core.messages import AIMessage

import toolset.browser.collections as collections


def test_nested_collection_reference_is_materialized(monkeypatch):
    record = {"collection_id": "links-1", "selector": "a.page", "data": {}}
    monkeypatch.setattr(collections, "_records", lambda messages: [record])
    monkeypatch.setattr(collections, "_snapshots", lambda records: records)
    monkeypatch.setattr(collections, "_coverage_complete", lambda snapshots: True)
    monkeypatch.setattr(collections, "_ordered_union", lambda records: ["https://x/1", "https://x/2"])
    reference = {"__rpa_collection__": {"collection_id": "links-1", "complete": True, "evidence": "fin"}}
    output = {"page_urls": reference, "search_verified": True}
    result = collections.resolve_browser_result({"messages": [AIMessage(content=json.dumps(output))]})
    assert result == {"page_urls": ["https://x/1", "https://x/2"], "search_verified": True}
    top = collections.resolve_browser_result({"messages": [AIMessage(content=json.dumps(reference))]})
    assert top == ["https://x/1", "https://x/2"]


def _patched(monkeypatch, ids=("links-1",)):
    records = [{"collection_id": cid, "selector": "a.page", "data": {}} for cid in ids]
    monkeypatch.setattr(collections, "_records", lambda messages: records)
    monkeypatch.setattr(collections, "_snapshots", lambda records: records)
    monkeypatch.setattr(collections, "_coverage_complete", lambda snapshots: True)
    monkeypatch.setattr(collections, "_ordered_union", lambda records: ["https://x/1", "https://x/2"])


def _resolve(output):
    return collections.resolve_browser_result({"messages": [AIMessage(content=json.dumps(output))]})


def test_reference_next_to_other_fields_fills_urls(monkeypatch):
    """El modelo pone la referencia en la raíz junto a otros campos: no es un fallo."""
    _patched(monkeypatch)
    output = {"__rpa_collection__": {"collection_id": "links-1", "complete": True, "evidence": "fin"},
              "filters_verified": True, "effective_filters": ["Año 2023-2026"]}
    assert _resolve(output) == {"filters_verified": True, "effective_filters": ["Año 2023-2026"],
                                "urls": ["https://x/1", "https://x/2"]}


def test_reference_shape_is_tolerant_but_coverage_still_rules(monkeypatch):
    _patched(monkeypatch)
    # Campos de más, evidencia vacía, complete como texto, sin collection_id con una sola colección.
    assert _resolve({"__rpa_collection__": {"collection_id": "links-1", "complete": "true", "evidence": "",
                                            "total": 121}}) == ["https://x/1", "https://x/2"]
    assert _resolve({"__rpa_collection__": {"complete": True}}) == ["https://x/1", "https://x/2"]
    assert _resolve({"__rpa_collection__": "links-1"}) == ["https://x/1", "https://x/2"]
    import pytest
    with pytest.raises(collections.CollectionError):
        _resolve({"__rpa_collection__": {"collection_id": "links-1", "complete": False}})
    monkeypatch.setattr(collections, "_coverage_complete", lambda snapshots: False)
    with pytest.raises(collections.CollectionError):
        _resolve({"__rpa_collection__": {"collection_id": "links-1", "complete": True, "evidence": "fin"}})


def test_ambiguous_reference_with_several_collections_fails(monkeypatch):
    _patched(monkeypatch, ids=("links-1", "links-2"))
    import pytest
    with pytest.raises(collections.CollectionError):
        _resolve({"__rpa_collection__": {"complete": True}})
