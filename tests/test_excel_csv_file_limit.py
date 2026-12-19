import csv

from toolset.excel.executor import ExcelExecutor


def test_csv_import_uses_file_limit_not_model_limit(tmp_path):
    path = tmp_path / "big.csv"
    with path.open("w", newline="") as stream:
        csv.writer(stream).writerows([[f"r{r}c{c}" for c in range(20)] for r in range(1000)])
    executor = ExcelExecutor(base_dir=tmp_path, max_cells=10_000)
    assert executor.max_file_cells >= 20_000
    assert executor.max_cells == 10_000


def test_csv_import_where_columns_numbers(tmp_path):
    import json
    from openpyxl import Workbook
    path = tmp_path / "t.csv"
    path.write_text("hotel,price,code\nA,850.31,007\nB,12,008\nA,3,=1+1\n", encoding="utf-8")
    book = tmp_path / "b.xlsx"
    Workbook().save(book)
    executor = ExcelExecutor(base_dir=tmp_path)
    wid = json.loads(executor.run("excel_open_workbook", path=str(book)))["data"]["workbook_id"]
    result = json.loads(executor.run("excel_import_csv", workbook_id=wid, sheet="Sheet", path=str(path),
                                     where={"hotel": "A"}, columns=["price", "code"], numbers=True))["data"]
    ws = executor.sheet(wid, "Sheet")
    assert result["rows"] == 3 and result["data_rows"] == 2
    assert [[c.value for c in r] for r in ws.iter_rows()] == [["price", "code"], [850.31, "007"], [3, "=1+1"]]
    assert ws["B3"].data_type == "s"
