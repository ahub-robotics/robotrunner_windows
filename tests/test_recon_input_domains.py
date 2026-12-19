"""El reconocimiento puede mirar las webs cuyas URLs vienen dentro del archivo de entrada."""
import json

import openpyxl

from services.recon_guard import input_file_domains


def test_domains_come_from_urls_inside_cited_tables(tmp_path):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Datos"
    sheet.append(["Datos", "Status"])
    sheet.append(["https://www.hotels.test/hotel/a.html", None])
    sheet.append(["https://www.hotels.test/hotel/b.html", None])
    sheet.append(["texto https://otra.test/x más texto", None])
    xlsx = tmp_path / "plantilla.xlsx"
    book.save(xlsx)
    data = tmp_path / "lista.json"
    data.write_text(json.dumps([{"url": "https://api.test/v1"}]), encoding="utf-8")
    request = f"Por cada URL de {xlsx}, hoja Datos, y de {data}: lee la ficha. Guarda en {tmp_path}/out.xlsx"
    assert input_file_domains(request) == ["www.hotels.test", "otra.test", "api.test"]
    assert input_file_domains("sin archivos ni webs") == []
    assert input_file_domains(f"lee {tmp_path}/no_existe.xlsx") == []
