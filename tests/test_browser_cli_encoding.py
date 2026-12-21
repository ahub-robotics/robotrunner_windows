"""agent-browser escribe UTF-8: la salida se decodifica como UTF-8 en cualquier plataforma."""
import json
import subprocess
import sys

from toolset.browser.output import format_cli_output


def test_format_cli_output_treats_none_as_empty():
    reply = json.loads(format_cli_output(None, None, 1, 1000))  # antes: AttributeError en stdout.strip()
    assert reply["ok"] is False and reply["stderr"] == ""


def test_executor_decodes_utf8_whatever_the_locale(monkeypatch, tmp_path):
    from toolset.browser import executor as module

    text = "Valencia · ★★★★ — 4 estrellas ✓ ž 東京"  # ★ ✓ ž 東 no existen en cp1252
    fake = tmp_path / "fake_agent_browser.py"
    fake.write_text("import sys, json\nsys.stdout.buffer.write(json.dumps({'ok': True, 'data': %r},"
                    " ensure_ascii=False).encode('utf-8'))\n" % text, encoding="utf-8")
    seen = {}
    real_run = subprocess.run

    def run(command, **kwargs):
        seen.update(kwargs)
        return real_run([sys.executable, str(fake)], **kwargs)

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setenv("RPA_CHROME_AUTOLAUNCH", "0")
    executor = module.BrowserExecutor.__new__(module.BrowserExecutor)
    executor.__dict__.update(executable="agent-browser", session="s", allowed_domains=None, extra_global_args=[],
                             timeout=30, max_output=100000, _chrome_ready=True)
    executor._transaction_state = type("S", (), {})()
    reply = json.loads(executor._run(["get", "title"]))
    assert seen["encoding"] == "utf-8" and seen["errors"] == "replace"
    assert text in reply["stdout"]
