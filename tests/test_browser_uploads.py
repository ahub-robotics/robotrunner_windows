"""Verified upload regression tests; no real selection or remote service."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from toolset.browser import uploads


CSV = b"ID,DueDate,InvoiceNo\r\nitem-1,24-11-2026,12345\r\n"
SHA = hashlib.sha256(CSV).hexdigest()
REAL_ASSERT_STATE = uploads._assert_upload_state


def envelope(data=None):
    return json.dumps({"ok": True, "exit_code": 0,
                       "stdout": json.dumps({"success": True, "data": data or {"uploaded": True}})})


class Browser:
    timeout = 90
    session = "verified-upload-tests"

    def __init__(self):
        self.calls = []
        self.payloads = []
        self.timeouts = []
        self.inside = False
        self.response = envelope()
        self.on_run = None
        self.on_lock = None

    @contextmanager
    def transaction(self, **kwargs):
        previous = self.inside
        self.inside = True
        try:
            if self.on_lock and not previous:
                self.on_lock()
            yield
        finally:
            self.inside = previous

    def run(self, argv):
        assert self.inside
        self.calls.append(argv)
        self.timeouts.append(self.timeout)
        self.payloads.append(Path(argv[2]).read_bytes())
        if self.on_run:
            self.on_run(argv)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.fixture
def setup(tmp_path, monkeypatch):
    source = tmp_path / "result.csv"
    source.write_bytes(CSV)
    stages = tmp_path / "snapshots"
    stages.mkdir()
    original_mkdtemp = uploads.tempfile.mkdtemp
    monkeypatch.setattr(uploads.tempfile, "mkdtemp",
                        lambda **kwargs: original_mkdtemp(dir=stages, **kwargs))
    guard = Mock()
    monkeypatch.setattr(uploads, "_assert_upload_state", guard)
    return Browser(), source, stages, guard


def invoke(browser, source, **kwargs):
    return json.loads(uploads.verified_upload(browser, selector="input[type=file]", path=str(source),
                                             expected_sha256=kwargs.pop("expected_sha256", SHA), **kwargs))


def assert_no_selection(result, browser, stages):
    assert result["ok"] is False
    assert result["data"]["selection_dispatched"] is False
    assert result["data"]["selection_confirmed"] is False
    assert result["data"]["application_verified"] is False
    assert not browser.calls
    assert not list(stages.iterdir())


def test_verified_snapshot_is_selected_once_and_retained_for_delayed_reads(setup):
    browser, source, stages, guard = setup
    result = invoke(browser, source, guard_id="guard-123")
    assert result["ok"] is True
    data = result["data"]
    selected = Path(data["upload_path"])
    assert browser.calls == [["upload", "input[type=file]", str(selected)]]
    assert selected != source and selected.name == source.name
    assert selected.parent.parent == stages
    assert selected.read_bytes() == CSV and browser.payloads == [CSV]
    assert stat.S_IMODE(selected.stat().st_mode) == stat.S_IRUSR
    assert stat.S_IMODE(selected.parent.stat().st_mode) == 0o700
    assert data["source_path"] == str(source)
    assert data["sha256"] == SHA and data["bytes"] == len(CSV)
    assert data["local_verified"] is True
    assert data["selection_dispatched"] is True and data["selection_confirmed"] is True
    assert data["application_verified"] is False
    assert data["guard_id"] == "guard-123"
    assert data["retained_directory"] == str(selected.parent)
    assert "asynchronously" in data["retention_reason"]
    assert guard.call_count == 2
    assert all(call.args[:2] == (browser, "guard-123") for call in guard.call_args_list)
    assert browser.timeout == 90
    assert source.read_bytes() == CSV


def test_accepts_uppercase_digest_without_changing_file_bytes(setup):
    browser, source, _, _ = setup
    result = invoke(browser, source, expected_sha256=SHA.upper())
    assert result["ok"] is True and result["data"]["sha256"] == SHA
    assert browser.payloads == [CSV]


def test_same_basename_and_unicode_are_preserved(setup):
    browser, source, _, _ = setup
    renamed = source.with_name("informe á final.csv")
    source.rename(renamed)
    result = invoke(browser, renamed)
    assert result["ok"] is True
    assert Path(browser.calls[0][2]).name == renamed.name


def test_hash_mismatch_stops_before_selection_and_removes_snapshot(setup):
    browser, source, stages, _ = setup
    result = invoke(browser, source, expected_sha256="0" * 64)
    assert_no_selection(result, browser, stages)
    assert "does not match" in result["error"]
    assert source.read_bytes() == CSV


@pytest.mark.parametrize("digest", ["/tmp/result.csv", "a" * 63, "z" * 64, "", " " + SHA, None])
def test_path_or_invalid_digest_never_reaches_browser(setup, digest):
    browser, source, stages, guard = setup
    result = invoke(browser, source, expected_sha256=digest)
    assert_no_selection(result, browser, stages)
    assert "expected_sha256" in result["error"]
    guard.assert_not_called()


def test_tool_schema_requires_actual_digest(setup):
    browser, source, _, _ = setup
    tool = uploads.make_verified_upload_tool(browser)
    schema = tool.args_schema.model_json_schema()
    assert {"selector", "path", "expected_sha256"} <= set(schema["required"])
    with pytest.raises(ValidationError):
        tool.invoke({"selector": "#csv", "path": str(source), "expected_sha256": str(source)})
    assert browser.calls == []


@pytest.mark.parametrize("kind", ["missing", "directory", "symlink", "fifo"])
def test_requires_existing_regular_file_without_symlink(setup, kind):
    browser, source, stages, _ = setup
    candidate = source.with_name("candidate.csv")
    if kind == "directory":
        candidate.mkdir()
    elif kind == "symlink":
        candidate.symlink_to(source)
    elif kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO unavailable")
        os.mkfifo(candidate)
    result = invoke(browser, candidate)
    assert_no_selection(result, browser, stages)
    assert source.read_bytes() == CSV


def test_file_size_limit_fails_before_selection(setup):
    browser, source, stages, _ = setup
    result = invoke(browser, source, max_bytes=len(CSV) - 1)
    assert_no_selection(result, browser, stages)
    assert "max_bytes" in result["error"]


def test_changed_source_during_copy_is_rejected(setup, monkeypatch):
    browser, source, stages, _ = setup
    actual_sha256 = hashlib.sha256

    class MutatingDigest:
        def __init__(self):
            self.digest = actual_sha256()

        def update(self, body):
            self.digest.update(body)
            source.write_bytes(b"changed while copying")

        def hexdigest(self):
            return self.digest.hexdigest()

    monkeypatch.setattr(uploads.hashlib, "sha256", MutatingDigest)
    result = invoke(browser, source)
    assert_no_selection(result, browser, stages)
    assert "changed during verification" in result["error"]


def test_replaced_source_during_copy_is_rejected(setup, monkeypatch):
    browser, source, stages, _ = setup
    actual_sha256 = hashlib.sha256

    class ReplacingDigest:
        def __init__(self):
            self.digest = actual_sha256()

        def update(self, body):
            self.digest.update(body)
            replacement = source.with_suffix(".new")
            replacement.write_bytes(CSV)
            replacement.replace(source)

        def hexdigest(self):
            return self.digest.hexdigest()

    monkeypatch.setattr(uploads.hashlib, "sha256", ReplacingDigest)
    result = invoke(browser, source)
    assert_no_selection(result, browser, stages)
    assert "changed during verification" in result["error"]


def test_later_original_mutation_cannot_change_selected_verified_snapshot(setup):
    browser, source, _, _ = setup

    def change_original(argv):
        source.write_bytes(b"new contents after validation")
        assert Path(argv[2]).read_bytes() == CSV

    browser.on_run = change_original
    result = invoke(browser, source)
    assert result["ok"] is True and result["data"]["sha256"] == SHA
    assert Path(result["data"]["upload_path"]).read_bytes() == CSV
    assert source.read_bytes() != CSV


@pytest.mark.parametrize("failure", [
    TimeoutError("upload reply timed out"),
    json.dumps({"ok": False, "error": "Browser command failed"}),
    json.dumps({"ok": True, "exit_code": 0, "stdout": "not JSON"}),
    json.dumps({"ok": True, "truncated": True, "stdout": "{}"}),
])
def test_uncertain_selection_is_not_retried_or_cleaned_up(setup, failure):
    browser, source, _, _ = setup
    browser.response = failure
    result = invoke(browser, source, timeout_seconds=5)
    assert result["ok"] is False
    data = result["data"]
    assert data["selection_dispatched"] is True
    assert data["selection_confirmed"] is False
    assert data["local_verified"] is True
    assert data["application_verified"] is False
    assert "do not select or submit again" in data["recovery"]
    assert len(browser.calls) == 1
    assert Path(data["upload_path"]).read_bytes() == CSV
    assert browser.timeout == 90 and browser.timeouts[0] <= 5


@pytest.mark.parametrize("which_check", [1, 2])
def test_state_guard_failure_never_selects_file(setup, which_check):
    browser, source, stages, guard = setup
    guard.side_effect = ([uploads.UploadError("Protected document changed")] if which_check == 1
                         else [None, uploads.UploadError("Protected document changed")])
    result = invoke(browser, source, guard_id="guard-123")
    assert_no_selection(result, browser, stages)
    assert "Protected document changed" in result["error"]
    assert browser.timeout == 90


def test_real_guard_helper_allows_unguarded_session(setup, monkeypatch):
    browser, source, _, _ = setup
    monkeypatch.setattr(uploads, "_assert_upload_state", REAL_ASSERT_STATE)
    result = invoke(browser, source)
    assert result["ok"] is True and len(browser.calls) == 1


def test_real_guard_helper_rejects_unknown_explicit_guard_before_staging(setup, monkeypatch):
    browser, source, stages, _ = setup
    monkeypatch.setattr(uploads, "_assert_upload_state", REAL_ASSERT_STATE)
    result = invoke(browser, source, guard_id="unknown-guard")
    assert_no_selection(result, browser, stages)
    assert "guard" in result["error"].lower()


@pytest.mark.parametrize("source_path", ["/", "/tmp/.."])
def test_directory_root_does_not_allocate_or_leak_snapshot(setup, source_path):
    browser, _, stages, guard = setup
    result = invoke(browser, source_path)
    assert_no_selection(result, browser, stages)
    guard.assert_not_called()


def test_deadline_spent_waiting_for_lock_prevents_all_preparation(setup, monkeypatch):
    browser, source, stages, guard = setup
    clock = [0.0]
    monkeypatch.setattr(uploads.time, "monotonic", lambda: clock[0])
    browser.on_lock = lambda: clock.__setitem__(0, 2.0)
    result = invoke(browser, source, timeout_seconds=1)
    assert_no_selection(result, browser, stages)
    guard.assert_not_called()


def test_deadline_spent_in_snapshot_prevents_selection(setup, monkeypatch):
    browser, source, stages, _ = setup
    clock = [0.0]
    monkeypatch.setattr(uploads.time, "monotonic", lambda: clock[0])
    original_snapshot = uploads._snapshot

    def delayed_snapshot(*args, **kwargs):
        result = original_snapshot(*args, **kwargs)
        clock[0] = 2.0
        return result

    monkeypatch.setattr(uploads, "_snapshot", delayed_snapshot)
    result = invoke(browser, source, timeout_seconds=1)
    assert_no_selection(result, browser, stages)


def test_cli_receives_only_remaining_budget_and_timeout_setting_is_restored(setup, monkeypatch):
    browser, source, _, _ = setup
    clock = [0.0]
    monkeypatch.setattr(uploads.time, "monotonic", lambda: clock[0])
    original_snapshot = uploads._snapshot

    def delayed_snapshot(*args, **kwargs):
        result = original_snapshot(*args, **kwargs)
        clock[0] = 2.0
        return result

    monkeypatch.setattr(uploads, "_snapshot", delayed_snapshot)
    result = invoke(browser, source, timeout_seconds=5)
    assert result["ok"] is True
    assert browser.timeouts == [3.0] and browser.timeout == 90


def test_late_cli_reply_keeps_verified_snapshot_and_reports_known_selection(setup, monkeypatch):
    browser, source, _, _ = setup
    clock = [0.0]
    monkeypatch.setattr(uploads.time, "monotonic", lambda: clock[0])
    browser.on_run = lambda argv: clock.__setitem__(0, 2.0)
    result = invoke(browser, source, timeout_seconds=1)
    assert result["ok"] is False
    assert result["data"]["selection_dispatched"] is True
    assert result["data"]["selection_confirmed"] is True
    assert Path(result["data"]["upload_path"]).read_bytes() == CSV
    assert len(browser.calls) == 1


def test_cleanup_failure_does_not_hide_original_hash_error(setup, monkeypatch):
    browser, source, stages, _ = setup
    original_unlink = Path.unlink

    def fail_snapshot_unlink(path, **kwargs):
        if path.parent.parent == stages:
            raise PermissionError("cleanup failed")
        return original_unlink(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_snapshot_unlink)
    result = invoke(browser, source, expected_sha256="0" * 64)
    assert result["ok"] is False and "does not match" in result["error"]
    assert result["data"]["selection_dispatched"] is False
    assert result["data"]["cleanup_warnings"]
    assert Path(result["data"]["retained_directory"]).is_dir()
    assert browser.calls == []


FOREGROUND_BLOCKED = json.dumps({
    "ok": False,
    "error": "The session's tab is hidden behind another tab and could not be brought to the "
             "foreground; the action was not dispatched",
    "technical_error": {"code": "tab_not_foreground", "scope": "item", "action": "observe"},
    "dispatch_evidence": {"version": 1, "state": "not_dispatched",
                          "stage": "foreground_preflight", "command": "upload"},
})


def test_foreground_refusal_is_not_reported_as_a_dispatched_selection(setup):
    # Regression (run 0e0e331e, 2026-11-26): a hidden tab blocked the upload,
    # yet selection_dispatched=true prevented any later retry.
    browser, source, stages, _ = setup
    browser.response = FOREGROUND_BLOCKED
    result = invoke(browser, source)
    assert result["ok"] is False and "not dispatched" in result["error"]
    assert result["data"]["selection_dispatched"] is False
    assert result["data"]["selection_confirmed"] is False
    assert "No file selection was dispatched" in result["data"]["recovery"]
    assert not list(stages.iterdir())

    browser.response = envelope()
    retry = invoke(browser, source)
    assert retry["ok"] is True and retry["data"]["selection_dispatched"] is True
    assert len(browser.calls) == 2


def test_uncertain_failure_still_counts_as_dispatched(setup):
    browser, source, _, _ = setup
    browser.response = json.dumps({"ok": False, "error": "Timeout after 30s"})
    result = invoke(browser, source)
    assert result["ok"] is False
    assert result["data"]["selection_dispatched"] is True
    assert "do not select or submit again blindly" in result["data"]["recovery"]
