"""Bounded network diagnostics and explicit HTTP file transfer."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import threading
import time
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from ..catalog import register
from ..common import ToolError, atomic_output, hash_path, path_info
from ..schemas import SystemArgs


_DNS_SLOTS = threading.BoundedSemaphore(8)


class HostArgs(SystemArgs):
    host: str = Field(min_length=1)
    port: int = Field(default=443, ge=1, le=65535)
    timeout: float = Field(default=10, gt=0)


class ConnectionWaitArgs(HostArgs):
    interval: float = Field(default=0.5, ge=0.05)


class TLSArgs(HostArgs):
    server_name: str | None = None
    verify: bool = True


class HttpArgs(SystemArgs):
    url: str
    method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"] = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    secret_headers: dict[str, str] = Field(default_factory=dict, description="Header name to credential reference")
    bearer_ref: str | None = None
    params: dict[str, str] = Field(default_factory=dict)
    json_body: Any = None
    text_body: str | None = None
    timeout: float = Field(default=30, gt=0)
    follow_redirects: bool = False
    verify_tls: bool = True
    max_bytes: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def body_exclusive(self):
        if self.json_body is not None and self.text_body is not None:
            raise ValueError("Choose json_body or text_body, not both")
        return self


class DownloadArgs(SystemArgs):
    url: str
    path: str
    headers: dict[str, str] = Field(default_factory=dict)
    secret_headers: dict[str, str] = Field(default_factory=dict)
    bearer_ref: str | None = None
    timeout: float = Field(default=60, gt=0)
    overwrite: bool = False
    expected_sha256: str | None = Field(default=None, pattern="^[0-9a-fA-F]{64}$")
    max_bytes: int | None = Field(default=None, gt=0)
    follow_redirects: bool = False
    verify_tls: bool = True
    resume: bool = Field(default=False, description="Persist partial bytes and resume using a validated strong ETag and HTTP Range")


class UploadArgs(SystemArgs):
    url: str
    path: str
    method: Literal["PUT", "POST", "PATCH"] = "PUT"
    multipart_field: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    secret_headers: dict[str, str] = Field(default_factory=dict)
    bearer_ref: str | None = None
    timeout: float = Field(default=60, gt=0)
    verify_tls: bool = True


def _timeout(executor, timeout):
    if timeout > executor.limits.max_timeout:
        raise ToolError("LIMIT_EXCEEDED", f"timeout exceeds max_timeout={executor.limits.max_timeout}")


def _url(url):
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ToolError("INVALID_URL", "Only absolute http:// and https:// URLs are supported")
    if parts.username is not None or parts.password is not None:
        raise ToolError("INVALID_URL", "Credentials in URLs are not supported; use credential references")
    return url


def _headers(executor, headers, secret_headers, bearer_ref):
    result = dict(headers or {})
    for name, reference in (secret_headers or {}).items():
        result[name] = executor.credential(reference)
    if bearer_ref:
        result["Authorization"] = "Bearer " + executor.credential(bearer_ref)
    return result


def _safe_headers(headers):
    return {key: value for key, value in headers.items()
            if key.lower() not in {"set-cookie", "authorization", "proxy-authorization", "cookie"}}


def _read_response(response, maximum, deadline):
    content = bytearray()
    truncated = False
    for chunk in response.iter_content(chunk_size=min(65536, maximum + 1)):
        if time.monotonic() > deadline:
            raise ToolError("NETWORK_TIMEOUT", "HTTP transfer exceeded its deadline; request effects may have occurred")
        remaining = maximum - len(content)
        content.extend(chunk[:remaining])
        if len(chunk) > remaining:
            truncated = True
            break
    raw = bytes(content)
    result = {"url": response.url, "status_code": response.status_code, "headers": _safe_headers(response.headers),
              "bytes": len(raw), "truncated": truncated}
    encoding = response.encoding or "utf-8"
    try:
        result["text"] = raw.decode(encoding)
    except (UnicodeDecodeError, LookupError):
        result["base64"] = base64.b64encode(raw).decode("ascii")
    if not truncated and "json" in response.headers.get("Content-Type", ""):
        try:
            result["json"] = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            pass
    if response.status_code >= 400:
        raise ToolError("HTTP_ERROR", f"HTTP request returned {response.status_code}", details=result)
    return result


def _request(executor, method, url, *, timeout=30, **kwargs):
    import requests
    _timeout(executor, timeout)
    _url(url)
    try:
        return requests.request(method, url, timeout=timeout, stream=True, **kwargs)
    except requests.RequestException as exc:
        # Avoid exception strings, which can include URLs or authorization data.
        raise ToolError("NETWORK_ERROR", f"HTTP request failed ({type(exc).__name__}); effects may have occurred") from exc


@register("Network", "system_network_info", SystemArgs)
def network_info(executor):
    """Inspect hostname, interface addresses when psutil is available, and configured proxy variable names."""
    result = {"hostname": socket.gethostname(), "ipv6_available": socket.has_ipv6,
              "proxy_variables": sorted(name for name in executor.environment if name.lower() in
                                        {"http_proxy", "https_proxy", "all_proxy", "no_proxy"})}
    if importlib.util.find_spec("psutil"):
        import psutil
        result["interfaces"] = {name: [{"family": str(a.family), "address": a.address,
                                        "netmask": a.netmask, "broadcast": a.broadcast} for a in addresses]
                                for name, addresses in psutil.net_if_addrs().items()}
    else:
        result["interfaces_available"] = False
        result["interfaces_reason"] = "Optional dependency psutil is not installed"
    return result


@register("Network", "system_resolve_host", HostArgs)
def resolve_host(executor, host, port=443, timeout=10):
    """Resolve IPv4/IPv6 addresses with a bounded caller wait; timed-out OS DNS queries cannot be cancelled."""
    _timeout(executor, timeout)
    finished = threading.Event()
    values = []
    errors = []
    if not _DNS_SLOTS.acquire(blocking=False):
        raise ToolError("DNS_BUSY", "Too many outstanding OS DNS queries", retryable=True)
    def resolve():
        try:
            values.extend(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except OSError as exc:
            errors.append(exc)
        finally:
            _DNS_SLOTS.release()
            finished.set()
    threading.Thread(target=resolve, daemon=True).start()
    if not finished.wait(timeout):
        raise ToolError("DNS_TIMEOUT", "Name resolution exceeded its deadline", retryable=True)
    if errors:
        raise ToolError("DNS_ERROR", str(errors[0]), retryable=True)
    addresses = list(dict.fromkeys(item[4][0] for item in values))
    return {"host": host, "port": port, "addresses": addresses}


@register("Network", "system_check_connection", HostArgs)
def check_connection(executor, host, port=443, timeout=10):
    """Attempt one TCP connection, close it immediately, and report connectivity and latency."""
    _timeout(executor, timeout)
    started = time.monotonic()
    addresses = resolve_host(executor, host, port, timeout)["addresses"]
    errors = []
    for address in addresses:
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            break
        try:
            with socket.create_connection((address, port), timeout=remaining):
                return {"host": host, "port": port, "connected": True,
                        "address": address, "elapsed_seconds": time.monotonic() - started}
        except OSError as exc:
            errors.append(type(exc).__name__)
    return {"host": host, "port": port, "connected": False,
            "elapsed_seconds": time.monotonic() - started, "errors": errors}


@register("Network", "system_wait_for_connection", ConnectionWaitArgs)
def wait_for_connection(executor, host, port=443, timeout=10, interval=0.5):
    """Poll TCP connectivity until available or the deadline; only connection probes are repeated."""
    _timeout(executor, timeout)
    deadline = time.monotonic() + timeout
    attempts = 0
    result = {"host": host, "port": port, "connected": False}
    while time.monotonic() < deadline:
        attempts += 1
        try:
            result = check_connection(executor, host, port, min(2, max(0.001, deadline - time.monotonic())))
            if result["connected"]:
                return {**result, "attempts": attempts}
        except ToolError as exc:
            result = {**result, "last_error": str(exc)}
        time.sleep(min(interval, max(0, deadline - time.monotonic())))
    raise ToolError("CONNECTION_TIMEOUT", "Connection did not become available before its deadline",
                    retryable=True, details={**result, "attempts": attempts})


@register("Network", "system_inspect_tls_certificate", TLSArgs)
def inspect_tls_certificate(executor, host, port=443, timeout=10, server_name=None, verify=True):
    """Inspect a TLS peer certificate and negotiated protocol; certificate verification is enabled by default."""
    _timeout(executor, timeout)
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    started = time.monotonic()
    addresses = resolve_host(executor, host, port, timeout)["addresses"]
    if not addresses:
        raise ToolError("DNS_ERROR", "No addresses resolved")
    with socket.create_connection((addresses[0], port), timeout=max(0.001, timeout - (time.monotonic() - started))) as raw:
        raw.settimeout(max(0.001, timeout - (time.monotonic() - started)))
        with context.wrap_socket(raw, server_hostname=server_name or host) as connection:
            der = connection.getpeercert(binary_form=True)
            return {"host": host, "port": port, "verified": verify,
                    "certificate": connection.getpeercert(), "sha256": hashlib.sha256(der).hexdigest(),
                    "pem": ssl.DER_cert_to_PEM_cert(der), "protocol": connection.version(), "cipher": connection.cipher()}


@register("HTTP", "system_http_request", HttpArgs, mutates=True)
def http_request(executor, url, method="GET", headers=None, secret_headers=None, bearer_ref=None, params=None,
                 json_body=None, text_body=None, timeout=30, follow_redirects=False, verify_tls=True, max_bytes=None):
    """Make one HTTP request without automatic retries; return a bounded body and structured HTTP failures."""
    maximum = min(max_bytes or executor.limits.max_read_bytes, executor.limits.max_read_bytes)
    body = text_body.encode() if text_body is not None else None
    if json_body is not None:
        body = json.dumps(json_body, ensure_ascii=False, allow_nan=False).encode()
        headers = {"Content-Type": "application/json", **(headers or {})}
    if body is not None and len(body) > executor.limits.max_write_bytes:
        raise ToolError("LIMIT_EXCEEDED", "HTTP body exceeds max_write_bytes")
    deadline = time.monotonic() + timeout
    with _request(executor, method, url, timeout=timeout,
                  headers=_headers(executor, headers, secret_headers, bearer_ref), params=params,
                  data=body, allow_redirects=follow_redirects, verify=verify_tls) as response:
        return _read_response(response, maximum, deadline)


@register("HTTP", "system_download_file", DownloadArgs, mutates=True)
def download_file(executor, url, path, headers=None, secret_headers=None, bearer_ref=None, timeout=60,
                  overwrite=False, expected_sha256=None, max_bytes=None, follow_redirects=False, verify_tls=True, resume=False):
    """Stream an HTTP download to an atomic local destination. resume=true retains partials and validates ETag/Range before appending."""
    if resume:
        return _resumable_download(executor, url, path, headers, secret_headers, bearer_ref, timeout,
                                  overwrite, expected_sha256, max_bytes, follow_redirects, verify_tls)
    target = executor.resolve_path(path)
    maximum = min(max_bytes or executor.limits.max_write_bytes, executor.limits.max_write_bytes)
    deadline = time.monotonic() + timeout
    total = 0
    with atomic_output(target, overwrite=overwrite) as temporary:
        with _request(executor, "GET", url, timeout=timeout, headers=_headers(executor, headers, secret_headers, bearer_ref),
                      allow_redirects=follow_redirects, verify=verify_tls) as response:
            if response.status_code >= 400:
                _read_response(response, executor.limits.max_read_bytes, deadline)
            if response.status_code not in {200, 201}:
                raise ToolError("HTTP_ERROR", f"Download requires a complete successful response, received {response.status_code}")
            content_length = response.headers.get("Content-Length")
            if content_length and content_length.isdigit() and int(content_length) > maximum:
                raise ToolError("LIMIT_EXCEEDED", "Download Content-Length exceeds configured limit")
            with temporary.open("wb") as output:
                for chunk in response.iter_content(chunk_size=65536):
                    if time.monotonic() > deadline:
                        raise ToolError("NETWORK_TIMEOUT", "Download exceeded its deadline")
                    total += len(chunk)
                    if total > maximum:
                        raise ToolError("LIMIT_EXCEEDED", "Download exceeds configured limit")
                    output.write(chunk)
        digest = hash_path(temporary)
        if expected_sha256 and digest.lower() != expected_sha256.lower():
            raise ToolError("HASH_MISMATCH", "Downloaded file does not match expected SHA-256", details={"actual_sha256": digest})
    return {"path": str(target), "bytes": total, "sha256": digest}


def _save_download_state(path, record):
    with atomic_output(path, overwrite=path.exists()) as temporary:
        temporary.write_text(json.dumps(record, ensure_ascii=False, allow_nan=False), encoding="utf-8")


def _strong_etag(value):
    return bool(value and not value.startswith("W/") and value.startswith('"') and value.endswith('"'))


def _resumable_download(executor, url, path, headers, secret_headers, bearer_ref, timeout,
                        overwrite, expected_sha256, max_bytes, follow_redirects, verify_tls):
    # A shared advisory guard coordinates cooperating executors with the same
    # state directory. Final publication still uses atomic_output's policy.
    from .coordination import _guard
    _timeout(executor, timeout)
    _url(url)
    target = executor.resolve_path(path)
    if os.path.lexists(target) and not overwrite:
        raise FileExistsError(str(target))
    if target.is_symlink():
        raise ToolError("SymlinkDestination", "Download destination must not be a symlink")
    maximum = min(max_bytes or executor.limits.max_write_bytes, executor.limits.max_write_bytes)
    request_headers = _headers(executor, headers, secret_headers, bearer_ref)
    if any(key.lower() in {"range", "if-range"} for key in request_headers):
        raise ToolError("INVALID_ARGUMENT", "Resumable downloads manage Range and If-Range headers themselves")
    request_headers = {key: value for key, value in request_headers.items() if key.lower() != "accept-encoding"}
    request_headers["Accept-Encoding"] = "identity"
    # Bind persisted bytes to URL, destination and credential/header context;
    # persist only the fingerprint, never credentials or query parameters.
    identity = hashlib.sha256(json.dumps([url, str(target), sorted(request_headers.items())], ensure_ascii=False).encode()).hexdigest()
    folder = executor.state_dir / "downloads"
    folder.mkdir(parents=True, exist_ok=True)
    partial = folder / f"{identity}.part"
    metadata = folder / f"{identity}.json"
    deadline = time.monotonic() + timeout
    with _guard(folder / f"{identity}.guard"):
        if partial.is_symlink() or metadata.is_symlink():
            raise ToolError("SymlinkDestination", "Persisted download state must not be symbolic links")
        record = json.loads(metadata.read_text()) if metadata.exists() else {}
        if record and record.get("identity") != identity:
            raise ToolError("DOWNLOAD_STATE_CHANGED", "Persisted download identity does not match this request")
        offset = partial.stat().st_size if partial.exists() else 0
        if offset:
            if not record or record.get("partial_bytes") != offset or record.get("partial_sha256") != hash_path(partial):
                raise ToolError("DOWNLOAD_STATE_CHANGED", "Persisted partial bytes changed since the previous transfer")
            if offset > maximum:
                raise ToolError("LIMIT_EXCEEDED", "Existing partial exceeds this download's byte limit")
        requested_offset = offset if offset and _strong_etag(record.get("etag")) else 0
        if requested_offset:
            request_headers["Range"] = f"bytes={requested_offset}-"
            request_headers["If-Range"] = record["etag"]
        else:
            # Without a strong validator, re-download the representation from
            # byte zero. Never splice an unverifiable partial into fresh data.
            offset = 0
        response = None
        received = 0
        range_size = None
        complete_from_416 = False
        replacement_record = None
        try:
            response = _request(executor, "GET", url, timeout=timeout, headers=request_headers,
                                allow_redirects=follow_redirects, verify=verify_tls)
            with response:
                etag = response.headers.get("ETag")
                response_identity = hashlib.sha256(response.url.encode()).hexdigest()
                encoding = response.headers.get("Content-Encoding", "identity").lower()
                if encoding not in {"", "identity"}:
                    raise ToolError("UNSUPPORTED_ENCODING", "Resumable transfers require an identity-encoded representation")
                if response.status_code == 416 and requested_offset:
                    match = re.fullmatch(r"bytes \*/(\d+)", response.headers.get("Content-Range", ""))
                    complete_from_416 = bool(match and int(match[1]) == requested_offset == record.get("expected_bytes")
                                             and etag == record.get("etag") and _strong_etag(etag)
                                             and record.get("response_identity") == response_identity)
                    if not complete_from_416:
                        raise ToolError("INVALID_RANGE_RESPONSE", "Server rejected the range without proving the partial is already complete")
                elif response.status_code == 206:
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                    if not requested_offset or not match:
                        raise ToolError("INVALID_RANGE_RESPONSE", "Unexpected or malformed partial-content response")
                    start, end, expected_bytes = map(int, match.groups())
                    if start != requested_offset or end < start or end >= expected_bytes:
                        raise ToolError("INVALID_RANGE_RESPONSE", "Content-Range does not match the requested continuation")
                    if etag != record.get("etag") or not _strong_etag(etag):
                        raise ToolError("DOWNLOAD_VERSION_CHANGED", "Server returned a different ETag for an If-Range continuation")
                    if record.get("response_identity") != response_identity:
                        raise ToolError("DOWNLOAD_VERSION_CHANGED", "Redirected resource URL changed; ETags are not interchangeable across resources")
                    if record.get("expected_bytes") is not None and expected_bytes != record["expected_bytes"]:
                        raise ToolError("DOWNLOAD_VERSION_CHANGED", "Remote representation size changed during continuation")
                    record["expected_bytes"] = expected_bytes
                    range_size = end - start + 1
                    offset = requested_offset
                elif response.status_code == 200:
                    length = response.headers.get("Content-Length")
                    expected_bytes = int(length) if length and length.isdigit() else None
                    offset = 0
                    replacement_record = {"identity": identity, "etag": etag if _strong_etag(etag) else None,
                                          "expected_bytes": expected_bytes, "response_identity": response_identity}
                else:
                    if response.status_code >= 400:
                        _read_response(response, executor.limits.max_read_bytes, deadline)
                    raise ToolError("HTTP_ERROR", f"Resumable download received unexpected HTTP {response.status_code}")
                active_record = replacement_record if replacement_record is not None else record
                if active_record.get("expected_bytes") is not None and active_record["expected_bytes"] > maximum:
                    raise ToolError("LIMIT_EXCEEDED", "Remote representation exceeds configured download limit")
                if not complete_from_416:
                    with partial.open("ab" if offset else "wb") as output:
                        if replacement_record is not None:
                            # Only associate the new validator with local bytes
                            # after opening/truncating the old partial succeeded.
                            record = replacement_record
                        for chunk in response.iter_content(65536):
                            if time.monotonic() > deadline:
                                raise ToolError("NETWORK_TIMEOUT", "Resumable download exceeded its deadline")
                            if offset + received + len(chunk) > maximum:
                                raise ToolError("LIMIT_EXCEEDED", "Download exceeds configured byte limit")
                            if range_size is not None and received + len(chunk) > range_size:
                                raise ToolError("INVALID_RANGE_RESPONSE", "Server sent more bytes than its advertised range")
                            output.write(chunk)
                            received += len(chunk)
                        output.flush()
                        os.fsync(output.fileno())
                    if range_size is not None and received != range_size:
                        raise ToolError("INCOMPLETE_DOWNLOAD", "Received bytes do not match Content-Range")
                    total = partial.stat().st_size
                    if record.get("expected_bytes") is not None and total != record["expected_bytes"]:
                        raise ToolError("INCOMPLETE_DOWNLOAD", "Downloaded bytes do not match the representation size")
                digest = hash_path(partial)
                if expected_sha256 and digest.lower() != expected_sha256.lower():
                    raise ToolError("HASH_MISMATCH", "Downloaded file does not match expected SHA-256", details={"actual_sha256": digest})
                with atomic_output(target, overwrite=overwrite) as temporary:
                    with partial.open("rb") as source, temporary.open("wb") as output:
                        shutil.copyfileobj(source, output, 1024 * 1024)
                    if hash_path(temporary) != digest:
                        raise ToolError("DOWNLOAD_STATE_CHANGED", "Partial changed during final publication")
                total = partial.stat().st_size
                partial.unlink()
                metadata.unlink(missing_ok=True)
                return {"path": str(target), "bytes": total, "sha256": digest,
                        "resumed_from": offset, "etag": record.get("etag"), "resume_enabled": True}
        except Exception as exc:
            # Persist the exact bytes that reached disk, including transfers
            # interrupted mid-stream, so a fresh executor can validate/reuse them.
            if partial.exists() and record.get("identity") == identity:
                record.update(partial_bytes=partial.stat().st_size, partial_sha256=hash_path(partial))
                _save_download_state(metadata, record)
            details = {"partial_path": str(partial), "metadata_path": str(metadata),
                       "partial_bytes": partial.stat().st_size if partial.exists() else 0,
                       "resume_enabled": True}
            if isinstance(exc, ToolError):
                raise ToolError(exc.code, str(exc), retryable=exc.retryable, details={**exc.details, **details}) from exc
            raise ToolError("DOWNLOAD_INTERRUPTED", f"Download interrupted ({type(exc).__name__}); verified partial state retained",
                            details=details) from exc


@register("HTTP", "system_upload_file", UploadArgs, mutates=True)
def upload_file(executor, url, path, method="PUT", multipart_field=None, headers=None, secret_headers=None,
                bearer_ref=None, timeout=60, verify_tls=True):
    """Upload a local file using raw PUT/POST/PATCH or multipart; bounded response, no automatic retries or redirects."""
    target = executor.resolve_path(path)
    size = target.stat().st_size
    if size > executor.limits.max_write_bytes:
        raise ToolError("LIMIT_EXCEEDED", "Upload exceeds max_write_bytes")
    deadline = time.monotonic() + timeout
    with target.open("rb") as source:
        arguments = {"files": {multipart_field: (target.name, source)}} if multipart_field else {"data": source}
        with _request(executor, method, url, timeout=timeout,
                      headers=_headers(executor, headers, secret_headers, bearer_ref),
                      allow_redirects=False, verify=verify_tls, **arguments) as response:
            return {**_read_response(response, executor.limits.max_read_bytes, deadline), "source": str(target), "uploaded_bytes": size}
