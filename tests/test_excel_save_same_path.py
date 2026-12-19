import json

from toolset.excel.executor import ExcelExecutor


def run(executor, name, **args):
    return json.loads(executor.run(name, **args))


def test_saving_again_to_own_path_is_a_normal_save_but_foreign_files_are_protected(tmp_path):
    executor = ExcelExecutor(base_dir=tmp_path)
    book = run(executor, "excel_create_workbook")["data"]["workbook_id"]
    target = tmp_path / "salida.xlsx"
    assert run(executor, "excel_save_workbook", workbook_id=book, path=str(target))["ok"]
    # La misma ruta otra vez (explícita u omitida): es «Guardar», no sobrescribir.
    assert run(executor, "excel_save_workbook", workbook_id=book, path=str(target))["ok"]
    assert run(executor, "excel_save_workbook", workbook_id=book)["ok"]

    foreign = tmp_path / "ajeno.xlsx"
    foreign.write_bytes(target.read_bytes())
    other = run(executor, "excel_create_workbook")["data"]["workbook_id"]
    refused = run(executor, "excel_save_workbook", workbook_id=other, path=str(foreign))
    assert not refused["ok"]
