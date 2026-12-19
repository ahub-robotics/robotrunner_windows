import json

from openpyxl import Workbook

from toolset.excel.executor import ExcelExecutor


def test_read_range_reports_only_non_default_number_formats(tmp_path):
    path = tmp_path / "in.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    ws["A1"] = "plain"
    ws["B1"] = 7
    ws["B1"].number_format = "000"
    wb.save(path)

    executor = ExcelExecutor(base_dir=tmp_path)
    opened = json.loads(executor.run("excel_open_workbook", path=str(path)))
    workbook_id = opened["data"]["workbook_id"]
    result = json.loads(executor.run("excel_read_range", workbook_id=workbook_id,
                                     sheet="Data", range="A1:B1"))
    cells = {cell["cell"]: cell for cell in result["data"]["cells"]}
    assert "number_format" not in cells["A1"]
    assert cells["B1"]["number_format"] == "000"
