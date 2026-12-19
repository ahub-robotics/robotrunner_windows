"""Verified downloads for an existing local Chrome/CDP session.

The CLI's ``download`` command requires ownership of the browser process. This
adapter instead observes the actual tab before clicking, stages files under a
private directory and publishes only the file identified by a completed GUID.
Only regular files inside our private staging directory can be returned or
copied; a remote-reported path outside that directory is never opened.
"""
from __future__ import annotations

import atexit
from collections import deque
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection, HTTPSConnection
import ipaddress
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import tempfile
import threading
import time
import unicodedata
from typing import Any, Literal
from urllib.parse import urlsplit

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
from websockets.sync.client import connect


class DownloadError(Exception):
    pass


class InlineResourceOpened(DownloadError):
    """The clicked tab displayed a resource instead of starting a download."""


class _PreparationFailed(DownloadError):
    def __init__(self, job: Any, message: str):
        super().__init__(message)
        self.job = job


def _cli_data(raw: str) -> dict:
    try:
        outer = json.loads(raw)
        if outer.get("truncated") or outer.get("output_complete") is False:
            raise DownloadError("Incomplete browser command response")
        inner = json.loads(outer.get("stdout") or "{}")
        if (outer.get("ok") is not True or outer.get("exit_code", 0) != 0
                or inner.get("success") is not True or inner.get("error")):
            raise DownloadError(str(outer.get("error") or inner.get("error")
                                    or outer.get("stderr") or "Browser command failed"))
        if inner.get("_rpa_output", {}).get("complete") is False:
            raise DownloadError("Incomplete browser command response")
        if not isinstance(inner.get("data"), dict):
            raise DownloadError("Browser command returned no metadata")
        return inner["data"]
    except (ValueError, TypeError, AttributeError) as exc:
        raise DownloadError("Invalid browser command response") from exc


def _local_endpoint(endpoint: str) -> bool:
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"ws", "wss"} or parsed.username or parsed.password:
        return False
    if parsed.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(parsed.hostname or "").is_loopback
    except ValueError:
        return False


def _browser_endpoint(endpoint: str, timeout: float) -> str:
    """CLI versions may report a page socket. Use its browser's event socket."""
    parsed = urlsplit(endpoint)
    if parsed.path.startswith("/devtools/browser/"):
        return endpoint
    connection_type = HTTPSConnection if parsed.scheme == "wss" else HTTPConnection
    connection = connection_type(parsed.hostname, parsed.port, timeout=timeout)
    try:
        connection.request("GET", "/json/version")
        response = connection.getresponse()
        if response.status != 200:
            raise DownloadError("Cannot resolve the browser's download event endpoint")
        body = response.read(1024 * 1024 + 1)
        if len(body) > 1024 * 1024:
            raise DownloadError("Oversized Chrome endpoint metadata")
        resolved = json.loads(body).get("webSocketDebuggerUrl", "")
        browser = urlsplit(resolved)
        if (not _local_endpoint(resolved) or browser.port != parsed.port
                or not browser.path.startswith("/devtools/browser/")):
            raise DownloadError("Chrome returned an unexpected download event endpoint")
        return resolved
    finally:
        connection.close()


class CDPConnection:
    """Small synchronous CDP transport; command replies never discard events."""

    def __init__(self, endpoint: str, timeout: float):
        self.ws = connect(endpoint, proxy=None, open_timeout=timeout,
                          close_timeout=1, max_size=8 * 1024 * 1024)
        self.sequence = 0
        self.events: deque[dict] = deque()

    def request(self, method: str, params: dict | None = None, *,
                session_id: str | None = None, timeout: float = 10) -> dict:
        self.sequence += 1
        message = {"id": self.sequence, "method": method, "params": params or {}}
        if session_id:
            message["sessionId"] = session_id
        self.ws.send(json.dumps(message))
        deadline = time.monotonic() + timeout
        while True:
            reply = self._receive(deadline)
            if reply.get("id") == self.sequence:
                if "error" in reply:
                    raise DownloadError(f"{method}: {reply['error'].get('message', 'CDP error')}")
                return reply.get("result", {})
            if "method" in reply:
                self.events.append(reply)

    def _receive(self, deadline: float) -> dict:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Download time budget exhausted")
        return json.loads(self.ws.recv(timeout=remaining))

    def next_event(self, deadline: float) -> dict:
        while True:
            reply = self.events.popleft() if self.events else self._receive(deadline)
            if "method" in reply:
                return reply

    def close(self):
        self.ws.close()


def _frames(tree: dict) -> set[str]:
    result = {tree["frame"]["id"]}
    for child in tree.get("childFrames", []):
        result.update(_frames(child))
    return result


def _filename(value: Any) -> str:
    if (not isinstance(value, str) or not value or value in {".", ".."}
            or "/" in value or "\\" in value or PureWindowsPath(value).drive
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        raise DownloadError("Chrome did not provide a safe original download filename")
    return value


def _destination(path: str, overwrite: bool, *, filename: str | None = None) -> Path:
    destination = Path(path).expanduser().absolute()
    if destination.is_symlink():
        raise DownloadError("Download destination must not be a symbolic link")
    if destination.is_dir() or path.endswith(("/", os.sep)):
        destination.mkdir(parents=True, exist_ok=True)
        if filename is None:  # preflight before the original name is known
            return destination.resolve()
        return _destination(str(destination / _filename(filename)), overwrite)
    if destination.exists() and (not overwrite or not destination.is_file()):
        raise DownloadError("Download destination already exists; use another path or overwrite=true")
    destination.parent.mkdir(parents=True, exist_ok=True)
    return destination.parent.resolve() / destination.name


def _verify(source: Path, expected_bytes: int | None) -> dict:
    """Verify in place so Chrome's download history can still open its file."""
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise DownloadError("Downloaded artifact is not a regular file")
    with os.fdopen(os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
        before = os.fstat(stream.fileno())
        if (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino):
            raise DownloadError("Downloaded artifact changed before verification")
        if expected_bytes is not None and before.st_size != expected_bytes:
            raise DownloadError("Downloaded artifact size does not match the completed event")
        digest = hashlib.sha256()
        size = 0
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
        after = os.fstat(stream.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns) or size != before.st_size:
            raise DownloadError("Downloaded artifact changed during verification")
    return {"path": str(source), "bytes": size, "sha256": digest.hexdigest(),
            "completed": True, "local_verified": True}


def _publish(source: Path, destination: Path, overwrite: bool, expected_bytes: int | None,
             *, deadline: float | None = None) -> dict:
    """Copy across filesystems and atomically publish without clobbering by default."""
    temporary: str | None = None

    def check_time():
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("File publication time budget exhausted")

    try:
        check_time()
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise DownloadError("Downloaded artifact is not a regular file")
        with os.fdopen(os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as src:
            before = os.fstat(src.fileno())
            if (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino):
                raise DownloadError("Downloaded artifact changed before verification")
            if expected_bytes is not None and before.st_size != expected_bytes:
                raise DownloadError("Downloaded artifact size does not match the completed event")
            fd, temporary = tempfile.mkstemp(prefix=".rpa-download-", dir=destination.parent)
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(fd, "wb") as dst:
                for chunk in iter(lambda: src.read(1024 * 1024), b""):
                    check_time()
                    dst.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
                dst.flush()
                os.fsync(dst.fileno())
            after = os.fstat(src.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns) or size != before.st_size:
                raise DownloadError("Downloaded artifact changed during verification")
        if destination.is_symlink():
            raise DownloadError("Download destination became a symbolic link")
        check_time()
        if overwrite:
            os.replace(temporary, destination)
        else:
            os.link(temporary, destination)  # atomic no-clobber, including dangling symlinks
        return {"path": str(destination), "bytes": size, "sha256": digest.hexdigest(),
                "completed": True, "local_verified": True}
    finally:
        if temporary:
            Path(temporary).unlink(missing_ok=True)


class DownloadJob:
    def __init__(self, endpoint: str, target_id: str, timeout: float):
        self.endpoint = endpoint
        self.target_id = target_id
        self.stage = Path(tempfile.mkdtemp(prefix="rpa-browser-download-"))
        self.cdp: CDPConnection | None = None
        self.context: dict = {}
        self.behavior_changed = False
        self.frames: set[str] = set()
        self.targets = {target_id}
        self.initial_targets: set[str] = set()
        self.page_session: str | None = None
        self.main_frame: str | None = None
        self.inline_resource: dict | None = None
        self.guid: str | None = None
        self.begin: dict = {}
        self.observed_names: dict[str, str] = {}
        self.progress: dict = {}
        self.state = "prepared"
        # A caller may trigger the action separately after prepare(). Only the
        # combined tool can affirm whether it dispatched a click itself.
        self.action_dispatched: bool | None = None
        self.path: str | None = None
        self.overwrite = False
        self.cleanup_error: str | None = None
        deadline = time.monotonic() + timeout
        try:
            self.cdp = CDPConnection(endpoint, max(.001, deadline - time.monotonic()))
            def request(method, params=None, **kwargs):
                return self.cdp.request(method, params, timeout=max(.001, deadline - time.monotonic()), **kwargs)
            target = request("Target.getTargetInfo", {"targetId": target_id})["targetInfo"]
            if target.get("browserContextId"):
                self.context = {"browserContextId": target["browserContextId"]}
            session = request("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]
            self.page_session = session
            frame_tree = request("Page.getFrameTree", session_id=session)["frameTree"]
            self.frames = _frames(frame_tree)
            self.main_frame = frame_tree["frame"]["id"]
            request("Page.enable", session_id=session)
            self.initial_targets = {info["targetId"] for info in
                                    request("Target.getTargets").get("targetInfos", [])}
            request("Target.setDiscoverTargets", {"discover": True})
            # Mark before the call: a lost response may still have applied it.
            self.behavior_changed = True
            request("Browser.setDownloadBehavior", {
                **self.context, "behavior": "allow", "downloadPath": str(self.stage),
                "eventsEnabled": True,
            })
        except Exception as exc:
            self.restore()
            if self.cleanup_error:
                self.state = "setup_failed"
                self.action_dispatched = False
                raise _PreparationFailed(self, str(exc)) from exc
            self.close()
            raise

    def metadata(self) -> dict:
        return {"state": self.state, "guid": self.guid,
                "action_dispatched": self.action_dispatched,
                "staging_directory": str(self.stage),
                "suggested_filename": self.begin.get("suggestedFilename"),
                **({"inline_resource": self.inline_resource} if self.inline_resource else {}),
                **({"restore_error": self.cleanup_error} if self.cleanup_error else {})}

    def restore(self):
        if self.behavior_changed and self.cdp:
            try:
                self.cdp.request("Browser.setDownloadBehavior", {
                    **self.context, "behavior": "default", "eventsEnabled": True,
                }, timeout=2)
                self.behavior_changed = False
                self.cleanup_error = None
            except Exception as exc:
                self.cleanup_error = f"Could not restore Chrome download preferences: {exc}"

    def _observe_inline_frame(self, frame: dict, target_id: str):
        mime = str(frame.get("mimeType", "")).lower().split(";", 1)[0]
        url = frame.get("url")
        if (not self.guid and isinstance(url, str) and urlsplit(url).scheme in {"http", "https"}
                and (mime.startswith("image/") or mime == "application/pdf")):
            self.inline_resource = {"url": url, "mime_type": mime, "target_id": target_id}
            self.state = "resource_opened"
            raise InlineResourceOpened(
                "The link opened an inline image/PDF instead of a browser download. "
                "Stop this observation with browser_download_cancel, then use browser_save_resource "
                "with the observed URL. Do not click again or keep waiting for a download event.")

    def _inspect_popup_resource(self, target_id: str, deadline: float):
        """Inspect only an attributed popup; never navigate or evaluate page code."""
        session = None
        frame = None
        try:
            remaining = max(.001, deadline - time.monotonic())
            session = self.cdp.request("Target.attachToTarget", {"targetId": target_id, "flatten": True},
                                       timeout=remaining)["sessionId"]
            frame = self.cdp.request("Page.getFrameTree", session_id=session,
                                     timeout=max(.001, deadline - time.monotonic()))["frameTree"]["frame"]
        except (DownloadError, TimeoutError, KeyError):
            # Attachment popups can disappear before inspection. Their download
            # events still identify a completed artifact and must remain usable.
            pass
        finally:
            if session:
                try:
                    self.cdp.request("Target.detachFromTarget", {"sessionId": session},
                                     timeout=max(.001, min(1, deadline - time.monotonic())))
                except Exception:
                    pass
        if frame:
            self._observe_inline_frame(frame, target_id)

    def wait(self, timeout: float):
        deadline = time.monotonic() + timeout
        assert self.cdp is not None
        if self.state == "resource_opened":
            raise InlineResourceOpened("An inline resource was observed; use browser_download_cancel "
                                       "then browser_save_resource, without repeating the click.")
        if self.state in {"canceled", "ambiguous", "setup_failed"}:
            raise DownloadError("Download observation is terminal; inspect retained files and stop observation before another action")
        while self.state != "completed":
            event = self.cdp.next_event(deadline)
            params = event.get("params", {})
            if event.get("method") in {"Target.targetCreated", "Target.targetInfoChanged"}:
                target = params.get("targetInfo", {})
                # A download link with target=_blank gets a new frame ID even
                # though its popup may close before the download completes.
                # Keep only new targets whose opener belongs to this action's
                # tab/frame/context, and retain IDs after targetDestroyed.
                target_id = target.get("targetId")
                if (isinstance(target_id, str) and target_id not in self.initial_targets
                        and target.get("type") == "page"
                        and target.get("openerId") in self.targets
                        and target.get("openerFrameId") in self.frames
                        and target.get("browserContextId") == self.context.get("browserContextId")):
                    self.targets.add(target_id)
                    self.frames.add(target_id)
                    if not self.guid and urlsplit(str(target.get("url", ""))).scheme in {"http", "https"}:
                        self._inspect_popup_resource(target_id, deadline)
            elif event.get("sessionId") == self.page_session:
                if (event.get("method") == "Page.frameAttached"
                        and params.get("parentFrameId") in self.frames
                        and isinstance(params.get("frameId"), str)):
                    self.frames.add(params["frameId"])
                elif event.get("method") == "Page.frameNavigated":
                    frame = params.get("frame", {})
                    if frame.get("id") == self.main_frame:
                        self._observe_inline_frame(frame, self.target_id)
                    if frame.get("parentId") in self.frames and isinstance(frame.get("id"), str):
                        self.frames.add(frame["id"])
            if event.get("method") == "Browser.downloadWillBegin":
                if isinstance(params.get("guid"), str) and isinstance(params.get("suggestedFilename"), str):
                    self.observed_names[params["guid"]] = params["suggestedFilename"]
            if event.get("method") == "Browser.downloadWillBegin" and params.get("frameId") in self.frames:
                guid = params.get("guid", "")
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", guid):
                    raise DownloadError("Invalid download identifier")
                if self.guid and self.guid != guid:
                    self.state = "ambiguous"
                    raise DownloadError("Multiple downloads started in the selected tab; staged files retained")
                self.guid, self.begin, self.state = guid, params, "in_progress"
            elif event.get("method") == "Browser.downloadProgress" and self.guid and params.get("guid") == self.guid:
                self.progress = params
                if params.get("state") == "canceled":
                    self.state = "canceled"
                    raise DownloadError("Chrome canceled the download")
                if params.get("state") == "completed":
                    self.state = "completed"

    def source(self) -> Path:
        """Resolve this GUID's completed file without selecting a different download."""
        assert self.guid is not None and self.state == "completed"
        stage = self.stage.resolve()
        reported = self.progress.get("filePath")
        if reported is not None:
            if not isinstance(reported, str) or not reported:
                raise DownloadError("Chrome returned an invalid downloaded file path")
            source = Path(reported)
            if (not source.is_absolute() or ".." in source.parts
                    or source.parent.resolve() != stage):
                raise DownloadError("Chrome's completed file path is outside this download's private staging directory")
            source = stage / _filename(source.name)
        else:
            name = _filename(self.begin.get("suggestedFilename"))
            key = unicodedata.normalize("NFC", name).casefold()
            if any(guid != self.guid and unicodedata.normalize("NFC", other).casefold() == key
                   for guid, other in self.observed_names.items()):
                raise DownloadError("Several downloads share this filename; Chrome did not identify their exact file paths")
            source = stage / name
        if source.is_symlink():
            raise DownloadError("Downloaded artifact must not be a symbolic link")
        if not source.exists():
            raise DownloadError("Chrome completed the download but its staged file is not accessible locally")
        return source

    def publish(self, path: str | None, overwrite: bool) -> dict:
        source = self.source()
        received = self.progress.get("receivedBytes")
        expected = int(received) if isinstance(received, (float, int)) and received >= 0 else None
        if path:
            destination = _destination(path, overwrite, filename=source.name)
            result = (_verify(source, expected) if destination == source else
                      _publish(source, destination, overwrite, expected))
        else:
            result = _verify(source, expected)
        # Preserve Chrome's own artifact, including when a custom output copy is
        # requested. Deleting it breaks Open/Show in folder in download history.
        result.update(guid=self.guid, suggested_filename=self.begin.get("suggestedFilename"),
                      filename=Path(result["path"]).name, browser_path=str(source))
        return result

    def close(self):
        self.restore()
        if self.cdp:
            try:
                self.cdp.close()
            except Exception:
                pass
        try:
            self.stage.rmdir()  # never delete unfinished or unrelated downloads
        except OSError:
            pass


_JOBS: dict[str, DownloadJob] = {}
_GUARD = threading.RLock()


@contextmanager
def _transaction(executor: Any, timeout: float):
    if hasattr(executor, "transaction"):
        with executor.transaction(timeout_seconds=timeout):
            yield
    else:
        lock = executor.lock
        if not lock.acquire(timeout=max(0, timeout)):
            raise TimeoutError("Timed out waiting for the browser session")
        try:
            yield
        finally:
            lock.release()


def _prepare(executor: Any, timeout: float) -> DownloadJob:
    deadline = time.monotonic() + timeout
    if executor.session in _JOBS:
        raise DownloadError("A download is already prepared or pending; use browser_download_wait or browser_download_cancel before another click")
    # tab both initializes an unconnected CLI session and identifies its actual
    # active target. Avoid guessing from URL, environment or tab order.
    tabs = _cli_data(executor.run(["tab"]))["tabs"]
    active = [tab for tab in tabs if tab.get("active") is True]
    if len(active) != 1 or not active[0].get("targetId"):
        raise DownloadError("Cannot identify the active browser tab")
    endpoint = _cli_data(executor.run(["get", "cdp-url"])).get("cdpUrl", "")
    if not isinstance(endpoint, str) or not _local_endpoint(endpoint):
        raise DownloadError("Local download requires a local Chrome CDP endpoint; remote providers need their artifact-download API")
    endpoint = _browser_endpoint(endpoint, max(.001, deadline - time.monotonic()))
    # Two agent-browser sessions can point at the same Chrome. Do not let our
    # own adapters change one another's staging directory.
    if any(urlsplit(job.endpoint).path == urlsplit(endpoint).path for job in _JOBS.values()):
        raise DownloadError("Another session has a prepared download in this browser")
    try:
        job = DownloadJob(endpoint, active[0]["targetId"], max(.001, deadline - time.monotonic()))
    except _PreparationFailed as exc:
        _JOBS[executor.session] = exc.job
        raise
    _JOBS[executor.session] = job
    return job


def _result(ok: bool, data: dict, error: str | None = None) -> str:
    return json.dumps({"ok": ok, **({"error": error} if error else {}), "data": data}, ensure_ascii=False)


def download(executor: Any, *, selector: str | None = None, path: str | None = None,
             timeout_seconds: float = 90, overwrite: bool = False, prepare: bool = False,
             cancel: bool = False, strategy: Literal["auto", "click"] = "auto") -> str:
    """Route file links to resource saving; observe clicks for generated downloads."""
    deadline = time.monotonic() + timeout_seconds
    try:
        with _transaction(executor, timeout_seconds):
            acquired = _GUARD.acquire(timeout=max(0, deadline - time.monotonic()))
            if not acquired:
                raise TimeoutError("Timed out waiting for another download operation")
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Download time budget exhausted")
                return _download(executor, selector=selector, path=path,
                                 timeout_seconds=remaining, overwrite=overwrite,
                                 prepare=prepare, cancel=cancel, strategy=strategy)
            finally:
                _GUARD.release()
    except Exception as exc:
        return _result(False, {"action_dispatched": False}, str(exc) or type(exc).__name__)


def _download(executor: Any, *, selector: str | None, path: str | None,
              timeout_seconds: float, overwrite: bool, prepare: bool, cancel: bool,
              strategy: Literal["auto", "click"] = "auto") -> str:
    job = None
    observation_used = False
    deadline = time.monotonic() + timeout_seconds

    def remaining():
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise TimeoutError("Download time budget exhausted")
        return budget

    try:
        if strategy not in {"auto", "click"}:
            raise DownloadError("Download strategy must be auto or click")
        job = _JOBS.get(executor.session)
        if cancel:
            if job:
                job.restore()
                if job.cleanup_error:
                    raise DownloadError(job.cleanup_error)
                job.close()
                _JOBS.pop(executor.session, None)
            return _result(True, {"observation_stopped": True, "files_retained": True,
                                  **(job.metadata() if job else {})})
        if path:
            _destination(path, overwrite)  # fail predictable collisions before clicking
        if selector is not None and not prepare and strategy == "auto":
            if job is not None:
                raise DownloadError("A download is already prepared or pending; inspect it and use browser_download_wait or browser_download_cancel before another download")
            from toolset.browser.download_routing import inspect_download_link
            from toolset.browser.resources import save_resource

            link = inspect_download_link(executor, selector, remaining())
            if link is not None:
                # Exactly one resource request, with no speculative click or retry
                # after failure: signed links can be valid for a single request.
                result = json.loads(save_resource(executor, url=link["url"], path=path,
                                                  timeout_seconds=remaining(), overwrite=overwrite))
                result["data"].update(download_strategy="resource", source_link=link)
                return json.dumps(result, ensure_ascii=False)
        if prepare or selector is not None:
            job = _prepare(executor, remaining())
            job.path, job.overwrite = path, overwrite
        if prepare:
            return _result(True, job.metadata())
        if job is None:
            if path:
                raise DownloadError("No prepared download: use browser_download(selector, path), or browser_download_prepare before clicking and then browser_download_wait(path). An untracked remote path cannot be safely moved locally")
            data = _cli_data(executor.run(["wait", "--download", "--timeout", str(max(1, int((deadline - time.monotonic()) * 1000)))]))
            return _result(True, {"completed": True, "local_verified": False,
                                  "reported_path": data.get("path"),
                                  "correlated_to_action": False})
        observation_used = True
        if selector is not None:
            remaining()
            job.action_dispatched = True  # a failed reply can still have clicked
            _cli_data(executor.run(["click", selector]))
        try:
            job.wait(remaining())
            data = job.publish(path or job.path, overwrite if path else job.overwrite)
        finally:
            job.restore()
        job.close()
        _JOBS.pop(executor.session, None)
        data.update(action_dispatched=job.action_dispatched, download_strategy="click")
        if job.stage.exists():
            data["retained_directory"] = str(job.stage)
        if job.cleanup_error:
            data["restore_error"] = job.cleanup_error
        return _result(True, data)
    except Exception as exc:
        if isinstance(exc, _PreparationFailed):
            job = exc.job
        if job and observation_used:
            job.restore()
        data = job.metadata() if job else {"action_dispatched": False}
        data["recovery"] = ("Use browser_download_cancel, then browser_save_resource with inline_resource.url; "
                            "do not repeat the click or wait for a download that did not start."
                            if job and job.state == "resource_opened" else
                            "Use browser_download_cancel to retry restoring Chrome defaults; no click was dispatched."
                            if job and job.state == "setup_failed" else
                            "No download start was observed. Inspect the tab and action outcome before recovery; do not blindly repeat the click or wait. If an observed HTTP(S) file URL can be saved directly, cancel this observation then use browser_save_resource."
                            if job and not job.guid else
                            "Use browser_download_wait to resume without another click, or browser_download_cancel to stop observing; files are retained."
                            if job else "Correct the configuration or destination before triggering a download.")
        return _result(False, data, str(exc) or type(exc).__name__)


class DownloadArgs(BaseModel):
    selector: str = Field(min_length=1, description="Element selector or observed @ref that triggers a download")
    path: str | None = Field(default=None, min_length=1, description="Optional exact output filename or directory (existing or ending in /). Omit to keep Chrome's original filename and extension")
    timeout_seconds: float = Field(default=90, gt=0, le=600, allow_inf_nan=False)
    overwrite: bool = Field(default=False, description="Explicitly replace an existing output file")
    strategy: Literal["auto", "click"] = Field(default="auto", description="auto saves an observed direct HTTP(S) file link through the browser session without clicking; other controls use one click plus download events. click explicitly requires the UI action (generated files, forms, blobs or custom link behavior)")


class WaitDownloadArgs(BaseModel):
    path: str | None = Field(default=None, min_length=1, description="Optional output filename or directory for a prepared download. Omit to preserve Chrome's original name and extension")
    timeout_seconds: float = Field(default=90, gt=0, le=600, allow_inf_nan=False)
    overwrite: bool = False


class CancelDownloadArgs(BaseModel):
    pass


def adapt_download_tools(executor: Any, toolsets: dict) -> dict:
    for group_tools in toolsets.values():
        for index, tool in enumerate(group_tools):
            if tool.name == "browser_download":
                group_tools[index] = StructuredTool.from_function(
                    func=lambda **kwargs: download(executor, **kwargs), name=tool.name,
                    description="Save a verified local file from an observed selector or @ref in Chrome/CDP. Default strategy=auto saves direct HTTP(S) file links (CSV, images, PDF, etc.) using the browser session without clicking or waiting for download events. Other controls use one click and event observation; strategy=click explicitly requires that UI action. Preserves filename/extension for directory paths. The tool itself checks the destination before acting: it creates a missing folder and, unless overwrite=true, refuses an existing file before clicking or fetching, so no separate filesystem check is needed. Returns local path, bytes and SHA-256. Resource failures do not trigger a fallback click. Only resume browser_download_wait for an actual pending download; without a GUID inspect the outcome first.",
                    args_schema=DownloadArgs)
            elif tool.name in {"browser_download_wait", "browser_wait_download"}:
                group_tools[index] = StructuredTool.from_function(
                    func=lambda **kwargs: download(executor, **kwargs), name=tool.name,
                    description="Resume a prepared/pending download without clicking again; verify and save its local file. Prepare before a separate click. After a timeout with no GUID, inspect the tab/action outcome before another wait; an inline resource needs browser_save_resource after canceling observation. Without preparation and without path, only reports the CLI's oldest unclaimed download, which may be old and is not locally verified.",
                    args_schema=WaitDownloadArgs)
    if "Downloads" in toolsets:
        from toolset.browser.resources import make_resource_tool

        toolsets["Downloads"].extend([
            make_resource_tool(executor),
            StructuredTool.from_function(
                func=lambda **kwargs: download(executor, prepare=True, **kwargs),
                name="browser_download_prepare", args_schema=WaitDownloadArgs,
                description="Prepare download observation in the current tab BEFORE a separate click/submission. Then trigger the action once and use browser_download_wait. Temporarily stages downloads in this Chrome context; wait/cancel restores Chrome defaults."),
            StructuredTool.from_function(
                func=lambda: download(executor, cancel=True), name="browser_download_cancel",
                args_schema=CancelDownloadArgs,
                description="Stop the pending download observation and restore Chrome defaults. Does not cancel the website action or delete downloaded/partial files. Inspect retained files before another click."),
        ])
    return toolsets


@atexit.register
def _close_downloads():
    for job in list(_JOBS.values()):
        job.close()
    _JOBS.clear()
