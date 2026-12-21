"""Logs en vivo hacia Robot Console y ruta de agent-browser en Windows (sin red)."""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

import pytest

from toolset.browser.cli_path import resolve_agent_browser
from toolset.console.live_log import (
    MAX_LOG_DATA,
    ConsoleEventHandler,
    ConsoleLogStream,
)

URL = "https://console.example.test"
TOKEN = "tok-SECRET-123"
EXEC = "EXEC123"


class FakeResponse:
    def __init__(self, status=201):
        self.status_code = status


class FakeSession:
    """Imita requests.Session.post y guarda lo que se envía."""

    def __init__(self, status=201, fail=None, delay=0.0):
        self.status = status
        self.fail = fail
        self.delay = delay
        self.posts = []
        self.lock = threading.Lock()

    def post(self, url, data=None, timeout=None, headers=None):
        if self.delay:
            time.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        with self.lock:
            self.posts.append({"url": url, "data": dict(data), "timeout": timeout, "headers": headers})
        return FakeResponse(self.status)


def _stream(session, tmp_path=None, **kwargs):
    fallback = (tmp_path / "fallback.jsonl") if tmp_path else None
    return ConsoleLogStream(URL, TOKEN, EXEC, session=session, fallback_path=fallback, **kwargs)


def test_sends_the_console_log_format(tmp_path):
    session = FakeSession()
    stream = _stream(session, tmp_path)
    assert stream.send("hola", "log")
    assert stream.send("fallo", "system_exception")
    stats = stream.close(timeout=5)

    assert stats["sent"] == 2
    first, second = (post["data"] for post in session.posts)
    assert session.posts[0]["url"] == f"{URL}/api/logs/"
    assert session.posts[0]["headers"]["Authorization"] == f"Token {TOKEN}"
    assert session.posts[0]["timeout"] == 5.0
    assert set(first) == {"ExecutionId", "LogId", "LogType", "LogData", "DateTime"}
    assert first["ExecutionId"] == EXEC and first["LogType"] == "log" and first["LogData"] == "hola"
    assert len(first["LogId"]) == 64 and first["LogId"] != second["LogId"]
    assert second["LogType"] == "syex"


@pytest.mark.parametrize("level,expected", [
    ("debug", "debug"), ("trace", "trace"), ("byex", "byex"), ("business_exception", "byex"),
    ("syex", "syex"), ("error", "syex"), ("warning", "log"), ("whatever", "log")])
def test_log_types(level, expected):
    session = FakeSession()
    stream = _stream(session)
    stream.send("x", level)
    stream.close(timeout=5)
    assert session.posts[0]["data"]["LogType"] == expected


def test_long_messages_are_truncated_and_the_token_is_hidden():
    session = FakeSession()
    stream = _stream(session)
    stream.send(f"token={TOKEN} " + "a" * 20000)
    stream.close(timeout=5)
    data = session.posts[0]["data"]["LogData"]
    assert len(data) == MAX_LOG_DATA
    assert TOKEN not in data
    assert data.endswith("[truncado]")


def test_send_does_not_block_on_a_slow_console():
    session = FakeSession(delay=0.5)
    stream = _stream(session)
    started = time.monotonic()
    for index in range(5):
        stream.send(f"línea {index}")
    assert time.monotonic() - started < 0.2
    stream.close(timeout=10)
    assert len(session.posts) == 5


def test_a_failing_console_never_raises_and_falls_back_locally(tmp_path):
    session = FakeSession(fail=ConnectionError("sin red"))
    stream = _stream(session, tmp_path, max_failures=2)
    for index in range(4):
        assert stream.send(f"línea {index}") is True
    stats = stream.close(timeout=5)

    assert stats["sent"] == 0 and stats["failed"] == 4 and stats["disabled"] is True
    saved = [json.loads(line) for line in (tmp_path / "fallback.jsonl").read_text("utf-8").splitlines()]
    assert [entry["LogData"] for entry in saved] == [f"línea {i}" for i in range(4)]
    assert all(TOKEN not in json.dumps(entry) for entry in saved)


def test_http_errors_count_as_failures(tmp_path):
    session = FakeSession(status=500)
    stream = _stream(session, tmp_path)
    stream.send("x")
    stats = stream.close(timeout=5)
    assert stats["failed"] == 1 and stats["sent"] == 0
    assert (tmp_path / "fallback.jsonl").exists()


def test_close_is_bounded_and_keeps_unsent_lines(tmp_path):
    session = FakeSession(delay=1.0)
    stream = _stream(session, tmp_path)
    for index in range(10):
        stream.send(f"línea {index}")
    started = time.monotonic()
    stats = stream.close(timeout=1.5)
    assert time.monotonic() - started < 3.0
    assert stats["sent"] + stats["dropped"] >= 9
    assert stats["dropped"] >= 1
    assert stream.send("tarde") is False  # cerrado


def test_a_full_queue_drops_instead_of_blocking(tmp_path):
    session = FakeSession(delay=0.3)
    stream = _stream(session, tmp_path, max_queue=2)
    results = [stream.send(f"línea {i}") for i in range(10)]
    assert results.count(False) >= 1
    stream.close(timeout=5)
    assert stream.stats()["dropped"] >= 1


def test_from_environment_needs_url_token_and_execution():
    session = FakeSession()
    env = {"ROBOT_CONSOLE_URL": URL, "ROBOT_CONSOLE_TOKEN": TOKEN, "ROBOT_CONSOLE_EXECUTION_ID": EXEC}
    stream = ConsoleLogStream.from_environment(env, session=session)
    assert stream is not None and stream.endpoint == f"{URL}/api/logs/"
    stream.close(timeout=2)
    for missing in env:
        partial = {k: v for k, v in env.items() if k != missing}
        assert ConsoleLogStream.from_environment(partial, session=session) is None
    assert ConsoleLogStream.from_environment({**env, "ROBOT_CONSOLE_URL": "ftp://x"}, session=session) is None


# -- eventos del motor -------------------------------------------------------
def _emit(handler, code, message, **data):
    record = logging.LogRecord("rpa", logging.INFO, __file__, 1, message, None, None)
    record.event_code = code
    record.event_data = data
    record.event_message = message
    handler.emit(record)


def test_event_handler_forwards_key_engine_events():
    session = FakeSession()
    stream = _stream(session)
    handler = ConsoleEventHandler(stream)
    _emit(handler, "TASK_START", "Abrir la categoría", task_path="root/abrir", agent_id="browser", attempt=1)
    _emit(handler, "TOOL_END", "browser_open", task_path="root/abrir")           # ruido: no se envía
    _emit(handler, "MODEL_END", "llm", task_path="root/abrir")                    # ruido: no se envía
    _emit(handler, "TASK_RETRY", "agent-browser not installed", task_path="root/abrir",
          agent_id="browser", attempt=2)
    _emit(handler, "TASK_ERROR", "No se pudo abrir", task_path="root/abrir", agent_id="browser", attempt=2)
    _emit(handler, "TASK_END", "fin", task_path="root/extraer", agent_id="scraper", attempt=1,
          duration_s=3.25, result=[{"a": 1}, {"a": 2}])
    _emit(handler, "WORKFLOW_END", "Proceso completado")
    stream.close(timeout=5)

    sent = [(post["data"]["LogType"], post["data"]["LogData"]) for post in session.posts]
    assert len(sent) == 5
    assert sent[0] == ("log", "▶ Paso root/abrir · agente browser: Abrir la categoría")
    assert sent[1][0] == "log" and "Reintento root/abrir · agente browser · intento 2" in sent[1][1]
    assert sent[2][0] == "syex" and sent[2][1].startswith("✖ Error en root/abrir")
    assert sent[3] == ("log", "✔ Paso root/extraer · agente scraper terminado en 3.2 s: 2 elementos")
    assert sent[4] == ("log", "■ Proceso completado")


def test_event_handler_ignores_plain_records_and_never_raises():
    class Boom:
        def send(self, *args, **kwargs):
            raise RuntimeError("boom")

    handler = ConsoleEventHandler(Boom())
    plain = logging.LogRecord("rpa", logging.INFO, __file__, 1, "hola", None, None)
    handler.emit(plain)
    _emit(handler, "TASK_START", "x", task_path="t")  # el error del envío se traga


def test_event_handler_on_a_real_run_logger(tmp_path):
    from orchestration.executor.logging import RunLogger

    session = FakeSession()
    stream = _stream(session)
    run_logger = RunLogger(tmp_path / "run")
    run_logger.logger.addHandler(ConsoleEventHandler(stream))
    run_logger.event("TASK_START", "Leer la web", task_id="leer", task_path="root/leer", agent_id="browser",
                     attempt=1)
    run_logger.event("TOOL_START", "browser_open", task_path="root/leer")
    run_logger.close()
    stream.close(timeout=5)
    assert [post["data"]["LogData"] for post in session.posts] == [
        "▶ Paso root/leer · agente browser: Leer la web"]


# -- main.py -----------------------------------------------------------------
@pytest.fixture
def main_module(monkeypatch):
    """main.py construye los agentes al importarse: necesita una clave (falsa) y sin Chrome."""
    import importlib

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-not-a-real-key")
    monkeypatch.setenv("RPA_CHROME_AUTOLAUNCH", "0")
    return importlib.import_module("main")


def test_main_helpers_summarise_plan_and_outputs(tmp_path, monkeypatch, main_module):
    main = main_module

    excel = tmp_path / "libros.xlsx"
    excel.write_bytes(b"x")
    tasks = [
        {"id": "abrir", "title": "Abrir", "kind": "simple", "agent": "browser"},
        {"id": "bucle", "title": "Cada página", "kind": "loop", "item_name": "pagina",
         "get_transactions": [{"id": "paginas", "title": "Listar", "kind": "simple", "agent": "scraper"}],
         "body": [{"id": "leer", "title": "Leer", "kind": "simple", "agent": "browser"}]},
    ]
    lines = main._plan_lines(tasks)
    assert lines[0] == "- Abrir [browser] · abrir"
    assert "  Por cada pagina:" in lines and "    - Leer [browser] · leer" in lines

    outputs = {"exportar": {"path": str(excel), "count": 3}, "otro": [str(excel)], "texto": "hola.txt"}
    assert main._output_files(outputs) == [str(excel)]

    session = FakeSession()
    stream = _stream(session)
    monkeypatch.setattr(main, "_LIVE_LOG", stream)
    main._log_final_result({"status": "failed", "outputs": outputs,
                            "error": {"message": "sin navegador", "task_path": "root/abrir",
                                      "agent_id": "browser"}})
    assert main._close_live_log(timeout=5)["sent"] == 2
    assert main._LIVE_LOG is None
    result, error = (post["data"] for post in session.posts)
    assert result["LogType"] == "syex" and "Resultado de la ejecución: failed" in result["LogData"]
    assert f"Archivos de salida:\n  {excel}" in result["LogData"]
    assert error["LogType"] == "syex" and error["LogData"] == "Error en root/abrir · browser: sin navegador"


def test_console_log_uses_the_live_stream(monkeypatch, main_module):
    main = main_module

    session = FakeSession()
    stream = _stream(session)
    monkeypatch.setattr(main, "_LIVE_LOG", stream)
    started = time.monotonic()
    main._console_log("Petición recibida: algo")
    assert time.monotonic() - started < 0.2
    main._close_live_log(timeout=5)
    assert session.posts[0]["data"]["LogData"] == "Petición recibida: algo"


# -- agent-browser en Windows ---------------------------------------------------
def _npm_layout(root: Path, *, native=True) -> Path:
    nodejs = root / "nodejs"
    (nodejs / "node_modules" / "agent-browser" / "bin").mkdir(parents=True)
    (nodejs / "agent-browser.cmd").write_text("@echo off", encoding="utf-8")
    if native:
        (nodejs / "node_modules" / "agent-browser" / "bin" / "agent-browser-win32-x64.exe").write_bytes(b"MZ")
    return nodejs


def test_windows_prefers_the_native_npm_binary(tmp_path):
    nodejs = _npm_layout(tmp_path)
    found = str(nodejs / "agent-browser.CMD")
    resolved = resolve_agent_browser(environ={"PATH": str(nodejs)}, windows=True,
                                     which=lambda name, path=None: found)
    assert resolved == str(nodejs / "node_modules" / "agent-browser" / "bin" / "agent-browser-win32-x64.exe")


def test_windows_falls_back_to_which_and_program_files(tmp_path):
    nodejs = _npm_layout(tmp_path, native=False)
    found = str(nodejs / "agent-browser.CMD")
    assert resolve_agent_browser(environ={"PATH": str(nodejs)}, windows=True,
                                 which=lambda name, path=None: found) == found
    # Sin nada en el PATH, la instalación global de Program Files también vale.
    program_files = tmp_path / "pf"
    _npm_layout(program_files)
    resolved = resolve_agent_browser(environ={"PATH": "", "ProgramFiles": str(program_files)}, windows=True,
                                     which=lambda name, path=None: None)
    assert resolved.endswith("agent-browser-win32-x64.exe")
    assert resolve_agent_browser(environ={"PATH": ""}, windows=True,
                                 which=lambda name, path=None: None) == "agent-browser"


def test_override_and_explicit_paths_are_respected(tmp_path):
    assert resolve_agent_browser(environ={"RPA_AGENT_BROWSER_BIN": r"C:\x\ab.exe"}, windows=True,
                                 which=lambda *a, **k: None) == r"C:\x\ab.exe"
    assert resolve_agent_browser("/opt/ab", environ={}, windows=True) == "/opt/ab"
    assert resolve_agent_browser(environ={"PATH": "/usr/bin"}, windows=False) == "agent-browser"


def test_rename_warning_for_any_agent_numbered_output(tmp_path):
    import os
    import time
    from toolset.console.live_log import renamed_outputs

    old = tmp_path / "libros_mystery.xlsx"
    new = tmp_path / "libros_mystery_1.xlsx"
    old.write_bytes(b"a")
    new.write_bytes(b"b")
    past = time.time() - 600
    os.utime(old, (past, past))
    excel_result = {"path": str(new), "sheets": ["Libros", "Resumen"]}
    assert renamed_outputs(excel_result) == [
        f"⚠ {old} ya existía y no se sobrescribió: guardado como {new}"]
    assert renamed_outputs(__import__("json").dumps(excel_result)) == renamed_outputs(excel_result)
    lone = tmp_path / "informe_2024.xlsx"  # sin hermano «informe.xlsx»: no es un renombrado
    lone.write_bytes(b"c")
    assert renamed_outputs({"path": str(lone)}) == []
    marked = {"doc": {"path": str(new), "requested_path": str(old), "saved_to_free_name": True}}
    assert len(renamed_outputs(marked)) == 1  # sin duplicar el aviso
