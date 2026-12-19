from contextlib import contextmanager
import hashlib
import json
from pathlib import Path

import pytest

from toolset.browser import downloads, resources


PNG = b"\x89PNG\r\n\x1a\n" + b"test-image-bytes"
PDF = b"%PDF-1.7\n" + b"test-pdf-bytes"


class Browser:
    session = "resource-unit-session"
    allowed_domains = None
    extra_global_args = []
    _process_env = {}

    def __init__(self):
        self.calls = []

    @contextmanager
    def transaction(self, **kwargs):
        yield

    def run(self, argv):
        self.calls.append(argv)
        data = ({"tabs": [{"active": True, "targetId": "test-target"}]}
                if argv == ["tab"] else {"cdpUrl": "ws://127.0.0.1:9222/devtools/browser/test"})
        return json.dumps({"ok": True, "exit_code": 0,
                           "stdout": json.dumps({"success": True, "data": data})})


class CDP:
    def __init__(self, body=PNG, mime="image/png", headers=None, status=200):
        self.body, self.offset = body, 0
        self.headers = {"Content-Type": mime, "Content-Length": str(len(body)), **(headers or {})}
        self.status, self.calls, self.closed = status, [], False
        self.chunk_override = None
        self.clock = None

    def request(self, method, params=None, *, session_id=None, timeout=10):
        self.calls.append((method, params, session_id, timeout))
        if self.clock is not None:
            self.clock[0] += .4
        if method == "Target.attachToTarget":
            return {"sessionId": "test-session"}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "test-frame"}}}
        if method == "Network.loadNetworkResource":
            return {"resource": {"success": self.status == 200, "httpStatusCode": self.status,
                                  "stream": "resource-stream", "headers": self.headers}}
        if method == "IO.read":
            if self.chunk_override is not None:
                return self.chunk_override
            import base64
            chunk = self.body[self.offset:self.offset + params["size"]]
            self.offset += len(chunk)
            return {"data": base64.b64encode(chunk).decode(), "base64Encoded": True,
                    "eof": self.offset == len(self.body)}
        return {}

    def close(self):
        self.closed = True


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.delenv("AGENT_BROWSER_ALLOWED_DOMAINS", raising=False)
    monkeypatch.delenv("AGENT_BROWSER_CONFIG", raising=False)
    monkeypatch.setattr(downloads, "_JOBS", {})
    browser = Browser()
    cdp = CDP()
    monkeypatch.setattr(downloads, "CDPConnection", lambda *_: cdp)
    return browser, cdp, tmp_path


def invoke(browser, path=None, **kwargs):
    return json.loads(resources.make_resource_tool(browser).invoke({
        "url": "https://files.example/sample.png", **({"path": str(path)} if path else {}), **kwargs}))


def assert_closed(cdp):
    assert cdp.closed
    assert any(call[0] == "IO.close" for call in cdp.calls)
    assert any(call[0] == "Target.detachFromTarget" for call in cdp.calls)


def test_saves_inline_bytes_with_original_filename_and_no_click(setup):
    browser, cdp, folder = setup
    result = invoke(browser, folder)
    assert result["ok"] is True
    data = result["data"]
    assert Path(data["path"]).read_bytes() == PNG
    assert data["filename"] == "sample.png"
    assert data["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert data["local_verified"] is True and data["completed"] is True
    assert data["requested_url"] == "https://files.example/sample.png"
    assert "final_url" not in data
    assert browser.calls == [["tab"], ["get", "cdp-url"]]
    request = next(call for call in cdp.calls if call[0] == "Network.loadNetworkResource")
    assert request[1]["options"]["includeCredentials"] is True
    assert not any("Cookie" in call[0] for call in cdp.calls)
    assert_closed(cdp)


def test_default_destination_retained_and_headers_do_not_leak(setup):
    browser, cdp, _ = setup
    cdp.headers.update({"Set-Cookie": "super-secret-cookie", "Authorization": "secret-token",
                        "Content-Disposition": "inline; filename=resource.part"})
    result = invoke(browser)
    target = Path(result["data"]["path"])
    try:
        assert target.read_bytes() == PNG
        assert "super-secret" not in json.dumps(result)
        assert "secret-token" not in json.dumps(result)
    finally:
        target.unlink()
        target.parent.rmdir()


@pytest.mark.parametrize("header,expected", [
    ('inline; filename="invoice one.png"', "invoice one.png"),
    ("inline; filename=old.png; filename*=UTF-8''factura%20%C3%B1.png", "factura ñ.png"),
    ('attachment; filename="invoice"', "invoice.png"),
])
def test_content_disposition_precedes_url_and_supplies_extension(setup, header, expected):
    browser, cdp, folder = setup
    cdp.headers["Content-Disposition"] = header
    result = invoke(browser, folder)
    assert result["ok"] and result["data"]["filename"] == expected
    assert result["data"]["filename_source"] == "content_disposition"


@pytest.mark.parametrize("header", ['inline; filename="../evil.png"', 'inline; filename="C:\\evil.png"',
                                    'inline; filename="a.png"; filename="b.png"', 'inline; filename="a.png"\r\nSet-Cookie: x'])
def test_unsafe_or_ambiguous_header_filename_fails(setup, header):
    browser, cdp, folder = setup
    cdp.headers["Content-Disposition"] = header
    assert invoke(browser, folder)["ok"] is False
    assert not list(folder.glob("*.png"))
    assert_closed(cdp)


@pytest.mark.parametrize("url,filename", [("https://files.example/", "resource.png"),
                                          ("https://files.example/receipt", "receipt.png"),
                                          ("https://files.example/export.php?filename=secret", "export.png"),
                                          ("https://files.example/invoice%20one.png", "invoice one.png")])
def test_missing_or_endpoint_extension_uses_verified_type(setup, url, filename):
    browser, cdp, folder = setup
    result = invoke(browser, folder, url=url)
    assert result["ok"] and result["data"]["filename"] == filename


def test_no_clobber_and_explicit_filename(setup):
    browser, cdp, folder = setup
    target = folder / "renamed.png"
    target.write_bytes(b"existing")
    assert invoke(browser, target)["ok"] is False
    assert not cdp.calls
    assert target.read_bytes() == b"existing"
    result = invoke(browser, target, overwrite=True)
    assert result["ok"] and result["data"]["filename"] == "renamed.png"
    assert target.read_bytes() == PNG


def test_directory_collision_preserves_existing_file(setup):
    browser, cdp, folder = setup
    (folder / "sample.png").write_bytes(b"existing")
    assert invoke(browser, folder)["ok"] is False
    assert (folder / "sample.png").read_bytes() == b"existing"


@pytest.mark.parametrize("url", ["file:///etc/passwd", "data:image/png;base64,AAAA", "https://a:b@example.com/a.png",
                                 "javascript:alert(1)", "https://files.example/a\n.png"])
def test_invalid_url_never_connects(setup, url):
    browser, cdp, folder = setup
    assert invoke(browser, folder, url=url)["ok"] is False
    assert browser.calls == [] and cdp.calls == []


@pytest.mark.parametrize("kind", ["executor", "environment", "private_environment", "argument", "argument_equals",
                                  "config_env", "config_arg", "config_arg_equals", "user_config", "project_config"])
def test_restrictive_domain_policy_fails_before_network(setup, monkeypatch, kind):
    browser, cdp, folder = setup
    config = folder / "restrictive.json"
    config.write_text('{"allowedDomains":["files.example"]}')
    if kind == "executor": browser.allowed_domains = "files.example"
    elif kind == "environment": monkeypatch.setenv("AGENT_BROWSER_ALLOWED_DOMAINS", "files.example")
    elif kind == "private_environment": browser._process_env = {"AGENT_BROWSER_ALLOWED_DOMAINS": "files.example"}
    elif kind == "argument": browser.extra_global_args = ["--allowed-domains", "files.example"]
    elif kind == "argument_equals": browser.extra_global_args = ["--allowed-domains=files.example"]
    elif kind == "config_env": monkeypatch.setenv("AGENT_BROWSER_CONFIG", str(config))
    elif kind == "config_arg": browser.extra_global_args = ["--config", str(config)]
    elif kind == "config_arg_equals": browser.extra_global_args = ["--config=" + str(config)]
    elif kind == "user_config":
        target = folder / "home/.agent-browser/config.json"
        target.parent.mkdir(parents=True)
        target.write_bytes(config.read_bytes())
    else: (folder / "agent-browser.json").write_bytes(config.read_bytes())
    result = invoke(browser, folder)
    assert result["ok"] is False
    assert "allowed_domains" in result["error"]
    assert browser.calls == [] and cdp.calls == []


def test_invalid_config_cannot_hide_policy(setup, monkeypatch):
    browser, cdp, folder = setup
    config = folder / "invalid.json"
    config.write_text("invalid")
    monkeypatch.setenv("AGENT_BROWSER_CONFIG", str(config))
    assert invoke(browser, folder)["ok"] is False
    assert not cdp.calls


def test_pending_download_is_not_canceled_or_clicked_again(setup):
    browser, cdp, folder = setup
    job = object()
    downloads._JOBS[browser.session] = job
    result = invoke(browser, folder)
    assert result["ok"] is False and "browser_download_cancel" in result["error"]
    assert downloads._JOBS[browser.session] is job
    assert browser.calls == [] and cdp.calls == []


@pytest.mark.parametrize("mime,body,url,expected", [
    ("text/html", b"<html>login</html>", "https://files.example/resource", None),
    ("image/png", b"<html>login</html>", "https://files.example/resource", None),
    ("image/png", PNG, "https://files.example/invoice.pdf", None),
    ("image/png", PNG, "https://files.example/resource", "application/pdf"),
    ("application/pdf", b"fake-pdf", "https://files.example/resource", None),
])
def test_html_login_mime_or_signature_mismatch_never_publishes(setup, mime, body, url, expected):
    browser, cdp, folder = setup
    cdp.body, cdp.headers = body, {"Content-Type": mime}
    result = invoke(browser, folder, url=url, expected_mime_type=expected)
    assert not result["ok"]
    assert not list(folder.iterdir())
    assert_closed(cdp)


def test_octet_stream_pdf_uses_signature_and_expected_type(setup):
    browser, cdp, folder = setup
    cdp.body, cdp.headers = PDF, {"Content-Type": "application/octet-stream"}
    result = invoke(browser, folder, url="https://files.example/invoice.pdf")
    assert result["ok"] and result["data"]["content_type"] == "application/pdf"


@pytest.mark.parametrize("mode", ["header", "stream", "invalid_base64", "huge_chunk", "partial", "no_progress", "empty"])
def test_bounds_encoding_and_completeness_errors_cleanup_stream(setup, mode):
    browser, cdp, folder = setup
    options = {}
    if mode == "header": options["max_bytes"] = 2
    elif mode == "stream":
        cdp.headers.pop("Content-Length")
        options["max_bytes"] = 2
    elif mode == "invalid_base64": cdp.chunk_override = {"data": "%%%%", "base64Encoded": True, "eof": True}
    elif mode == "huge_chunk": cdp.chunk_override = {"data": "x" * 70000, "eof": True}
    elif mode == "partial": cdp.headers["Content-Length"] = "1000"
    elif mode == "no_progress": cdp.chunk_override = {"data": "", "eof": False}
    else: cdp.body, cdp.headers = b"", {"Content-Type": "image/png"}
    assert invoke(browser, folder, **options)["ok"] is False
    assert not list(folder.iterdir())
    assert_closed(cdp)


def test_http_error_and_deadline_cleanup(setup, monkeypatch):
    browser, cdp, folder = setup
    cdp.status = 404
    assert invoke(browser, folder)["ok"] is False
    assert_closed(cdp)
    cdp.status = 200
    clock = [0.0]
    cdp.clock = clock
    monkeypatch.setattr(resources.time, "monotonic", lambda: clock[0])
    result = invoke(browser, folder, timeout_seconds=1)
    assert not result["ok"] and "time budget" in result["error"]
    assert not list(folder.iterdir())
    assert_closed(cdp)


def test_cleanup_failures_do_not_hide_verified_result_or_leak_exception_text(setup, monkeypatch):
    browser, cdp, folder = setup
    original = cdp.request

    def request(method, *args, **kwargs):
        if method in {"IO.close", "Target.detachFromTarget"}:
            raise RuntimeError("Set-Cookie: secret-error-detail")
        return original(method, *args, **kwargs)

    def close():
        raise RuntimeError("Set-Cookie: secret-error-detail")

    monkeypatch.setattr(cdp, "request", request)
    monkeypatch.setattr(cdp, "close", close)
    result = invoke(browser, folder)
    assert result["ok"] is True
    assert (folder / "sample.png").read_bytes() == PNG
    assert len(result["data"]["cleanup_warnings"]) == 3
    assert "secret-error-detail" not in json.dumps(result)


def test_resource_publishing_receives_total_deadline(setup, monkeypatch):
    browser, cdp, folder = setup
    original = downloads._publish
    deadlines = []

    def publish(*args, deadline=None, **kwargs):
        deadlines.append(deadline)
        return original(*args, deadline=deadline, **kwargs)

    monkeypatch.setattr(downloads, "_publish", publish)
    assert invoke(browser, folder)["ok"] is True
    assert len(deadlines) == 1 and deadlines[0] is not None
