"""Launch and close only the disposable Chrome owned by an acceptance run."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from toolset.browser.executor import BrowserExecutor


@contextmanager
def isolated_browser(*, chrome_path=None, headed=False, timeout=45):
    binary = chrome_path or next((path for path in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chromium-browser"),
    ) if path and Path(path).is_file()), None)
    if binary is None:
        raise RuntimeError("Chrome/Chromium is required; supply --chrome with its executable path")
    if shutil.which("agent-browser") is None:
        raise RuntimeError("agent-browser must be installed and available on PATH")
    command = [binary]
    if sys.platform == "darwin":
        arm = subprocess.run(["/usr/sbin/sysctl", "-n", "hw.optional.arm64"],
                             capture_output=True, text=True, timeout=5)
        if arm.returncode == 0 and arm.stdout.strip() == "1":
            command = ["/usr/bin/arch", "-arm64", binary]
    saved = dict(os.environ)
    with tempfile.TemporaryDirectory(prefix="ocr-ui-", dir="/tmp" if Path("/tmp").is_dir() else None) as temporary:
        work = Path(temporary).resolve()
        profile = work / "profile"
        profile.mkdir()
        config = work / "config.json"
        config.write_text("{}")
        process, executor = None, None
        with (work / "chrome.log").open("wb") as log:
            try:
                args = [*command, "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
                        f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                        "--disable-background-networking"]
                if not headed:
                    args.append("--headless=new")
                process = subprocess.Popen([*args, "about:blank"], stdout=log, stderr=subprocess.STDOUT)
                deadline = time.monotonic() + timeout
                marker = profile / "DevToolsActivePort"
                while not marker.is_file():
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError("Isolated Chrome did not publish its CDP port")
                    time.sleep(.05)
                port = marker.read_text().splitlines()[0]
                if not port.isdigit():
                    raise RuntimeError("Invalid isolated Chrome port metadata")
                for name in list(os.environ):
                    if name.startswith("AGENT_BROWSER_"):
                        os.environ.pop(name)
                os.environ.update(AGENT_BROWSER_CDP=port, AGENT_BROWSER_SOCKET_DIR=str(work / "run"),
                                  AGENT_BROWSER_CONFIG=str(config), RPA_CHROME_AUTOLAUNCH="0")
                executor = BrowserExecutor(session="ocr-" + uuid4().hex[:12], timeout=timeout,
                                           max_output=64000, groups=["Core", "Get info", "Wait", "Extraction"])
                yield executor
            finally:
                if executor is not None:
                    try:
                        executor.run(["close"])
                    except Exception:
                        pass
                if process is not None and process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                os.environ.clear()
                os.environ.update(saved)
