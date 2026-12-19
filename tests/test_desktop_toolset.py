"""Pruebas offline del agente de escritorio: un agent-desktop simulado, sin apps ni red."""
from __future__ import annotations

import json
import os
import stat
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from toolset.desktop import DesktopExecutor
from toolset.desktop.catalog import CATALOG
from toolset.desktop.executor import render
from toolset.desktop.output import limit_text, render_error, render_find, render_snapshot

SID = "s8f3k2p9"
SNAPSHOT = {"app": "TextEdit", "snapshot_id": SID, "ref_count": 3, "complete": True,
            "window": {"id": "w-1", "title": "Sin título"},
            "tree": {"role": "window", "name": "Sin título", "children": [
                {"role": "group", "children": [
                    {"role": "textfield", "name": "Nombre", "value": "Ana", "states": ["focused"],
                     "ref_id": f"@{SID}:e1", "available_actions": ["SetValue"],
                     "native_id": {"kind": "ax_identifier", "value": "name"}},
                    {"role": "button", "name": "Guardar", "ref_id": f"@{SID}:e2"}]},
                {"role": "table", "name": "Pedidos", "ref_id": f"@{SID}:e3", "row_count": 40,
                 "column_count": 5, "children_count": 40, "subtree_truncated": True}]}}

# CLI simulado: registra argv/stdin/env y responde según FAKE_DESKTOP_SCRIPT.
FAKE_CLI = r'''#!{python}
import json, os, sys
log = os.environ["FAKE_DESKTOP_LOG"]
args = sys.argv[1:]
stdin = None if sys.stdin.isatty() else sys.stdin.read()
with open(log, "a") as handle:
    handle.write(json.dumps({{"argv": args, "stdin": stdin,
        "home": os.environ.get("AGENT_DESKTOP_HOME"),
        "session": os.environ.get("AGENT_DESKTOP_SESSION")}}) + "\n")
script = json.load(open(os.environ["FAKE_DESKTOP_SCRIPT"]))
command = next(a for a in args if not a.startswith("-"))
reply = script.get(command, {{"ok": True, "data": {{}}}})
if isinstance(reply, list):
    count = sum(1 for line in open(log) if json.loads(line)["argv"].count(command))
    reply = reply[min(count, len(reply)) - 1]
print("log line on stderr", file=sys.stderr)
print(json.dumps({{"version": "2.7", "command": command, **reply}}))
'''


@pytest.fixture
def cli(tmp_path, monkeypatch):
    exe = tmp_path / "agent-desktop"
    exe.write_text(FAKE_CLI.format(python=sys.executable))
    exe.chmod(0o755)
    log, script = tmp_path / "calls.jsonl", tmp_path / "script.json"
    script.write_text("{}")
    monkeypatch.setenv("FAKE_DESKTOP_LOG", str(log))
    monkeypatch.setenv("FAKE_DESKTOP_SCRIPT", str(script))
    monkeypatch.setenv("AGENT_DESKTOP_SESSION", "otra-sesion")

    class Cli:
        path = str(exe)

        def respond(self, **replies):
            script.write_text(json.dumps(replies))

        def calls(self):
            return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return Cli()


def make(cli, tmp_path, **kwargs):
    return DesktopExecutor(executable=cli.path, state_dir=tmp_path / "state", **kwargs)


def tool(executor, name):
    return next(t for t in executor.tools if t.name == name)


def spec(name):
    return next(s for specs in CATALOG.values() for s in specs if s.name == name)


def test_catalog_names_effects_and_default_surface(tmp_path, cli):
    specs = [s for group in CATALOG.values() for s in group]
    assert all(s.name.startswith("desktop_") and s.description for s in specs)
    assert {s.effect for s in specs} <= {"observe", "idempotent", "effect"}
    names = {t.name for t in make(cli, tmp_path).tools}
    assert {"desktop_snapshot", "desktop_find", "desktop_click", "desktop_set_value",
            "desktop_press", "desktop_launch", "desktop_status"} <= names
    # Entrada física y grupos opcionales fuera por defecto (tokens y foco del usuario).
    assert not names & {"desktop_hover", "desktop_drag", "desktop_focus", "desktop_focus_window",
                        "desktop_clipboard_get", "desktop_screenshot", "desktop_minimize"}
    headed = make(cli, tmp_path, allow_headed=True, groups=["Mouse"])
    assert "desktop_hover" in {t.name for t in headed.tools}


def test_render_special_cases():
    argv, stdin = render(spec("desktop_snapshot"), {"app": "TextEdit"})
    assert argv == ["snapshot", "--app", "TextEdit", "--compact", "-i"] and stdin is None
    assert "-i" not in render(spec("desktop_snapshot"), {"text_nodes": True, "root": "@s:e3"})[0]
    argv, _ = render(spec("desktop_find"), {"role": "button", "states": ["enabled", "focused"]})
    assert argv == ["find", "--role", "button", "--state", "enabled", "--state", "focused", "--limit", "20"]
    assert "--limit" not in render(spec("desktop_find"), {"name": "x", "first": True})[0]
    argv, stdin = render(spec("desktop_type"), {"ref": "@s:e1", "text": "secreto 123"})
    assert argv == ["type", "@s:e1", "--stdin"] and stdin == "secreto 123"
    argv, stdin = render(spec("desktop_set_value"), {"ref": "@s:e1", "value": "-5", "wait_for": ":Guardado"})
    assert argv == ["set-value", "@s:e1", "--stdin", "--wait-for", ":Guardado"] and stdin == "-5"
    assert render(spec("desktop_move_window"), {"x": -100, "y": 20})[0] == ["move-window", "--x=-100", "--y=20"]
    assert render(spec("desktop_launch"), {"app": "Numbers", "open_args": ["/tmp/a.numbers"]})[0] == \
        ["launch", "Numbers", "--arg=/tmp/a.numbers"]


def test_headless_private_state_and_isolated_session(cli, tmp_path):
    cli.respond(snapshot={"ok": True, "data": SNAPSHOT})
    executor = make(cli, tmp_path)
    tool(executor, "desktop_snapshot").invoke({"app": "TextEdit"})
    call = cli.calls()[-1]
    assert "--headed" not in call["argv"]
    assert call["session"] is None
    assert call["home"] == str(tmp_path / "state")
    assert stat.S_IMODE(os.stat(call["home"]).st_mode) == 0o700
    make(cli, tmp_path, allow_headed=True).run_argv(["status"])
    assert cli.calls()[-1]["argv"][0] == "--headed"


def test_snapshot_is_compact_text_with_ref_hint(cli, tmp_path):
    cli.respond(snapshot={"ok": True, "data": SNAPSHOT})
    text = tool(make(cli, tmp_path), "desktop_snapshot").invoke({"app": "TextEdit"})
    lines = text.splitlines()
    assert lines[0].startswith(f"snapshot {SID} · app TextEdit")
    assert lines[1] == f"Para actuar: ref=@{SID}:eN"
    assert '  textfield "Nombre" ="Ana" [focused] e1' in lines
    assert '  button "Guardar" e2' in lines
    assert '  table "Pedidos" [40x5] (+40 sin leer) e3' in lines
    assert "group" not in text  # contenedor anónimo aplanado
    assert "available_actions" not in text and "ax_identifier" not in text
    assert "INCOMPLETO" in render_snapshot({**SNAPSHOT, "complete": False})


def test_find_rendering():
    data = {"snapshot_id": SID, "total_matches": 2, "truncated": True, "matches": [
        {"ref_id": f"@{SID}:e4", "role": "button", "name": "Aceptar", "states": [], "value": None,
         "path": ["window:Main", "group", "sheet:Guardar"]},
        {"ref_id": None, "role": "statictext", "name": "Aviso", "states": [], "value": None, "path": []}]}
    text = render_find(data)
    assert 'button "Aceptar" e4  ← sheet:Guardar' in text and "truncado" in text
    empty = render_find({"matches": [], "total_matches": 0, "roles_present": ["button", "textfield"]})
    assert "roles presentes: button, textfield" in empty


def test_errors_keep_codes_disposition_and_fixed_next_step(cli, tmp_path):
    cli.respond(click={"ok": False, "error": {
        "code": "PERM_DENIED", "message": "Accessibility not granted",
        "suggestion": "Run agent-desktop permissions --guide",
        "disposition": {"delivery": "not_delivered", "retry": "safe"},
        "details": {"kind": "accessibility", "path": "/x"}}})
    executor = make(cli, tmp_path)
    result = json.loads(tool(executor, "desktop_click").invoke({"ref": f"@{SID}:e2"}))
    assert result["code"] == "PERM_DENIED" and result["retry"] == "safe"
    assert result["kind"] == "accessibility" and "__rpa_failure__" in result["next"]
    assert executor.delivered_effects() == []  # not_delivered no cuenta como efecto


def test_uncertain_effect_cannot_be_repeated_without_observing(cli, tmp_path):
    cli.respond(click={"ok": False, "error": {"code": "TIMEOUT", "message": "x",
                "disposition": {"delivery": "delivery_uncertain", "retry": "unsafe"}}},
                find={"ok": True, "data": {"snapshot_id": SID, "total_matches": 0, "matches": []}})
    executor = make(cli, tmp_path)
    click = tool(executor, "desktop_click")
    assert json.loads(click.invoke({"ref": f"@{SID}:e2"}))["code"] == "TIMEOUT"
    blocked = json.loads(click.invoke({"ref": f"@{SID}:e2"}))
    assert blocked["code"] == "OBSERVE_FIRST"
    assert sum(c["argv"][0] == "click" for c in cli.calls()) == 1  # no se envió de nuevo
    tool(executor, "desktop_find").invoke({"name": "Guardar"})
    assert json.loads(click.invoke({"ref": f"@{SID}:e2"}))["code"] == "TIMEOUT"
    assert sum(c["argv"][0] == "click" for c in cli.calls()) == 2


def test_delivered_effects_are_tracked_per_task(cli, tmp_path):
    ok = {"ok": True, "data": {"action": "x", "disposition": {"delivery": "delivered_verified", "retry": "unsafe"},
                               "post_state": {"value": "Ana"}, "steps": [{"m": 1}]}}
    cli.respond(click=ok, **{"set-value": ok})
    executor = make(cli, tmp_path)
    executor.begin_task()
    text = json.loads(tool(executor, "desktop_set_value").invoke({"ref": f"@{SID}:e1", "value": "Ana"}))
    assert text == {"ok": True, "delivery": "delivered_verified", "post_state": {"value": "Ana"}}
    assert executor.delivered_effects() == []  # idempotente
    tool(executor, "desktop_click").invoke({"ref": f"@{SID}:e2"})
    assert executor.delivered_effects() == [{"tool": "desktop_click", "target": f"@{SID}:e2",
                                             "delivery": "delivered_verified", "ok": True}]
    executor.begin_task()
    assert executor.delivered_effects() == []


def test_post_action_wait_reports_match_without_tree(cli, tmp_path):
    cli.respond(click={"ok": True, "data": {**SNAPSHOT, "elapsed_ms": 120, "matched_selector": ":Guardado",
                       "after_action": {"action": "click", "disposition": {"delivery": "delivered_verified"}}}})
    result = json.loads(tool(make(cli, tmp_path), "desktop_click").invoke(
        {"ref": f"@{SID}:e2", "wait_for": ":Guardado"}))
    assert result["matched_selector"] == ":Guardado" and result["delivery"] == "delivered_verified"
    assert "tree" not in result
    assert cli.calls()[-1]["argv"] == ["click", f"@{SID}:e2", "--wait-for", ":Guardado"]


def test_missing_cli_and_unparseable_output(tmp_path, cli):
    executor = DesktopExecutor(executable=str(tmp_path / "no-existe"), state_dir=tmp_path / "s")
    assert json.loads(tool(executor, "desktop_status").invoke({}))["code"] == "NOT_INSTALLED"
    broken = tmp_path / "broken"
    broken.write_text("#!/bin/sh\necho no-json\nexit 3\n")
    broken.chmod(0o755)
    executor = DesktopExecutor(executable=str(broken), state_dir=tmp_path / "s")
    executor.begin_task()
    result = json.loads(tool(executor, "desktop_click").invoke({"ref": "@s:e1"}))
    assert result["code"] == "CLI_OUTPUT" and result["retry"] == "unknown"
    assert executor.delivered_effects()[0]["delivery"] == "delivery_uncertain"


def test_error_rendering_without_details_and_output_limit():
    text = render_error({"ok": False, "error": {"code": "NUEVO", "message": "m"}})
    assert json.loads(text)["next"].startswith("Observa")
    long = "\n".join(f"line {i}" for i in range(2000))
    limited = limit_text(long, 600)
    assert len(limited) <= 600 and "líneas omitidas" in limited


# -- agente ------------------------------------------------------------------------------

class ScriptedModel(BaseChatModel):
    responses: list[AIMessage]
    calls: list = Field(default_factory=list)

    @property
    def _llm_type(self):
        return "offline-desktop"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        index = len(self.calls)
        self.calls.append(deepcopy(messages))
        return ChatResult(generations=[ChatGeneration(message=self.responses[index].model_copy(deep=True))])


def test_agent_marks_external_effect_when_failing_after_delivered_click(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-not-a-real-key")
    from agents import DesktopAgent

    cli.respond(click={"ok": True, "data": {"action": "click",
                       "disposition": {"delivery": "delivered_unverified", "retry": "unsafe"}}})
    executor = make(cli, tmp_path)
    failure = {"__rpa_failure__": {"message": "No apareció la confirmación", "evidence": {"x": 1}}}
    model = ScriptedModel(responses=[
        AIMessage(content="", tool_calls=[{"id": "1", "name": "desktop_click", "args": {"ref": f"@{SID}:e2"}}]),
        AIMessage(content=json.dumps(failure, ensure_ascii=False))])
    agent = DesktopAgent.build_desktop_agent(model=model, executor=executor)
    executor.begin_task()
    result = agent.invoke({"messages": [{"role": "user", "content": "Guarda el documento"}]})
    marked = json.loads(DesktopAgent.mark_external_effects(DesktopAgent._content(result),
                                                           executor.delivered_effects()))
    assert marked["__rpa_failure__"]["external_effect"] is True
    assert marked["__rpa_failure__"]["evidence"]["x"] == 1
    assert marked["__rpa_failure__"]["evidence"]["desktop_actions"][0]["tool"] == "desktop_click"
    # Sin efectos entregados o con éxito, la respuesta no cambia.
    assert DesktopAgent.mark_external_effects(json.dumps(failure), []) == json.dumps(failure)
    assert DesktopAgent.mark_external_effects('{"ok": true}', [{"tool": "x"}]) == '{"ok": true}'
    assert DesktopAgent.mark_external_effects(failure, [{"tool": "x"}])["__rpa_failure__"]["external_effect"]


def test_agent_registry_and_runtime_settings(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-not-a-real-key")
    from agents import DesktopAgent
    from agents.utils.base import registry

    entry = next(e for e in registry.get_catalog() if e["agent_id"] == "desktop")
    assert any(c.startswith("desktop_snapshot:") for c in entry["capabilities"])
    with pytest.raises(ValueError, match="desconocidas"):
        DesktopAgent._runtime({"configurable": {"desktop": {"headed": True}}})


def test_templates_only_use_flags_the_installed_cli_accepts():
    """A tool whose flag the CLI rejects always fails; check every template against --help."""
    import re
    import shutil
    import subprocess
    import pytest
    from toolset.desktop.catalog import CATALOG
    if shutil.which("agent-desktop") is None:
        pytest.skip("agent-desktop no instalado")
    problems = []
    for specs in CATALOG.values():
        for spec in specs:
            words = [w for w in spec.command if not w.startswith(("{", "--"))]
            flags = set(re.findall(r"\{\??(--[a-z-]+)", " ".join(spec.command)))
            flags |= {w for w in spec.command if w.startswith("--")}
            text = subprocess.run(["agent-desktop", *words, "--help"], capture_output=True, text=True).stdout
            missing = sorted(flag for flag in flags if flag not in text)
            if "Usage" not in text or missing:
                problems.append((spec.name, missing))
    assert problems == []


def test_focus_errors_point_to_the_semantic_path():
    import json as _json
    from toolset.desktop.output import render_error
    out = _json.loads(render_error({"error": {
        "code": "ACTION_FAILED", "message": "The named window does not hold keyboard focus; no key was sent",
        "suggestion": "Bring the named window to the front yourself, or tell the user",
        "details": {"cause": "exact_window_focus_unconfirmed"}}}))
    assert "suggestion" not in out and "desktop_set_value" in out["next"]
