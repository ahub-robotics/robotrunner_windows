"""The transform agent runs mechanical steps without a model, always the same way."""
import json

from agents.TransformAgent import collect, run_operations, transform_call
from orchestration.executor.agents import AgentCall

LOOP = {"processed_count": 3, "failed_count": 1, "items": [
    {"index": 0, "status": "completed", "item": {"id": "a", "due": "10-12-2026"},
     "outputs": {"norm": {"total": {"value": "6300.00"}}}},
    {"index": 1, "status": "failed", "item": {"id": "b"}, "outputs": {}},
    {"index": 2, "status": "completed", "item": {"id": "c", "due": "01-11-2026"},
     "outputs": {"norm": {"total": {"value": "10.50"}}}},
]}


def call(instructions, inputs):
    return AgentCall(run_id="r", task_id="t", task_path="root/t", agent_id="transform",
                     instructions=instructions, expected_results="x", inputs=inputs,
                     output_type="object", attempt=1)


NO_FALLBACK = {"configurable": {"transform": {"model_fallback": False}}}


def transform_call_nf(call_, _config):
    return transform_call(call_, NO_FALLBACK)


def test_collect_filters_and_orders_fields():
    result = collect(LOOP["items"], [{"path": "/status", "equals": "completed"}],
                     {"ID": "/item/id", "TotalDue": "/outputs/norm/total/value"})
    assert result["columns"] == ["ID", "TotalDue"]
    assert result["rows"] == [["a", "6300.00"], ["c", "10.50"]] and result["excluded"] == 1


def test_real_system_tools_and_references(tmp_path):
    spec = {"operations": [
        {"name": "due", "tool": "system_normalize_date",
         "arguments": {"value": {"$input": "row", "path": "/due"}, "input_formats": ["%d-%m-%Y"],
                       "output_format": "%Y-%m-%d"}},
        {"name": "cmp", "tool": "system_compare_dates",
         "arguments": {"value": {"$op": "due", "path": "/value"}, "input_formats": ["%Y-%m-%d"],
                       "reference": "2026-12-09"}},
        {"name": "rows", "op": "collect", "from": {"$input": "loop", "path": "/items"},
         "where": [{"path": "/status", "equals": "completed"}],
         "fields": {"ID": "/item/id", "TotalDue": "/outputs/norm/total/value"}},
        {"name": "csv", "tool": "system_write_csv",
         "arguments": {"path": str(tmp_path / "out.csv"), "rows": {"$op": "rows", "path": "/rows"},
                       "columns": {"$op": "rows", "path": "/columns"}}},
    ]}
    result = transform_call_nf(call(json.dumps(spec), {"row": {"due": "10-12-2026"}, "loop": LOOP}), {})
    assert result["due"]["value"] == "2026-12-10" and result["cmp"]["is_due"] is False
    assert (tmp_path / "out.csv").read_text().splitlines() == ["ID,TotalDue", "a,6300.00", "c,10.50"]


def test_errors_are_failure_signals_not_guesses():
    bad = transform_call_nf(call("normaliza la fecha", {}), {})
    assert "__rpa_failure__" in bad and "JSON" in bad["__rpa_failure__"]["message"]
    missing = transform_call_nf(call(json.dumps({"operations": [
        {"name": "x", "op": "collect", "from": {"$input": "nope"}}]}), {}), {})
    assert "unknown input" in missing["__rpa_failure__"]["message"]
    forbidden = transform_call_nf(call(json.dumps({"operations": [
        {"name": "x", "tool": "system_run_command", "arguments": {}}]}), {}), {})
    assert "not available to transform" in forbidden["__rpa_failure__"]["message"]
    ambiguous = transform_call_nf(call(json.dumps({"operations": [
        {"name": "d", "tool": "system_normalize_date",
         "arguments": {"value": "10-12-2026", "input_formats": ["%d-%m-%Y", "%m-%d-%Y"]}}]}), {}), {})
    assert "AmbiguousDate" in ambiguous["__rpa_failure__"]["message"]


def _task(instructions, inputs=(), props=()):
    from types import SimpleNamespace as N
    return N(instructions=instructions, inputs=[N(name=n) for n in inputs],
             output_schema=N(properties=[N(name=p) for p in props]))


def test_plan_time_validation_rejects_unrunnable_programs():
    import pytest
    from agents.TransformAgent import validate_task
    with pytest.raises(ValueError, match="SOLO un objeto JSON"):
        validate_task(_task("Normaliza la fecha"))
    with pytest.raises(ValueError, match="desconocidos"):
        validate_task(_task(json.dumps({"operations": [{"name": "c", "tool": "system_write_csv",
                      "arguments": {"path": "x", "rows": [], "bom": False}}]})))
    with pytest.raises(ValueError, match="no está en inputs"):
        validate_task(_task(json.dumps({"operations": [{"name": "c", "op": "collect", "from": {"$input": "z"}}]})))
    with pytest.raises(ValueError, match="output_schema"):
        validate_task(_task(json.dumps({"operations": [{"name": "c", "op": "collect", "from": {"$input": "z"}}]}),
                            inputs=["z"], props=["otra"]))
    validate_task(_task(json.dumps({"operations": [{"name": "c", "op": "collect", "from": {"$input": "z"}}]}),
                        inputs=["z"], props=["c"]))


def test_plan_model_refuses_prose_for_transform():
    import pytest
    from pydantic import ValidationError
    from models.Plan import build_plan_model
    from orchestration.executor import AgentRegistry, FunctionAgent
    import agents.TransformAgent  # registra el validador
    registry = AgentRegistry()
    registry.register("transform", FunctionAgent(lambda c, k: {}), "t")
    Plan = build_plan_model(registry)
    task = {"id": "t", "kind": "simple", "title": "t", "instructions": "normaliza", "expected_results": "r",
            "agent": "transform", "output_type": "object", "inputs": []}
    with pytest.raises(ValidationError, match="Instructions no ejecutables"):
        Plan.model_validate({"objective": "x", "responsibilities": [], "blockers": [], "tasks": [task]})


def test_compare_dates_reference_in_value_format():
    from toolset.system.tools.tabular import compare_dates
    assert compare_dates(None, "08-12-2026", "09-12-2026", ["%d-%m-%Y"])["is_due"] is True
    assert compare_dates(None, "08-12-2026", "2026-12-09", ["%d-%m-%Y"])["is_due"] is True


def test_result_keys_match_real_tools(tmp_path):
    from agents.TransformAgent import RESULT_KEYS
    from toolset.system import SystemExecutor
    tools = {t.name: t for t in SystemExecutor(base_dir=tmp_path).tools}
    csv, js = str(tmp_path / "a.csv"), str(tmp_path / "a.json")
    calls = [("system_normalize_date", {"value": "2026-12-01", "input_formats": ["%Y-%m-%d"]}),
             ("system_compare_dates", {"value": "2026-12-01", "reference": "2026-12-09", "input_formats": ["%Y-%m-%d"]}),
             ("system_normalize_decimal", {"value": "1.00"}), ("system_get_clock", {}),
             ("system_write_csv", {"path": csv, "rows": [["1"]], "columns": ["A"]}),
             ("system_validate_csv", {"path": csv, "columns": ["A"]}), ("system_read_csv", {"path": csv}),
             ("system_write_json", {"path": js, "data": {}}), ("system_read_json", {"path": js}),
             ("system_hash_file", {"path": csv}), ("system_path_exists", {"path": csv})]
    for name, arguments in calls:
        data = json.loads(tools[name].invoke(arguments))["data"]
        assert set(data) == set(RESULT_KEYS[name]), name
        from agents.TransformAgent import RESULT_TYPES
        from models.output_schema import _TYPES
        for key, kind in RESULT_TYPES[name].items():
            if kind != "any":
                assert type(data[key]) in _TYPES[kind] and not (kind != "boolean" and type(data[key]) is bool), (name, key)


def test_output_schema_nested_keys_must_exist():
    import pytest
    from types import SimpleNamespace as N
    from agents.TransformAgent import validate_task
    program = json.dumps({"operations": [{"name": "csv", "tool": "system_write_csv",
                                          "arguments": {"path": "x", "rows": []}}]})
    def task(keys):
        return N(instructions=program, inputs=[], output_schema=N(properties=[
            N(name="csv", value_schema=N(properties=[N(name=k) for k in keys]))]))
    with pytest.raises(ValueError, match="no devuelve"):
        validate_task(task(["rows_written"]))
    validate_task(task(["path", "sha256"]))


def test_time_formats_rejected_at_planning_and_clock_has_date():
    import pytest
    from types import SimpleNamespace as N
    from agents.TransformAgent import validate_task
    from toolset.system.tools.context import get_clock
    program = json.dumps({"operations": [{"name": "d", "tool": "system_normalize_date", "arguments": {
        "value": "x", "input_formats": ["%Y-%m-%dT%H:%M:%S%z"]}}]})
    with pytest.raises(ValueError, match="system_get_clock -> /date"):
        validate_task(N(instructions=program, inputs=[], output_schema=None))
    clock = get_clock(None, "UTC")
    assert clock["date"] == clock["iso"][:10]


def test_literal_argument_types_checked():
    import pytest
    from types import SimpleNamespace as N
    from agents.TransformAgent import validate_task
    program = json.dumps({"operations": [{"name": "d", "tool": "system_normalize_decimal",
                                          "arguments": {"value": "1", "scale": "dos"}}]})
    with pytest.raises(ValueError, match="scale"):
        validate_task(N(instructions=program, inputs=[], output_schema=None))


def test_output_schema_nested_types_must_match():
    import pytest
    from types import SimpleNamespace as N
    from agents.TransformAgent import validate_task
    program = json.dumps({"operations": [{"name": "clock", "tool": "system_get_clock", "arguments": {}}]})
    def task(kind):
        return N(instructions=program, inputs=[], output_schema=N(properties=[N(name="clock", value_schema=N(
            properties=[N(name="timestamp", value_schema=N(type=kind))]))]))
    with pytest.raises(ValueError, match="timestamp es number"):
        validate_task(task("string"))
    validate_task(task("number"))


def test_validator_never_crashes_on_odd_shapes():
    import pytest
    from types import SimpleNamespace as N
    from agents.TransformAgent import validate_task
    nested = json.dumps({"operations": [{"name": "c", "tool": {"name": "system_get_clock", "arguments": {}}}]})
    with pytest.raises(ValueError, match="mismo nivel"):
        validate_task(N(instructions=nested, inputs=[], output_schema=None))
    weird = json.dumps({"operations": [{"name": "c", "op": "collect", "from": {"$input": ["x"]}}]})
    with pytest.raises(ValueError):
        validate_task(N(instructions=weird, inputs=[], output_schema=None))


def test_failed_program_falls_back_to_system_agent_with_diagnosis(monkeypatch):
    import agents.TransformAgent as module
    seen = {}

    def fake_fallback(call_, config, error):
        seen["error"] = error
        return {"x": {"ok": True}}

    monkeypatch.setattr(module, "_fallback", fake_fallback)
    program = json.dumps({"operations": [{"name": "x", "op": "collect", "from": {"$input": "nope"}}]})
    assert transform_call(call(program, {}), {}) == {"x": {"ok": True}}
    assert "unknown input" in seen["error"]
    assert "__rpa_failure__" in transform_call(call(program, {}), NO_FALLBACK)


def test_collect_explode_flattens_records_of_each_iteration_then_dedupe():
    from agents.TransformAgent import run_operations
    loop = {"items": [
        {"status": "completed", "outputs": {"leer": {"records": [{"url": "a", "p": 1}, {"url": "b", "p": 2}]}}},
        {"status": "failed", "outputs": {}},
        {"status": "completed", "outputs": {"leer": {"records": [{"url": "a", "p": 1}, {"url": "c", "p": 3}]}}},
    ]}
    out = run_operations({"operations": [
        {"name": "todos", "op": "collect", "from": {"$input": "loop", "path": "/items"},
         "where": [{"path": "/status", "equals": "completed"}], "explode": "/outputs/leer/records",
         "fields": {"url": "/url", "precio": "/p"}},
        {"name": "unicos", "op": "dedupe", "from": {"$op": "todos"}, "subset": ["url"]},
    ]}, {"loop": loop})
    assert out["todos"]["count"] == 4 and out["todos"]["excluded"] == 1
    assert [r["url"] for r in out["unicos"]["records"]] == ["a", "b", "c"]


def test_cast_ignores_units_around_a_single_number():
    from toolset.data.tables import _parse_decimal
    assert _parse_decimal("98.000 km", ".", ".", []) == 98000
    assert _parse_decimal("Precio: 1.200,50 €", ",", ".", ["€"]) == 1200.5
    assert _parse_decimal("12 uds", ".", None, []) == 12
    import pytest
    with pytest.raises(Exception):
        _parse_decimal("2 x 3", ".", None, [])


def test_repeated_write_goes_to_a_free_name_without_model(tmp_path):
    """Repetir un robot: el CSV de la vez anterior sigue ahí y no se pidió sobrescribir.
    El paso determinista lo guarda como nombre_2.csv (sin tocar el anterior) en vez de fallar."""
    from agents.TransformAgent import run_operations
    target = tmp_path / "resumen.csv"
    target.write_text("anterior\n", encoding="utf-8")
    spec = {"operations": [
        {"name": "filas", "op": "collect", "from": {"$input": "registros"}, "fields": {"pagos": "/pagos"}},
        {"name": "archivo", "tool": "system_write_csv", "arguments": {
            "path": str(target), "rows": {"$op": "filas", "path": "/rows"}, "columns": ["pagos"], "overwrite": False}},
        {"name": "tabla", "op": "write_table", "from": {"$op": "filas", "path": "/records"}, "path": str(target)},
    ]}
    out = run_operations(spec, {"registros": [{"pagos": 6}]}, {"configurable": {"system": {"base_dir": str(tmp_path)}}})
    assert target.read_text(encoding="utf-8") == "anterior\n"
    assert out["archivo"]["path"].endswith("resumen_2.csv") and out["archivo"]["saved_to_free_name"] is True
    assert out["archivo"]["requested_path"] == str(target)
    assert out["tabla"]["path"].endswith("resumen_3.csv")
