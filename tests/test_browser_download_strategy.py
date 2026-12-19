"""Regression tests for choosing resource GETs before native download clicks."""
from contextlib import contextmanager
import hashlib
import importlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from toolset.browser import download_routing, downloads, resources


URL = "https://files.example/invoices/example.csv"
LINK = {"url": URL, "href": "/invoices/example.csv", "tag_name": "a", "source": "ref"}
CSV = b"ID,DueDate,InvoiceNo\n1,2026-11-23,INV-1\n"


def envelope(data):
    return json.dumps({"ok": True, "exit_code": 0,
                       "stdout": json.dumps({"success": True, "data": data})})


class Browser:
    session = "download-strategy-test"
    allowed_domains = None
    extra_global_args = []
    _process_env = {}

    def __init__(self):
        self.calls = []

    @contextmanager
    def transaction(self, **_kwargs):
        yield

    def run(self, argv):
        self.calls.append(argv)
        if argv == ["tab"]:
            return envelope({"tabs": [{"active": True, "targetId": "main"}]})
        if argv == ["get", "cdp-url"]:
            return envelope({"cdpUrl": "ws://127.0.0.1:9222/devtools/browser/test"})
        if argv[0] == "click":
            return envelope({})
        raise AssertionError(argv)


class Job:
    action_dispatched = False
    state = "prepared"
    guid = None
    cleanup_error = None
    path = None
    overwrite = False

    def __init__(self, directory):
        self.stage = directory / "absent-stage"
        self.calls = []

    def metadata(self):
        return {"action_dispatched": self.action_dispatched, "state": self.state, "guid": self.guid}

    def wait(self, timeout):
        self.calls.append(("wait", timeout))
        self.guid, self.state = "native-guid", "completed"

    def publish(self, path, overwrite):
        self.calls.append(("publish", path, overwrite))
        return {"local_verified": True, "completed": True, "path": path}

    def restore(self):
        self.calls.append(("restore",))

    def close(self):
        self.calls.append(("close",))


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.delenv("AGENT_BROWSER_ALLOWED_DOMAINS", raising=False)
    monkeypatch.delenv("AGENT_BROWSER_CONFIG", raising=False)
    monkeypatch.setattr(downloads, "_JOBS", {})
    browser = Browser()
    inspect = Mock(return_value=dict(LINK))
    monkeypatch.setattr(download_routing, "inspect_download_link", inspect)
    prepare = Mock(side_effect=AssertionError("Native download observation must not start"))
    monkeypatch.setattr(downloads, "_prepare", prepare)
    return browser, inspect, prepare, tmp_path


def invoke(browser, directory, **kwargs):
    return json.loads(downloads.download(browser, selector="@e6121", path=str(directory), **kwargs))


def success_payload(directory):
    return downloads._result(True, {"path": str(directory / "example.csv"), "filename": "example.csv",
                                   "completed": True, "local_verified": True, "bytes": len(CSV),
                                   "sha256": hashlib.sha256(CSV).hexdigest(),
                                   "action_dispatched": False, "resource_request_dispatched": True})


def test_default_download_routes_observed_file_to_one_resource_save(setup, monkeypatch):
    browser, inspect, prepare, folder = setup
    save = Mock(return_value=success_payload(folder))
    monkeypatch.setattr(resources, "save_resource", save)
    result = invoke(browser, folder)
    assert result["ok"] is True
    assert result["data"]["download_strategy"] == "resource"
    assert result["data"]["source_link"] == LINK
    assert result["data"]["filename"] == "example.csv"
    assert result["data"]["local_verified"] is True
    assert result["data"]["action_dispatched"] is False
    assert result["data"]["resource_request_dispatched"] is True
    assert inspect.call_count == save.call_count == 1
    assert inspect.call_args.args[:2] == (browser, "@e6121")
    assert save.call_args.kwargs["url"] == URL
    assert save.call_args.kwargs["path"] == str(folder)
    assert save.call_args.kwargs["overwrite"] is False
    assert 0 < save.call_args.kwargs["timeout_seconds"] <= 90
    prepare.assert_not_called()
    assert browser.calls == [] and downloads._JOBS == {}


@pytest.mark.parametrize("error,dispatched", [("HTTP 404", True), ("Resource timeout", True),
                                             ("Domain policy cannot verify redirects", False)])
def test_resource_failure_never_falls_back_to_click_or_wait(setup, monkeypatch, error, dispatched):
    browser, _, prepare, folder = setup
    save = Mock(return_value=downloads._result(False, {"action_dispatched": False,
                                                      "resource_request_dispatched": dispatched}, error))
    monkeypatch.setattr(resources, "save_resource", save)
    result = invoke(browser, folder)
    assert result["ok"] is False and result["error"] == error
    assert result["data"]["resource_request_dispatched"] is dispatched
    assert result["data"]["download_strategy"] == "resource"
    save.assert_called_once()
    prepare.assert_not_called()
    assert browser.calls == [] and downloads._JOBS == {}


def test_pending_observation_is_retained_without_inspection_or_get(setup, monkeypatch):
    browser, inspect, prepare, folder = setup
    job = Job(folder)
    downloads._JOBS[browser.session] = job
    save = Mock()
    monkeypatch.setattr(resources, "save_resource", save)
    result = invoke(browser, folder)
    assert result["ok"] is False
    assert downloads._JOBS[browser.session] is job
    assert job.calls == []
    inspect.assert_not_called()
    prepare.assert_not_called()
    save.assert_not_called()
    assert browser.calls == []


@pytest.mark.parametrize("problem", [ValueError("Ambiguous selector"), TimeoutError("Inspection timeout")])
def test_inspection_failure_has_no_fallback_action(setup, monkeypatch, problem):
    browser, inspect, prepare, folder = setup
    inspect.side_effect = problem
    save = Mock()
    monkeypatch.setattr(resources, "save_resource", save)
    result = invoke(browser, folder)
    assert result["ok"] is False
    assert result["data"]["action_dispatched"] is False
    assert str(problem) in result["error"]
    save.assert_not_called()
    prepare.assert_not_called()
    assert browser.calls == []


@pytest.mark.parametrize("strategy", ["auto", "click"])
def test_controls_keep_single_click_and_event_observation(setup, monkeypatch, strategy):
    browser, inspect, prepare, folder = setup
    inspect.return_value = None
    job = Job(folder)
    prepare.side_effect = None
    prepare.return_value = job
    save = Mock()
    monkeypatch.setattr(resources, "save_resource", save)
    result = invoke(browser, folder, strategy=strategy)
    assert result["ok"] is True
    assert result["data"]["download_strategy"] == "click"
    assert result["data"]["action_dispatched"] is True
    assert browser.calls == [["click", "@e6121"]]
    assert sum(call[0] == "wait" for call in job.calls) == 1
    assert sum(call[0] == "publish" for call in job.calls) == 1
    assert inspect.call_count == (1 if strategy == "auto" else 0)
    save.assert_not_called()


def test_inspection_and_resource_share_one_time_budget(setup, monkeypatch):
    browser, inspect, _, folder = setup
    clock = [100.0]
    monkeypatch.setattr(downloads.time, "monotonic", lambda: clock[0])

    def inspect_with_delay(*_args):
        clock[0] += 3
        return dict(LINK)

    inspect.side_effect = inspect_with_delay
    save = Mock(return_value=success_payload(folder))
    monkeypatch.setattr(resources, "save_resource", save)
    result = invoke(browser, folder, timeout_seconds=10)
    assert result["ok"] is True
    assert inspect.call_args.args[2] == 10
    assert save.call_args.kwargs["timeout_seconds"] == 7


@pytest.mark.parametrize("link", [LINK, None])
def test_expired_inspection_budget_never_starts_network_or_click(setup, monkeypatch, link):
    browser, inspect, prepare, folder = setup
    clock = [100.0]
    monkeypatch.setattr(downloads.time, "monotonic", lambda: clock[0])

    def inspect_with_delay(*_args):
        clock[0] += 11
        return link

    inspect.side_effect = inspect_with_delay
    save = Mock()
    monkeypatch.setattr(resources, "save_resource", save)
    result = invoke(browser, folder, timeout_seconds=10)
    assert result["ok"] is False
    save.assert_not_called()
    prepare.assert_not_called()
    assert browser.calls == []


@pytest.mark.parametrize("module", ["executor", "runtime_executor"])
def test_both_executors_expose_auto_strategy_and_use_the_router(setup, monkeypatch, module):
    _, inspect, prepare, folder = setup
    cls = importlib.import_module("toolset.browser." + module).BrowserExecutor
    browser = cls(session="strategy-schema-test", groups=["Downloads"])
    tool = next(tool for tool in browser.tools if tool.name == "browser_download")
    schema = tool.args_schema.model_json_schema()["properties"]["strategy"]
    assert schema["default"] == "auto" and set(schema["enum"]) == {"auto", "click"}
    save = Mock(return_value=success_payload(folder))
    monkeypatch.setattr(resources, "save_resource", save)
    result = json.loads(tool.invoke({"selector": "@e6121", "path": str(folder)}))
    assert result["ok"] and result["data"]["download_strategy"] == "resource"
    inspect.assert_called_once()
    save.assert_called_once()
    prepare.assert_not_called()


def test_native_preparation_cannot_dispatch_click_after_deadline(setup, monkeypatch):
    browser, _, prepare, folder = setup
    clock = [100.0]
    monkeypatch.setattr(downloads.time, "monotonic", lambda: clock[0])
    job = Job(folder)

    def slow_preparation(*_args):
        clock[0] += 11
        downloads._JOBS[browser.session] = job
        return job

    prepare.side_effect = slow_preparation
    result = invoke(browser, folder, strategy="click", timeout_seconds=10)
    assert result["ok"] is False and result["data"]["action_dispatched"] is False
    assert browser.calls == []
    assert not any(call[0] in {"wait", "publish"} for call in job.calls)
    assert ("restore",) in job.calls
    assert downloads._JOBS[browser.session] is job


class ResourceCDP:
    def __init__(self, *, status=200, error=None):
        self.status, self.error, self.calls = status, error, []

    def request(self, method, params=None, **_kwargs):
        self.calls.append(method)
        if method == "Target.attachToTarget":
            return {"sessionId": "resource-session"}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "frame"}}}
        if method == "Network.loadNetworkResource":
            if self.error:
                raise self.error
            return {"resource": {"success": self.status == 200, "httpStatusCode": self.status,
                                  "stream": "resource-stream", "headers": {
                                      "Content-Type": "text/csv", "Content-Length": str(len(CSV))}}}
        if method == "IO.read":
            return {"data": CSV.decode(), "base64Encoded": False, "eof": True}
        return {}

    def close(self):
        self.calls.append("close")


@pytest.mark.parametrize("outcome", ["success", "http_error", "timeout", "policy", "collision"])
def test_resource_request_metadata_distinguishes_get_from_ui_action(setup, monkeypatch, outcome):
    browser, _, prepare, folder = setup
    cdp = ResourceCDP(status=404 if outcome == "http_error" else 200,
                      error=TimeoutError("request timed out") if outcome == "timeout" else None)
    monkeypatch.setattr(downloads, "CDPConnection", lambda *_: cdp)
    destination = folder / "example.csv"
    if outcome == "policy":
        browser.allowed_domains = "files.example"
    if outcome == "collision":
        destination.write_bytes(b"existing")
    result = invoke(browser, destination)
    dispatched = outcome not in {"policy", "collision"}
    assert result["ok"] is (outcome == "success")
    assert result["data"]["action_dispatched"] is False
    # A preflight filename collision is rejected by download before save_resource.
    assert result["data"].get("resource_request_dispatched", False) is dispatched
    assert cdp.calls.count("Network.loadNetworkResource") == int(dispatched)
    assert not any(argv[0] == "click" for argv in browser.calls)
    prepare.assert_not_called()
    if outcome == "success":
        assert destination.read_bytes() == CSV
        assert result["data"]["sha256"] == hashlib.sha256(CSV).hexdigest()
    elif outcome == "collision":
        assert destination.read_bytes() == b"existing"
    else:
        assert not destination.exists()
