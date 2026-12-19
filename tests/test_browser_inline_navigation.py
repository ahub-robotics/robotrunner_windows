from collections import deque
import time

import pytest

from toolset.browser.downloads import DownloadError, DownloadJob, InlineResourceOpened, _publish


def event(method, params, **extra):
    return {"method": method, "params": params, **extra}


def popup(**extra):
    return event("Target.targetInfoChanged", {"targetInfo": {
        "targetId": "popup", "type": "page", "openerId": "main", "openerFrameId": "frame",
        "browserContextId": "context", "url": "https://example.test/sample.jpg", **extra}})


def completed():
    return [event("Browser.downloadWillBegin", {"guid": "download-1", "frameId": "popup",
                                               "suggestedFilename": "example.csv"}),
            event("Browser.downloadProgress", {"guid": "download-1", "state": "completed"})]


class CDP:
    def __init__(self, events, frame=None, disappear=False):
        self.events = deque(events)
        self.frame = frame or {"id": "popup", "url": "https://example.test/sample.jpg", "mimeType": "image/jpeg"}
        self.disappear = disappear
        self.calls = []

    def next_event(self, deadline):
        if not self.events:
            raise TimeoutError("No download event")
        return self.events.popleft()

    def request(self, method, params=None, **kwargs):
        self.calls.append(method)
        if method == "Target.attachToTarget":
            return {"sessionId": "popup-session"}
        if method == "Page.getFrameTree":
            if self.disappear:
                raise DownloadError("Target closed")
            return {"frameTree": {"frame": self.frame}}
        if method == "Target.detachFromTarget":
            return {}
        raise AssertionError(method)


def job(events, **kwargs):
    value = DownloadJob.__new__(DownloadJob)
    value.cdp = CDP(events, **kwargs)
    value.state = "prepared"
    value.guid = None
    value.begin = {}
    value.observed_names = {}
    value.progress = {}
    value.target_id = "main"
    value.targets = {"main"}
    value.frames = {"frame"}
    value.main_frame = "frame"
    value.page_session = "main-session"
    value.initial_targets = {"main", "unrelated"}
    value.context = {"browserContextId": "context"}
    value.inline_resource = None
    return value


@pytest.mark.parametrize("mime", ["image/jpeg", "image/png", "application/pdf"])
def test_correlated_inline_popup_returns_actionable_evidence_without_waiting(mime):
    value = job([popup()], frame={"id": "popup", "url": "https://example.test/resource", "mimeType": mime})
    started = time.monotonic()
    with pytest.raises(InlineResourceOpened, match="browser_save_resource"):
        value.wait(90)
    assert time.monotonic() - started < 1
    assert value.state == "resource_opened"
    assert value.guid is None
    assert value.inline_resource == {"url": "https://example.test/resource", "mime_type": mime, "target_id": "popup"}
    assert value.cdp.calls[-1] == "Target.detachFromTarget"
    calls = value.cdp.calls.copy()
    with pytest.raises(InlineResourceOpened):
        value.wait(90)
    assert value.cdp.calls == calls


def test_same_tab_inline_navigation_is_detected():
    value = job([event("Page.frameNavigated", {"frame": {
        "id": "frame", "url": "https://example.test/sample.jpg", "mimeType": "image/jpeg"}},
        sessionId="main-session")])
    with pytest.raises(InlineResourceOpened):
        value.wait(90)
    assert value.inline_resource["target_id"] == "main"


@pytest.mark.parametrize("extra", [{"openerId": "unrelated"}, {"openerFrameId": "other-frame"},
                                  {"browserContextId": "other-context"}, {"targetId": "unrelated"}])
def test_unrelated_popup_is_not_selected(extra):
    value = job([popup(**extra)])
    with pytest.raises(TimeoutError):
        value.wait(.01)
    assert value.inline_resource is None
    assert value.cdp.calls == []


@pytest.mark.parametrize("disappear", [False, True])
def test_actual_attachment_popup_still_completes(disappear):
    value = job([popup(), *completed()], disappear=disappear,
                frame={"id": "popup", "url": "about:blank", "mimeType": "text/html"})
    value.wait(1)
    assert value.state == "completed"
    assert value.begin["suggestedFilename"] == "example.csv"
    assert value.inline_resource is None


def test_inline_navigation_does_not_override_started_download():
    events = completed()
    value = job([events[0], popup(), events[1]])
    value.frames.add("popup")
    value.wait(1)
    assert value.state == "completed"
    assert value.cdp.calls == []


def test_inline_iframe_is_not_mistaken_for_main_tab_navigation():
    value = job([event("Page.frameNavigated", {"frame": {
        "id": "child", "parentId": "frame", "url": "https://example.test/image.jpg",
        "mimeType": "image/jpeg"}}, sessionId="main-session")])
    with pytest.raises(TimeoutError):
        value.wait(.01)
    assert value.inline_resource is None
    assert "child" in value.frames


def test_resource_publication_deadline_does_not_publish_partial_file(tmp_path):
    source = tmp_path / "source.jpg"
    source.write_bytes(b"original resource")
    target = tmp_path / "result.jpg"
    with pytest.raises(TimeoutError, match="publication"):
        _publish(source, target, False, source.stat().st_size, deadline=time.monotonic() - 1)
    assert not target.exists()
    assert source.read_bytes() == b"original resource"
    assert not list(tmp_path.glob(".rpa-download-*"))
