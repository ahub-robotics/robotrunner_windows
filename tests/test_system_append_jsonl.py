"""Añadir registros a un JSONL sin escribir JSON a mano.

Caso real (run 21a0ac76...): el agente construía cada línea como texto y cerró una
con una llave de más; la lectura posterior falló por línea corrupta.
"""
import json

import pytest

from toolset.system import SystemExecutor
from toolset.system.common import ToolError
from toolset.system.tools.content import append_text
from toolset.system.tools.structured import append_jsonl, read_jsonl

RECORD = {"id": "a", "position": 1, "evidence": {"invoice_no": {"page": 1, "region": {"x": 1.5}}}}


@pytest.fixture
def ex(tmp_path):
    return SystemExecutor(base_dir=tmp_path)


def test_append_records_as_objects(ex, tmp_path):
    append_jsonl(ex, "r.jsonl", [RECORD])
    result = append_jsonl(ex, "r.jsonl", [{**RECORD, "id": "b"}, {**RECORD, "id": "c"}])
    assert result["appended_records"] == 2
    lines = (tmp_path / "r.jsonl").read_text().splitlines()
    assert [json.loads(line)["id"] for line in lines] == ["a", "b", "c"]
    assert read_jsonl(ex, "r.jsonl")["items"][0] == RECORD


def test_create_false_requires_existing_file(ex):
    with pytest.raises(FileNotFoundError):
        append_jsonl(ex, "missing.jsonl", [RECORD], create=False)


def test_refuses_to_append_after_incomplete_last_line(ex, tmp_path):
    (tmp_path / "r.jsonl").write_text('{"id": "a"}')
    with pytest.raises(ToolError):
        append_jsonl(ex, "r.jsonl", [RECORD])


def test_append_text_rejects_malformed_jsonl_line(ex, tmp_path):
    line = json.dumps(RECORD) + "}\n"  # la llave de más del caso real
    with pytest.raises(ToolError):
        append_text(ex, "r.jsonl", line)
    assert not (tmp_path / "r.jsonl").exists()


def test_append_text_accepts_valid_jsonl_and_other_files(ex, tmp_path):
    append_text(ex, "r.jsonl", json.dumps(RECORD) + "\n")
    append_text(ex, "notes.txt", "not json }}\n")
    assert len((tmp_path / "r.jsonl").read_text().splitlines()) == 1


def test_append_refuses_a_wrapper_inconsistent_with_the_file(tmp_path):
    from toolset.system.common import ToolError
    from toolset.system.tools.structured import _check_wrapper_consistency
    _check_wrapper_consistency([{"id": 1}], {"id": 0})
    _check_wrapper_consistency([{"record": {"id": 1}}], {"record": {"id": 0}})
    _check_wrapper_consistency([{"id": 1}], None)
    import pytest
    with pytest.raises(ToolError):
        _check_wrapper_consistency([{"record": {"id": 1}}], {"id": 0, "x": 1})
    with pytest.raises(ToolError):
        _check_wrapper_consistency([{"id": 1, "x": 2}, {"record": {"id": 2}}], None)
