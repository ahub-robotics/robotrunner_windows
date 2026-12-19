"""Save an observed HTTP resource through Chrome without another page action.

Inline images/PDFs need not emit browser download events. This adapter reads a
separate, explicit GET using the active frame's session, then atomically saves
the returned bytes. Cookies remain inside Chrome. It does not replay a click.
"""
from __future__ import annotations

import base64
from email.message import Message
from email.utils import collapse_rfc2231_value
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import Any
from urllib.parse import unquote, urlsplit

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from toolset.browser import downloads


_EXTENSIONS = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "image/bmp": ".bmp", "image/tiff": ".tiff",
    "image/svg+xml": ".svg", "image/x-icon": ".ico", "image/avif": ".avif",
    "application/pdf": ".pdf", "text/csv": ".csv", "text/plain": ".txt",
    "application/json": ".json", "application/xml": ".xml", "text/xml": ".xml",
    "application/zip": ".zip", "application/gzip": ".gz",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls", "application/octet-stream": ".bin",
}
_MIMES = {extension: mime for mime, extension in _EXTENSIONS.items()}
_MIMES.update({".jpeg": "image/jpeg", ".tif": "image/tiff"})
_MIME_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg",
                 "application/x-pdf": "application/pdf", "application/x-zip-compressed": "application/zip"}


class SaveResourceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=16384,
                     description="Absolute HTTP(S) resource URL already observed in the page/tab/link; never invent a URL")
    path: str | None = Field(default=None, min_length=1,
                            description="Output filename or directory (existing or ending in /). Omit to keep the inferred original filename in a private local directory")
    timeout_seconds: float = Field(default=90, gt=0, le=600, allow_inf_nan=False)
    max_bytes: int = Field(default=64 * 1024 * 1024, gt=0, le=512 * 1024 * 1024, strict=True)
    overwrite: bool = False
    expected_mime_type: str | None = Field(default=None, max_length=200,
                                          description="Expected MIME type, e.g. image/jpeg, application/pdf or image/*; HTML is always rejected")


def _url(value: str):
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise downloads.DownloadError("Resource URL contains invalid characters")
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError()
        parsed.port
    except ValueError as exc:
        raise downloads.DownloadError("Resource URL must be absolute HTTP(S), without embedded credentials") from exc
    return parsed


def _mime(value: Any) -> str:
    value = value.split(";", 1)[0].strip().lower() if isinstance(value, str) else ""
    if not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/(?:[a-z0-9!#$&^_.+-]+|\*)", value):
        return ""
    return _MIME_ALIASES.get(value, value)


def _config_policy(path: Path, *, required=False):
    if not path.exists() and not required:
        return
    descriptor = None
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
            raise ValueError("Invalid config file")
        with os.fdopen(descriptor, encoding="utf-8") as stream:
            descriptor = None
            contents = stream.read(1024 * 1024 + 1)
        if len(contents) > 1024 * 1024:
            raise ValueError("Oversized config file")
        config = json.loads(contents)
        if not isinstance(config, dict):
            raise ValueError("Invalid config object")
        if config.get("allowedDomains") or config.get("allowed_domains"):
            raise downloads.DownloadError("Resource saving cannot verify redirects under configured allowed_domains; use the policy-aware browser workflow")
    except downloads.DownloadError:
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        raise downloads.DownloadError("Cannot verify browser domain policy from its configuration") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _check_domain_policy(executor):
    # The CDP operation cannot inspect every redirect before it happens. Refuse
    # restrictive configurations rather than bypass the CLI's domain policy.
    if getattr(executor, "allowed_domains", None):
        raise downloads.DownloadError("Resource saving cannot verify redirects under configured allowed_domains; use the policy-aware browser workflow")
    environments = [os.environ]
    private = getattr(executor, "_process_env", None)
    if isinstance(private, dict):
        environments.append(private)
    configs: set[Path] = set()
    for environment in environments:
        if environment.get("AGENT_BROWSER_ALLOWED_DOMAINS", "").strip():
            raise downloads.DownloadError("Resource saving cannot verify redirects under configured allowed_domains; use the policy-aware browser workflow")
        if environment.get("AGENT_BROWSER_CONFIG"):
            configs.add(Path(environment["AGENT_BROWSER_CONFIG"]).expanduser())
    args = list(getattr(executor, "extra_global_args", ()) or ())
    for index, argument in enumerate(args):
        if argument == "--allowed-domains" or argument.startswith("--allowed-domains="):
            raise downloads.DownloadError("Resource saving cannot verify redirects under configured allowed_domains; use the policy-aware browser workflow")
        if argument == "--config":
            if index + 1 >= len(args):
                raise downloads.DownloadError("Cannot verify browser config argument")
            configs.add(Path(args[index + 1]).expanduser())
        elif argument.startswith("--config="):
            configs.add(Path(argument.split("=", 1)[1]).expanduser())
    for path in configs:
        _config_policy(path, required=True)
    # Conservative detection also covers implicit user/project configurations.
    _config_policy(Path.home() / ".agent-browser" / "config.json")
    _config_policy(Path.cwd() / "agent-browser.json")


def _header_filename(disposition: str | None) -> str | None:
    if not disposition:
        return None
    if len(disposition) > 8192 or "\r" in disposition or "\n" in disposition:
        raise downloads.DownloadError("Invalid Content-Disposition metadata")
    message = Message()
    message["Content-Disposition"] = disposition
    values = [value for name, value in message.get_params(header="content-disposition", unquote=True)[1:]
              if name.lower() == "filename"]
    extended = [value for value in values if isinstance(value, tuple)]
    selected = extended or values
    if not selected:
        return None
    try:
        names = {collapse_rfc2231_value(value, errors="strict") if isinstance(value, tuple) else value
                 for value in selected}
    except (LookupError, UnicodeError) as exc:
        raise downloads.DownloadError("Invalid filename encoding in Content-Disposition") from exc
    if len(names) != 1:
        raise downloads.DownloadError("Ambiguous filenames in Content-Disposition")
    return downloads._filename(next(iter(names)))


def _resource_filename(url: str, headers: dict[str, str], content_type: str) -> tuple[str, str]:
    filename = _header_filename(headers.get("content-disposition"))
    origin = "content_disposition"
    if filename is None:
        try:
            filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1], encoding="utf-8", errors="strict")
        except UnicodeError as exc:
            raise downloads.DownloadError("Invalid filename encoding in resource URL") from exc
        origin = "url"
        if not filename:
            filename, origin = "resource", "mime_type"
        filename = downloads._filename(filename)
    extension = _EXTENSIONS.get(content_type)
    suffix = Path(filename).suffix.lower()
    if not suffix:
        filename += extension or ".bin"
    elif origin == "url" and extension and suffix not in _MIMES:
        # A URL endpoint such as export.php is not a file-format declaration.
        filename = str(Path(filename).with_suffix(extension))
    return downloads._filename(filename), origin


def _sniff(prefix: bytes) -> str | None:
    stripped = prefix.lstrip(b"\xef\xbb\xbf\x00\t\r\n ").lower()
    if any(stripped.startswith(marker) for marker in (b"<!doctype html", b"<html", b"<head", b"<body", b"<script")):
        return "text/html"
    if prefix.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if prefix.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if prefix.startswith(b"%PDF-"):
        return "application/pdf"
    if prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP":
        return "image/webp"
    if prefix.startswith(b"BM"):
        return "image/bmp"
    if prefix.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    if prefix.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    return None


def _validate_content(content_type: str, expected: str | None, prefix: bytes) -> str:
    detected = _sniff(prefix)
    if content_type in {"text/html", "application/xhtml+xml"} or detected == "text/html":
        raise downloads.DownloadError("Resource returned HTML instead of a downloadable document (possibly a login/error page)")
    if content_type in {"", "application/octet-stream"} and detected:
        content_type = detected
    if expected and not (content_type == expected or expected.endswith("/*")
                         and content_type.startswith(expected[:-1])):
        raise downloads.DownloadError("Resource MIME type does not match the expected file type")
    signatures = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp",
                  "image/tiff", "image/x-icon", "application/pdf"}
    if content_type in signatures and detected != content_type:
        raise downloads.DownloadError("Resource bytes do not match their declared document type")
    return content_type or "application/octet-stream"


def save_resource(executor: Any, **kwargs) -> str:
    """Fetch an explicitly observed resource using Chrome's active frame."""
    cdp = None
    session_id = stream_handle = None
    stage = source = None
    keep_stage = False
    result = None
    error = None
    cleanup_warnings = []
    resource_request_dispatched = False
    try:
        args = SaveResourceArgs.model_validate(kwargs)
        parsed = _url(args.url)
        expected = _mime(args.expected_mime_type) if args.expected_mime_type else None
        if args.expected_mime_type and not expected:
            raise downloads.DownloadError("Invalid expected MIME type")
        if expected is None:
            inferred = _MIMES.get(Path(unquote(parsed.path)).suffix.lower())
            expected = inferred if inferred and (inferred.startswith("image/") or inferred == "application/pdf") else None
        _check_domain_policy(executor)
        deadline = time.monotonic() + args.timeout_seconds

        def remaining():
            value = deadline - time.monotonic()
            if value <= 0:
                raise TimeoutError("Resource save time budget exhausted")
            return value

        with downloads._transaction(executor, args.timeout_seconds):
            from toolset.browser.state_guard import StateGuardError, assert_active_state

            try:
                assert_active_state(executor, timeout_seconds=remaining())
            except StateGuardError as exc:
                raise downloads.DownloadError(str(exc)) from exc
            if executor.session in downloads._JOBS:
                raise downloads.DownloadError("A download observation is pending. Use browser_download_wait for an actual download, or browser_download_cancel after observing inline navigation; do not repeat the click")
            if args.path:
                downloads._destination(args.path, args.overwrite)
            tabs = downloads._cli_data(executor.run(["tab"])).get("tabs", [])
            active = [tab for tab in tabs if isinstance(tab, dict) and tab.get("active") is True]
            if len(active) != 1 or not active[0].get("targetId"):
                raise downloads.DownloadError("Cannot identify the active browser tab")
            endpoint = downloads._cli_data(executor.run(["get", "cdp-url"])).get("cdpUrl", "")
            if not isinstance(endpoint, str) or not downloads._local_endpoint(endpoint):
                raise downloads.DownloadError("Resource saving requires a local Chrome CDP endpoint")
            endpoint = downloads._browser_endpoint(endpoint, remaining())
            cdp = downloads.CDPConnection(endpoint, remaining())

            def request(method, params=None):
                return cdp.request(method, params, session_id=session_id, timeout=remaining())

            session_id = request("Target.attachToTarget", {"targetId": active[0]["targetId"], "flatten": True})["sessionId"]
            frame_id = request("Page.getFrameTree")["frameTree"]["frame"]["id"]
            remaining()
            resource_request_dispatched = True  # a failed reply can still have sent the GET
            resource = request("Network.loadNetworkResource", {
                "frameId": frame_id, "url": args.url,
                "options": {"disableCache": False, "includeCredentials": True},
            }).get("resource", {})
            stream_handle = resource.get("stream")
            status = resource.get("httpStatusCode")
            if resource.get("success") is not True or type(status) is not int or status != 200:
                raise downloads.DownloadError(f"Resource request did not return a complete HTTP 200 response (status={status if type(status) is int else 'unavailable'})")
            if not isinstance(stream_handle, str) or not stream_handle:
                raise downloads.DownloadError("Chrome returned no resource stream")
            raw_headers = resource.get("headers", {})
            if not isinstance(raw_headers, dict):
                raise downloads.DownloadError("Chrome returned invalid resource metadata")
            headers = {key.lower(): value for key, value in raw_headers.items()
                       if isinstance(key, str) and isinstance(value, str)}
            content_type = _mime(headers.get("content-type"))
            if content_type in {"text/html", "application/xhtml+xml"}:
                raise downloads.DownloadError("Resource returned HTML instead of a downloadable document (possibly a login/error page)")
            length = headers.get("content-length", "")
            if length.isdigit() and int(length) > args.max_bytes:
                raise downloads.DownloadError("Resource Content-Length exceeds max_bytes")
            stage = Path(tempfile.mkdtemp(prefix="rpa-browser-resource-"))
            body_directory = stage / "body"
            body_directory.mkdir()
            source = body_directory / "resource.part"
            total, empty_reads, prefix = 0, 0, b""
            with source.open("xb") as output:
                while True:
                    read_size = min(65536, args.max_bytes - total + 1)
                    chunk = request("IO.read", {"handle": stream_handle, "size": read_size})
                    data = chunk.get("data")
                    encoded = chunk.get("base64Encoded", False)
                    if not isinstance(data, str) or type(encoded) is not bool or type(chunk.get("eof")) is not bool:
                        raise downloads.DownloadError("Chrome returned an invalid resource chunk")
                    if len(data) > (4 * ((read_size + 2) // 3) if encoded else read_size):
                        raise downloads.DownloadError("Resource chunk exceeds its requested size")
                    try:
                        body = base64.b64decode(data, validate=True) if encoded else data.encode("utf-8")
                    except (ValueError, UnicodeError) as exc:
                        raise downloads.DownloadError("Chrome returned invalid resource encoding") from exc
                    total += len(body)
                    if total > args.max_bytes or len(body) > read_size:
                        raise downloads.DownloadError("Resource exceeds max_bytes")
                    prefix = (prefix + body)[:4096]
                    output.write(body)
                    empty_reads = empty_reads + 1 if not body else 0
                    if chunk["eof"]:
                        break
                    if empty_reads >= 8:
                        raise downloads.DownloadError("Resource stream made no progress")
                output.flush()
                os.fsync(output.fileno())
            if total == 0:
                raise downloads.DownloadError("Resource is empty")
            if length.isdigit() and not headers.get("content-encoding") and int(length) != total:
                raise downloads.DownloadError("Resource size does not match Content-Length")
            content_type = _validate_content(content_type, expected, prefix)
            filename, filename_source = _resource_filename(args.url, headers, content_type)
            destination = downloads._destination(args.path, args.overwrite, filename=filename) if args.path else stage / filename
            if destination.resolve() == source.resolve():
                raise downloads.DownloadError("Resource destination conflicts with its staging file")
            remaining()
            result = downloads._publish(source, destination, args.overwrite, total, deadline=deadline)
            keep_stage = not args.path
            result.update(filename=destination.name, suggested_filename=filename, filename_source=filename_source,
                          content_type=content_type, http_status=status, requested_url=args.url,
                          method="cdp_network_resource", action_dispatched=False)
    except Exception as exc:
        result = None
        error = str(exc) if isinstance(exc, (downloads.DownloadError, TimeoutError)) else type(exc).__name__
    finally:
        if cdp is not None:
            if isinstance(stream_handle, str) and stream_handle:
                try:
                    cdp.request("IO.close", {"handle": stream_handle}, session_id=session_id, timeout=2)
                except Exception:
                    cleanup_warnings.append("Chrome resource stream cleanup could not be confirmed")
            if session_id:
                try:
                    cdp.request("Target.detachFromTarget", {"sessionId": session_id}, timeout=2)
                except Exception:
                    cleanup_warnings.append("Chrome resource session detach could not be confirmed")
            try:
                cdp.close()
            except Exception:
                cleanup_warnings.append("Chrome resource connection close could not be confirmed")
        if source is not None:
            try:
                source.unlink(missing_ok=True)
            except OSError:
                cleanup_warnings.append("Resource staging file cleanup could not be confirmed")
            try:
                source.parent.rmdir()
            except OSError:
                pass
        if stage is not None and not keep_stage:
            try:
                stage.rmdir()
            except OSError:
                pass
    data = result if result is not None else {"action_dispatched": False}
    data["resource_request_dispatched"] = resource_request_dispatched
    if error and resource_request_dispatched:
        data["recovery"] = "A resource GET was attempted. No click or automatic retry was performed; inspect the error and outcome before requesting the resource again."
    if cleanup_warnings:
        data["cleanup_warnings"] = cleanup_warnings
    return downloads._result(error is None, data, error)


def make_resource_tool(executor: Any) -> StructuredTool:
    return StructuredTool.from_function(
        func=lambda **kwargs: save_resource(executor, **kwargs), name="browser_save_resource",
        args_schema=SaveResourceArgs,
        description="Save an already observed HTTP(S) file URL (CSV, image, PDF, etc.) using the active Chrome session, without clicking or navigating. Use directly for file URLs; no need to first attempt a native download. Returns a verified local file, filename, MIME, bytes and SHA-256. Preserves inferred filename/extension for directory paths. Rejects HTML, MIME mismatches, oversized files and restrictive domain policies that cannot be enforced across redirects. Cancel a pending download observation first after inspecting its outcome. resource_request_dispatched records whether a GET was attempted; action_dispatched=false means no UI click, not that no request occurred.",
    )
