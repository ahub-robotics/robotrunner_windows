"""Tablas pandas, SQL y documentos Word/PDF del paso transform (sin modelo, sin red)."""
import json
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace as N

import pytest

from agents.TransformAgent import run_operations, transform_call, validate_task
from orchestration.executor.agents import FAILURE_KEY, AgentCall

DATA = Path(__file__).resolve().parent / "fixtures" / "data"


def _task(spec, inputs=(), props=()):
    return N(instructions=json.dumps(spec), inputs=[N(name=n) for n in inputs],
             output_schema=N(properties=[N(name=p) for p in props]))


@pytest.fixture()
def db(tmp_path):
    target = tmp_path / "ventas.db"
    shutil.copyfile(DATA / "ventas.db", target)
    return target


def _call(instructions, inputs):
    return AgentCall(run_id="r", task_id="t", task_path="root/t", agent_id="transform",
                     instructions=instructions, expected_results="x", inputs=inputs,
                     output_type="object", attempt=1)


def _config(tmp_path, **extra):
    return {"configurable": {"system": {"base_dir": str(tmp_path)}, **extra}}


def test_reconciliation_pipeline(tmp_path, db):
    spec = {"operations": [
        {"name": "pedidos", "op": "sql_query", "connection": f"sqlite:///{db}",
         "sql": "SELECT p.id, c.nombre, c.provincia, p.estado, p.importe FROM pedidos p "
                "JOIN clientes c ON c.id = p.cliente_id WHERE p.estado = :estado", "params": {"estado": "pagado"}},
        {"name": "pagos", "op": "read_table", "path": str(DATA / "pagos_banco.csv"), "delimiter": ";"},
        {"name": "norm", "op": "normalize_columns", "from": {"$op": "pagos"}},
        {"name": "tipos", "op": "cast", "from": {"$op": "norm"}, "columns": {"importe": "decimal", "fecha_valor": "date"},
         "decimal_separator": ",", "group_separator": ".", "date_formats": ["%d/%m/%Y"]},
        {"name": "unicos", "op": "dedupe", "from": {"$op": "tipos"}, "subset": ["no_pedido"]},
        {"name": "sin_pago", "op": "join", "left": {"$op": "pedidos"}, "right": {"$op": "unicos"},
         "left_on": "id", "right_on": "no_pedido", "how": "anti"},
        {"name": "provincias", "op": "group", "from": {"$op": "pedidos"}, "by": ["provincia"],
         "aggregations": {"total": {"column": "importe", "func": "sum"}, "n": {"func": "size"}}},
        {"name": "orden", "op": "sort", "from": {"$op": "provincias"}, "by": [{"column": "total", "descending": True}]},
        {"name": "xlsx", "op": "write_table", "from": {"$op": "sin_pago"}, "path": "out/sin_pago.xlsx",
         "columns": ["id", "nombre", "importe"]},
    ], "output": ["sin_pago", "orden", "xlsx", "tipos"]}
    validate_task(_task(spec, props=["sin_pago", "xlsx"]))
    result = run_operations(spec, {}, _config(tmp_path))
    assert set(result) == {"sin_pago", "orden", "xlsx", "tipos"}
    assert [r["id"] for r in result["sin_pago"]["records"]] == [108]  # id conserva su tipo
    assert result["orden"]["records"] == [{"provincia": "Madrid", "total": 2345.75, "n": 3},
                                          {"provincia": "Sevilla", "total": 2189.9, "n": 2}]
    assert result["tipos"]["records"][0] == {"fecha_valor": "2026-11-03", "concepto": "Pago pedido 101",
                                             "importe": 1250.5, "no_pedido": "101"}
    assert Path(result["xlsx"]["path"]) == tmp_path / "out" / "sin_pago.xlsx" and result["xlsx"]["count"] == 1
    # No sobrescribe un resultado existente salvo overwrite=true: lo deja y guarda en un nombre libre.
    before = (tmp_path / "out" / "sin_pago.xlsx").read_bytes()
    again = run_operations(spec, {}, _config(tmp_path))
    assert Path(again["xlsx"]["path"]) == tmp_path / "out" / "sin_pago_2.xlsx" and again["xlsx"]["saved_to_free_name"]
    assert (tmp_path / "out" / "sin_pago.xlsx").read_bytes() == before


def test_table_ops_filter_pivot_compute_and_errors():
    rows = [{"cliente": "A", "mes": "ene", "uds": "2", "precio": "10.5"},
            {"cliente": "A", "mes": "feb", "uds": "1", "precio": "4"},
            {"cliente": "B", "mes": "ene", "uds": "3", "precio": "1"}]
    spec = {"operations": [
        {"name": "num", "op": "cast", "from": {"$input": "t"}, "columns": {"uds": "int", "precio": "float"}},
        {"name": "imp", "op": "compute", "from": {"$op": "num"}, "column": "importe", "op_type": "multiply",
         "columns": ["uds", "precio"]},
        {"name": "etq", "op": "compute", "from": {"$op": "imp"}, "column": "etiqueta", "op_type": "template",
         "template": "{cliente}-{mes}"},
        {"name": "f", "op": "filter", "from": {"$op": "etq"}, "where": [{"column": "importe", "op": "ge", "value": 4},
                                                                      {"column": "mes", "op": "in", "value": ["ene"]}]},
        {"name": "pv", "op": "pivot", "from": {"$op": "imp"}, "index": "cliente", "columns": "mes",
         "values": "importe", "fill_value": 0},
    ]}
    result = run_operations(spec, {"t": rows})
    assert [r["etiqueta"] for r in result["f"]["records"]] == ["A-ene"]
    assert result["pv"]["records"] == [{"cliente": "A", "ene": 21.0, "feb": 4.0}, {"cliente": "B", "ene": 3.0, "feb": 0.0}]
    bad = {"operations": [{"name": "s", "op": "select", "from": {"$input": "t"}, "columns": ["Cliente"]}]}
    with pytest.raises(Exception, match=r"no existen las columnas \['Cliente'\]; disponibles"):
        run_operations(bad, {"t": rows})
    wrong_type = {"operations": [{"name": "c", "op": "cast", "from": {"$input": "t"}, "columns": {"cliente": "int"}}]}
    with pytest.raises(Exception, match="no convierten"):
        run_operations(wrong_type, {"t": rows})


def test_table_failure_is_reported_without_model_fallback():
    call = _call(json.dumps(
        {"operations": [{"name": "s", "op": "select", "from": {"$input": "t"}, "columns": ["x"]}]}),
        {"t": [{"a": 1}]})
    result = transform_call(call, {})
    assert "disponibles: ['a']" in result[FAILURE_KEY]["message"]


def test_plan_validation_of_new_ops():
    with pytest.raises(ValueError, match="faltan \\['right'\\]"):
        validate_task(_task({"operations": [{"name": "j", "op": "join", "left": [], "on": "id"}]}))
    with pytest.raises(ValueError, match="how='lateral' no válido"):
        validate_task(_task({"operations": [{"name": "j", "op": "join", "left": [], "right": [], "on": "id",
                                             "how": "lateral"}]}))
    with pytest.raises(ValueError, match="cross no usa on"):
        validate_task(_task({"operations": [{"name": "j", "op": "join", "left": [], "right": [], "on": "id",
                                             "how": "cross"}]}))
    with pytest.raises(ValueError, match="allow_write=true"):
        validate_task(_task({"operations": [{"name": "w", "op": "sql_execute", "connection": "sqlite:///x.db",
                                             "sql": "DELETE FROM t", "allow_write": False}]}))
    with pytest.raises(ValueError, match="para escribir usa execute"):
        validate_task(_task({"operations": [{"name": "q", "op": "sql_query", "connection": "sqlite:///x.db",
                                             "sql": "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d"}]}))
    with pytest.raises(ValueError, match="no escribas la URL"):
        validate_task(_task({"operations": [{"name": "q", "op": "sql_query",
                                             "connection": "postgresql://u:p@h/db", "sql": "SELECT 1"}]}))
    with pytest.raises(ValueError, match="template .* o content"):
        validate_task(_task({"operations": [{"name": "d", "op": "render_document", "output": "a.pdf"}]}))
    with pytest.raises(ValueError, match="no devuelve \\['total'\\]"):
        task = _task({"operations": [{"name": "g", "op": "summary", "from": []}]})
        task.output_schema.properties[:] = [N(name="g", value_schema=N(properties=[N(name="total")]))]
        validate_task(task)
    with pytest.raises(ValueError, match="op='pivotar' no existe"):
        validate_task(_task({"operations": [{"name": "p", "op": "pivotar", "from": []}]}))
    with pytest.raises(ValueError, match="output_schema declara"):
        validate_task(_task({"operations": [{"name": "a", "op": "summary", "from": []},
                                            {"name": "b", "op": "summary", "from": []}], "output": ["b"]},
                            props=["a"]))


def test_sql_connections_by_reference_and_safe_writes(tmp_path, db, monkeypatch):
    from toolset.database import client
    from toolset.database.client import DatabaseError, DatabaseSettings

    with pytest.raises(DatabaseError, match="credenciales"):
        client.resolve_url("mysql://user:pw@host/db", DatabaseSettings())
    with pytest.raises(DatabaseError, match="no es de base de datos"):
        client.resolve_url("secret:env/OPENROUTER_API_KEY", DatabaseSettings())
    monkeypatch.setenv("DB_PRUEBA_URL", f"sqlite:///{db}")
    rows = client.query("secret:env/DB_PRUEBA_URL", "SELECT count(*) AS n FROM pedidos")
    assert rows["records"] == [{"n": 8}]
    named = DatabaseSettings(connections={"ventas": "secret:env/DB_PRUEBA_URL"})
    assert client.query("ventas", "SELECT id FROM clientes ORDER BY id", settings=named, max_rows=2)["truncated"]
    with pytest.raises(DatabaseError, match="UNA sentencia"):
        client.query("ventas", "SELECT 1; DELETE FROM pedidos", settings=named)
    # Escritura: sin permiso no; expect_rows distinto deshace; correcta confirma.
    with pytest.raises(DatabaseError, match="no autorizada"):
        client.execute("ventas", "UPDATE pedidos SET estado='x'", settings=named)
    with pytest.raises(DatabaseError, match="deshecha"):
        client.execute("ventas", "UPDATE pedidos SET estado = 'revisado' WHERE estado = :e", {"e": "pendiente"},
                       expect_rows=1, settings=named, allow_write=True)
    assert sqlite3.connect(db).execute("select count(*) from pedidos where estado='revisado'").fetchone()[0] == 0
    done = client.execute("ventas", "UPDATE pedidos SET estado = 'revisado' WHERE estado = :e", {"e": "pendiente"},
                          expect_rows=2, settings=named, allow_write=True)
    assert done["rowcount"] == 2
    # query abre SQLite en solo lectura aunque una escritura burlara el filtro de texto.
    monkeypatch.setattr(client, "statement_kind", lambda sql: "read")
    with pytest.raises(DatabaseError, match="readonly"):
        client.query(f"sqlite:///{db}", "DELETE FROM pedidos")
    client.dispose_all()


def test_committed_write_marks_external_effect(tmp_path, db):
    call = _call(json.dumps({"operations": [
        {"name": "w", "op": "sql_execute", "connection": f"sqlite:///{db}", "allow_write": True,
         "sql": "INSERT INTO incidencias (pedido_id, estado) VALUES (:p, 'abierta')", "params": {"p": 108}},
        {"name": "x", "op": "select", "from": {"$op": "w"}, "columns": ["nada"]}]}), {})
    result = transform_call(call, _config(tmp_path))
    assert result[FAILURE_KEY]["external_effect"] is True
    assert result[FAILURE_KEY]["evidence"]["committed_writes"] == [{"operation": "w", "rowcount": 1}]


def test_database_agent_tools_save_full_result(tmp_path, db):
    from toolset.database import DatabaseExecutor

    executor = DatabaseExecutor(settings={"base_dir": str(tmp_path)})
    tables = executor.invoke("db_list_tables", {"connection": f"sqlite:///{db}"})
    assert set(tables["data"]["tables"]) >= {"clientes", "pedidos"}
    described = executor.invoke("db_describe_table", {"connection": f"sqlite:///{db}", "table": "pedidos"})
    assert described["data"]["foreign_keys"] == [{"columns": ["cliente_id"], "references": "clientes(id)"}]
    result = executor.invoke("db_query", {"connection": f"sqlite:///{db}", "sql": "SELECT * FROM pedidos",
                                          "preview_rows": 2, "save_to": "salida/pedidos.csv"})["data"]
    assert result["count"] == 8 and len(result["records"]) == 2 and result["preview_complete"] is False
    assert (tmp_path / "salida" / "pedidos.csv").read_text().count("\n") == 9
    refused = executor.invoke("db_execute", {"connection": f"sqlite:///{db}", "sql": "DELETE FROM pedidos"})
    assert refused["error"]["code"] == "WriteNotAllowed" and executor.delivered_effects() == []


def test_documents_from_templates_and_blocks(tmp_path):
    from toolset.reports import read_document_text

    filas = [{"nombre": "Talleres Soto", "pedidos": 2, "total": 2189.9}]
    data = {"periodo": "nov 2026", "destinatario": "Dirección", "filas": filas, "total": 2189.9}
    spec = {"operations": [
        {"name": "w", "op": "render_document", "template": str(DATA / "plantilla_informe.docx"),
         "output": "doc/informe.docx", "data": data},
        {"name": "p", "op": "render_document", "template": str(DATA / "plantilla_informe.html"),
         "output": "doc/informe.pdf", "data": data},
        {"name": "b", "op": "render_document", "output": "doc/bloques.pdf", "title": "Resumen",
         "content": [{"type": "heading", "text": "Resumen"}, {"type": "table", "table": filas,
                     "headers": {"nombre": "Cliente"}, "number_format": {"total": 2}},
                     {"type": "list", "items": ["uno", "dos"]}]},
        {"name": "bw", "op": "render_document", "output": "doc/bloques.docx",
         "content": [{"type": "paragraph", "text": "Hola"}, {"type": "table", "table": filas}]},
    ]}
    validate_task(_task(spec))
    result = run_operations(spec, {}, _config(tmp_path))
    assert result["p"]["pages"] == 1 and result["w"]["format"] == "docx"
    word = read_document_text(Path(result["w"]["path"]))
    assert "Talleres Soto | 2 | 2.189,90" in word and "Total facturado: 2.189,90 €" in word
    assert "Talleres Soto 2 2.189,90" in read_document_text(Path(result["p"]["path"]))
    assert "Cliente" in read_document_text(Path(result["b"]["path"]))
    assert "Talleres Soto" in read_document_text(Path(result["bw"]["path"]))
    missing = {"operations": [{"name": "w", "op": "render_document", "template": str(DATA / "plantilla_informe.html"),
                               "output": "doc/otro.pdf", "data": {"periodo": "x"}}]}
    with pytest.raises(Exception, match="dato que no se ha pasado"):
        run_operations(missing, {}, _config(tmp_path))
    assert not (tmp_path / "doc" / "otro.pdf").exists()


def test_recon_inspection_tools_and_lenient_records():
    from toolset.data.inspect import describe_sqlite, inspect_template, preview_table

    template = inspect_template(str(DATA / "plantilla_informe.docx"))
    assert template["variables"] == ["destinatario", "filas", "periodo", "total"]
    assert template["lists"] == {"filas": {"item_fields": ["nombre", "pedidos", "total"]}}
    assert inspect_template(str(DATA / "plantilla_informe.html"))["variables"] == template["variables"]
    preview = preview_table(str(DATA / "pagos_banco.csv"), delimiter=";")
    assert preview["normalized_columns"]["Nº Pedido"] == "no_pedido" and preview["count"] == 6
    schema = describe_sqlite(str(DATA / "ventas.db"))
    assert schema["tables"]["pedidos"]["rows"] == 8
    # Un input ya atado con path "/records" admite repetir el path; sort acepta ascending.
    rows = [{"a": 2}, {"a": 1}]
    result = run_operations({"operations": [{"name": "s", "op": "sort", "from": {"$input": "t", "path": "/records"},
                                             "by": [{"column": "a", "ascending": True}]}]}, {"t": rows})
    assert result["s"]["records"] == [{"a": 1}, {"a": 2}]
    with pytest.raises(ValueError, match="sort.by"):
        validate_task(_task({"operations": [{"name": "s", "op": "sort", "from": [], "by": [{"column": "a",
                                                                                           "orden": "desc"}]}]}))


def test_retry_may_replace_its_own_outputs_only(tmp_path):
    spec = {"operations": [{"name": "w", "op": "write_table", "from": [{"a": 1}], "path": "o.csv"},
                           {"name": "s", "op": "summary", "from": [{"x": 1.5}, {"x": 2.0}]}]}
    first = run_operations(spec, {}, _config(tmp_path), owner="run:task")
    assert type(first["s"]["profile"]["x"]["max"]) is float  # nunca numpy.float64
    again = run_operations(spec, {}, _config(tmp_path), owner="run:task")  # reintento de la misma tarea
    assert again["w"]["sha256"] == first["w"]["sha256"]
    # Otra tarea (o un archivo cambiado por otro) no se reemplaza: se guarda en un nombre libre.
    other = run_operations(spec, {}, _config(tmp_path), owner="otra:tarea")
    assert other["w"]["path"].endswith("o_2.csv") and other["w"]["requested_path"].endswith("o.csv")
    (tmp_path / "o.csv").write_text("cambiado por otro\n")
    changed = run_operations(spec, {}, _config(tmp_path), owner="run:task")
    assert changed["w"]["path"].endswith("o_3.csv") and (tmp_path / "o.csv").read_text() == "cambiado por otro\n"


def test_table_schema_declarations_and_sqlite_absolute_path(tmp_path):
    from toolset.database import client
    from toolset.database.client import DatabaseSettings

    task = _task({"operations": [{"name": "g", "op": "dedupe", "from": []}]})
    task.output_schema.properties[:] = [N(name="g", value_schema=N(properties=[N(name="rows", value_schema=N(
        type="array", items=N(type="object")))]))]
    with pytest.raises(ValueError, match="no declares rows"):
        validate_task(task)
    raw = str(DATA / "ventas.db").lstrip("/")
    rows = client.query(f"sqlite:///{raw}", "SELECT count(*) AS n FROM clientes",
                        settings=DatabaseSettings(base_dir=str(tmp_path)))
    assert rows["records"] == [{"n": 4}]


def test_write_after_join_requires_explicit_columns(tmp_path):
    base = [{"name": "j", "op": "join", "left": [{"id": 1, "a": 2}], "right": [{"id": 1, "b": 3}], "on": "id"},
            {"name": "f", "op": "filter", "from": {"$op": "j"}, "where": [{"column": "a", "op": "gt", "value": 0}]}]
    with pytest.raises(ValueError, match="viene de un join"):
        validate_task(_task({"operations": [*base, {"name": "w", "op": "write_table", "from": {"$op": "f"},
                                                    "path": "x.csv"}]}))
    spec = {"operations": [*base, {"name": "w", "op": "write_table", "from": {"$op": "f"}, "path": "x.csv",
                                   "columns": {"ID": "id", "B": "b"}}]}
    validate_task(_task(spec))
    assert run_operations(spec, {}, _config(tmp_path))["w"]["columns"] == ["ID", "B"]


def test_normalized_names_are_identifiers_and_writer_extension_guard():
    from toolset.data import tables as T
    frame = T.to_frame([{"Nº Pedido": 1, "Fecha Valor": 2}])
    assert list(T.normalize_columns(frame, case="lower").columns) == ["no_pedido", "fecha_valor"]
    assert list(T.normalize_columns(frame, case="upper").columns) == ["NO_PEDIDO", "FECHA_VALOR"]
    with pytest.raises(ValueError, match="usa op write_table"):
        validate_task(_task({"operations": [{"name": "x", "tool": "system_write_csv", "arguments": {
            "path": "out/a.xlsx", "rows": [], "columns": ["a"]}}]}))


def test_compute_arguments_checked_at_planning():
    with pytest.raises(ValueError, match="necesita columns"):
        validate_task(_task({"operations": [{"name": "c", "op": "compute", "from": [], "column": "x",
                                             "op_type": "strip"}]}))
    with pytest.raises(ValueError, match="necesita template"):
        validate_task(_task({"operations": [{"name": "c", "op": "compute", "from": [], "column": "x",
                                             "op_type": "template"}]}))


def test_cast_date_formats_per_column():
    rows = [{"a": "2026-11-03", "b": "03/11/2026"}]
    spec = {"operations": [{"name": "c", "op": "cast", "from": {"$input": "t"}, "columns": {"a": "date", "b": "date"},
                            "date_formats": {"a": ["%Y-%m-%d"], "b": ["%d/%m/%Y"]}}]}
    validate_task(_task(spec, inputs=["t"]))
    assert run_operations(spec, {"t": rows})["c"]["records"] == [{"a": "2026-11-03", "b": "2026-11-03"}]
    with pytest.raises(ValueError, match="date_formats es una lista"):
        validate_task(_task({"operations": [{"name": "c", "op": "cast", "from": [], "columns": {"a": "date"},
                                             "date_formats": "dd/mm/yyyy"}]}))



# --------------------------------------------------------------------------- headers y reparación

_FILAS = [{"titulo": "A", "precio": 10.5}, {"titulo": "B", "precio": 3.0}]


@pytest.mark.parametrize("output", ["doc/t.docx", "doc/t.html"])
def test_render_table_headers_list_by_position(tmp_path, output):
    from toolset.reports import read_document_text

    spec = {"operations": [{"name": "d", "op": "render_document", "output": output, "content": [
        {"type": "table", "table": _FILAS, "columns": ["titulo", "precio"], "headers": ["Título", "Precio (£)"]}]}]}
    result = run_operations(spec, {}, _config(tmp_path))
    text = read_document_text(Path(result["d"]["path"]))
    assert "Título" in text and "Precio (£)" in text and "titulo" not in text


def test_render_table_headers_dict_still_works(tmp_path):
    from toolset.reports import read_document_text

    spec = {"operations": [{"name": "d", "op": "render_document", "output": "doc/t.docx", "content": [
        {"type": "table", "table": _FILAS, "headers": {"precio": "Precio"}}]}]}
    text = read_document_text(Path(run_operations(spec, {}, _config(tmp_path))["d"]["path"]))
    assert "Precio" in text and "Titulo" in text  # la columna sin título se humaniza


@pytest.mark.parametrize("headers, message", [
    (["solo uno"], "headers trae 1 títulos para 2 columnas"),
    ("Título", "headers debe ser un objeto"),
])
def test_render_table_headers_invalid_is_clear_error(tmp_path, headers, message):
    spec = {"operations": [{"name": "d", "op": "render_document", "output": "doc/t.docx", "content": [
        {"type": "heading", "text": "x"}, {"type": "table", "table": _FILAS, "headers": headers}]}]}
    with pytest.raises(Exception, match=r"bloque 1 \(table\).*" + message):
        run_operations(spec, {}, _config(tmp_path))
    assert not (tmp_path / "doc" / "t.docx").exists()


def test_render_malformed_block_is_report_error_not_crash(tmp_path):
    spec = {"operations": [{"name": "d", "op": "render_document", "output": "doc/t.docx", "content": [
        {"type": "heading", "text": "Título", "level": "grande"}]}]}
    with pytest.raises(Exception, match=r"bloque 0 \(heading\) mal formado: ValueError"):
        run_operations(spec, {}, _config(tmp_path))


class _FakeModel:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def invoke(self, messages, config=None):
        self.prompts.append(messages[0].content)
        return N(content=self.reply)


def _bad_program():
    return json.dumps({"operations": [{"name": "d", "op": "render_document", "output": "doc/r.docx", "content": [
        {"type": "table", "table": {"$input": "libros"}, "headers": "Título"}]}]})


def _retry_call(previous_error=None):
    call = _call(_bad_program(), {"libros": _FILAS})
    if previous_error:
        from dataclasses import replace
        call = replace(call, attempt=2, previous_error=previous_error)
    return call


def test_first_attempt_content_error_fails_without_model(tmp_path):
    model = _FakeModel("{}")
    result = transform_call(_retry_call(), _config(tmp_path, transform={"repair_model": model}))
    assert "headers debe ser un objeto" in result[FAILURE_KEY]["message"] and model.prompts == []


def test_retry_repairs_program_with_model_and_reruns(tmp_path):
    fixed = {"operations": [{"name": "d", "op": "render_document", "output": "doc/r.docx", "content": [
        {"type": "table", "table": {"$input": "libros"}, "headers": {"titulo": "Título"}}]}]}
    model = _FakeModel("```json\n" + json.dumps(fixed) + "\n```")
    call = _retry_call({"type": "TaskExecutionError", "message": "headers debe ser un objeto"})
    result = transform_call(call, _config(tmp_path, transform={"repair_model": model}))
    assert FAILURE_KEY not in result and Path(result["d"]["path"]).exists()
    prompt = model.prompts[0]
    assert "headers debe ser un objeto" in prompt and '"libros"' in prompt and "render_document" in prompt
    assert "10.5" not in prompt  # la forma de las entradas, no sus valores


def test_retry_repair_that_still_fails_reports_both_errors(tmp_path):
    model = _FakeModel(_bad_program())
    call = _retry_call({"type": "TaskExecutionError", "message": "x"})
    result = transform_call(call, _config(tmp_path, transform={"repair_model": model}))
    failure = result[FAILURE_KEY]
    assert "el programa corregido también falló" in failure["message"]
    assert "repaired_program" in failure["evidence"]


def test_retry_repair_can_be_disabled_and_bad_reply_keeps_original_error(tmp_path):
    call = _retry_call({"type": "TaskExecutionError", "message": "x"})
    off = _FakeModel("{}")
    result = transform_call(call, _config(tmp_path, transform={"repair_model": off, "model_repair": False}))
    assert FAILURE_KEY in result and off.prompts == []
    junk = _FakeModel("no sé")
    result = transform_call(call, _config(tmp_path, transform={"repair_model": junk}))
    assert "headers debe ser un objeto" in result[FAILURE_KEY]["message"]
    assert "no se pudo corregir" in result[FAILURE_KEY]["evidence"]["repair"]


class _SequenceModel(_FakeModel):
    def __init__(self, replies):
        super().__init__(None)
        self.replies = list(replies)

    def invoke(self, messages, config=None):
        self.prompts.append(messages[0].content)
        return N(content=self.replies.pop(0))


def test_retry_repair_validates_contract_and_gets_a_second_round(tmp_path):
    from dataclasses import replace

    schema = {"type": "object", "properties": [{"name": "libros", "schema": {"type": "object", "properties": [
        {"name": "records", "schema": {"type": "array", "items": {"type": "object", "properties": [
            {"name": "price", "schema": {"type": "number"}}]}}}]}}]}
    bad = {"operations": [{"name": "libros", "op": "cast", "from": {"$input": "filas"},
                           "columns": {"price": "float"}}]}
    no_contract = {"operations": [{"name": "libros", "op": "cast", "from": {"$input": "filas"},
                                   "columns": {"precio": "float"}}]}
    fixed = {"operations": [{"name": "r", "op": "select", "from": {"$input": "filas"},
                             "columns": {"price": "precio"}},
                            {"name": "libros", "op": "cast", "from": {"$op": "r"}, "columns": {"price": "float"}}],
             "output": ["libros"]}
    call = replace(_call(json.dumps(bad), {"filas": [{"precio": "10.5"}, {"precio": "3"}]}),
                   attempt=2, previous_error={"message": "no existen las columnas ['price']"},
                   output_schema=schema)
    model = _SequenceModel([json.dumps(no_contract), json.dumps(fixed)])
    result = transform_call(call, _config(tmp_path, transform={"repair_model": model}))
    assert FAILURE_KEY not in result, result
    assert [r["price"] for r in result["libros"]["records"]] == [10.5, 3.0]
    assert len(model.prompts) == 2
    assert "CONTRATO DE SALIDA DEL PASO" in model.prompts[0] and '"price"' in model.prompts[0]
    assert "no cumple el contrato de salida" in model.prompts[1]


# --------------------------------------------------------------------------- claves de los bloques

@pytest.mark.parametrize("block, message", [
    ({"type": "key_values", "values": {"Total": 32}}, r"desconocidas \['values'\], faltan \['items'\].*usa items, no values"),
    ({"type": "key_values", "items": {}}, r"key_values\): items es un objeto no vacío"),
    ({"type": "list", "items": []}, r"list\): items es una lista no vacía"),
    ({"type": "paragraph", "text": "  "}, r"paragraph\): text está vacío"),
    ({"type": "table", "rows": []}, r"usa table, no rows"),
])
def test_render_rejects_unknown_keys_and_empty_blocks(tmp_path, block, message):
    spec = {"operations": [{"name": "d", "op": "render_document", "output": "doc/k.docx",
                            "content": [{"type": "heading", "text": "x"}, block]}]}
    with pytest.raises(Exception, match=r"bloque 1 .*" + message):
        run_operations(spec, {}, _config(tmp_path))
    with pytest.raises(ValueError, match=message):
        validate_task(_task(spec))
    assert not (tmp_path / "doc" / "k.docx").exists()


def test_plan_check_accepts_references_and_render_checks_them_resolved(tmp_path):
    spec = {"operations": [{"name": "d", "op": "render_document", "output": "doc/r.docx", "content": [
        {"type": "key_values", "items": {"Total": {"$input": "total"}}},
        {"type": "key_values", "items": {"$input": "resumen"}}]}]}
    validate_task(_task(spec, inputs=["total", "resumen"]))
    with pytest.raises(Exception, match=r"bloque 1 \(key_values\): items es un objeto no vacío"):
        run_operations(spec, {"total": 32, "resumen": {}}, _config(tmp_path))
    from toolset.reports import read_document_text
    result = run_operations(spec, {"total": 32, "resumen": {"Media": 31.72}}, _config(tmp_path))
    text = read_document_text(Path(result["d"]["path"]))
    assert "Total" in text and "32" in text and "31,72" in text


def test_console_warns_when_output_saved_under_another_name():
    from toolset.console.live_log import ConsoleEventHandler, renamed_outputs

    result = {"doc": {"path": "C:/r/informe_mystery_2.docx", "requested_path": "C:/r/informe_mystery.docx",
                      "saved_to_free_name": True}, "otro": {"path": "a.xlsx"}}
    assert renamed_outputs(result) == ["⚠ C:/r/informe_mystery.docx ya existía y no se sobrescribió: "
                                       "guardado como C:/r/informe_mystery_2.docx"]
    sent = []
    handler = ConsoleEventHandler(N(send=lambda text, level="log": sent.append((text, level))))
    import logging
    record = logging.LogRecord("x", logging.INFO, "", 0, "fin", None, None)
    record.event_code, record.event_data = "TASK_END", {"task_path": "root/informe", "result": result}
    handler.emit(record)
    assert sent[0][0].startswith("✔ Paso root/informe") and sent[1] == (renamed_outputs(result)[0], "warning")


# --------------------------------------------------------------------------- contrato del resultado

_TEXT_PRICE = {"type": "object", "properties": [{"name": "libros", "schema": {"type": "object", "properties": [
    {"name": "records", "schema": {"type": "array", "items": {"type": "object", "properties": [
        {"name": "price_text", "schema": {"type": "string"}}]}}}]}}]}


def test_coerce_numbers_to_text_when_contract_asks_string():
    from agents.TransformAgent import coerce_to_schema

    schema = {"type": "string"}
    assert [coerce_to_schema(v, schema) for v in (51.33, 3.0, 7, True, "x")] == ["51.33", "3", "7", "true", "x"]
    assert coerce_to_schema(float("nan"), schema) != coerce_to_schema(float("nan"), schema)  # NaN se queda


def test_csv_number_read_by_pandas_satisfies_string_contract(tmp_path):
    from dataclasses import replace

    csv = tmp_path / "libros.csv"
    csv.write_text("title,price_text\nA,51.33\nB,10.69\n", encoding="utf-8")
    spec = {"operations": [{"name": "libros", "op": "read_table", "path": str(csv)}]}
    call = replace(_call(json.dumps(spec), {}), output_schema=_TEXT_PRICE)
    result = transform_call(call, _config(tmp_path))
    assert FAILURE_KEY not in result, result
    assert [r["price_text"] for r in result["libros"]["records"]] == ["51.33", "10.69"]


def test_contract_violation_is_content_error_repaired_on_retry(tmp_path):
    from dataclasses import replace

    schema = {"type": "object", "properties": [{"name": "total", "schema": {"type": "integer"}}]}
    wrong = {"operations": [{"name": "suma", "op": "summary", "from": {"$input": "filas"}}]}
    fixed = {"operations": [{"name": "s", "op": "summary", "from": {"$input": "filas"}}],
             "output": {"total": {"$op": "s", "path": "/count"}}}
    first = replace(_call(json.dumps(wrong), {"filas": [{"a": 1}, {"a": 2}]}), output_schema=schema)
    model = _FakeModel(json.dumps(fixed))
    failed = transform_call(first, _config(tmp_path, transform={"repair_model": model}))
    assert "no cumple el contrato de salida" in failed[FAILURE_KEY]["message"] and model.prompts == []
    retry = replace(first, attempt=2, previous_error={"message": failed[FAILURE_KEY]["message"]})
    repaired = transform_call(retry, _config(tmp_path, transform={"repair_model": model}))
    assert model.prompts and "no cumple el contrato de salida" in model.prompts[0]
    assert repaired == {"total": 2}, repaired


def test_report_defaults_are_readable_headers_and_two_decimals(tmp_path):
    from toolset.reports import read_document_text

    filas = [{"precio_medio": 31.7190625, "total_libros": 32, "titulo_mas_caro": "Boar Island"}]
    spec = {"operations": [{"name": "d", "op": "render_document", "output": "doc/r.docx", "content": [
        {"type": "table", "table": filas},
        {"type": "key_values", "items": {"Precio medio (£)": 31.7190625, "Total": 32}},
        {"type": "table", "table": filas, "columns": ["precio_medio"], "number_format": {"precio_medio": 3}}]}]}
    text = read_document_text(Path(run_operations(spec, {}, _config(tmp_path))["d"]["path"]))
    assert "Precio medio" in text and "Total libros" in text and "Titulo mas caro" in text
    assert "precio_medio" not in text and "31.7190625" not in text
    assert "31,72" in text and "32" in text and "31,719" in text  # number_format explícito manda
