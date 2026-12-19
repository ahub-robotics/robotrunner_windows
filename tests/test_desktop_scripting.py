"""Document save/close by app scripting: quoting and explicit errors."""
import json
import subprocess

import toolset.desktop.scripting as scripting


def test_quotes_names_and_reports_timeouts(monkeypatch):
    seen = {}

    def fake_run(args, **kwargs):
        seen["script"] = args[2]
        raise subprocess.TimeoutExpired(args, 15)

    monkeypatch.setattr(scripting.sys, "platform", "darwin")
    monkeypatch.setattr(scripting.subprocess, "run", fake_run)
    out = json.loads(scripting.save_document.invoke({"app": "TextEdit", "document": 'a"b.txt'}))
    assert out["ok"] is False and "desktop_close_app" in out["error"]
    assert '"a\\"b.txt"' in seen["script"]
