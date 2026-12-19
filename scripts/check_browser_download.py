#!/usr/bin/env python3
"""Exercise real CDP downloads in a disposable Chrome profile and local server.

Run explicitly with `.venv/bin/python scripts/check_browser_download.py`.
The script prints JSON evidence, exits nonzero on failure, and never attaches to
an existing browser or imports an agent/model. Nothing is installed.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from toolset.browser.executor import BrowserExecutor
from toolset.browser.downloads import _browser_endpoint


HTTP_BYTES = b"RPA HTTP download\x00\xff\x80\r\n" + bytes(range(256)) * 64
BLOB_BYTES = b"RPA blob download\x00\xff\x80\r\n" + bytes(range(255, -1, -1)) * 8
PAGE = ("""<!doctype html><meta charset="utf-8"><title>Isolated RPA download check</title>
<a id="download" href="/download">HTTP download</a>
<a id="popup" href="/download" target="_blank">Popup download</a>
<button id="blob" onclick="saveBlob()">Blob download</button>
<script>
function saveBlob() {
  const url = URL.createObjectURL(new Blob([new Uint8Array(BLOB_PAYLOAD)],
    {type: 'application/octet-stream'}));
  const link = document.createElement('a');
  link.href = url; link.download = 'source-blob.bin';
  document.body.appendChild(link); link.click(); link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}
</script>""").replace("BLOB_PAYLOAD", json.dumps(list(BLOB_BYTES))).encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.path == "/download":
            body, content_type = HTTP_BYTES, "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Disposition", 'attachment; filename="source-http.bin"')
        elif self.path == "/":
            body, content_type = PAGE, "text/html; charset=utf-8"
            self.send_response(200)
        else:
            body, content_type = b"not found", "text/plain"
            self.send_response(404)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


@contextmanager
def isolated_environment(values):
    """Limit CLI configuration to this process and restore even on exceptions."""
    saved = dict(os.environ)
    saved_tempdir = tempfile.tempdir
    try:
        for name in list(os.environ):
            if name.startswith("AGENT_BROWSER_"):
                os.environ.pop(name)
        os.environ.update(values)
        tempfile.tempdir = None
        yield
    finally:
        tempfile.tempdir = saved_tempdir
        os.environ.clear()
        os.environ.update(saved)


def decoded(raw):
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict):
        raise RuntimeError(f"Expected JSON object, received {value!r}")
    if value.get("ok") is False or value.get("success") is False:
        raise RuntimeError(json.dumps(value, ensure_ascii=False))
    if value.get("output_complete") is False:
        raise RuntimeError("Browser result was truncated")
    if "stdout" in value:
        return decoded(value["stdout"])
    return value.get("data", value)


def chrome_binary(override):
    candidates = [override] if override else [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome"), shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    raise RuntimeError("Chrome/Chromium not found; pass --chrome /path/to/executable")


def wait_for_port(profile, chrome, timeout):
    deadline = time.monotonic() + timeout
    marker = profile / "DevToolsActivePort"
    while time.monotonic() < deadline:
        if chrome.poll() is not None:
            raise RuntimeError(f"Owned Chrome exited with status {chrome.returncode}")
        try:
            lines = marker.read_text().splitlines()
            if len(lines) == 2 and lines[0].isdigit() and lines[1].startswith("/devtools/browser/"):
                return int(lines[0]), lines[1]
        except OSError:
            pass
        time.sleep(0.05)
    raise TimeoutError("Owned Chrome did not publish DevToolsActivePort")


def native_chrome_command(binary):
    # A Rosetta Python otherwise starts the x64 slice of universal Chrome,
    # which Chrome itself warns is unsupported on Apple silicon.
    if sys.platform == "darwin":
        arm = subprocess.run(["/usr/sbin/sysctl", "-n", "hw.optional.arm64"],
                             capture_output=True, text=True, timeout=5, check=False)
        if arm.returncode == 0 and arm.stdout.strip() == "1":
            return ["/usr/bin/arch", "-arm64", binary]
    return [binary]


def verify_artifact(name, raw, destination, expected, original_filename):
    data = decoded(raw)
    if not destination.is_file():
        raise RuntimeError(f"{name}: destination file missing despite result {data}")
    actual = destination.read_bytes()
    if actual != expected:
        raise RuntimeError(f"{name}: downloaded content differs ({len(actual)} bytes)")
    digest = hashlib.sha256(actual).hexdigest()
    if (data.get("path") != str(destination) or data.get("bytes") != len(actual)
            or data.get("sha256") != digest or data.get("completed") is not True
            or data.get("local_verified") is not True):
        raise RuntimeError(f"{name}: tool metadata does not match the verified artifact: {data}")
    retained = Path(data.get("retained_directory", destination.parent))
    original = retained / original_filename
    if not original.is_file() or original.read_bytes() != expected:
        raise RuntimeError(f"{name}: Chrome's original named file was not retained: {original}")
    if data.get("browser_path") != str(original):
        raise RuntimeError(f"{name}: browser_path does not identify Chrome's retained file")
    return {"case": name, "bytes": len(actual), "sha256": digest,
            "contents_verified": True, "metadata_verified": True,
            "original_filename": original_filename, "chrome_source_retained": True,
            "browser_path": str(original)}


def verify_chrome_history(profile, checks):
    """Read filenames only from this test's stopped Chrome profile."""
    database = profile / "Default" / "History"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        rows = connection.execute("SELECT target_path, current_path FROM downloads ORDER BY id").fetchall()
    expected = [check["browser_path"] for check in checks if "browser_path" in check]
    actual = [target for target, _current in rows]
    if actual != expected or [current for _target, current in rows] != expected:
        raise RuntimeError(f"Chrome history paths differ: {rows!r}, expected {expected!r}")
    if any(not Path(current).is_file() for _target, current in rows):
        raise RuntimeError("Chrome history points to a removed original download")
    return {"case": "chrome_history_original_names", "filenames": [Path(path).name for path in actual],
            "all_original_files_exist": True, "all_original_paths_match": True}


def run_check(options):
    report = {"ok": False, "checks": [], "diagnostics": {}, "cleanup": {}}
    chrome = server = server_thread = None
    executable = shutil.which(options.agent_browser)
    if not executable:
        raise RuntimeError(f"CLI executable not found: {options.agent_browser}")
    # A short path avoids macOS's Unix socket path limit for the CLI daemon.
    with tempfile.TemporaryDirectory(prefix="rpa-dl-", dir="/tmp") as temporary:
        work = Path(temporary).resolve()
        profile = work / "profile"
        profile.mkdir()
        staging = work / "staging"
        staging.mkdir()
        config = work / "config.json"
        config.write_text("{}\n")
        log_path = work / "chrome.log"
        session = "dl-" + uuid.uuid4().hex[:10]
        report["session"] = session
        with log_path.open("wb") as chrome_log:
            try:
                chrome = subprocess.Popen([
                    *native_chrome_command(chrome_binary(options.chrome)), "--headless=new",
                    "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
                    f"--user-data-dir={profile}", "--no-first-run",
                    "--no-default-browser-check", "--disable-background-networking", "about:blank",
                ], stdout=chrome_log, stderr=subprocess.STDOUT)
                port, endpoint_path = wait_for_port(profile, chrome, options.timeout)
                report["diagnostics"].update(chrome_pid=chrome.pid, cdp_port=port)
                server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                server_thread = threading.Thread(target=server.serve_forever, daemon=True)
                server_thread.start()
                page_url = f"http://127.0.0.1:{server.server_port}/"
                with isolated_environment({
                    "AGENT_BROWSER_CDP": str(port), "RPA_CHROME_AUTOLAUNCH": "0",
                    "AGENT_BROWSER_SOCKET_DIR": str(work / "run"),
                    "AGENT_BROWSER_CONFIG": str(config),
                    "TMPDIR": str(staging),
                }):
                    executor = BrowserExecutor(session=session, executable=executable,
                                               timeout=options.timeout, groups=["Downloads", "Wait"])
                    try:
                        decoded(executor.run(["open", page_url]))
                        endpoint = decoded(executor.run(["get", "cdp-url"]))["cdpUrl"]
                        parsed = urlsplit(endpoint)
                        if (parsed.scheme != "ws" or parsed.hostname != "127.0.0.1"
                                or parsed.port != port):
                            raise RuntimeError(f"Unexpected browser endpoint: {endpoint}")
                        tabs = decoded(executor.run(["tab", "list"]))["tabs"]
                        active = [tab for tab in tabs if tab.get("active") and tab.get("url") == page_url]
                        if len(active) != 1 or not active[0].get("targetId"):
                            raise RuntimeError(f"Cannot confirm the owned page target: {tabs}")
                        if parsed.path not in {endpoint_path, "/devtools/page/" + active[0]["targetId"]}:
                            raise RuntimeError(f"Endpoint does not identify the owned browser/page: {endpoint}")
                        report["diagnostics"]["targetId"] = active[0]["targetId"]
                        report["diagnostics"]["endpoint_kind"] = "page" if "/page/" in parsed.path else "browser"
                        page_endpoint = f"ws://127.0.0.1:{port}/devtools/page/{active[0]['targetId']}"
                        resolved_endpoint = _browser_endpoint(page_endpoint, options.timeout)
                        if resolved_endpoint != f"ws://127.0.0.1:{port}{endpoint_path}":
                            raise RuntimeError(f"Page endpoint resolved to an unexpected browser: {resolved_endpoint}")
                        report["checks"].append({"case": "page_endpoint_normalization",
                                                 "matches_owned_browser": True})
                        tools = {tool.name: tool for tool in executor.tools}
                        for name, selector, expected, original_filename in [
                            ("http", "#download", HTTP_BYTES, "source-http.bin"),
                            ("blob", "#blob", BLOB_BYTES, "source-blob.bin"),
                        ]:
                            destination = work / f"saved {name}.bin"
                            raw = tools["browser_download"].invoke({
                                "selector": selector, "path": str(destination),
                                "timeout_seconds": options.timeout, "strategy": "click",
                            })
                            report["diagnostics"][f"{name}_result"] = raw
                            report["checks"].append(verify_artifact(name, raw, destination, expected,
                                                                    original_filename))
                        destination = work / "saved prepared.bin"
                        prepared = tools["browser_download_prepare"].invoke({
                            "path": str(destination), "timeout_seconds": options.timeout,
                        })
                        report["diagnostics"]["prepare_result"] = prepared
                        decoded(prepared)
                        decoded(executor.run(["click", "#download"]))
                        raw = tools["browser_wait_download"].invoke({"timeout_seconds": options.timeout})
                        report["diagnostics"]["prepared_wait_result"] = raw
                        report["checks"].append(verify_artifact("prepare_click_wait_alias", raw,
                                                                destination, HTTP_BYTES, "source-http.bin"))
                        prepared = tools["browser_download_prepare"].invoke({
                            "timeout_seconds": options.timeout,
                        })
                        report["diagnostics"]["no_path_prepare_result"] = prepared
                        decoded(prepared)
                        decoded(executor.run(["click", "#blob"]))
                        raw = tools["browser_download_wait"].invoke({"timeout_seconds": options.timeout})
                        report["diagnostics"]["no_path_wait_result"] = raw
                        destination = Path(decoded(raw)["path"])
                        if destination.name != "source-blob.bin":
                            raise RuntimeError(f"No-path download lost its original name: {destination.name}")
                        report["checks"].append(verify_artifact("prepare_blob_wait_without_path", raw,
                                                                destination, BLOB_BYTES, "source-blob.bin"))
                        raw = tools["browser_download"].invoke({
                            "selector": "#popup", "timeout_seconds": options.timeout, "strategy": "click",
                        })
                        report["diagnostics"]["popup_result"] = raw
                        popup_result = json.loads(raw)
                        resumed = False
                        if (popup_result.get("ok") is False
                                and popup_result.get("data", {}).get("action_dispatched") is True):
                            # Native click can time out waiting for a disappearing
                            # popup after it has already triggered the download.
                            # Resume the prepared observer; never click again.
                            raw = tools["browser_download_wait"].invoke({"timeout_seconds": options.timeout})
                            report["diagnostics"]["popup_resume_result"] = raw
                            resumed = True
                        destination = Path(decoded(raw)["path"])
                        if destination.name != "source-http.bin":
                            raise RuntimeError(f"Popup download lost its original name: {destination.name}")
                        popup_check = verify_artifact("popup_download_without_path", raw,
                                                      destination, HTTP_BYTES, "source-http.bin")
                        popup_check["resumed_without_reclick"] = resumed
                        report["checks"].append(popup_check)
                        report["ok"] = True
                    finally:
                        # This unique CLI session can only address the Chrome process above.
                        try:
                            report["cleanup"]["cli_close"] = decoded(executor.run(["close"]))
                        except Exception as exc:
                            report["cleanup"]["cli_close_error"] = str(exc)
                            report["ok"] = False
            except Exception as exc:
                report["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                if chrome is not None:
                    if chrome.poll() is None:
                        chrome.terminate()
                        try:
                            chrome.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            chrome.kill()
                            chrome.wait(timeout=5)
                    report["cleanup"]["owned_chrome_stopped"] = chrome.poll() is not None
                    if report["ok"]:
                        try:
                            report["checks"].append(verify_chrome_history(profile, report["checks"]))
                        except Exception as exc:
                            report["ok"] = False
                            report["error"] = f"Chrome history check: {type(exc).__name__}: {exc}"
                if server is not None:
                    server.shutdown()
                    server.server_close()
                if server_thread is not None:
                    server_thread.join(timeout=5)
                    report["cleanup"]["server_stopped"] = not server_thread.is_alive()
                if not report["ok"]:
                    report["diagnostics"]["chrome_log_tail"] = log_path.read_text(errors="replace")[-6000:]
        report["cleanup"]["temporary_files_removed"] = True
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", help="Chrome/Chromium executable")
    parser.add_argument("--agent-browser", default="agent-browser", help="agent-browser executable")
    parser.add_argument("--timeout", type=float, default=20, help="Per-operation deadline in seconds")
    options = parser.parse_args()
    if not 0 < options.timeout <= 120:
        parser.error("--timeout must be between 0 and 120 seconds")
    try:
        report = run_check(options)
    except Exception as exc:
        report = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
