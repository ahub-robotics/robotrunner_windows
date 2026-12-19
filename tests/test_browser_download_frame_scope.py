"""Real regression: CLI eval and element selectors have different frame scopes."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
from threading import Thread
from unittest.mock import Mock

import pytest

from scripts.check_browser_resources import decoded
from scripts.isolated_browser import isolated_browser
from toolset.browser.downloads import download


@contextmanager
def framed_files(same_href):
    requests = []
    main_href = "data.csv" if same_href else "/main.csv"
    frame_href = "data.csv" if same_href else "/frame.csv"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            requests.append(self.path)
            mime = "text/html; charset=utf-8"
            if self.path == "/frame":
                body = (f'<base href="/child/"><a id="download" href="{frame_href}">'
                        'Frame CSV</a>').encode()
            elif self.path.endswith(".csv"):
                body, mime = b"ID,Source\n1,unexpected-download\n", "text/csv"
            else:
                body = (f'<base href="/parent/"><a id="download" href="{main_href}">'
                        'Main CSV</a><iframe id="f" src="/frame"></iframe>').encode()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", requests, frame_href
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.tools
@pytest.mark.parametrize("same_href", [False, True], ids=["different-hrefs", "same-href-different-base"])
def test_auto_download_rejects_unverifiable_css_frame_scope(tmp_path, monkeypatch, same_href):
    if not shutil.which("agent-browser"):
        pytest.skip("agent-browser is not installed")
    if not (Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome").is_file()
            or any(shutil.which(name) for name in ("google-chrome", "chromium", "chromium-browser"))):
        pytest.skip("Chrome/Chromium is not installed")
    with framed_files(same_href) as (url, requests, frame_href), isolated_browser(timeout=20) as browser:
        decoded(browser.run(["open", url]))
        decoded(browser.run(["frame", "#f"]))
        # Native element reads honor the selected iframe. Fixed eval in this CLI
        # runs in the main document, where the same CSS selector also matches.
        assert decoded(browser.run(["get", "attr", "#download", "href"]))["value"] == frame_href
        tracked = Mock(wraps=browser.run)
        monkeypatch.setattr(browser, "run", tracked)
        for frame in (None, "main"):
            if frame:
                decoded(browser.run(["frame", frame]))
            result = json.loads(download(browser, selector="#download", path=str(tmp_path),
                                         timeout_seconds=3))
            assert result["ok"] is False, "An unverified frame scope must not select another document's URL"
            assert result["data"]["action_dispatched"] is False
            assert not result["data"].get("resource_request_dispatched", False)
            assert "frame" in result["error"].lower()
        assert not any(path.endswith(".csv") for path in requests), requests
        assert not any(call.args[0][0] == "click" for call in tracked.call_args_list)
        assert not list(tmp_path.iterdir())
