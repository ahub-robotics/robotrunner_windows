"""Transform: series de fechas, cruce de tablas, días y formatos de fecha y parámetros de URL."""
import datetime as dt

import pytest

from agents.TransformAgent import run_operations
from toolset.data import tables as T


def test_weekly_series_aligned_to_next_monday_for_one_year():
    # 2026-12-14 es lunes: 'next' salta al lunes siguiente, como hace un robot que empieza "el próximo lunes".
    frame = T.date_series(start="today", align_weekday="monday", align="next", end="+1y", step_days=7,
                          span_days=7, today=dt.date(2026, 12, 14))
    records = frame.to_dict("records")
    assert records[0] == {"index": 1, "start": "2026-12-21", "end": "2026-12-28"}
    assert records[-1]["start"] == "2027-12-13" and len(records) == 52
    same_day = T.date_series(start="2026-12-14", align_weekday="lunes", count=2, step_days=7)
    assert list(same_day["start"]) == ["2026-12-14", "2026-12-21"]


def test_series_per_row_expands_each_week_into_nights():
    weeks = [{"hotel": "A", "inicio": "2027-01-04"}, {"hotel": "B", "inicio": "2027-01-11"}]
    spec = {"operations": [{"name": "noches", "op": "date_series", "from": {"$input": "w"}, "start_column": "inicio",
                            "count": 7, "step_days": 1, "span_days": 1, "start_name": "checkin",
                            "end_name": "checkout", "index_name": "noche"}]}
    rows = run_operations(spec, {"w": weeks})["noches"]["records"]
    assert len(rows) == 14
    assert rows[0] == {"hotel": "A", "inicio": "2027-01-04", "noche": 1, "checkin": "2027-01-04",
                       "checkout": "2027-01-05"}
    assert rows[-1]["checkin"] == "2027-01-17" and rows[-1]["hotel"] == "B"


def test_cross_join_and_url_params_build_one_url_per_hotel_and_week():
    hotels = [{"url": "https://h.test/hotel/a.es.html"}, {"url": "https://h.test/hotel/b.es.html?aid=7"}]
    spec = {"operations": [
        {"name": "semanas", "op": "date_series", "start": "2027-01-04", "count": 2, "step_days": 7},
        {"name": "x", "op": "join", "left": {"$input": "h"}, "right": {"$op": "semanas"}, "how": "cross"},
        {"name": "u", "op": "compute", "from": {"$op": "x"}, "column": "url_semana", "op_type": "url_params",
         "columns": ["url"], "value": {"checkin": "{start}", "checkout": "{end}", "group_adults": 2}},
        {"name": "mes", "op": "compute", "from": {"$op": "u"}, "column": "mes", "op_type": "date_format",
         "columns": ["start"], "value": "%Y-%m"},
        {"name": "fin", "op": "compute", "from": {"$op": "mes"}, "column": "salida", "op_type": "add_days",
         "columns": ["start"], "value": 7},
    ]}
    rows = run_operations(spec, {"h": hotels})["fin"]["records"]
    assert len(rows) == 4
    assert rows[0]["url_semana"] == ("https://h.test/hotel/a.es.html?checkin=2027-01-04&checkout=2027-01-11"
                                     "&group_adults=2")
    assert rows[3]["url_semana"].startswith("https://h.test/hotel/b.es.html?aid=7&checkin=2027-01-11")
    assert rows[0]["mes"] == "2027-01" and rows[0]["salida"] == "2027-01-11"


def test_date_errors_are_explicit():
    with pytest.raises(T.TableError, match="count o end"):
        T.date_series(start="2027-01-01")
    with pytest.raises(T.TableError, match="no es una fecha"):
        T.compute(T.to_frame([{"d": "04/01/2027"}]), "x", "add_days", ["d"], 3)
    with pytest.raises(T.TableError, match="formato strftime"):
        T.compute(T.to_frame([{"d": "2027-01-04"}]), "x", "date_format", ["d"], "mes")
    assert T.date_series(start="2027-01-31", end="+1m", step_days=7)["start"].tolist() == [
        "2027-01-31", "2027-02-07", "2027-02-14", "2027-02-21"]


def test_planner_cannot_hardcode_a_near_date_unless_the_user_fixed_it():
    import datetime as dt
    from toolset.data import operations
    near = (dt.date.today() + dt.timedelta(days=7)).isoformat()
    with pytest.raises(ValueError, match="start='today'"):
        operations.validate({"name": "s", "op": "date_series", "start": near, "count": 4, "step_days": 7})
    operations.validate({"name": "s", "op": "date_series", "start": near, "count": 4, "fixed_start": True})
    operations.validate({"name": "s", "op": "date_series", "start": "today", "align_weekday": "monday",
                         "align": "next", "end": "+1y", "step_days": 7})
    operations.validate({"name": "s", "op": "date_series", "start": "2020-01-06", "count": 2})


def test_without_step_days_periods_follow_each_other():
    frame = T.date_series(start="2030-01-07", count=3, span_days=7)
    assert list(frame["start"]) == ["2030-01-07", "2030-01-14", "2030-01-21"]
    assert list(T.date_series(start="2030-01-07", count=2)["start"]) == ["2030-01-07", "2030-01-08"]


def test_excel_tasks_cannot_carry_calculations():
    from types import SimpleNamespace as N
    from models.Plan import _no_calculations_in_office_agent as rule
    with pytest.raises(ValueError, match="transform"):
        rule(N(instructions="Escribe la hoja Consolidado agrupando por hotel con la media mensual del precio"))
    with pytest.raises(ValueError, match="transform"):
        rule(N(instructions="Calcula el precio por noche y guárdalo"))
    rule(N(instructions="Escribe en la hoja Consolidado las filas recibidas, con las columnas pedidas"))


@pytest.mark.parametrize("text", [
    "Genera informe_mystery.docx con las cifras del resumen y una tabla con los 5 libros",
    "Crea el informe en Word con el resumen",
    "Guarda un PDF resumen.pdf con la tabla de equipos",
    "Write report.html with the figures",
])
def test_document_agent_cannot_be_asked_to_create_files(text):
    from types import SimpleNamespace as N
    from models.Plan import INSTRUCTION_VALIDATORS
    with pytest.raises(ValueError, match="render_document"):
        INSTRUCTION_VALIDATORS["document"](N(instructions=text))


@pytest.mark.parametrize("text", [
    "Lee factura.pdf y extrae el número, la fecha y el importe total",
    "Haz OCR de escaneo.pdf y guarda los campos que pide el esquema",
    "Inspecciona contrato.docx y devuelve las partes firmantes",
])
def test_document_agent_reading_tasks_pass(text):
    from types import SimpleNamespace as N
    from models.Plan import INSTRUCTION_VALIDATORS
    INSTRUCTION_VALIDATORS["document"](N(instructions=text))


def test_table_op_output_must_be_declared_as_object_not_array():
    import json
    from types import SimpleNamespace as N
    from agents.TransformAgent import validate_task
    program = json.dumps({"operations": [{"name": "weeks", "op": "date_series", "start": "today",
                                          "count": 4, "step_days": 7}], "output": ["weeks"]})

    def task(kind):
        prop = N(name="weeks", value_schema=N(type=kind, properties=[], items=None))
        return N(id="t", instructions=program, inputs=[], output_schema=N(properties=[prop]))
    with pytest.raises(ValueError, match="OBJETO"):
        validate_task(task("array"))
    validate_task(task("object"))


def test_browser_loop_reading_parameterized_urls_must_use_scraper():
    from types import SimpleNamespace as N
    from models.Plan import _validate_bulk_reads_use_scraper as rule

    def browser(text):
        return N(kind="simple", id="leer", agent="browser", instructions=text)

    def loop(*body):
        return N(kind="loop", id="bucle", get_transactions=[], body=list(body))
    by_url = browser("Navegar a la URL del hotel con checkin={checkin} y checkout={checkout} y leer la tabla")
    with pytest.raises(ValueError, match="scraper"):
        rule([loop(by_url)], ["browser", "scraper", "transform"])
    rule([loop(by_url)], ["browser", "transform"])  # sin scraper en el catálogo no aplica
    rule([by_url], ["browser", "scraper"])  # una sola lectura fuera de loop no aplica
    rule([loop(browser("Navegar a la url de la ficha y devolver is_match=true si cumple"))], ["browser", "scraper"])


def test_scraper_with_urls_from_never_goes_inside_a_loop():
    from types import SimpleNamespace as N
    from models.Plan import _validate_bulk_reads_use_scraper as rule
    scraper = N(kind="simple", id="leer", agent="scraper", instructions="Leer con urls_from el archivo de URLs")
    with pytest.raises(ValueError, match="fuera del loop"):
        rule([N(kind="loop", id="b", get_transactions=[], body=[scraper])], ["scraper"])
    rule([scraper], ["scraper"])
    one = N(kind="simple", id="una", agent="scraper", instructions="Leer la URL de esta transacción")
    with pytest.raises(ValueError, match="fuera del loop"):
        rule([N(kind="loop", id="b", get_transactions=[], body=[one])], ["scraper"])


def test_collect_over_loop_items_only_reads_declared_fields():
    import json
    from types import SimpleNamespace as N
    from models.Plan import _validate_transform_loop_paths as rule
    from models.output_schema import OutputSchema
    schema = OutputSchema.model_validate({"type": "object", "properties": [
        {"name": "hotel_url", "schema": {"type": "string"}},
        {"name": "rates", "schema": {"type": "array", "items": {"type": "object", "properties": [
            {"name": "price", "schema": {"type": "number"}}]}}}]})
    child = N(kind="simple", id="leer", agent="browser", output_schema=schema)
    loop = N(kind="loop", id="bucle", get_transactions=[], body=[child])

    def transform(fields, explode=None):
        op = {"name": "c", "op": "collect", "from": {"$input": "items"}, "fields": fields}
        if explode:
            op["explode"] = explode
        return N(kind="simple", id="t", agent="transform", instructions=json.dumps({"operations": [op]}),
                 inputs=[N(name="items", source=N(source="task", key="bucle", path="/items"))])
    rule([loop, transform({"url": "/outputs/leer/hotel_url"})])
    rule([loop, transform({"p": "/price"}, explode="/outputs/leer/rates")])
    with pytest.raises(ValueError, match="week_checkin"):
        rule([loop, transform({"w": "/outputs/leer/week_checkin"})])
    with pytest.raises(ValueError, match="tarifa"):
        rule([loop, transform({"p": "/tarifa"}, explode="/outputs/leer/rates")])


def test_exploded_fields_are_relative_to_each_element():
    import json
    from types import SimpleNamespace as N
    from agents.TransformAgent import validate_task
    def task(fields):
        program = {"operations": [{"name": "c", "op": "collect", "from": {"$input": "items"},
                                   "explode": "/outputs/leer/rates", "fields": fields}]}
        return N(id="t", instructions=json.dumps(program), inputs=[N(name="items")], output_schema=None)
    with pytest.raises(ValueError, match="'/price'"):
        validate_task(task({"p": "/outputs/leer/rates/price"}))
    validate_task(task({"p": "/price"}))


def test_browser_loop_over_urls_built_by_transform_must_use_scraper():
    import json
    from types import SimpleNamespace as N
    from models.Plan import _validate_bulk_reads_use_scraper as rule
    build = N(kind="simple", id="urls", agent="transform", instructions=json.dumps({"operations": [
        {"name": "u", "op": "compute", "from": {"$op": "t"}, "column": "url_dia", "op_type": "url_params",
         "columns": ["url"], "value": {"d": "{d}"}}]}))

    def loop(text):
        return N(kind="loop", id="b", get_transactions=[], body=[N(kind="simple", id="leer", agent="browser",
                                                                    instructions=text)])
    with pytest.raises(ValueError, match="leer"):
        rule([build, loop("Navegar a url_dia y leer las tarifas")], ["browser", "scraper"])
    rule([build, loop("Abrir hotel_url, no url_dia, y leer las puntuaciones")], ["browser", "scraper"])


def test_page_status_filters_use_scraper_values():
    import json
    from types import SimpleNamespace as N
    from models.Plan import _validate_page_status_values as rule
    scraper = N(kind="simple", id="s", agent="scraper", instructions="leer")

    def transform(value):
        return N(kind="simple", id="t", agent="transform", instructions=json.dumps({"operations": [
            {"name": "f", "op": "filter", "from": {"$op": "x"},
             "where": [{"column": "page_status", "op": "eq", "value": value}]}]}))
    with pytest.raises(ValueError, match="success"):
        rule([scraper, transform("success")])
    rule([scraper, transform("ok")])


def test_text_table_values_follow_declared_types():
    from agents.TransformAgent import coerce_to_schema
    schema = {"type": "object", "properties": [{"name": "t", "schema": {"type": "object", "properties": [
        {"name": "records", "schema": {"type": "array", "items": {"type": "object", "properties": [
            {"name": "stars", "schema": {"type": "number", "nullable": True}},
            {"name": "n", "schema": {"type": "integer"}},
            {"name": "ok", "schema": {"type": "boolean"}},
            {"name": "name", "schema": {"type": "string"}}]}}}]}}]}
    value = {"t": {"records": [{"stars": "8.8", "n": "2", "ok": "False", "name": "007"},
                               {"stars": "", "n": "x", "ok": "True", "name": "a"}]}}
    out = coerce_to_schema(value, schema)
    assert out["t"]["records"][0] == {"stars": 8.8, "n": 2, "ok": False, "name": "007"}
    assert out["t"]["records"][1] == {"stars": None, "n": "x", "ok": True, "name": "a"}


def test_declared_table_columns_must_be_produced():
    from models.Plan import _op_columns
    ops = {"g": {"name": "g", "op": "group", "from": {"$op": "t"}, "by": ["hotel"],
                 "aggregations": {"media": {"column": "precio", "func": "mean"}}},
           "c": {"name": "c", "op": "compute", "from": {"$input": "rows"}, "column": "mes",
                 "op_type": "date_format", "columns": ["checkin"], "value": "%Y-%m"}}
    assert _op_columns(ops["g"], ops, {}, {"g"}) == ["hotel", "media"]
    assert _op_columns(ops["c"], ops, {("rows", ""): ["checkin", "precio"]}, {"c"}) == ["checkin", "precio", "mes"]
    assert _op_columns(ops["c"], ops, {}, {"c"}) is None  # entrada sin columnas conocidas: no se juzga


def test_cast_spanish_separators_keeps_canonical_decimals():
    from toolset.data.tables import _parse_decimal
    assert _parse_decimal("8.8", ",", ".", []) == 8.8
    assert _parse_decimal("850.31", ",", ".", ["€"]) == 850.31
    assert _parse_decimal("1.058", ",", ".", []) == 1058
    assert _parse_decimal("€ 1.058,02", ",", ".", ["€"]) == 1058.02


def test_select_accepts_same_words_in_other_order():
    import pandas as pd
    from toolset.data.tables import select
    out = select(pd.DataFrame({"cancellation_free": [True], "price": [1]}), ["price", "free_cancellation"])
    assert list(out.columns) == ["price", "free_cancellation"] and out.iloc[0, 1]


def test_transform_cannot_read_columns_scraper_does_not_export():
    import json
    from pathlib import Path
    import pytest
    from models.Plan import build_plan_model
    from orchestration.executor import AgentRegistry, FunctionAgent
    registry = AgentRegistry()
    for name in ["system", "transform", "scraper", "excel", "browser"]:
        registry.register(name, FunctionAgent(lambda *a, **k: {}), name)
    plan = json.loads((Path(__file__).parent / "fixtures" / "plan_scraper_missing_columns.json").read_text())
    with pytest.raises(Exception, match="free_cancellation"):
        build_plan_model(registry, require_output_schema=True).model_validate(plan)


def test_transform_select_of_column_dropped_by_group_is_rejected():
    import json
    from pathlib import Path
    import pytest
    from models.Plan import build_plan_model
    from orchestration.executor import AgentRegistry, FunctionAgent
    registry = AgentRegistry()
    for name in ["system", "transform", "scraper", "excel", "browser"]:
        registry.register(name, FunctionAgent(lambda *a, **k: {}), name)
    plan = json.loads((Path(__file__).parent / "fixtures" / "plan_select_after_group.json").read_text())
    with pytest.raises(Exception, match="tarifas_fallback_sel"):
        build_plan_model(registry, require_output_schema=True).model_validate(plan)


def test_concat_ignores_empty_tables_with_other_columns():
    import pandas as pd
    from toolset.data.tables import concat
    out = concat([pd.DataFrame({"a": [1], "b": [2]}), pd.DataFrame(columns=["a", "c"])], strict=True)
    assert list(out.columns) == ["a", "b"] and len(out) == 1


def test_columns_tracked_from_scraper_declared_csv():
    import json
    from pathlib import Path
    import pytest
    from models.Plan import build_plan_model
    from orchestration.executor import AgentRegistry, FunctionAgent
    registry = AgentRegistry()
    for name in ["system", "transform", "scraper", "excel", "browser"]:
        registry.register(name, FunctionAgent(lambda *a, **k: {}), name)
    Plan = build_plan_model(registry, require_output_schema=True)
    fixtures = Path(__file__).parent / "fixtures"
    with pytest.raises(Exception, match="no fija sus columnas"):
        Plan.model_validate(json.loads((fixtures / "plan_booking_v2_ok.json").read_text()))
    with pytest.raises(Exception, match="nombre"):
        Plan.model_validate(json.loads((fixtures / "plan_group_missing_name.json").read_text()))


def test_export_columns_regex_keeps_whole_first_name():
    from models.Plan import _EXPORT_COLUMNS
    assert _EXPORT_COLUMNS.search("con columnas exactas row_index,url,checkin").group(1).startswith("row_index")
    assert _EXPORT_COLUMNS.search("Columnas exactas del CSV: hotel_id, excel_row, x").group(1).startswith("hotel_id")


def test_date_series_fills_existing_empty_columns():
    import pandas as pd
    from toolset.data.tables import date_series
    src = pd.DataFrame({"week_start": ["2027-01-04"], "night_start": [None], "night_end": [""]})
    out = date_series(source=src, start_column="week_start", count=2, step_days=1, span_days=1,
                      start_name="night_start", end_name="night_end")
    assert list(out["night_start"]) == ["2027-01-04", "2027-01-05"]


def test_scraper_output_linked_through_shared_path_binding():
    import json
    from pathlib import Path
    import pytest
    from models.Plan import build_plan_model
    from orchestration.executor import AgentRegistry, FunctionAgent
    registry = AgentRegistry()
    for name in ["system", "transform", "scraper", "excel", "browser"]:
        registry.register(name, FunctionAgent(lambda *a, **k: {}), name)
    Plan = build_plan_model(registry, require_output_schema=True)
    fixtures = Path(__file__).parent / "fixtures"
    Plan.model_validate(json.loads((fixtures / "plan_booking_v2_prueba_ok.json").read_text()))
    with pytest.raises(Exception, match="consultar_semanas"):
        Plan.model_validate(json.loads((fixtures / "plan_scraper_output_via_paths.json").read_text()))


def test_input_path_on_string_input_rejected():
    import json
    from pathlib import Path
    import pytest
    from models.Plan import build_plan_model
    from orchestration.executor import AgentRegistry, FunctionAgent
    registry = AgentRegistry()
    for name in ["system", "transform", "scraper", "excel", "browser"]:
        registry.register(name, FunctionAgent(lambda *a, **k: {}), name)
    Plan = build_plan_model(registry, require_output_schema=True)
    fixtures = Path(__file__).parent / "fixtures"
    with pytest.raises(Exception, match="quita path|fuera del proyecto"):
        Plan.model_validate(json.loads((fixtures / "plan_input_path_on_string.json").read_text()))


def test_join_chained_does_not_collide_on_suffix():
    import pandas as pd
    from toolset.data.tables import join
    left = pd.DataFrame({"k": [1], "a": [1], "a_right": [2]})
    right = pd.DataFrame({"k": [1], "a": [3]})
    out = join(left, right, left_on=["k"], right_on=["k"], how="left")
    assert out.loc[0, "a"] == 1 and out.loc[0, "a_right"] == 2 and out.loc[0, "a_right2"] == 3


def test_join_suffixed_columns_tracked():
    import json
    from pathlib import Path
    import pytest
    from models.Plan import build_plan_model
    from orchestration.executor import AgentRegistry, FunctionAgent
    registry = AgentRegistry()
    for name in ["system", "transform", "scraper", "excel", "browser"]:
        registry.register(name, FunctionAgent(lambda *a, **k: {}), name)
    Plan = build_plan_model(registry, require_output_schema=True)
    fixtures = Path(__file__).parent / "fixtures"
    with pytest.raises(Exception, match="tipo_habitacion_semana"):
        Plan.model_validate(json.loads((fixtures / "plan_join_suffixes.json").read_text()))


def test_write_table_columns_tracked():
    import json
    from pathlib import Path
    import pytest
    from models.Plan import build_plan_model
    from orchestration.executor import AgentRegistry, FunctionAgent
    registry = AgentRegistry()
    for name in ["system", "transform", "scraper", "excel", "browser", "mail"]:
        try:
            registry.register(name, FunctionAgent(lambda *a, **k: {}), name)
        except Exception:
            pass
    Plan = build_plan_model(registry, require_output_schema=True)
    fixtures = Path(__file__).parent / "fixtures"
    with pytest.raises(Exception, match="origen_precio"):
        Plan.model_validate(json.loads((fixtures / "plan_write_table_missing_column.json").read_text()))
