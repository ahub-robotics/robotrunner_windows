"""Agente console contra una Robot Console simulada (API v2 real: robots, items, assets, logs)."""
from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from toolset import secret_refs
from toolset.console import ConsoleExecutor, apply_launch_arguments
from toolset.console.executor import from_console_data, to_console_data

TOKEN = "tok-123456"


class FakeConsole:
    def __init__(self):
        self.queues, self.items, self.logs, self.executions = {}, {}, [], {"EX1": "working"}
        self.assets = [
            {"asset_id": "A1", "asset_name": "erp", "asset_type": "credential", "data_1": "robot", "data_2": "S3cr3t!"},
            {"asset_id": "A2", "asset_name": "carpeta", "asset_type": "string", "data_1": "/tmp/x", "data_2": ""},
        ]
        self.robots = [{"RobotId": "R1", "Name": "demo", "description": "d", "framework": "", "private": "False",
                        "formModel": '<form-template><fields><field type="text" required="true" label="Email" '
                                     'name="mail"></field></fields></form-template>'}]
        self.list_items_broken = False
        self.queues_api = False
        self.fail_next_item_post = None
        self.requests = []


def _server(state: FakeConsole):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body):
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json" if body is not None else "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _form(self):
            length = int(self.headers.get("Content-Length", 0))
            return {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}

        def _auth(self):
            if self.headers.get("Authorization") != f"Token {TOKEN}":
                self._send(401, {"detail": "Invalid token."})
                return False
            return True

        def do_GET(self):
            state.requests.append(("GET", self.path))
            if not self._auth():
                return
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path == "/api/robots/":
                return self._send(200, state.robots)
            if url.path.startswith("/api/robots/"):
                robot = next((r for r in state.robots if r["RobotId"] == url.path.split("/")[3]), None)
                return self._send(200 if robot else 404, robot or {"detail": "Not found."})
            if url.path == "/api/assets/":
                rows = [a for a in state.assets if all(a.get(k) == v for k, v in query.items())]
                return self._send(200, rows)
            if url.path == "/api/queues/" and state.queues_api:
                rows = [q for q in state.queues.values() if all(str(q.get(k)) == v for k, v in query.items())]
                return self._send(200, rows)
            if url.path == "/api/items/":
                if state.list_items_broken:
                    return self._send(500, None)
                rows = [i for i in state.items.values() if all(str(i.get(k)) == v for k, v in query.items())]
                return self._send(200, rows)
            return self._send(404, None)

        def do_POST(self):
            state.requests.append(("POST", self.path))
            if not self._auth():
                return
            form = self._form()
            path = urlsplit(self.path).path
            if path.startswith("/api/robots/") and path.endswith("/add_queue/"):
                queue_id = f"Q{len(state.queues) + 1:015d}"
                state.queues[queue_id] = {"QueueId": queue_id, "QueueName": form["QueueName"],
                                          "robots": [path.split("/")[3]], "status": "pending", "item_count": 0}
                return self._send(200, state.queues[queue_id])
            if path == "/api/items/":
                if state.fail_next_item_post:
                    status, state.fail_next_item_post = state.fail_next_item_post, None
                    return self._send(status, None)
                data = json.loads(form["Data"])
                assert all(isinstance(v, list) for v in data.values())
                item = {"ItemId": form["ItemId"], "QueueId": form["QueueId"], "Status": form["Status"],
                        "Data": data, "CreationTime": form["CreationTime"], "ResolutionTime": None}
                state.items[form["ItemId"]] = item
                return self._send(201, item)
            if path == "/api/logs/":
                state.logs.append(form)
                return self._send(201, form)
            return self._send(404, None)

        def do_PUT(self):
            state.requests.append(("PUT", self.path))
            if not self._auth():
                return
            form = self._form()
            parts = urlsplit(self.path).path.split("/")
            if parts[2] == "items" and parts[4] == "set_item":
                item = state.items.get(parts[3])
                if item is None:
                    return self._send(500, None)
                item["Status"] = form.get("Status", item["Status"])
                item["ResolutionTime"] = form.get("ResolutionTime")
                return self._send(200, item)
            if parts[2] == "executions" and parts[4] == "set_status":
                state.executions[parts[3]] = form["status"]
                return self._send(202, {"ExecutionStatus": form["status"]})
            return self._send(404, None)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture()
def console(tmp_path):
    state = FakeConsole()
    server = _server(state)
    env = {"ROBOT_CONSOLE_URL": f"http://127.0.0.1:{server.server_address[1]}/",
           "ROBOT_CONSOLE_TOKEN": TOKEN, "ROBOT_CONSOLE_ROBOT_ID": "R1", "ROBOT_CONSOLE_EXECUTION_ID": "EX1"}
    executor = ConsoleExecutor(settings={"state_dir": str(tmp_path / "state"), "files_dir": str(tmp_path / "files"),
                                         "max_retries": 1, "timeout_seconds": 5}, environ=env)
    executor.client().backoff = 0.01
    yield executor, state, env
    server.shutdown()
    secret_refs.clear()


def test_data_roundtrip_matches_console_format():
    data = {"nombre": "Ana", "importe": 12.5, "tags": ["a", "b"], "vacio": None, "obj": {"x": 1}}
    stored = to_console_data(data)
    assert stored == {"nombre": ["Ana"], "importe": ["12.5"], "tags": ["a", "b"], "obj": ['{"x": 1}']}
    assert from_console_data(stored) == {"nombre": "Ana", "importe": "12.5", "tags": ["a", "b"], "obj": '{"x": 1}'}


def test_status_and_not_configured(console, tmp_path):
    executor, _state, _env = console
    status = executor.invoke("console_status")
    assert status["ok"] and status["data"]["reachable"] and status["data"]["robot_found"]
    assert TOKEN not in json.dumps(status)
    empty = ConsoleExecutor(settings={"state_dir": str(tmp_path / "s2")}, environ={})
    result = empty.invoke("console_status")
    assert result["ok"] and result["data"]["configured"] is False
    error = empty.invoke("console_list_robots")
    assert not error["ok"] and error["error"]["code"] == "NOT_CONFIGURED"


def test_queue_items_lifecycle(console):
    executor, state, _env = console
    queue = executor.invoke("console_create_queue", {"name": "facturas"})["data"]
    again = executor.invoke("console_create_queue", {"name": "facturas"})["data"]
    assert again["reused"] and again["queue_id"] == queue["queue_id"] and len(state.queues) == 1
    rows = [{"factura": "F1", "importe": 10}, {"factura": "F2", "importe": 20}]
    added = executor.invoke("console_add_items", {"queue_id": queue["queue_id"], "items": rows,
                                                  "unique_by": ["factura"]})["data"]
    assert added["added"] == 2
    dup = executor.invoke("console_add_items", {"queue_id": queue["queue_id"], "items": rows + [{"factura": "F3"}],
                                                "unique_by": ["factura"]})["data"]
    assert dup["added"] == 1 and dup["skipped_duplicates"] == [0, 1]
    taken = executor.invoke("console_take_items", {"queue_id": queue["queue_id"], "max_items": 2})["data"]
    assert taken["count"] == 2 and taken["taken"][0]["data"] == {"factura": "F1", "importe": "10"}
    ids = [item["item_id"] for item in taken["taken"]]
    assert all(state.items[i]["Status"] == "working" for i in ids)
    done = executor.invoke("console_set_item_status", {"item_ids": [ids[0]], "status": "ok"})["data"]
    assert done["updated"] == [ids[0]] and state.items[ids[0]]["ResolutionTime"]
    executor.invoke("console_set_item_status", {"item_ids": [ids[1]], "status": "fail", "reason": "sin NIF"})
    assert state.logs[-1]["LogType"] == "byex" and "sin NIF" in state.logs[-1]["LogData"]
    # Reintentos de fallidos (set_retry_times): solo hasta el límite por item.
    executor.invoke("console_take_items", {"queue_id": queue["queue_id"], "max_items": 1})  # F3
    retry = executor.invoke("console_take_items", {"queue_id": queue["queue_id"], "retry_failed_times": 1})["data"]
    assert retry["taken"][0]["item_id"] == ids[1] and retry["taken"][0]["retry"]
    executor.invoke("console_set_item_status", {"item_ids": [ids[1]], "status": "fail"})
    final = executor.invoke("console_take_items", {"queue_id": queue["queue_id"], "retry_failed_times": 1})["data"]
    assert final["count"] == 0 and final["queue_empty"]
    effects = executor.delivered_effects()
    assert {e["tool"] for e in effects} == {"console_create_queue", "console_add_items", "console_take_items"}


def test_item_listing_falls_back_to_local_journal(console):
    executor, state, _env = console
    queue_id = executor.invoke("console_create_queue", {"name": "q"})["data"]["queue_id"]
    executor.invoke("console_add_items", {"queue_id": queue_id, "items": [{"a": 1}]})
    state.list_items_broken = True
    listed = executor.invoke("console_list_items", {"queue_id": queue_id})["data"]
    assert listed["total"] == 1 and listed["warnings"]
    taken = executor.invoke("console_take_items", {"queue_id": queue_id})["data"]
    assert taken["count"] == 1 and taken["warnings"]
    found = executor.invoke("console_find_queues", {"name": "q"})["data"]
    assert found["source"] == "local_journal" and found["queues"][0]["queue_id"] == queue_id


def test_uncertain_item_post_is_not_retried(console):
    executor, state, _env = console
    queue_id = executor.invoke("console_create_queue", {"name": "q"})["data"]["queue_id"]
    state.fail_next_item_post = 502
    result = executor.invoke("console_add_items", {"queue_id": queue_id, "items": [{"a": 1}, {"a": 2}]})
    assert not result["ok"] and result["error"]["delivery"] == "uncertain"
    assert result["error"]["details"]["not_attempted"] == [1]
    assert sum(1 for method, path in state.requests if method == "POST" and path == "/api/items/") == 1


def test_credential_asset_never_reaches_model(console):
    executor, _state, _env = console
    listed = executor.invoke("console_list_assets")
    assert "S3cr3t!" not in json.dumps(listed)
    cred = executor.invoke("console_get_asset", {"name": "erp"})["data"]
    assert cred["username"] == "robot" and "S3cr3t!" not in json.dumps(cred)
    assert secret_refs.resolve(cred["password_ref"]) == "S3cr3t!"
    assert secret_refs.resolve_refs({"text": cred["password_ref"]}) == {"text": "S3cr3t!"}
    assert secret_refs.redact("valor S3cr3t! visto") == "valor [REDACTED] visto"
    plain = executor.invoke("console_get_asset", {"asset_id": "A2"})["data"]
    assert plain["value"] == "/tmp/x"
    missing = executor.invoke("console_get_asset", {"name": "nope"})
    assert missing["error"]["code"] == "NOT_FOUND"


def test_logs_exceptions_and_execution_status(console, tmp_path):
    executor, state, _env = console
    assert executor.invoke("console_log", {"message": "hola", "level": "trace"})["data"]["delivered"]
    executor.invoke("console_report_exception", {"kind": "system", "message": "boom", "details": ["l1"],
                                                 "execution_failed": True})
    assert [log["LogType"] for log in state.logs] == ["trace", "syex", "syex", "syex"]
    assert state.logs[-1]["LogData"] == "[Execution Failed]" and len(state.logs[0]["LogId"]) == 64
    executor.invoke("console_set_execution_status", {"status": "ok"})
    assert state.executions["EX1"] == "ok"
    local = ConsoleExecutor(settings={"state_dir": str(tmp_path / "s3")}, environ={})
    result = local.invoke("console_log", {"message": "sin ejecución"})["data"]
    assert result["delivered"] is False and "sin ejecución" in open(result["local_file"]).read()


def test_params_files_and_launch_arguments(console, tmp_path):
    executor, _state, env = console
    payload = base64.b64encode(b"hola mundo").decode()
    argv = ["main.py", str({"RobotId": "R1", "ExecutionId": "EX9", "url": env["ROBOT_CONSOLE_URL"],
                            "token": TOKEN, "params": {"mail": "a@b.c", "file": f"datos.txt,data:text/plain;base64,{payload}"}})]
    launch_env = dict(env)
    info = apply_launch_arguments(argv, launch_env)
    assert "token" not in info and launch_env["ROBOT_CONSOLE_EXECUTION_ID"] == "EX9"
    executor.environ = launch_env
    params = executor.invoke("console_get_params")["data"]
    assert params["params"]["mail"] == "a@b.c" and params["params"]["file"]["file_name"] == "datos.txt"
    saved = executor.invoke("console_save_param_file", {"name": "file"})["data"]
    assert open(saved["path"], "rb").read() == b"hola mundo"
    assert executor.invoke("console_save_param_file", {"name": "file"})["data"]["already_saved"]
    robot = executor.invoke("console_get_robot")["data"]
    assert robot["parameters_form"] == [{"name": "mail", "label": "Email", "type": "text", "required": True}]
    assert apply_launch_arguments(["main.py", "__import__('os')"], {}) is None


def test_bad_token_is_reported_without_leaking(console):
    executor, _state, env = console
    bad = ConsoleExecutor(settings={"state_dir": executor.settings.state_dir},
                          environ={**env, "ROBOT_CONSOLE_TOKEN": "wrong-token"})
    result = bad.invoke("console_list_robots")
    assert result["error"]["code"] == "AUTH" and "wrong-token" not in json.dumps(result)


def test_agent_registered_for_planner():
    from agents.ConsoleAgent import console_task, tools
    from agents.utils.base import registry
    assert registry.get_agent("console") is console_task
    names = {tool.name for tool in tools}
    assert {"console_take_items", "console_add_items", "console_get_asset", "console_log"} <= names


def test_browser_and_system_resolve_secret_refs(tmp_path):
    from toolset.system.executor import SystemExecutor
    ref = secret_refs.register("console", "erp.password", "Pw-987")
    system = SystemExecutor(base_dir=tmp_path)
    assert system.credential(ref) == "Pw-987"
    from toolset.browser import executor as browser_executor
    seen = {}

    class Fake(browser_executor.BrowserExecutor):
        def run(self, argv, *, stdin=None):
            seen["argv"] = argv
            return json.dumps({"ok": True, "echo": " ".join(argv)})

    fake = Fake.__new__(Fake)
    fake.enable_sensitive = False
    tools = browser_executor.get_toolsets(fake, groups=["Core"])["Core"]
    fill = next(tool for tool in tools if tool.name == "browser_fill")
    output = fill.invoke({"selector": "#pw", "text": ref})
    assert "Pw-987" in seen["argv"] and "Pw-987" not in output
    secret_refs.clear()


def test_unique_by_ignores_field_case_and_separators(console):
    executor, _state, _env = console
    queue_id = executor.invoke("console_create_queue", {"name": "q"})["data"]["queue_id"]
    executor.invoke("console_add_items", {"queue_id": queue_id, "items": [{"nif": "B123", "cliente": "ACME"}]})
    again = executor.invoke("console_add_items", {"queue_id": queue_id,
                                                  "items": [{"NIF": " b123", "Cliente": "ACME"}, {"NIF": "C9"}],
                                                  "unique_by": ["Nif"]})["data"]
    assert again["added"] == 1 and again["skipped_duplicates"] == [0]
    assert not again.get("warnings")
    other = executor.invoke("console_add_items", {"queue_id": queue_id, "items": [{"cif": "Z1"}],
                                                  "unique_by": ["cif"]})["data"]
    assert any("campos" in warning for warning in other["warnings"])


def test_queues_api_is_preferred_when_available(console):
    executor, state, _env = console
    state.queues_api = True
    state.queues["QEXTERNA00000001"] = {"QueueId": "QEXTERNA00000001", "QueueName": "externa", "robots": ["R1"],
                                        "status": "pending", "item_count": 0}
    reused = executor.invoke("console_create_queue", {"name": "externa"})["data"]
    assert reused == {"queue_id": "QEXTERNA00000001", "name": "externa", "robot_id": "R1", "reused": True,
                      "source": "console"}
    found = executor.invoke("console_find_queues", {"name": "externa"})["data"]
    assert found["source"] == "console" and found["queues"][0]["queue_id"] == "QEXTERNA00000001"
    queue = executor.invoke("console_get_queue", {"queue_id": "QEXTERNA00000001"})["data"]
    assert queue["source"] == "console" and queue["name"] == "externa"


def test_launch_request_and_robot_env(tmp_path):
    from toolset.console import launch_request, load_robot_env

    assert launch_request({"params": {"request": "  Descarga el informe  "}}) == "Descarga el informe"
    assert launch_request({"params": {"peticion": "Otra"}}) == "Otra"
    assert launch_request({"params": {}}) is None
    assert launch_request(None) is None
    env_file = tmp_path / "rpa-agent.env"
    env_file.write_text("OPENROUTER_API_KEY=clave\nYA_DEFINIDA=nueva\n")
    environ = {"RPA_ENV_FILE": str(env_file), "YA_DEFINIDA": "vieja"}
    assert load_robot_env(environ) == str(env_file)
    assert environ["OPENROUTER_API_KEY"] == "clave" and environ["YA_DEFINIDA"] == "vieja"
    assert load_robot_env({"RPA_ENV_FILE": str(tmp_path / "no-existe.env")}) is None


def test_file_lock_is_exclusive(tmp_path):
    from toolset.file_lock import lock_file, unlock_file

    path = tmp_path / "x.lock"
    with open(path, "w") as first, open(path, "w") as second:
        lock_file(first)
        import os
        if os.name != "nt":  # flock es por descripción de archivo: el segundo handle debe chocar
            with pytest.raises(BlockingIOError):
                lock_file(second, blocking=False)
        unlock_file(first)
        lock_file(second, blocking=False)
        unlock_file(second)


def test_request_comes_from_params_first(console):
    from toolset.console import resolve_launch_request

    _executor, state, env = console
    launch = {"RobotId": "R1", "ExecutionId": "EX1", "params": {"request": "  haz algo  "}}
    assert resolve_launch_request(launch, dict(env)) == ("haz algo", "params", None)
    assert not any("/api/robots/" in str(r) for r in state.requests)


def test_request_falls_back_to_the_form_default(console):
    from toolset.console import resolve_launch_request

    _executor, state, env = console
    state.robots.append({
        "RobotId": "R2", "Name": "rpa", "description": "", "framework": "", "private": "True",
        "formModel": '<form-template ><fields><field type="text" required="true" label="Request" '
                     'class-name="form-control" name="request" subtype="text" '
                     'value="Abre https://quotes.toscrape.com y guarda citas.xlsx"></field>'
                     '</fields></form-template>'})
    launch = {"RobotId": "R2", "ExecutionId": "EX1", "params": "None"}
    request, source, reason = resolve_launch_request(launch, dict(env))
    assert (request, source, reason) == (
        "Abre https://quotes.toscrape.com y guarda citas.xlsx", "form_default", None)


def test_form_default_reads_textarea_text_and_ignores_other_fields():
    from toolset.console.launch import form_default_request

    xml = ('<form-template><fields><field type="text" name="mail" value="a@b.c"></field>'
           '<field type="textarea" name="request">  Extrae las citas  </field></fields></form-template>')
    assert form_default_request(xml) == "Extrae las citas"
    assert form_default_request('<form-template><fields><field name="request" value="  ">'
                                '</field></fields></form-template>') is None
    assert form_default_request("<roto") is None
    assert form_default_request(None) is None


def test_missing_request_keeps_failing_with_a_clear_reason(console):
    from toolset.console import resolve_launch_request

    _executor, _state, env = console
    # R1's form has no 'request' field.
    request, source, reason = resolve_launch_request({"RobotId": "R1", "params": None}, dict(env))
    assert request is None and source is None and "request" in reason
    # Unknown robot: the console answers 404; nothing leaks the token.
    request, _source, reason = resolve_launch_request({"RobotId": "NOPE"}, dict(env))
    assert request is None and TOKEN not in reason
    # Without console connection data.
    assert resolve_launch_request({"RobotId": "R1"}, {})[0] is None
