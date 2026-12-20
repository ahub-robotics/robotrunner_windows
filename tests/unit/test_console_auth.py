"""Peticiones de Robot Console sin cabecera Authorization (@require_console_or_token)."""
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

import api.auth as auth


@pytest.fixture
def server():
    s = MagicMock()
    s.token = "console_token"
    s.url = "console.example"
    s.http_protocol = "https://"
    s.machine_id = "MACHINE1"
    s.license_key = "LICENSE1"
    s.execution_id = None
    return s


@pytest.fixture
def client():
    auth._confirmed_executions.clear()
    app = Flask(__name__)

    for path, methods in (("/run", ["POST"]), ("/stop", ["GET"]), ("/status", ["GET"]),
                          ("/execution", ["GET"]), ("/pause", ["GET"]), ("/block", ["GET"])):
        def view():
            return {"ok": True}
        view.__name__ = path.strip("/")
        app.route(path, methods=methods)(auth.require_console_or_token(view))
    return app.test_client()


def _console(machine="MACHINE1", status_code=200):
    response = MagicMock(status_code=status_code)
    response.json.return_value = {"ExecutionId": "EX1", "Machine": machine}
    return response


def test_header_token_still_works(client, server):
    with patch("api.auth.get_server", return_value=server):
        assert client.get("/stop", headers={"Authorization": "Bearer console_token"}).status_code == 200
        assert client.get("/stop", headers={"Authorization": "otro"}).status_code == 403


def test_run_confirmed_by_console(client, server):
    with patch("api.auth.get_server", return_value=server), \
            patch("api.auth.requests.get", return_value=_console()) as get:
        response = client.post("/run", json={"execution": "EX1", "robot": "R1", "token": "git"})
    assert response.status_code == 200
    url = get.call_args.args[0]
    assert url == "https://console.example/api/executions/EX1/"
    assert get.call_args.kwargs["headers"] == {"Authorization": "Token console_token"}


def test_run_for_other_machine_or_unknown_is_rejected(client, server):
    with patch("api.auth.get_server", return_value=server):
        with patch("api.auth.requests.get", return_value=_console(machine="OTRA")):
            assert client.post("/run", json={"execution": "EX1"}).status_code == 401
        with patch("api.auth.requests.get", return_value=_console(status_code=404)):
            assert client.post("/run", json={"execution": "EX2"}).status_code == 401
        assert client.post("/run", json={"robot": "R1"}).status_code == 401


def test_status_uses_machine_credentials(client, server):
    with patch("api.auth.get_server", return_value=server):
        assert client.get("/status?machine_id=MACHINE1&license_key=LICENSE1").status_code == 200
        assert client.get("/status?machine_id=MACHINE1&license_key=MAL").status_code == 401
        assert client.get("/status").status_code == 401


def test_stop_and_execution_use_query_id(client, server):
    with patch("api.auth.get_server", return_value=server), \
            patch("api.auth.requests.get", return_value=_console()):
        assert client.get("/stop?id=EX1").status_code == 200
        assert client.get("/execution?id=EX1").status_code == 200


def test_pause_needs_a_confirmed_current_execution(client, server):
    with patch("api.auth.get_server", return_value=server):
        assert client.get("/pause").status_code == 401
        server.execution_id = "EX1"
        with patch("api.auth.requests.get", return_value=_console()):
            assert client.get("/pause").status_code == 200


def test_block_without_id_is_allowed(client, server):
    with patch("api.auth.get_server", return_value=server):
        assert client.get("/block").status_code == 200
