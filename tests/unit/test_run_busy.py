"""POST /run rechaza con 409 mientras hay otra ejecución en marcha."""
import json
from unittest.mock import MagicMock, patch

import pytest

flask = pytest.importorskip("flask")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ROBOT_RUNNER_LOCK_DIR", str(tmp_path))
    from api.rest.execution import rest_execution_bp
    app = flask.Flask("t")
    app.register_blueprint(rest_execution_bp)
    return app.test_client()


def test_run_is_refused_while_another_execution_holds_the_machine(client):
    from executors import execution_lock
    server = MagicMock(token="tok")
    delay = MagicMock()
    with patch("api.rest.execution.get_server", return_value=server), \
            patch("api.auth.get_server", return_value=server), \
            patch("executors.tasks.run_robot_task.delay", delay), \
            execution_lock.hold("EX_RUNNING"):
        response = client.post("/run", data=json.dumps({"execution_id": "EX_NEW"}),
                               content_type="application/json", headers={"Authorization": "Bearer tok"})
    assert response.status_code == 409
    assert response.json == {"message": "busy", "running_execution_id": "EX_RUNNING", "execution_id": "EX_NEW"}
    delay.assert_not_called()
    server.change_status.assert_not_called()  # la ejecución en marcha sigue con su estado
