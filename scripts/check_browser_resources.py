#!/usr/bin/env python3
"""Verify resource saving and automatic downloads in an isolated Chrome profile.

By default only the local HTTP fixture is used. --live-samples also reads the
public OCR challenge's sample links, without START or uploads. Output files and
the JSON report are preserved in --output-dir for review.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import time
from urllib.parse import quote, urljoin, urlsplit
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.isolated_browser import isolated_browser


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jz1cAAAAASUVORK5CYII=")
CSV = b"ID,DueDate,InvoiceNo,InvoiceDate,CompanyName,TotalDue\r\n1,23-11-2026,INV-1,22-11-2026,Example,12.34\r\n"


def fixture_pdf():
    parts = [b"%PDF-1.4\n"]
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>",
               b"<< /Length 0 >>\nstream\n\nendstream"]
    offsets = [0]
    for index, body in enumerate(objects, 1):
        offsets.append(sum(map(len, parts)))
        parts.append(str(index).encode() + b" 0 obj\n" + body + b"\nendobj\n")
    xref = sum(map(len, parts))
    parts.append(b"xref\n0 5\n0000000000 65535 f \n")
    parts.extend(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
    parts.append(f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return b"".join(parts)


PDF = fixture_pdf()
UNICODE_FILENAME = "factura á.pdf"
HTML = b"<!doctype html><title>Login required</title><form>Sign in</form>"
PAGE = b"""<!doctype html><meta charset="utf-8"><title>Resource fixture</title>
<a id="inline" href="/inline.png" target="_blank">Inline image</a>
<a id="csv" href="/example.csv" download>Example CSV</a>
<a id="pdf" href="/inline.pdf">Inline PDF</a>
<a id="unicode" href="/unicode">Named PDF</a>
<a id="authenticated" href="/authenticated.png">Authenticated image</a>
<a id="login" href="/login-as-image.png">Login response</a>
<a id="missing" href="/404.png">Missing image</a>
<a id="large" href="/large.png">Oversized image</a>
<output id="click-count" data-count="0">0</output>
<script>
document.addEventListener('click', function () {
  const counter = document.getElementById('click-count');
  counter.dataset.count = String(Number(counter.dataset.count) + 1);
  counter.textContent = counter.dataset.count;
});
</script>
"""


@contextmanager
def local_resource_server():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            route = urlsplit(self.path).path
            authenticated = "rpa_resource_session=valid" in self.headers.get("Cookie", "")
            requests.append({"path": route, "authenticated": authenticated})
            status, body, mime, extra = 200, PNG, "image/png", {}
            if route == "/":
                body, mime = PAGE, "text/html; charset=utf-8"
                extra["Set-Cookie"] = "rpa_resource_session=valid; Path=/; HttpOnly; SameSite=Lax"
            elif route == "/inline.pdf":
                body, mime = PDF, "application/pdf"
            elif route == "/example.csv":
                body, mime = CSV, "text/csv"
            elif route == "/unicode":
                body, mime = PDF, "application/pdf"
                extra["Content-Disposition"] = "inline; filename=fallback.pdf; filename*=UTF-8''" + quote(UNICODE_FILENAME)
            elif route == "/authenticated.png" and not authenticated:
                status, body, mime = 401, HTML, "text/html"
            elif route == "/login-as-image.png":
                body, mime = HTML, "text/html; charset=utf-8"
            elif route == "/404.png":
                status, body, mime = 404, b"missing", "text/plain"
            elif route == "/large.png":
                body = PNG * 4096
            elif route not in {"/inline.png", "/authenticated.png"}:
                status, body, mime = 404, b"missing", "text/plain"
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in extra.items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def decoded(raw):
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict):
        raise AssertionError("Tool result is not a JSON object")
    if value.get("ok") is False or value.get("success") is False:
        raise AssertionError(json.dumps(value, ensure_ascii=False))
    if value.get("output_complete") is False or value.get("truncated"):
        raise AssertionError("Incomplete tool result")
    if "stdout" in value:
        return decoded(value["stdout"])
    return value.get("data", value)


def verified(case, raw, destination, expected=None):
    data = decoded(raw)
    path = Path(data["path"])
    assert path.is_file(), f"{case}: output file missing"
    assert path == destination.resolve(), f"{case}: wrong output path"
    contents = path.read_bytes()
    if expected is not None:
        assert contents == expected, f"{case}: bytes changed"
    sha = hashlib.sha256(contents).hexdigest()
    assert data["bytes"] == len(contents) and data["sha256"] == sha
    assert data["completed"] is True and data["local_verified"] is True
    assert data["action_dispatched"] is False
    assert data["filename"] == destination.name
    return {"case": case, "ok": True, "path": str(path), "bytes": len(contents),
            "sha256": sha, "content_type": data["content_type"], "filename": data["filename"],
            "http_status": data["http_status"], "requested_url": data["requested_url"],
            "method": data["method"], "action_dispatched": data["action_dispatched"]}


def tab_state(browser):
    tabs = decoded(browser.run(["tab", "list"]))["tabs"]
    return sorted((item["tabId"], item["url"], item["active"]) for item in tabs)


def observed_link_ref(browser, name):
    """Use a fresh observed ref, including icons in accessible link names."""
    snapshot = decoded(browser.run(["snapshot"]))
    refs = [ref for ref, metadata in snapshot["refs"].items()
            if metadata.get("role") == "link" and name in metadata.get("name", "")]
    assert len(refs) == 1, f"Expected one observed link named {name!r}, got {refs}"
    return "@" + refs[0]


def browser_download_tool(browser):
    from toolset.browser.executor import get_toolset

    return next(tool for tool in get_toolset(browser, groups=["Downloads"])
                if tool.name == "browser_download")


def check_auto_downloads(browser, folder, timeout=20):
    """Exercise the default public tool, with no strategy hint from the caller."""
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    tool = browser_download_tool(browser)
    checks = []
    with local_resource_server() as (url, requests):
        decoded(browser.run(["open", url]))
        before = tab_state(browser)
        for selector_kind in ("css", "ref"):
            case_folder = folder / selector_kind
            case_folder.mkdir()
            for label, css, filename, payload in [
                ("Example CSV", "#csv", "example.csv", CSV),
                ("Inline image", "#inline", "inline.png", PNG),
            ]:
                selector = css if selector_kind == "css" else observed_link_ref(browser, label)
                path = "/" + filename
                previous_requests = sum(item["path"] == path for item in requests)
                started = time.monotonic()
                inputs = {"selector": selector, "path": str(case_folder) + "/", "timeout_seconds": timeout}
                raw = tool.invoke(inputs)
                elapsed = time.monotonic() - started
                check = verified(f"auto_{selector_kind}_{filename}", raw, case_folder / filename, payload)
                assert check["method"] == "cdp_network_resource", check
                assert decoded(raw)["download_strategy"] == "resource"
                assert decoded(raw)["resource_request_dispatched"] is True
                assert sum(item["path"] == path for item in requests) - previous_requests == 1
                assert tab_state(browser) == before, "Automatic resource download changed browser tabs"
                assert decoded(browser.run(["get", "attr", "#click-count", "data-count"]))["value"] == "0"
                check.update(selector=selector, elapsed_seconds=round(elapsed, 3),
                             requests=1, clicks=0, tabs_unchanged=True, tool=tool.name,
                             inputs=inputs, result=json.loads(raw))
                checks.append(check)

        for case, label, route, filename in [
            ("auto_html_rejected_without_fallback", "Login response", "/login-as-image.png", "login.png"),
            ("auto_404_rejected_without_fallback", "Missing image", "/404.png", "missing.png"),
        ]:
            selector = observed_link_ref(browser, label)
            destination = folder / filename
            previous_requests = sum(item["path"] == route for item in requests)
            started = time.monotonic()
            inputs = {"selector": selector, "path": str(destination), "timeout_seconds": timeout}
            result = json.loads(tool.invoke(inputs))
            elapsed = time.monotonic() - started
            assert result.get("ok") is False, f"{case}: expected rejection"
            assert result.get("data", {}).get("action_dispatched") is False, result
            assert result.get("data", {}).get("download_strategy") == "resource", result
            assert not destination.exists(), f"{case}: published a rejected response"
            assert sum(item["path"] == route for item in requests) - previous_requests == 1, result
            assert tab_state(browser) == before, f"{case}: rejection triggered a click or navigation"
            assert decoded(browser.run(["get", "attr", "#click-count", "data-count"]))["value"] == "0"
            checks.append({"case": case, "ok": True, "rejected": True,
                           "requests": 1, "clicks": 0, "tabs_unchanged": True,
                           "elapsed_seconds": round(elapsed, 3), "tool": tool.name,
                           "inputs": inputs, "result": result})
    return checks


def check_fixture(browser, folder, timeout=20):
    from toolset.browser.resources import make_resource_tool
    from toolset.browser.downloads import download

    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    tool = make_resource_tool(browser)
    checks = []
    with local_resource_server() as (url, requests):
        decoded(browser.run(["open", url]))
        before = decoded(browser.run(["tab", "list"]))["tabs"]
        for case, selector, filename, payload, mime in [
            ("inline_png", "#inline", "inline.png", PNG, "image/png"),
            ("inline_pdf", "#pdf", "inline.pdf", PDF, "application/pdf"),
            ("unicode_content_disposition", "#unicode", UNICODE_FILENAME, PDF, "application/pdf"),
            ("browser_http_only_cookie", "#authenticated", "authenticated.png", PNG, "image/png"),
        ]:
            relative = decoded(browser.run(["get", "attr", selector, "href"]))["value"]
            raw = tool.invoke({"url": urljoin(url, relative), "path": str(folder),
                               "timeout_seconds": timeout, "expected_mime_type": mime})
            checks.append(verified(case, raw, folder / filename, payload))
        assert any(item == {"path": "/authenticated.png", "authenticated": True} for item in requests)
        after = decoded(browser.run(["tab", "list"]))["tabs"]
        tab_state = lambda tabs: sorted((item["tabId"], item["url"], item["active"]) for item in tabs)
        assert tab_state(after) == tab_state(before), "Resource saving changed browser tabs or navigation"
        checks.append({"case": "tabs_and_navigation_unchanged", "ok": True})

        for case, relative, filename, options in [
            ("html_login_rejected", "/login-as-image.png", "login.png", {}),
            ("http_error_rejected", "/404.png", "missing.png", {}),
            ("oversized_rejected", "/large.png", "large.png", {"max_bytes": 100}),
        ]:
            destination = folder / filename
            result = json.loads(tool.invoke({"url": urljoin(url, relative), "path": str(destination),
                                             "timeout_seconds": timeout, **options}))
            assert result.get("ok") is False, f"{case}: expected rejection"
            assert not destination.exists(), f"{case}: published a rejected response"
            checks.append({"case": case, "ok": True, "rejected": True, "error": result.get("error")})

        original = (folder / "inline.png").read_bytes()
        duplicate = json.loads(tool.invoke({"url": urljoin(url, "/inline.png"), "path": str(folder),
                                            "timeout_seconds": timeout}))
        assert duplicate.get("ok") is False
        assert (folder / "inline.png").read_bytes() == original
        checks.append({"case": "existing_file_preserved", "ok": True})

        # Keep the native event observer covered independently of automatic routing.
        started = time.monotonic()
        inline = json.loads(download(browser, selector="#inline", path=str(folder / "opened-image.png"),
                                     timeout_seconds=min(timeout, 10), strategy="click"))
        elapsed = time.monotonic() - started
        assert inline.get("ok") is False
        assert inline.get("data", {}).get("state") == "resource_opened", inline
        assert elapsed < 15, "Inline resource detection waited as if a download were in progress"
        decoded(download(browser, cancel=True))
        checks.append({"case": "inline_popup_detected_without_download_wait", "ok": True,
                       "elapsed_seconds": round(elapsed, 3), "state": "resource_opened"})
        tabs = decoded(browser.run(["tab", "list"]))["tabs"]
        image_tab = next(item for item in tabs if item["url"] == urljoin(url, "/inline.png"))
        decoded(browser.run(["tab", image_tab["tabId"]]))
        raw = tool.invoke({"url": image_tab["url"], "path": str(folder / "opened-image.png"),
                           "timeout_seconds": timeout})
        checks.append(verified("opened_inline_image", raw, folder / "opened-image.png", PNG))
    return checks


def check_live_samples(browser, folder, timeout=30):
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    url = "https://rpachallengeocr.azurewebsites.net/"
    tool = browser_download_tool(browser)
    decoded(browser.run(["open", url]))
    decoded(browser.run(["set", "viewport", "1440", "1100"]))
    decoded(browser.run(["wait", "#start"]))
    before = tab_state(browser)
    assert any(active and tab_url == url for _tab_id, tab_url, active in before)
    checks = []
    for filename, label, mime in [
        ("example.csv", "Download example CSV", "text/csv"),
        ("sample1.jpg", "Download sample invoice 1", "image/jpeg"),
        ("sample2.jpg", "Download sample invoice 2", "image/jpeg"),
    ]:
        selector = observed_link_ref(browser, label)
        observed = decoded(browser.run(["get", "attr", selector, "href"]))["value"]
        source = urljoin(url, observed)
        started = time.monotonic()
        inputs = {"selector": selector, "path": str(folder) + "/", "timeout_seconds": timeout}
        raw = tool.invoke(inputs)
        elapsed = time.monotonic() - started
        check = verified("live_auto_" + filename, raw, folder / filename)
        assert check["content_type"].split(";", 1)[0] == mime
        assert check["method"] == "cdp_network_resource"
        assert decoded(raw)["download_strategy"] == "resource"
        assert decoded(raw)["resource_request_dispatched"] is True
        assert check["requested_url"] == source
        assert tab_state(browser) == before, "Automatic live download changed browser tabs or navigation"
        data = (folder / filename).read_bytes()
        if filename.endswith(".jpg"):
            assert data.startswith(b"\xff\xd8\xff")
        else:
            assert data.startswith(b"ID,DueDate,InvoiceNo,InvoiceDate,CompanyName,TotalDue")
        check.update(tool="browser_download", selector=selector, elapsed_seconds=round(elapsed, 3),
                     tabs_unchanged=True, inputs=inputs, result=json.loads(raw))
        checks.append(check)
    checks.append({"case": "challenge_not_started_or_submitted", "ok": True})
    return checks


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "runs" / ("resource-verification-" + uuid4().hex[:8]))
    parser.add_argument("--chrome")
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--live-samples", action="store_true")
    args = parser.parse_args(argv)
    if not 0 < args.timeout <= 120:
        parser.error("--timeout must be between 0 and 120 seconds")
    folder = args.output_dir.resolve()
    if folder.exists() and any(folder.iterdir()):
        parser.error("Use a new output directory")
    folder.mkdir(parents=True, exist_ok=True)
    report = {"ok": False, "directory": str(folder), "checks": []}
    try:
        with isolated_browser(chrome_path=args.chrome, timeout=args.timeout) as browser:
            report["checks"].extend(check_fixture(browser, folder / "fixture", args.timeout))
            report["checks"].extend(check_auto_downloads(browser, folder / "auto", args.timeout))
            if args.live_samples:
                report["checks"].extend(check_live_samples(browser, folder / "live", args.timeout))
            report["ok"] = True
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
