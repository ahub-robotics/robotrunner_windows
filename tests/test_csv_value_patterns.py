"""system_validate_csv: la forma de cada columna del ejemplo bloquea valores copiados del documento.

Caso real (run 989f0bf6...): el CSV subido llevaba "#284210" en InvoiceNo cuando el
ejemplo solo tiene dígitos; el sitio respondió FAILED. Sin LLM ni navegador.
"""
import pytest

from toolset.system import SystemExecutor
from toolset.system.tools.tabular import validate_csv

COLUMNS = ["ID", "DueDate", "InvoiceNo", "InvoiceDate", "CompanyName", "TotalDue"]
EXAMPLE = (
    "ID,DueDate,InvoiceNo,InvoiceDate,CompanyName,TotalDue\r\n"
    "5jef1y8yx4t8yupbpo3fzg,25-02-2019,10021,13-02-2019,Sit Amet Corp.,1234.40\r\n"
    "g11rzk7loegnitbclwnh8k,06-04-2019,223543,30-01-2019,Aenean LLC,976.00\r\n"
)


def _write(tmp_path, name, rows):
    body = "ID,DueDate,InvoiceNo,InvoiceDate,CompanyName,TotalDue\r\n" + "".join(r + "\r\n" for r in rows)
    (tmp_path / name).write_bytes(body.encode())
    return name


@pytest.fixture
def executor(tmp_path):
    (tmp_path / "example.csv").write_bytes(EXAMPLE.encode())
    return SystemExecutor(base_dir=tmp_path)


def _codes(result):
    return [(e["code"], e.get("column"), e.get("row")) for e in result["errors"]]


def test_hash_prefix_blocked_by_reference_shape(executor, tmp_path):
    path = _write(tmp_path, "out.csv", [
        "xa6aqems74jn723u0rcv5,16-10-2026,#284210,01-06-2019,Aenean LLC,3000.00",
        "kddyijlibko02ymbq2wh9ab,14-10-2026,284213,03-06-2019,Aenean LLC,9778.40",
    ])
    result = validate_csv(executor, path, COLUMNS, reference_path="example.csv",
                          date_columns={"DueDate": "%d-%m-%Y", "InvoiceDate": "%d-%m-%Y"},
                          decimal_columns={"TotalDue": 2})
    assert not result["valid"]
    assert _codes(result) == [("value_pattern", "InvoiceNo", 2)]


def test_clean_csv_passes_with_reference(executor, tmp_path):
    path = _write(tmp_path, "out.csv", [
        "xa6aqems74jn723u0rcv5,16-10-2026,284210,01-06-2019,Aenean LLC,3000.00",
    ])
    result = validate_csv(executor, path, COLUMNS, reference_path="example.csv",
                          date_columns={"DueDate": "%d-%m-%Y", "InvoiceDate": "%d-%m-%Y"},
                          decimal_columns={"TotalDue": 2}, id_column="ID")
    assert result["valid"], result["errors"]


def test_explicit_pattern_without_reference(executor, tmp_path):
    path = _write(tmp_path, "out.csv", [
        "a,16-10-2026,#1,01-06-2019,Aenean LLC,3000.00",
        "b,16-10-2026,2,01-06-2019,Aenean LLC,3000.00",
    ])
    result = validate_csv(executor, path, COLUMNS, pattern_columns={"InvoiceNo": r"[0-9]+"})
    assert _codes(result) == [("value_pattern", "InvoiceNo", 2)]


def test_explicit_pattern_overrides_inferred_shape(executor, tmp_path):
    path = _write(tmp_path, "out.csv", ["a,16-10-2026,INV-7,01-06-2019,Aenean LLC,3000.00"])
    result = validate_csv(executor, path, COLUMNS, reference_path="example.csv",
                          pattern_columns={"InvoiceNo": r"INV-[0-9]+"})
    assert result["valid"], result["errors"]


@pytest.mark.parametrize("bad", [{"Nope": "x"}, {"InvoiceNo": "("}, {"InvoiceNo": ""}])
def test_invalid_pattern_rules_rejected(executor, tmp_path, bad):
    path = _write(tmp_path, "out.csv", ["a,16-10-2026,1,01-06-2019,Aenean LLC,3000.00"])
    with pytest.raises(ValueError):
        validate_csv(executor, path, COLUMNS, pattern_columns=bad)
