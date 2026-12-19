#!/usr/bin/env python3
"""Verify state preservation and hash-checked uploads with isolated local Chrome.

Only the disposable HTTP fixture is used. No personal tab or external website is
opened. The report retains the downloaded invoice and submitted CSV for review.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Thread
import time
from urllib.parse import urlsplit
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.check_browser_resources import PNG, decoded
from scripts.isolated_browser import isolated_browser


PAGE = b"""<!doctype html><meta charset="utf-8"><title>Stateful workflow fixture</title>
<button id="start">START</button><output id="status">Ready</output>
<output id="run" data-run-id=""></output>
<table><tbody id="rows"></tbody></table>
<button id="page1">Page 1</button><button id="page2">Page 2</button>
<a id="invoice" href="/invoice.png" target="_blank">Invoice</a>
<section id="submission" hidden><input id="csv" type="file" name="csv" style="display:none"></section>
<output id="receipt" data-count="0"></output>
<script>
(() => {
  let runId = '';
  let page = 1;
  let sends = 0;
  const byId = id => document.getElementById(id);
  function render() {
    byId('rows').replaceChildren();
    for (let position = (page - 1) * 2 + 1; position <= page * 2; position++) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.id = 'row-' + position;
      cell.textContent = runId.slice(0, 8) + '-row-' + position;
      row.append(cell);
      byId('rows').append(row);
    }
  }
  byId('start').addEventListener('click', () => {
    if (runId) return;
    runId = crypto.randomUUID();
    byId('run').dataset.runId = runId;
    byId('run').textContent = runId;
    byId('status').textContent = 'In Progress';
    byId('start').textContent = 'In Progress';
    byId('start').disabled = true;
    byId('submission').hidden = false;
    page = 1;
    render();
  });
  byId('page1').addEventListener('click', () => { page = 1; render(); });
  byId('page2').addEventListener('click', () => { page = 2; render(); });
  byId('csv').addEventListener('change', async event => {
    if (!runId || event.target.files.length !== 1) return;
    sends += 1;
    byId('receipt').dataset.count = String(sends);
    const file = event.target.files[0];
    const response = await fetch('/submit', {
      method: 'POST', body: file,
      headers: {'X-Run-ID': runId, 'X-Upload-Name': encodeURIComponent(file.name)}
    });
    byId('receipt').textContent = await response.text();
  });
})();
</script>
"""


@contextmanager
def stateful_server():
    """A reload really loses START, while pagination stays in one document."""
    requests = []
    submissions = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def send(self, status, body, mime):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            route = urlsplit(self.path).path
            requests.append(route)
            if route == "/":
                self.send(200, PAGE, "text/html; charset=utf-8")
            elif route == "/invoice.png":
                self.send(200, PNG, "image/png")
            else:
                self.send(404, b"not found", "text/plain")

        def do_POST(self):
            if urlsplit(self.path).path != "/submit":
                self.send(404, b"not found", "text/plain")
                return
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 1024 * 1024:
                self.send(413, b"too large", "text/plain")
                return
            body = self.rfile.read(length)
            submissions.append({"body": body, "run_id": self.headers.get("X-Run-ID"),
                                "filename": self.headers.get("X-Upload-Name"),
                                "sha256": hashlib.sha256(body).hexdigest()})
            self.send(200, b"ACCEPTED", "text/plain")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", requests, submissions
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def toolset(browser):
    from toolset.browser.executor import get_toolset

    return {tool.name: tool for tool in get_toolset(browser, groups=["Core", "Navigation", "Downloads"])}


def call(tools, name, **arguments):
    return decoded(tools[name].invoke(arguments))


def rejected(raw):
    value = json.loads(raw) if isinstance(raw, str) else raw
    assert isinstance(value, dict) and (value.get("ok") is False or value.get("success") is False), value
    return value


def attribute(browser, selector, name):
    return decoded(browser.run(["get", "attr", selector, name]))["value"]


def content(browser, selector):
    return decoded(browser.run(["get", "text", selector]))["text"]


def start_and_protect(browser, tools, url, timeout):
    decoded(browser.run(["open", url]))
    decoded(browser.run(["click", "#start"]))
    assert content(browser, "#status") == "In Progress"
    run_id = attribute(browser, "#run", "data-run-id")
    assert run_id
    protected = call(tools, "browser_protect_state", checks=[
        {"selector": "#status", "text": "In Progress"},
        {"selector": "#run", "attribute": "data-run-id", "value": run_id},
    ], timeout_seconds=timeout)
    return run_id, protected["guard_id"]


def wait_for_submission(submissions, timeout):
    deadline = time.monotonic() + timeout
    while not submissions and time.monotonic() < deadline:
        time.sleep(.02)
    assert len(submissions) == 1, f"Expected one submission; got {len(submissions)}"


def check_stateful_workflow(browser, folder, timeout=20):
    """Complete the fixture while blocking the navigation that broke the real run."""
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    tools = toolset(browser)
    checks = []
    with stateful_server() as (url, requests, submissions):
        guard_id = None
        try:
            run_id, guard_id = start_and_protect(browser, tools, url, timeout)
            first_ids = [content(browser, f"#row-{position}") for position in (1, 2)]
            checks.append({"case": "started_state_protected", "ok": True, "run_id": run_id,
                           "guard_id": guard_id, "ids": first_ids})

            before_requests = list(requests)
            for command in (["open", url + "invoice.png"], ["open", url], ["back"], ["reload"]):
                result = rejected(browser.run(command))
                assert not result.get("data", {}).get("action_dispatched", False), result
                assert requests == before_requests, (command, requests)
                assert attribute(browser, "#run", "data-run-id") == run_id
                assert content(browser, "#status") == "In Progress"
            checks.append({"case": "destructive_navigation_blocked", "ok": True,
                           "commands": ["open invoice", "open root", "back", "reload"],
                           "requests_dispatched": 0})

            # Separate tasks reconstruct tools. The guard must belong to the
            # browser session rather than a particular StructuredTool instance.
            tools = toolset(browser)
            call(tools, "browser_check_state", guard_id=guard_id, timeout_seconds=timeout)
            checks.append({"case": "guard_survives_toolset_reconstruction", "ok": True})

            downloaded = call(tools, "browser_save_resource", url=url + "invoice.png",
                              path=str(folder) + "/", timeout_seconds=timeout,
                              expected_mime_type="image/png")
            image_path = Path(downloaded["path"])
            assert image_path.read_bytes() == PNG
            assert image_path.name == "invoice.png" and downloaded["local_verified"] is True
            assert downloaded["sha256"] == hashlib.sha256(PNG).hexdigest()
            assert attribute(browser, "#run", "data-run-id") == run_id
            assert [content(browser, f"#row-{p}") for p in (1, 2)] == first_ids
            assert requests.count("/invoice.png") == 1
            checks.append({"case": "resource_download_preserves_started_document", "ok": True,
                           "path": str(image_path), "sha256": downloaded["sha256"]})

            decoded(browser.run(["click", "#page2"]))
            final_ids = [content(browser, f"#row-{p}") for p in (3, 4)]
            assert final_ids == [run_id[:8] + f"-row-{p}" for p in (3, 4)]
            call(tools, "browser_check_state", guard_id=guard_id, checks=[
                {"selector": f"#row-{p}", "text": row_id} for p, row_id in zip((3, 4), final_ids)
            ], timeout_seconds=timeout)
            checks.append({"case": "pagination_preserves_state_and_final_ids", "ok": True,
                           "ids": [*first_ids, *final_ids]})

            csv = folder / "result.csv"
            payload = ("ID,Value\r\n" + "".join(f"{row_id},{index}\r\n"
                       for index, row_id in enumerate([*first_ids, *final_ids], 1))).encode()
            csv.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            mismatch = rejected(tools["browser_upload_verified"].invoke({
                "selector": "#csv", "path": str(csv), "expected_sha256": "0" * 64,
                "guard_id": guard_id, "timeout_seconds": timeout,
            }))
            assert not mismatch.get("data", {}).get("selection_dispatched", False)
            assert not submissions and attribute(browser, "#receipt", "data-count") == "0"
            call(tools, "browser_check_state", guard_id=guard_id, timeout_seconds=timeout)
            checks.append({"case": "hash_mismatch_prevents_file_selection", "ok": True,
                           "submissions": 0})

            uploaded = call(tools, "browser_upload_verified", selector="#csv", path=str(csv),
                            expected_sha256=digest, guard_id=guard_id, timeout_seconds=timeout)
            assert uploaded["sha256"] == digest and uploaded["local_verified"] is True
            assert uploaded["selection_dispatched"] is True
            wait_for_submission(submissions, timeout)
            assert submissions[0] == {"body": payload, "run_id": run_id,
                                      "filename": "result.csv", "sha256": digest}
            decoded(browser.run(["wait", "--text", "ACCEPTED"]))
            assert content(browser, "#receipt") == "ACCEPTED"
            assert attribute(browser, "#receipt", "data-count") == "1"
            checks.append({"case": "verified_upload_submits_exact_bytes_once", "ok": True,
                           "source_path": str(csv), "sha256": digest, "bytes": len(payload),
                           "submissions": 1, "response_observed": "ACCEPTED"})

            repeated = rejected(tools["browser_upload_verified"].invoke({
                "selector": "#csv", "path": str(csv), "expected_sha256": digest,
                "guard_id": guard_id, "timeout_seconds": timeout,
            }))
            assert len(submissions) == 1
            assert attribute(browser, "#receipt", "data-count") == "1"
            checks.append({"case": "protected_submission_not_repeated", "ok": True,
                           "submissions": 1, "error": repeated.get("error")})
        finally:
            if guard_id:
                call(tools, "browser_release_state", guard_id=guard_id,
                     reason="Local verification complete; preserve evidence and close owned browser.")
    return checks


def reload_outside_adapter(browser, timeout):
    """Simulate a user/external client reload through the owned Chrome CDP target."""
    from toolset.browser.downloads import CDPConnection, _browser_endpoint

    tabs = decoded(browser.run(["tab"]))["tabs"]
    active = [tab for tab in tabs if tab.get("active")]
    assert len(active) == 1
    endpoint = decoded(browser.run(["get", "cdp-url"]))["cdpUrl"]
    connection = CDPConnection(_browser_endpoint(endpoint, timeout), timeout)
    session = None
    try:
        session = connection.request("Target.attachToTarget", {
            "targetId": active[0]["targetId"], "flatten": True}, timeout=timeout)["sessionId"]
        connection.request("Page.reload", {}, session_id=session, timeout=timeout)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            observed = connection.request("Runtime.evaluate", {
                "expression": "document.readyState === 'complete' && document.querySelector('#status')?.textContent === 'Ready'",
                "returnByValue": True}, session_id=session, timeout=max(.01, deadline - time.monotonic()))
            if observed.get("result", {}).get("value") is True:
                return
            time.sleep(.02)
        raise AssertionError("External reload did not reset the fixture")
    finally:
        if session:
            connection.request("Target.detachFromTarget", {"sessionId": session}, timeout=2)
        connection.close()


def check_external_state_loss(browser, folder, timeout=20):
    """Detect an external reload before any CSV can be selected."""
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    tools = toolset(browser)
    with stateful_server() as (url, requests, submissions):
        guard_id = None
        try:
            _run_id, guard_id = start_and_protect(browser, tools, url, timeout)
            csv = folder / "result.csv"
            payload = b"ID,Value\r\nold-id,1\r\n"
            csv.write_bytes(payload)
            reload_outside_adapter(browser, timeout)
            assert requests.count("/") == 2
            failed = rejected(tools["browser_check_state"].invoke({
                "guard_id": guard_id, "timeout_seconds": timeout}))
            upload = rejected(tools["browser_upload_verified"].invoke({
                "selector": "#csv", "path": str(csv),
                "expected_sha256": hashlib.sha256(payload).hexdigest(),
                "guard_id": guard_id, "timeout_seconds": timeout,
            }))
            resource = rejected(tools["browser_save_resource"].invoke({
                "url": url + "invoice.png", "path": str(folder / "stale-invoice.png"),
                "timeout_seconds": timeout,
            }))
            assert not submissions
            assert requests.count("/invoice.png") == 0
            assert resource["data"]["resource_request_dispatched"] is False
            assert attribute(browser, "#receipt", "data-count") == "0"
            return [{"case": "external_reload_detected_before_upload", "ok": True,
                     "submissions": 0, "check_error": failed.get("error"),
                     "upload_error": upload.get("error"), "resource_error": resource.get("error")}]
        finally:
            if guard_id:
                call(tools, "browser_release_state", guard_id=guard_id,
                     reason="Local test observed external state loss; abandon its old data.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path,
                        default=ROOT / "runs" / ("stateful-verification-" + uuid4().hex[:8]))
    parser.add_argument("--chrome")
    parser.add_argument("--timeout", type=float, default=20)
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
            report["checks"].extend(check_stateful_workflow(browser, folder / "workflow", args.timeout))
            report["checks"].extend(check_external_state_loss(browser, folder / "external-reload", args.timeout))
        report["ok"] = True
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
