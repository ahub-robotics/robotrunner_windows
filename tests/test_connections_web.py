"""Conexiones en la web: solo nombres de claves, formulario local y origen restringido."""
from __future__ import annotations

from fastapi.testclient import TestClient

import scripts.keys_form as keys_form
from webapp import connections
from webapp.server import app


def test_listing_never_returns_values(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('TELEGRAM_BOT_TOKEN="valor-secreto-123456"\nOTRA=1\n')
    monkeypatch.setattr(connections, "ENV", env)
    rows = TestClient(app).get("/api/connections").json()
    telegram = next(r for r in rows if r["id"] == "telegram")
    assert telegram["configured"] and "valor-secreto" not in str(rows)


def test_foreign_origin_is_rejected(monkeypatch):
    opened = []
    monkeypatch.setattr(connections, "open_form", lambda group: opened.append(group))
    client = TestClient(app)
    assert client.post("/api/connections/slack/form", headers={"origin": "https://otra.web"}).status_code == 403
    assert client.post("/api/connections/slack/form", headers={"origin": "http://127.0.0.1:8765"}).status_code == 200
    assert opened == ["slack"]


def test_write_env_keeps_other_lines(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('A="1"\nTELEGRAM_DEFAULT_CHAT_ID="1"\n')
    monkeypatch.setattr(keys_form, "ENV", env)
    keys_form.write_env({"TELEGRAM_DEFAULT_CHAT_ID": "555", "SLACK_DEFAULT_CHANNEL": "#avisos"})
    text = env.read_text()
    assert 'A="1"' in text and 'TELEGRAM_DEFAULT_CHAT_ID="555"' in text and 'SLACK_DEFAULT_CHANNEL="#avisos"' in text
    assert oct(env.stat().st_mode)[-3:] == "600"
    assert not keys_form.valid('con"comillas') and keys_form.valid("xoxb-123-abc")
