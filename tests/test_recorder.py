"""Grabar pasos con IA de una ejecución buena y repetirlos sin modelo."""
import json

import pytest

from webapp import recorder

TASK = {"id": "leer_pagina", "kind": "simple", "agent": "browser", "title": "Leer una página",
        "instructions": "Ir a la página pagina y leer las tarjetas", "expected_results": "records",
        "output_schema": {"type": "object", "properties": [{"name": "records", "schema": {"type": "array"}}]}}


def _sample(page, rows, url):
    records = [{"title": r["title"], "price": int(r["price_text"].replace(".", "").replace(" €", "")), "page": url}
               for r in rows]
    return {"task_path": f"root/bucle[{page - 1}]/leer_pagina", "inputs": {"pagina": page, "tab_id": "t9"},
            "output": {"records": records, "nota": "leído"},
            "calls": [
                {"tool": "browser_tab_switch", "inputs": {"tab": "t9"}, "output": {"success": True, "data": {}}, "failed": False},
                {"tool": "browser_snapshot", "inputs": {}, "output": {"success": True, "data": {"tree": "..."}}, "failed": False},
                {"tool": "browser_find_role", "inputs": {"locator": "link", "name": f"Página {page}", "action": "click"},
                 "output": {"success": True, "data": {"clicked": "@e5"}}, "failed": False},
                {"tool": "browser_get_url", "inputs": {}, "output": {"success": True, "data": {"url": url}}, "failed": False},
                {"tool": "browser_read_items", "inputs": {"item_selector": ".card", "fields": [{"name": "title", "selector": "h2"}]},
                 "output": {"ok": True, "data": {"rows": rows}}, "failed": False},
            ]}


SAMPLES = [
    _sample(1, [{"title": "A", "price_text": "24.500 €"}, {"title": "B", "price_text": "9.990 €"}], "https://x/?pg=1"),
    _sample(2, [{"title": "C", "price_text": "31.000 €"}], "https://x/?pg=2"),
]

GOOD = {"operations": [
    {"name": "tab", "tool": "browser_tab_switch", "arguments": {"tab": {"$input": "tab_id"}}},
    {"name": "ir", "tool": "browser_find_role", "arguments": {"locator": "link", "name": {"$template": "Página {pagina}"},
                                                             "action": "click"}},
    {"name": "url", "tool": "browser_get_url", "arguments": {}},
    {"name": "leer", "tool": "browser_read_items", "arguments": {"item_selector": ".card",
                                                                "fields": [{"name": "title", "selector": "h2"}]}},
    {"name": "tabla", "op": "cast", "from": {"$op": "leer", "path": "/rows"}, "columns": {"price_text": "int"},
     "group_separator": ".", "currency_symbols": ["€"]},
    {"name": "pag", "op": "compute", "from": {"$op": "tabla"}, "column": "page", "op_type": "constant",
     "value": {"$op": "url", "path": "/url"}},
    {"name": "final", "op": "rename", "from": {"$op": "pag"}, "columns": {"price_text": "price"}},
], "output": {"records": {"$op": "final", "path": "/records"}}}


def test_verify_accepts_a_program_that_reproduces_every_recorded_iteration():
    check = recorder.verify(GOOD, TASK, SAMPLES)
    assert check["ok"], check
    assert check["passed"] == 2


def test_verify_rejects_constants_that_should_be_read():
    bad = json.loads(json.dumps(GOOD))
    bad["operations"][1]["arguments"]["name"] = "Página 1"  # constante en vez de la entrada
    check = recorder.verify(bad, TASK, SAMPLES)
    assert not check["ok"] and ("mismos argumentos" in check["reason"] or "no usa el dato" in check["reason"])
    wrong = json.loads(json.dumps(GOOD))
    wrong["output"] = {"records": {"$op": "leer", "path": "/rows"}}  # sin convertir el precio
    check = recorder.verify(wrong, TASK, SAMPLES)
    assert not check["ok"] and "price" in check["reason"] or "falta" in check["reason"]


def test_compile_retries_with_the_difference_and_stops_on_not_recordable():
    asked = []

    def ask(prompt, attempt):
        asked.append(prompt)
        return {"operations": [{"name": "x", "tool": "browser_get_url", "arguments": {}}],
                "output": {"records": []}} if attempt == 0 else GOOD
    result = recorder.compile_task(TASK, SAMPLES, ask=ask)
    assert result["status"] == "recorded" and result["verified"]["passed"] == 2
    assert "NO REPRODUCE LO GRABADO" in asked[1]
    judged = recorder.compile_task(TASK, SAMPLES, ask=lambda p, a: {"not_recordable": "elige el mejor anuncio"})
    assert judged["status"] == "needs_ai" and "elige el mejor anuncio" in judged["reason"]
    assert recorder.compile_task(TASK, [], ask=lambda p, a: GOOD)["status"] == "not_run"


class FakeTool:
    def __init__(self, name, reply):
        self.name, self.reply, self.calls = name, reply, []

    def invoke(self, arguments, config=None):
        self.calls.append(arguments)
        return self.reply(arguments) if callable(self.reply) else self.reply


def test_with_recordings_replays_falls_back_to_ai_and_refuses_in_no_ai_mode(tmp_path, monkeypatch):
    from orchestration.executor.agents import AgentCall, FunctionAgent
    from orchestration.executor.outcome import FAILURE_KEY
    from webapp.worker import with_recordings

    page = {"n": 3}
    tools = {
        "browser_tab_switch": FakeTool("browser_tab_switch", {"success": True, "data": {}}),
        "browser_find_role": FakeTool("browser_find_role", lambda a: {"success": a["name"] == f"Página {page['n']}",
                                                                      "data": {}, "error": None if a["name"] == f"Página {page['n']}" else "no existe"}),
        "browser_get_url": FakeTool("browser_get_url", {"success": True, "data": {"url": "https://x/?pg=3"}}),
        "browser_read_items": FakeTool("browser_read_items", {"ok": True, "data": {"rows": [{"title": "D", "price_text": "1.000 €"}]}}),
    }
    monkeypatch.setattr(recorder, "agent_tools", lambda agent_id, config: tools)
    used_ai = []
    ai = FunctionAgent(lambda call, config: used_ai.append(call.previous_error) or {"records": []})
    programs = {"leer_pagina": {"program": GOOD}}
    call = AgentCall(run_id="r", task_id="leer_pagina", task_path="root/leer_pagina", agent_id="browser",
                     instructions="", expected_results="", inputs={"pagina": 3, "tab_id": "t9"}, output_type="object",
                     attempt=1)
    agents = with_recordings({"browser": ai, "transform": object()}, programs, tmp_path, {}, log=lambda t: None)
    out = agents["browser"].invoke(call, {})
    assert out == {"records": [{"title": "D", "price": 1000, "page": "https://x/?pg=3"}]} and not used_ai
    trace = [json.loads(l) for l in (tmp_path / recorder.TASK_TRACE).read_text().splitlines()]
    assert trace[-1]["replayed"] is True
    # La web cambió: lo grabado no encaja y la IA retoma el paso sabiendo dónde falló.
    page["n"] = 99
    assert agents["browser"].invoke(call, {}) == {"records": []}
    assert used_ai and used_ai[0]["type"] == "RecordedStepFailed" and "browser_find_role" in used_ai[0]["message"]
    # «Sin IA»: falla diciendo por qué, sin llamar a la IA; y los pasos sin grabar tampoco la usan.
    strict = with_recordings({"browser": ai, "excel": ai, "transform": FunctionAgent(lambda c, k: {})}, programs,
                             tmp_path, {}, no_ai=True, log=lambda t: None)
    failure = strict["browser"].invoke(call, {})[FAILURE_KEY]
    assert "no ha encajado" in failure["message"] and len(used_ai) == 1
    from dataclasses import replace
    assert FAILURE_KEY in strict["excel"].invoke(replace(call, task_id="otro", agent_id="excel"), {})
    assert len(used_ai) == 1


def test_status_and_active_programs_follow_plan_changes(tmp_path, monkeypatch):
    from webapp import common
    monkeypatch.setattr(common, "JOBS_DIR", tmp_path / "jobs")
    env = {"jobs": tmp_path / "jobs"}
    plan = {"tasks": [TASK, {"id": "t", "kind": "simple", "agent": "transform", "instructions": "{}"}]}
    common.write_json(env["jobs"] / "a1b2c3d4e5f6" / recorder.RECORDING, {"run_id": "r", "steps": {
        "leer_pagina": {"status": "recorded", "program": GOOD, "task_hash": recorder.task_hash(TASK)}}})
    assert recorder.status("a1b2c3d4e5f6", plan)["complete"] is True
    assert set(recorder.active_programs("a1b2c3d4e5f6", plan)) == {"leer_pagina"}
    changed = {"tasks": [{**TASK, "instructions": "otra cosa"}]}
    assert recorder.active_programs("a1b2c3d4e5f6", changed) == {}
    assert recorder.status("a1b2c3d4e5f6", changed)["steps"][0]["status"] == "changed"


def test_value_ops_cover_extraction_ranges_checks_and_buckets():
    from agents.TransformAgent import TransformError, run_operations
    spec = {"operations": [
        {"name": "total", "op": "extract", "from": "heading: 828 resultados", "pattern": r"([\d.]+) resultados",
         "group": 1, "number": True, "group_separator": "."},
        {"name": "paginas", "op": "calc", "operation": "ceil_div", "values": [{"$op": "total"}, 30]},
        {"name": "lista", "op": "range", "start": 1, "end": {"$op": "paginas"}},
        {"name": "coches", "op": "map", "from": [{"a": ["Diesel", "2019", "111.000 km"], "p": "32.900 €"},
                                                 {"a": ["2023", "Híbrido", "8.000 km"], "p": "64.900 €"}],
         "fields": {"year": {"path": "/a", "pattern": r"^(19|20)\d{2}$", "number": True},
                    "km": {"path": "/a", "pattern": r"([\d.]+) km", "group": 1, "number": True, "group_separator": "."},
                    "price": {"path": "/p", "number": True, "group_separator": "."}}},
        {"name": "ok", "op": "check", "value": {"$op": "coches", "path": "/count"}, "min": 1, "message": "sin coches"},
        {"name": "tramos", "op": "bucket", "from": {"$op": "coches"}, "column": "km", "label_column": "rango",
         "bins": [{"label": "0-10k", "min": 0, "max": 10000}, {"label": "10k-25k", "min": 10000, "max": 25000},
                  {"label": ">25k", "min": 25000}],
         "aggregations": {"n": {"func": "count"}, "media": {"column": "price", "func": "mean"}}},
        {"name": "nota", "op": "if", "value": {"$op": "coches", "path": "/count"}, "equals": 2, "then": "completo",
         "else": "parcial"},
    ], "output": {"paginas": {"$op": "lista"}, "tramos": {"$op": "tramos", "path": "/records"}, "nota": {"$op": "nota"}}}
    out = run_operations(spec, {})
    assert out["paginas"] == list(range(1, 29))
    assert out["tramos"] == [{"rango": "0-10k", "n": 1, "media": 64900}, {"rango": "10k-25k", "n": 0, "media": None},
                             {"rango": ">25k", "n": 1, "media": 32900}]
    assert out["nota"] == "completo"
    spec["operations"][4]["min"] = 5
    with pytest.raises(TransformError, match="sin coches"):
        run_operations(spec, {})


def test_verify_catches_a_broken_input_reference_in_an_action():
    bad = json.loads(json.dumps(GOOD))
    bad["operations"][0]["arguments"]["tab"] = "{$input:tab_id}"  # texto, no referencia
    check = recorder.verify(bad, TASK, SAMPLES[:1])
    assert not check["ok"] and "no usa el dato de las entradas" in check["reason"]


def test_repeated_reads_answer_in_recorded_order():
    sample = {"task_path": "root/x", "inputs": {}, "output": {"antes": "https://a", "despues": "https://b"},
              "calls": [{"tool": "browser_get_url", "inputs": {}, "output": {"ok": True, "data": {"url": "https://a"}}, "failed": False},
                        {"tool": "browser_click", "inputs": {"selector": "#go"}, "output": {"ok": True, "data": {}}, "failed": False},
                        {"tool": "browser_get_url", "inputs": {}, "output": {"ok": True, "data": {"url": "https://b"}}, "failed": False}]}
    program = {"operations": [{"name": "a", "tool": "browser_get_url", "arguments": {}},
                              {"name": "c", "tool": "browser_click", "arguments": {"selector": "#go"}},
                              {"name": "b", "tool": "browser_get_url", "arguments": {}}],
               "output": {"antes": {"$op": "a", "path": "/url"}, "despues": {"$op": "b", "path": "/url"}}}
    assert recorder.verify(program, {"output_schema": None}, [sample])["ok"]


def test_replay_waits_for_elements_that_are_still_loading():
    calls = []

    class Slow:
        name = "browser_find_role"

        def invoke(self, arguments, config=None):
            calls.append(1)
            if len(calls) < 3:
                return {"ok": True, "stdout": json.dumps({"success": False, "error": "No element found: getByRole"})}
            return {"ok": True, "stdout": json.dumps({"success": True, "data": {"clicked": "@e1"}})}
    patient = recorder._Patient(Slow(), sleep=lambda s: None)
    from agents.TransformAgent import _tool_reply
    assert _tool_reply(patient.invoke({"name": "x"}))["ok"] is True and len(calls) == 3

    class Broken(Slow):
        def invoke(self, arguments, config=None):
            calls.append(1)
            return {"ok": True, "stdout": json.dumps({"success": False, "error": "Label x is already used"})}
    calls.clear()
    assert _tool_reply(recorder._Patient(Broken(), sleep=lambda s: None).invoke({}))["ok"] is False and len(calls) == 1


def test_a_covered_click_is_done_with_the_keyboard():
    done = []

    def tool(name, reply):
        class T:
            pass
        t = T()
        t.name = name
        t.invoke = lambda arguments, config=None: done.append((name, arguments)) or reply
        return t
    covered = {"ok": True, "stdout": json.dumps({"success": False, "error": "Element '@e5' is covered by <div.ad>"})}
    ok = {"ok": True, "data": {}}
    siblings = {"browser_scrollintoview": tool("browser_scrollintoview", ok), "browser_focus": tool("browser_focus", ok),
                "browser_press": tool("browser_press", ok)}
    click = recorder._Patient(tool("browser_find_role", covered), sleep=lambda s: None, siblings=siblings)
    reply = click.invoke({"locator": "link", "name": "Página 1", "action": "click"})
    assert reply["ok"] is True and reply["data"]["clicked"] == "@e5"
    assert [n for n, _ in done] == ["browser_find_role", "browser_scrollintoview", "browser_find_role",
                                    "browser_focus", "browser_press"]  # sin browser_scroll disponible


def test_operations_can_be_skipped_with_when():
    from agents.TransformAgent import run_operations
    clicked = []

    class Click:
        name = "browser_click"

        def invoke(self, arguments, config=None):
            clicked.append(arguments)
            return {"ok": True, "data": {}}
    spec = {"operations": [
        {"name": "go", "tool": "browser_click", "arguments": {"selector": "#p"},
         "when": {"value": {"$input": "pagina"}, "not_equals": 1}},
        {"name": "url", "op": "calc", "operation": "coalesce", "values": [{"$op": "go"}, "ya estaba"]}],
        "output": {"$op": "url"}}
    assert run_operations(spec, {"pagina": 1}, tools={"browser_click": Click()}) == "ya estaba" and not clicked
    run_operations(spec, {"pagina": 2}, tools={"browser_click": Click()})
    assert clicked == [{"selector": "#p"}]


def test_tab_label_in_use_opens_with_a_free_label():
    seen = []

    class TabNew:
        name = "browser_tab_new"

        def invoke(self, arguments, config=None):
            seen.append(arguments["label"])
            if arguments["label"] in ("x", "x_2"):
                return {"ok": True, "stdout": json.dumps({"success": False, "error": "Label `x` is already used by another tab"})}
            return {"ok": True, "stdout": json.dumps({"success": True, "data": {"tabId": "t9"}})}
    from agents.TransformAgent import _tool_reply
    reply = _tool_reply(recorder._Patient(TabNew(), sleep=lambda s: None).invoke({"url": "u", "label": "x"}))
    assert reply["ok"] is True and seen == ["x", "x_2", "x_3"]


def test_a_local_step_that_did_not_happen_is_written_from_its_instructions():
    task = {"id": "marcar", "agent": "excel", "title": "Marcar", "instructions": "Escribe incompleto", "inputs": []}
    program = {"operations": [{"name": "w", "tool": "nope", "arguments": {}}], "output": {}}
    good = {"operations": [{"name": "s", "tool": "excel_save_workbook", "arguments": {"workbook_id": {"$input": "workbook_id"}}}],
            "output": {"complete": False}}
    answers = iter([program, good])
    result = recorder.compile_task(task, [], ask=lambda prompt, attempt: next(answers))
    assert result["status"] == "recorded" and result["verified"]["from_instructions"]
    assert recorder.compile_task({**task, "agent": "browser"}, [], ask=lambda p, a: good)["status"] == "not_run"
