"""Per-user / per-session locking, stale recovery and state persistence."""
from __future__ import annotations

import json
import os
import time

import pytest

from models.errors import SessionAlreadyInUseError
from models.execution import ExecutionState, ExecutionStatus
from service.locks import LockInfo, LockManager
from service.state_store import ExecutionStateStore

pytestmark = pytest.mark.unit


@pytest.fixture
def lock_manager(tmp_path) -> LockManager:
    return LockManager(str(tmp_path / "locks"), stale_lock_seconds=0.0)


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------
def test_user_lock_blocks_a_second_execution(lock_manager):
    key = lock_manager.user_key("srv\\robot01")

    with lock_manager.acquire(key, execution_id="exec-1"):
        with pytest.raises(SessionAlreadyInUseError) as info:
            with lock_manager.acquire(key, execution_id="exec-2"):
                pass

    assert "exec-1" in str(info.value.details.get("held_by_execution", ""))


def test_lock_is_released_after_the_context(lock_manager):
    key = lock_manager.user_key("srv\\robot01")

    with lock_manager.acquire(key, execution_id="exec-1"):
        pass
    with lock_manager.acquire(key, execution_id="exec-2"):
        pass  # must not raise


def test_lock_is_released_even_when_the_body_raises(lock_manager):
    key = lock_manager.user_key("srv\\robot01")

    with pytest.raises(RuntimeError):
        with lock_manager.acquire(key, execution_id="exec-1"):
            raise RuntimeError("boom")

    with lock_manager.acquire(key, execution_id="exec-2"):
        pass


def test_different_users_do_not_block_each_other(lock_manager):
    with lock_manager.acquire(lock_manager.user_key("srv\\robot01"),
                              execution_id="e1"):
        with lock_manager.acquire(lock_manager.user_key("srv\\robot02"),
                                  execution_id="e2"):
            pass  # must not raise


def test_session_lock_is_independent_of_the_user_lock(lock_manager):
    with lock_manager.acquire(lock_manager.user_key("srv\\robot01"),
                              execution_id="e1"):
        with lock_manager.acquire(lock_manager.session_key(3), execution_id="e1"):
            with pytest.raises(SessionAlreadyInUseError):
                with lock_manager.acquire(lock_manager.session_key(3),
                                          execution_id="e2"):
                    pass


def test_user_key_is_case_insensitive(lock_manager):
    assert lock_manager.user_key("SRV\\Robot01") == lock_manager.user_key(
        "srv\\robot01"
    )


def test_lock_file_records_the_owner(lock_manager, tmp_path):
    key = lock_manager.user_key("srv\\robot01")

    with lock_manager.acquire(key, execution_id="exec-9"):
        info = lock_manager.read(key)
        assert info is not None
        assert info.owner_pid == os.getpid()
        assert info.execution_id == "exec-9"

    assert lock_manager.read(key) is None


# ---------------------------------------------------------------------------
# Stale recovery
# ---------------------------------------------------------------------------
def test_a_lock_from_a_dead_process_is_reclaimed(tmp_path):
    directory = tmp_path / "locks"
    manager = LockManager(str(directory), stale_lock_seconds=0.0)
    key = manager.user_key("srv\\robot01")

    # Simulate a crash: a lock file owned by a PID that cannot exist.
    stale = LockInfo(key=key, owner_pid=2 ** 31 - 1, execution_id="dead",
                     acquired_at=time.time() - 3600, boot_id=manager._boot_id)
    directory.mkdir(parents=True, exist_ok=True)
    with open(manager._path(key), "w", encoding="utf-8") as handle:
        json.dump(stale.to_dict(), handle)

    assert manager.recover_stale_locks() == [key]
    assert manager.read(key) is None
    with manager.acquire(key, execution_id="fresh"):
        pass


def test_a_lock_from_a_previous_boot_is_reclaimed(tmp_path):
    manager = LockManager(str(tmp_path / "locks"), stale_lock_seconds=9999)
    info = LockInfo(key="user::x", owner_pid=os.getpid(),
                    execution_id="old", acquired_at=time.time(),
                    boot_id=manager._boot_id - 10_000)

    assert info.is_stale(current_boot_id=manager._boot_id, stale_after=9999) is True


def test_a_live_owner_is_never_considered_stale(tmp_path):
    manager = LockManager(str(tmp_path / "locks"), stale_lock_seconds=0.0)
    info = LockInfo(key="user::x", owner_pid=os.getpid(), execution_id="live",
                    acquired_at=time.time() - 10_000, boot_id=manager._boot_id)

    assert info.is_stale(current_boot_id=manager._boot_id, stale_after=0.0) is False


def test_a_dead_owner_within_the_grace_period_is_not_yet_stale(tmp_path):
    manager = LockManager(str(tmp_path / "locks"), stale_lock_seconds=300)
    info = LockInfo(key="user::x", owner_pid=2 ** 31 - 1, execution_id="new",
                    acquired_at=time.time(), boot_id=manager._boot_id)

    assert info.is_stale(current_boot_id=manager._boot_id, stale_after=300) is False


def test_a_corrupt_lock_file_is_treated_as_free(lock_manager, tmp_path):
    key = lock_manager.user_key("srv\\robot01")
    os.makedirs(os.path.dirname(lock_manager._path(key)), exist_ok=True)
    with open(lock_manager._path(key), "w", encoding="utf-8") as handle:
        handle.write("{not json")

    assert lock_manager.read(key) is None


def test_locks_from_another_live_process_are_not_removed(tmp_path):
    """Never delete a lock whose owner is alive -- that is our own PID here."""
    manager = LockManager(str(tmp_path / "locks"), stale_lock_seconds=0.0)
    key = manager.user_key("srv\\robot01")

    with manager.acquire(key, execution_id="mine"):
        assert manager.recover_stale_locks() == []
        assert manager.read(key) is not None


# ---------------------------------------------------------------------------
# State store
# ---------------------------------------------------------------------------
@pytest.fixture
def store(tmp_path) -> ExecutionStateStore:
    return ExecutionStateStore(str(tmp_path / "state"), retention_seconds=3600)


def _state(execution_id="exec-1", status=ExecutionStatus.RUNNING) -> ExecutionState:
    state = ExecutionState(
        execution_id=execution_id, user_key="srv\\robot01",
        masked_user="SRV\\ro***1",
    )
    state.touch(status)
    state.session_id = 3
    state.freerdp_pid = 111
    state.executor_pid = 222
    return state


def test_state_round_trip(store):
    store.save(_state())

    loaded = store.load("exec-1")
    assert loaded is not None
    assert loaded.status is ExecutionStatus.RUNNING
    assert loaded.session_id == 3
    assert loaded.masked_user == "SRV\\ro***1"


def test_persisted_state_contains_no_secrets_or_command(store, tmp_path):
    store.save(_state())
    path = os.path.join(store.directory, "exec-1.json")

    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)

    assert "command" not in payload
    assert "arguments" not in payload
    assert "password" not in json.dumps(payload).lower()
    # Only the masked user is stored.
    assert payload["user"] == "SRV\\ro***1"


def test_load_all_and_delete(store):
    store.save(_state("a"))
    store.save(_state("b"))

    assert {s.execution_id for s in store.load_all()} == {"a", "b"}
    assert store.delete("a") is True
    assert store.delete("a") is False
    assert {s.execution_id for s in store.load_all()} == {"b"}


def test_mark_interrupted_flags_non_terminal_records(store):
    store.save(_state("running-one", ExecutionStatus.RUNNING))
    done = _state("done-one", ExecutionStatus.COMPLETED)
    store.save(done)

    interrupted = store.mark_interrupted()

    assert [s.execution_id for s in interrupted] == ["running-one"]
    reloaded = store.load("running-one")
    assert reloaded.status is ExecutionStatus.FAILED
    assert reloaded.error_code == "service_restarted"
    # A finished execution is left untouched.
    assert store.load("done-one").status is ExecutionStatus.COMPLETED


def test_purge_expired_only_removes_old_terminal_records(store):
    old = _state("old", ExecutionStatus.COMPLETED)
    old.finished_at = time.time() - 10_000
    store.save(old)
    recent = _state("recent", ExecutionStatus.COMPLETED)
    store.save(recent)
    running = _state("running", ExecutionStatus.RUNNING)
    store.save(running)

    assert store.purge_expired() == 1
    assert {s.execution_id for s in store.load_all()} == {"recent", "running"}


def test_missing_record_returns_none(store):
    assert store.load("nope") is None


def test_corrupt_record_does_not_break_load_all(store):
    store.save(_state("good"))
    with open(os.path.join(store.directory, "bad.json"), "w",
              encoding="utf-8") as handle:
        handle.write("{broken")

    assert [s.execution_id for s in store.load_all()] == ["good"]
