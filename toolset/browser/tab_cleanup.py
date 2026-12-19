"""Close the browser tabs a run opened, leaving pre-existing tabs untouched.

Runs connect to a long-lived Chrome over CDP and their sessions only detach on
close, so every tab they open (recon session, resources opened in new tabs,
etc.) would otherwise survive the run. Leftover tabs of the same site pile up
and can cover the tab a later run works on (see runtime_executor's foreground
preflight).

Policy: take a snapshot of page targets at run start; at the end close every
page target that was not in the snapshot. If that would leave the browser with
no pages, the most recent page is kept so the window stays usable. Cleanup is
best effort: failures are reported, never raised.

Concurrent runs share the same Chrome, so a tab created during this run may
belong to another live run. Each tracker registers itself while it runs; if
another registered run is still alive at close, nothing is closed and this
run's new tabs are left pending. The last live run closes its own tabs and the
pending ones of runs that already finished.
"""
from __future__ import annotations

from toolset.file_lock import lock_file, unlock_file
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

DEFAULT_CDP = "9223"
REGISTRY = Path(__file__).resolve().parents[2] / ".rpa" / "browser" / "tab_runs"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def cdp_http_base(cdp: str | None) -> str | None:
    """HTTP discovery base for a CDP setting (port, http(s) URL or ws(s) URL)."""
    value = (cdp or "").strip()
    if not value:
        return None
    if value.isdigit():
        return f"http://127.0.0.1:{value}"
    parsed = urlparse(value)
    if parsed.scheme in {"http", "https", "ws", "wss"} and parsed.hostname:
        scheme = "https" if parsed.scheme in {"https", "wss"} else "http"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{scheme}://{parsed.hostname}{port}"
    return None


class RunTabTracker:
    def __init__(self, cdp: str | None = None, timeout: float = 3.0, registry: Path | None = None):
        self.base = cdp_http_base(cdp if cdp is not None else os.environ.get("AGENT_BROWSER_CDP", DEFAULT_CDP))
        self.timeout = timeout
        self.baseline: set[str] | None = None
        self.registry = Path(registry) if registry is not None else REGISTRY
        self.marker = self.registry / f"{os.getpid()}-{id(self)}.json"

    @contextmanager
    def _locked(self):
        self.registry.mkdir(parents=True, exist_ok=True)
        with open(self.registry / ".lock", "w") as lock:
            lock_file(lock)
            try:
                yield
            finally:
                unlock_file(lock)

    def _others_alive(self) -> bool:
        alive = False
        for marker in self.registry.glob("*-*.json"):
            if marker == self.marker:
                continue
            try:
                pid = int(marker.name.split("-", 1)[0])
            except ValueError:
                continue
            if _alive(pid):
                alive = True
            else:
                marker.unlink(missing_ok=True)  # run that died without closing
        return alive

    def _pending(self) -> set[str]:
        try:
            return set(json.loads((self.registry / "pending.json").read_text()))
        except (OSError, ValueError):
            return set()

    def _set_pending(self, ids: set[str]) -> None:
        (self.registry / "pending.json").write_text(json.dumps(sorted(ids)))

    def _pages(self) -> list[dict]:
        with urlopen(f"{self.base}/json/list", timeout=self.timeout) as response:
            targets = json.load(response)
        return [t for t in targets if isinstance(t, dict) and t.get("type") == "page" and isinstance(t.get("id"), str)]

    def _close(self, target_id: str) -> None:
        request = Request(f"{self.base}/json/close/{target_id}", method="PUT")
        with urlopen(request, timeout=self.timeout) as response:
            response.read()

    def start(self) -> "RunTabTracker":
        """Record pre-existing pages. Without a reachable browser nothing will be closed."""
        if self.base is None:
            return self
        try:
            self.baseline = {page["id"] for page in self._pages()}
        except Exception:
            # Browser not running yet (it may be auto-launched by the run): all
            # its pages will belong to this run.
            self.baseline = set()
        try:
            with self._locked():
                self.marker.write_text(json.dumps({"pid": os.getpid(), "started": time.time()}))
        except OSError:
            pass
        return self

    def close(self) -> dict:
        report = {"closed": [], "kept": [], "errors": []}
        if self.base is None or self.baseline is None:
            return report
        try:
            pages = self._pages()
        except Exception as exc:
            report["errors"].append(f"list: {type(exc).__name__}: {exc}")
            return report
        created = [page for page in pages if page["id"] not in self.baseline]
        try:
            with self._locked():
                self.marker.unlink(missing_ok=True)
                pending = self._pending()
                if self._others_alive():
                    # These tabs may belong to a run still working: leave them pending.
                    self._set_pending(pending | {page["id"] for page in created})
                    report["deferred"] = [page["id"] for page in created]
                    return report
                self._set_pending(set())
        except OSError as exc:
            report["errors"].append(f"registry: {type(exc).__name__}: {exc}")
            pending = set()
        current = {page["id"] for page in pages}
        created += [page for page in pages if page["id"] in pending and page["id"] in self.baseline]
        created = [page for page in created if page["id"] in current]
        if created and len(created) == len(pages):
            # /json/list lists the most recently active page first.
            report["kept"].append(created.pop(0)["id"])
        for page in created:
            try:
                self._close(page["id"])
                report["closed"].append(page["id"])
            except Exception as exc:
                report["errors"].append(f"{page['id']}: {type(exc).__name__}: {exc}")
        return report
