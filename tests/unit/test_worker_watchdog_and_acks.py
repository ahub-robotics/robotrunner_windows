"""Worker que deja de consumir, tarea de robot confirmada al recibirla y log sin secretos."""
import pytest


def _watchdog(states, alive=True):
    from shared.celery_app.worker import CeleryWorkerWatchdog
    calls = {'restart': 0}
    it = iter(states)
    t = [0.0]
    wd = CeleryWorkerWatchdog(check=lambda: next(it), restart=lambda: calls.__setitem__('restart', calls['restart'] + 1),
                              is_alive=lambda: alive, log=lambda m: None, failures_before_restart=2,
                              cooldown=300, clock=lambda: t[0])
    return wd, calls, t


def test_watchdog_restarts_after_two_checks_without_consumers():
    wd, calls, _ = _watchdog([(4, 0), (4, 0)])
    assert wd.check_once() is False
    assert wd.check_once() is True
    assert calls['restart'] == 1


def test_watchdog_leaves_healthy_worker_alone():
    wd, calls, _ = _watchdog([(0, 1), (3, 1), (0, 1)])
    for _ in range(3):
        assert wd.check_once() is False
    assert calls['restart'] == 0


def test_watchdog_resets_count_when_consumer_comes_back():
    wd, calls, _ = _watchdog([(1, 0), (0, 1), (1, 0)])
    for _ in range(3):
        wd.check_once()
    assert calls['restart'] == 0


def test_watchdog_respects_cooldown():
    wd, calls, t = _watchdog([(1, 0)] * 6)
    wd.check_once(); wd.check_once()
    assert calls['restart'] == 1
    t[0] = 100.0
    wd.check_once(); wd.check_once()
    assert calls['restart'] == 1
    t[0] = 400.0
    wd.check_once(); wd.check_once()
    assert calls['restart'] == 2


def test_watchdog_restarts_dead_thread_even_with_consumers():
    wd, calls, _ = _watchdog([(0, 1), (0, 1)], alive=False)
    wd.check_once(); wd.check_once()
    assert calls['restart'] == 1


def test_watchdog_survives_broker_errors():
    from shared.celery_app.worker import CeleryWorkerWatchdog

    def boom():
        raise ConnectionError('broker caído')
    wd = CeleryWorkerWatchdog(check=boom, restart=lambda: pytest.fail('no debe reiniciar'),
                              is_alive=lambda: True, log=lambda m: None)
    assert wd.check_once() is False


def test_robot_task_is_acked_on_receipt():
    from executors.tasks import run_robot_task
    assert run_robot_task.acks_late is False
    assert run_robot_task.reject_on_worker_lost is False


def test_request_log_masks_tokens_and_passwords():
    from api.rest.execution import mask_secrets
    data = {'token': 'gho_' + 'A' * 36, 'robot': 'R1', 'params': {'password': 'x-y-z', 'q': 'hola'}}
    text = mask_secrets(data)
    assert 'gho_' not in text and 'x-y-z' not in text
    assert "'robot': 'R1'" in text and "'q': 'hola'" in text
    assert 'license_key=***' in mask_secrets('GET /status?machine_id=M1&license_key=ABC123DEF')
    assert 'ghp_' not in mask_secrets('url https://ghp_' + 'b' * 36 + '@github.com/x')
    assert mask_secrets('Authorization: Token abcdefghijklmnop').count('abcdefghijklmnop') == 0


def test_log_to_file_writes_masked(tmp_path, monkeypatch):
    import api.rest.execution as ex
    log = tmp_path / 'requests.log'
    monkeypatch.setattr(ex, 'REQUEST_LOG_FILE', log)
    ex.log_to_file("[ENDPOINT /run] Datos recibidos: {'token': 'gho_" + 'Q' * 36 + "'}")
    assert 'gho_' not in log.read_text() and "'token': '***'" in log.read_text()
