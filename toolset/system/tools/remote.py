"""Session-owned SSH/SFTP, FTPS, WebDAV and S3 connectors with explicit capabilities."""
from __future__ import annotations

import base64
import ftplib
import importlib.util
import io
import json
import posixpath
import re
import shlex
import socket
import ssl
import stat
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

from pydantic import Field

from ..catalog import register
from ..common import ToolError, atomic_output, hash_path, page
from ..schemas import SystemArgs


class ConnectArgs(SystemArgs):
    protocol: Literal["sftp", "ssh", "ftps", "webdav", "s3"]
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = None
    password_ref: str | None = None
    private_key_path: str | None = None
    private_key_passphrase_ref: str | None = None
    known_hosts_path: str | None = None
    endpoint: str | None = Field(default=None, description="HTTPS WebDAV base URL or optional S3 compatible endpoint")
    bucket: str | None = None
    region: str | None = None
    access_key_ref: str | None = None
    secret_key_ref: str | None = None
    session_token_ref: str | None = None
    timeout: float = Field(default=30, gt=0)


class ConnectionArgs(SystemArgs):
    connection_id: str


class RemotePathArgs(ConnectionArgs):
    path: str


class RemoteListArgs(RemotePathArgs):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=10000)


class RemoteReadArgs(RemotePathArgs):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=65536, ge=1)
    encoding: str | None = "utf-8"


class RemoteWriteArgs(RemotePathArgs):
    text: str | None = None
    base64_data: str | None = None
    encoding: str = "utf-8"
    overwrite: bool = False


class RemoteDownloadArgs(RemotePathArgs):
    local_path: str
    overwrite: bool = False
    expected_sha256: str | None = Field(default=None, pattern="^[0-9a-fA-F]{64}$")


class RemoteUploadArgs(RemotePathArgs):
    local_path: str
    overwrite: bool = False


class RemoteRenameArgs(RemotePathArgs):
    destination: str
    overwrite: bool = False


class RemoteDeleteArgs(RemotePathArgs):
    directory: bool = False


class RemoteCommandArgs(ConnectionArgs):
    argv: list[str] = Field(min_length=1)
    cwd: str | None = None
    timeout: float = Field(default=60, gt=0)


class RemoteJobArgs(ConnectionArgs):
    job_id: str


class RemoteJobOutputArgs(RemoteJobArgs):
    stream: Literal["stdout", "stderr"] = "stdout"
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=65536, ge=1)


def _dependency(name):
    if importlib.util.find_spec(name) is None:
        raise ToolError("Unavailable", f"Optional dependency {name} is not installed")


def _deadline(executor, timeout):
    if timeout > executor.limits.max_timeout:
        raise ToolError("LIMIT_EXCEEDED", f"timeout exceeds max_timeout={executor.limits.max_timeout}")


def _remote_path(path):
    if not path or any(char in path for char in ("\x00", "\r", "\n")):
        raise ToolError("INVALID_PATH", "Remote path must be nonempty and contain no NUL or line breaks")
    return path


class _BoundedSource:
    """Bound uploads even if their source grows while being transferred."""
    def __init__(self, source, maximum, timeout):
        self.source, self.maximum = source, maximum
        self.deadline = time.monotonic() + timeout
    def read(self, size=-1):
        if time.monotonic() > self.deadline:
            raise ToolError("REMOTE_TIMEOUT", "Remote upload exceeded its deadline; effects may have occurred")
        remaining = self.maximum - self.source.tell()
        data = self.source.read(min(size if size >= 0 else remaining + 1, remaining + 1))
        if len(data) > remaining:
            raise ToolError("LIMIT_EXCEEDED", "Upload source grew beyond the transfer limit")
        return data
    def __getattr__(self, name):
        return getattr(self.source, name)


def _attributes(path, value):
    return {"path": path, "name": posixpath.basename(path.rstrip("/")), "size": value.st_size,
            "mtime": value.st_mtime, "mode": oct(value.st_mode or 0),
            "is_dir": stat.S_ISDIR(value.st_mode or 0), "is_symlink": stat.S_ISLNK(value.st_mode or 0)}


class _SSH:
    capabilities = ["commands"]
    def __init__(self, client):
        self.client = client
    def close(self):
        self.client.close()


class _SFTP(_SSH):
    capabilities = ["list", "stat", "read", "write", "mkdir", "download", "upload", "rename", "delete", "commands"]
    def __init__(self, client):
        self.client = client
        self.sftp = client.open_sftp()
    def close(self):
        self.sftp.close()
        self.client.close()
    def listing(self, path, maximum):
        values = []
        for value in self.sftp.listdir_iter(path):
            values.append(_attributes(posixpath.join(path, value.filename), value))
            if len(values) > maximum:
                raise ToolError("LIMIT_EXCEEDED", "Remote listing exceeds max_entries; narrow the path")
        return values
    def info(self, path):
        return _attributes(path, self.sftp.lstat(path))
    def read(self, path, offset, maximum):
        with self.sftp.open(path, "rb") as source:
            source.seek(offset)
            return source.read(maximum)
    def download(self, path, output, maximum):
        total = 0
        deadline = time.monotonic() + self.timeout
        with self.sftp.open(path, "rb") as source:
            while True:
                if time.monotonic() > deadline:
                    raise ToolError("REMOTE_TIMEOUT", "SFTP download exceeded its deadline")
                chunk = source.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > maximum:
                    raise ToolError("LIMIT_EXCEEDED", "Remote file exceeds transfer limit")
                output.write(chunk)
        return total
    def upload(self, path, source, size, overwrite):
        temporary = path + ".rpa-" + uuid4().hex + ".tmp"
        try:
            try:
                existing = self.sftp.lstat(path)
            except FileNotFoundError:
                existing = None
            if existing is not None and (not overwrite or stat.S_ISLNK(existing.st_mode)):
                raise ToolError("DESTINATION_EXISTS", "Destination exists or is a symlink")
            with self.sftp.open(temporary, "wx") as output:
                while True:
                    chunk = source.read(65536)
                    if not chunk:
                        break
                    output.write(chunk)
                output.flush()
            if overwrite:
                self.sftp.posix_rename(temporary, path)
            else:
                self.sftp.rename(temporary, path)
            return {"bytes": size, "publication": "server_rename", "overwrite_extension_required": overwrite}
        finally:
            try:
                self.sftp.remove(temporary)
            except OSError:
                pass
    def mkdir(self, path):
        self.sftp.mkdir(path)
    def rename(self, path, destination, overwrite):
        self.sftp.posix_rename(path, destination) if overwrite else self.sftp.rename(path, destination)
    def delete(self, path, directory):
        self.sftp.rmdir(path) if directory else self.sftp.remove(path)


class _FTPS:
    capabilities = ["list", "stat", "read", "write", "mkdir", "download", "upload", "rename", "delete"]
    def __init__(self, client):
        self.client = client
    def close(self):
        self.client.close()
    def listing(self, path, maximum):
        values = []
        def receive(line):
            raw_facts, _, name = line.partition(" ")
            facts = dict(item.split("=", 1) for item in raw_facts.rstrip(";").split(";") if "=" in item)
            if facts.get("type") in {"cdir", "pdir"}:
                return
            values.append({"path": posixpath.join(path, name), "name": name, "size": int(facts.get("size", 0)),
                           "is_dir": facts.get("type") == "dir", "facts": facts})
            if len(values) > maximum:
                self.client.close()
                raise ToolError("LIMIT_EXCEEDED", "Remote listing exceeds max_entries")
        self.client.retrlines("MLSD " + path, receive)
        return values
    def info(self, path):
        name = posixpath.basename(path.rstrip("/"))
        for value in self.listing(posixpath.dirname(path) or ".", 10000):
            if value["name"] == name:
                return value
        raise FileNotFoundError(path)
    def download(self, path, output, maximum):
        total = 0
        deadline = time.monotonic() + self.timeout
        def receive(chunk):
            nonlocal total
            total += len(chunk)
            if total > maximum or time.monotonic() > deadline:
                # Abort invalidates the FTP session control/data synchronization.
                self.client.close()
                raise ToolError("LIMIT_EXCEEDED", "Transfer exceeds limit; reconnect FTPS session")
            output.write(chunk)
        self.client.retrbinary("RETR " + path, receive, blocksize=65536)
        return total
    def read(self, path, offset, maximum):
        size = self.info(path)["size"]
        if size > offset + maximum:
            raise ToolError("UNSUPPORTED_RANGE", "FTPS bounded reads require the remaining file to fit the read limit")
        output = io.BytesIO()
        deadline = time.monotonic() + self.timeout
        def receive(chunk):
            if output.tell() + len(chunk) > maximum or time.monotonic() > deadline:
                self.client.close()
                raise ToolError("LIMIT_EXCEEDED", "FTPS read exceeded its byte/deadline limit; reconnect session")
            output.write(chunk)
        self.client.retrbinary("RETR " + path, receive, blocksize=65536, rest=offset or None)
        return output.getvalue()
    def upload(self, path, source, size, overwrite):
        try:
            self.info(path)
            exists = True
        except FileNotFoundError:
            exists = False
        if exists and not overwrite:
            raise ToolError("DESTINATION_EXISTS", "Remote destination already exists")
        # FTP rename lacks conditional publication guarantees; state this clearly.
        temporary = path + ".rpa-" + uuid4().hex + ".tmp"
        try:
            self.client.storbinary("STOR " + temporary, source)
            self.client.rename(temporary, path)
        finally:
            try:
                self.client.delete(temporary)
            except (OSError, ftplib.Error):
                pass
        return {"bytes": size, "publication": "server_rename", "collision_check_atomic": False}
    def mkdir(self, path):
        self.client.mkd(path)
    def rename(self, path, destination, overwrite):
        if not overwrite:
            try:
                self.info(destination)
            except FileNotFoundError:
                pass
            else:
                raise ToolError("DESTINATION_EXISTS", "Remote destination exists")
        self.client.rename(path, destination)
    def delete(self, path, directory):
        self.client.rmd(path) if directory else self.client.delete(path)


class _WebDAV:
    capabilities = ["list", "stat", "read", "write", "mkdir", "download", "upload", "rename", "delete"]
    def __init__(self, endpoint, username, password, timeout):
        import requests
        parts = urlsplit(endpoint)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
            raise ToolError("INVALID_URL", "WebDAV requires an HTTPS endpoint without embedded credentials")
        self.base = endpoint.rstrip("/") + "/"
        self.session = requests.Session()
        if username is not None:
            self.session.auth = (username, password or "")
        self.timeout = timeout
    def close(self):
        self.session.close()
    def url(self, path):
        if any(part == ".." for part in path.split("/")):
            raise ToolError("INVALID_PATH", "WebDAV paths cannot contain parent traversal")
        return self.base + quote(path.lstrip("/"), safe="/")
    def request(self, method, path, **kwargs):
        response = self.session.request(method, self.url(path), timeout=self.timeout, allow_redirects=False, stream=True, **kwargs)
        if response.status_code >= 400 or 300 <= response.status_code < 400:
            code = response.status_code
            response.close()
            raise ToolError("REMOTE_HTTP_ERROR", f"WebDAV returned HTTP {code}")
        return response
    def properties(self, path, maximum, depth):
        with self.request("PROPFIND", path, headers={"Depth": str(depth)}) as response:
            body = bytearray()
            for chunk in response.iter_content(65536):
                body.extend(chunk)
                if len(body) > 8 * 1024 * 1024:
                    raise ToolError("LIMIT_EXCEEDED", "WebDAV directory metadata exceeds 8MB")
            if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
                raise ToolError("INVALID_XML", "DTD and entities are not allowed in WebDAV responses")
            root = ET.fromstring(body)
        values = []
        for item in root.findall("{DAV:}response"):
            href = item.findtext("{DAV:}href", "")
            prop = next((entry.find("{DAV:}prop") for entry in item.findall("{DAV:}propstat")
                         if " 200 " in entry.findtext("{DAV:}status", "")), None)
            if prop is None:
                continue
            absolute_path = unquote(urlsplit(href).path)
            base_path = unquote(urlsplit(self.base).path)
            relative_path = absolute_path[len(base_path):] if absolute_path.startswith(base_path) else absolute_path
            values.append({"path": relative_path or "/", "href": href,
                           "size": int(prop.findtext("{DAV:}getcontentlength", "0")),
                           "etag": prop.findtext("{DAV:}getetag"),
                           "is_dir": prop.find("{DAV:}resourcetype/{DAV:}collection") is not None})
            if len(values) > maximum:
                raise ToolError("LIMIT_EXCEEDED", "WebDAV listing exceeds max_entries")
        return values
    def listing(self, path, maximum):
        return self.properties(path, maximum, 1)
    def info(self, path):
        values = self.properties(path, 1, 0)
        if not values:
            raise ToolError("REMOTE_METADATA_MISSING", "WebDAV returned no successful metadata for this resource")
        return values[0]
    def read(self, path, offset, maximum):
        headers = {"Range": f"bytes={offset}-{offset + maximum - 1}"}
        with self.request("GET", path, headers=headers) as response:
            if offset and response.status_code != 206:
                raise ToolError("UNSUPPORTED_RANGE", "WebDAV server ignored the requested byte range")
            output = bytearray()
            for chunk in response.iter_content(min(maximum, 65536)):
                output.extend(chunk[:maximum - len(output)])
                if len(output) >= maximum:
                    break
            return bytes(output)
    def download(self, path, output, maximum):
        total = 0
        deadline = time.monotonic() + self.timeout
        with self.request("GET", path) as response:
            for chunk in response.iter_content(65536):
                if time.monotonic() > deadline:
                    raise ToolError("REMOTE_TIMEOUT", "WebDAV download exceeded its deadline")
                total += len(chunk)
                if total > maximum:
                    raise ToolError("LIMIT_EXCEEDED", "WebDAV download exceeds transfer limit")
                output.write(chunk)
        return total
    def upload(self, path, source, size, overwrite):
        headers = {"Content-Length": str(size)}
        if not overwrite:
            headers["If-None-Match"] = "*"
        with self.request("PUT", path, data=source, headers=headers) as response:
            return {"bytes": size, "status_code": response.status_code, "publication": "server_put"}
    def mkdir(self, path):
        self.request("MKCOL", path).close()
    def rename(self, path, destination, overwrite):
        self.request("MOVE", path, headers={"Destination": self.url(destination), "Overwrite": "T" if overwrite else "F"}).close()
    def delete(self, path, directory):
        if directory or self.info(path).get("is_dir"):
            raise ToolError("UNSUPPORTED_OPERATION", "WebDAV collection deletion may recurse; delete files explicitly")
        self.request("DELETE", path).close()


class _S3:
    capabilities = ["list", "stat", "read", "write", "mkdir", "download", "upload", "delete"]
    def __init__(self, client, bucket):
        self.client, self.bucket = client, bucket
    def close(self):
        self.client.close()
    def listing(self, path, maximum):
        values = []
        for result in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=path.lstrip("/")):
            for item in result.get("Contents", []):
                values.append({"path": item["Key"], "size": item["Size"], "etag": item["ETag"],
                               "modified": item["LastModified"].isoformat(), "is_dir": item["Key"].endswith("/")})
                if len(values) > maximum:
                    raise ToolError("LIMIT_EXCEEDED", "S3 prefix exceeds max_entries; narrow the prefix")
        return values
    def info(self, path):
        result = self.client.head_object(Bucket=self.bucket, Key=path.lstrip("/"))
        return {"path": path, "size": result["ContentLength"], "etag": result.get("ETag"),
                "version_id": result.get("VersionId"), "metadata": result.get("Metadata", {})}
    def read(self, path, offset, maximum):
        result = self.client.get_object(Bucket=self.bucket, Key=path.lstrip("/"), Range=f"bytes={offset}-{offset+maximum-1}")
        try:
            return result["Body"].read(maximum)
        finally:
            result["Body"].close()
    def download(self, path, output, maximum):
        result = self.client.get_object(Bucket=self.bucket, Key=path.lstrip("/"))
        total = 0
        deadline = time.monotonic() + self.timeout
        try:
            for chunk in result["Body"].iter_chunks(65536):
                if time.monotonic() > deadline:
                    raise ToolError("REMOTE_TIMEOUT", "S3 download exceeded its deadline")
                total += len(chunk)
                if total > maximum:
                    raise ToolError("LIMIT_EXCEEDED", "S3 object exceeds transfer limit")
                output.write(chunk)
        finally:
            result["Body"].close()
        return total
    def upload(self, path, source, size, overwrite):
        kwargs = {} if overwrite else {"IfNoneMatch": "*"}
        result = self.client.put_object(Bucket=self.bucket, Key=path.lstrip("/"), Body=source, ContentLength=size, **kwargs)
        return {"bytes": size, "etag": result.get("ETag"), "version_id": result.get("VersionId"), "publication": "object_put"}
    def mkdir(self, path):
        self.client.put_object(Bucket=self.bucket, Key=path.lstrip("/").rstrip("/") + "/", Body=b"", IfNoneMatch="*")
    def rename(self, path, destination, overwrite):
        raise ToolError("UNSUPPORTED_OPERATION", "S3 has no atomic rename; use an explicit copy-and-delete workflow")
    def delete(self, path, directory):
        if directory:
            raise ToolError("UNSUPPORTED_OPERATION", "S3 prefixes are not directories; delete explicit object keys")
        self.client.delete_object(Bucket=self.bucket, Key=path.lstrip("/"))


@dataclass
class _Connection:
    adapter: object
    protocol: str
    timeout: float
    lock: threading.RLock = field(default_factory=threading.RLock)
    jobs: dict = field(default_factory=dict)
    closed: bool = False


def _connections(executor):
    with executor.lock:
        return executor.state.setdefault("remote_connections", {})


def _connection(executor, connection_id):
    with executor.lock:
        connection = _connections(executor).get(connection_id)
    if connection is None or connection.closed:
        raise ToolError("CONNECTION_NOT_FOUND", "Remote connection is unknown or closed")
    return connection


def _require(connection, operation):
    if operation not in connection.adapter.capabilities:
        raise ToolError("UNSUPPORTED_OPERATION", f"Backend {connection.protocol} does not support {operation}")


@register("Remote", "system_remote_backends", SystemArgs)
def remote_backends(executor):
    """List concrete remote backends, their optional dependencies and capabilities without opening connections."""
    values = []
    for protocol, dependency, adapter in (("ssh", "paramiko", _SSH), ("sftp", "paramiko", _SFTP),
                                           ("ftps", None, _FTPS), ("webdav", "requests", _WebDAV),
                                           ("s3", "boto3", _S3)):
        available = dependency is None or importlib.util.find_spec(dependency) is not None
        values.append({"protocol": protocol, "available": available, "dependency": dependency,
                       "reason": None if available else f"Optional dependency {dependency} is not installed",
                       "capabilities": adapter.capabilities})
    return {"backends": values, "remote_commands_shell": "POSIX",
            "ssh_host_key_policy": "reject_unknown", "credentials": ["env:NAME", "keyring:service/user"]}


@register("Remote", "system_remote_connect", ConnectArgs, mutates=True)
def remote_connect(executor, protocol, host=None, port=None, username=None, password_ref=None,
                   private_key_path=None, private_key_passphrase_ref=None, known_hosts_path=None,
                   endpoint=None, bucket=None, region=None, access_key_ref=None, secret_key_ref=None,
                   session_token_ref=None, timeout=30):
    """Connect to SSH/SFTP, explicit FTPS, HTTPS WebDAV or S3. Credentials are references; SSH host keys must already be trusted."""
    _deadline(executor, timeout)
    with executor.lock:
        if sum(not item.closed for item in _connections(executor).values()) >= 32:
            raise ToolError("LIMIT_EXCEEDED", "At most 32 remote sessions can be open; close an existing session")
    credential = lambda ref: executor.credential(ref) if ref else None
    if protocol in {"ssh", "sftp"}:
        _dependency("paramiko")
        import paramiko
        if not host:
            raise ValueError("SSH/SFTP requires host")
        client = paramiko.SSHClient()
        client.load_system_host_keys()
        if known_hosts_path:
            client.load_host_keys(str(executor.resolve_path(known_hosts_path)))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        try:
            client.connect(hostname=host, port=port or 22, username=username, password=credential(password_ref),
                           key_filename=str(executor.resolve_path(private_key_path)) if private_key_path else None,
                           passphrase=credential(private_key_passphrase_ref), timeout=timeout,
                           banner_timeout=timeout, auth_timeout=timeout, channel_timeout=timeout)
            adapter = _SFTP(client) if protocol == "sftp" else _SSH(client)
            if protocol == "sftp":
                adapter.sftp.get_channel().settimeout(timeout)
        except Exception:
            client.close()
            raise
    elif protocol == "ftps":
        if not host or not username:
            raise ValueError("FTPS requires host and username")
        client = ftplib.FTP_TLS(context=ssl.create_default_context(), timeout=timeout)
        try:
            client.connect(host, port or 21)
            client.login(username, credential(password_ref) or "")
            client.prot_p()
            adapter = _FTPS(client)
        except Exception:
            client.close()
            raise
    elif protocol == "webdav":
        if not endpoint:
            raise ValueError("WebDAV requires endpoint")
        adapter = _WebDAV(endpoint, username, credential(password_ref), timeout)
        # Validate access immediately; PROPFIND capability is checked on use.
        try:
            adapter.info("")
        except Exception:
            adapter.close()
            raise
    elif protocol == "s3":
        _dependency("boto3")
        import boto3
        from botocore.config import Config
        if not bucket:
            raise ValueError("S3 requires bucket")
        if endpoint and urlsplit(endpoint).scheme != "https":
            raise ValueError("S3 custom endpoints must use HTTPS")
        client = boto3.client("s3", endpoint_url=endpoint, region_name=region,
                              aws_access_key_id=credential(access_key_ref), aws_secret_access_key=credential(secret_key_ref),
                              aws_session_token=credential(session_token_ref),
                              config=Config(connect_timeout=timeout, read_timeout=timeout, retries={"max_attempts": 0}))
        try:
            client.head_bucket(Bucket=bucket)
            adapter = _S3(client, bucket)
        except Exception:
            client.close()
            raise
    else:
        raise ToolError("UNSUPPORTED_PROTOCOL", protocol)
    adapter.timeout = timeout
    connection = _Connection(adapter, protocol, timeout)
    connection_id = "remote_" + uuid4().hex[:16]
    with executor.lock:
        _connections(executor)[connection_id] = connection
    def cleanup():
        with connection.lock:
            if not connection.closed:
                for job in connection.jobs.values():
                    job.cancelled = True
                    job.channel.close()
                adapter.close()
                connection.closed = True
                connection.jobs.clear()
    executor.register_cleanup(cleanup)
    return {"connection_id": connection_id, "protocol": protocol, "capabilities": adapter.capabilities,
            "timeout": timeout, "session_persistent_across_restart": False}


@register("Remote", "system_remote_list", RemoteListArgs)
def remote_list(executor, connection_id, path, offset=0, limit=100):
    """List remote files or an S3 prefix with bounded results; offsets apply to the current listing."""
    connection = _connection(executor, connection_id)
    _require(connection, "list")
    with connection.lock:
        values = connection.adapter.listing(_remote_path(path), executor.limits.max_entries)
    return page(values, offset, min(limit, executor.limits.max_entries))


@register("Remote", "system_remote_stat", RemotePathArgs)
def remote_stat(executor, connection_id, path):
    """Inspect remote file/object metadata using the connected backend's native semantics."""
    connection = _connection(executor, connection_id)
    _require(connection, "stat")
    with connection.lock:
        return connection.adapter.info(_remote_path(path))


@register("Remote", "system_remote_read", RemoteReadArgs)
def remote_read(executor, connection_id, path, offset=0, limit=65536, encoding="utf-8"):
    """Read a bounded remote byte range as text or base64; FTPS supports ranges only when the remaining file fits."""
    connection = _connection(executor, connection_id)
    _require(connection, "read")
    maximum = min(limit, executor.limits.max_read_bytes)
    with connection.lock:
        value = connection.adapter.read(_remote_path(path), offset, maximum)
    return {"path": path, "offset": offset, "bytes": len(value), "next_offset": offset + len(value),
            **({"text": value.decode(encoding)} if encoding else {"base64": base64.b64encode(value).decode()})}


@register("Remote", "system_remote_write", RemoteWriteArgs, mutates=True)
def remote_write(executor, connection_id, path, text=None, base64_data=None, encoding="utf-8", overwrite=False):
    """Write bounded text or base64 bytes remotely; server-specific publication and collision guarantees are returned."""
    if (text is None) == (base64_data is None):
        raise ValueError("Provide exactly one of text or base64_data")
    data = text.encode(encoding) if text is not None else base64.b64decode(base64_data, validate=True)
    if len(data) > executor.limits.max_write_bytes:
        raise ToolError("LIMIT_EXCEEDED", "Remote write exceeds max_write_bytes")
    connection = _connection(executor, connection_id)
    _require(connection, "write")
    with connection.lock:
        result = connection.adapter.upload(_remote_path(path),
            _BoundedSource(io.BytesIO(data), len(data), connection.timeout), len(data), overwrite)
    return {"path": path, **result}


@register("Remote", "system_remote_mkdir", RemotePathArgs, mutates=True)
def remote_mkdir(executor, connection_id, path):
    """Create one remote directory; on S3 create a trailing-slash marker object, not a real directory."""
    connection = _connection(executor, connection_id)
    _require(connection, "mkdir")
    with connection.lock:
        connection.adapter.mkdir(_remote_path(path))
    return {"path": path, "protocol": connection.protocol}


@register("Remote", "system_remote_download", RemoteDownloadArgs, mutates=True)
def remote_download(executor, connection_id, path, local_path, overwrite=False, expected_sha256=None):
    """Download a remote file to an atomic local destination and optionally verify SHA-256 before publication."""
    connection = _connection(executor, connection_id)
    _require(connection, "download")
    target = executor.resolve_path(local_path)
    with atomic_output(target, overwrite=overwrite) as temporary:
        with connection.lock, temporary.open("wb") as output:
            size = connection.adapter.download(_remote_path(path), output, executor.limits.max_write_bytes)
        digest = hash_path(temporary)
        if expected_sha256 and digest.lower() != expected_sha256.lower():
            raise ToolError("HASH_MISMATCH", "Remote download does not match expected SHA-256", details={"actual_sha256": digest})
    return {"path": str(target), "remote_path": path, "bytes": size, "sha256": digest}


@register("Remote", "system_remote_upload", RemoteUploadArgs, mutates=True)
def remote_upload(executor, connection_id, path, local_path, overwrite=False):
    """Upload a bounded local file with explicit collision policy and backend-specific publication guarantees."""
    connection = _connection(executor, connection_id)
    _require(connection, "upload")
    source = executor.resolve_path(local_path)
    size = source.stat().st_size
    if size > executor.limits.max_write_bytes:
        raise ToolError("LIMIT_EXCEEDED", "Remote upload exceeds max_write_bytes")
    with connection.lock, source.open("rb") as stream:
        result = connection.adapter.upload(_remote_path(path),
            _BoundedSource(stream, size, connection.timeout), size, overwrite)
    return {"path": path, "local_path": str(source), **result}


@register("Remote", "system_remote_rename", RemoteRenameArgs, mutates=True)
def remote_rename(executor, connection_id, path, destination, overwrite=False):
    """Rename within a remote backend; S3 explicitly rejects rename because it has no atomic rename operation."""
    connection = _connection(executor, connection_id)
    _require(connection, "rename")
    with connection.lock:
        connection.adapter.rename(_remote_path(path), _remote_path(destination), overwrite)
    return {"source": path, "destination": destination, "protocol": connection.protocol,
            "collision_check_atomic": connection.protocol != "ftps"}


@register("Remote", "system_remote_delete", RemoteDeleteArgs, mutates=True)
def remote_delete(executor, connection_id, path, directory=False):
    """Delete one remote file/object or supported empty directory; no implicit recursive prefix or collection deletion."""
    connection = _connection(executor, connection_id)
    _require(connection, "delete")
    with connection.lock:
        connection.adapter.delete(_remote_path(path), directory)
    return {"path": path, "deleted": True}


@register("Remote", "system_remote_close", ConnectionArgs, mutates=True)
def remote_close(executor, connection_id):
    """Close a remote session and its local SSH channels; remote process termination is not guaranteed."""
    connection = _connection(executor, connection_id)
    with connection.lock:
        for job in connection.jobs.values():
            job.cancelled = True
            job.channel.close()
        connection.adapter.close()
        connection.closed = True
        connection.jobs.clear()
    return {"connection_id": connection_id, "closed": True}


@dataclass
class _RemoteJob:
    channel: object
    job_id: str
    started_at: float
    maximum: int
    timeout: float
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)
    totals: dict = field(default_factory=lambda: {"stdout": 0, "stderr": 0})
    lock: threading.RLock = field(default_factory=threading.RLock)
    done: threading.Event = field(default_factory=threading.Event)
    exit_code: int | None = None
    timed_out: bool = False
    cancelled: bool = False
    error: str | None = None


def _remote_monitor(job):
    deadline = time.monotonic() + job.timeout
    try:
        while True:
            progressed = False
            for stream in ("stdout", "stderr"):
                ready = job.channel.recv_ready if stream == "stdout" else job.channel.recv_stderr_ready
                receive = job.channel.recv if stream == "stdout" else job.channel.recv_stderr
                if ready():
                    chunk = receive(65536)
                    with job.lock:
                        target = getattr(job, stream)
                        target.extend(chunk[:max(0, job.maximum - len(target))])
                        job.totals[stream] += len(chunk)
                    progressed = True
            if not progressed and job.channel.exit_status_ready():
                job.exit_code = job.channel.recv_exit_status()
                break
            if job.cancelled:
                break
            if time.monotonic() >= deadline:
                job.timed_out = True
                break
            if not progressed:
                time.sleep(0.02)
    except Exception as exc:
        job.error = type(exc).__name__
    finally:
        job.channel.close()
        job.done.set()


def _remote_summary(job, include_output=False):
    with job.lock:
        status = ("timeout" if job.timed_out else "cancelled" if job.cancelled else "error" if job.error else
                  "running" if not job.done.is_set() else "completed" if job.exit_code == 0 else "failed")
        result = {"job_id": job.job_id, "status": status, "exit_code": job.exit_code,
                  "stdout_bytes": job.totals["stdout"], "stderr_bytes": job.totals["stderr"],
                  "stdout_truncated": job.totals["stdout"] > len(job.stdout),
                  "stderr_truncated": job.totals["stderr"] > len(job.stderr),
                  "remote_termination_confirmed": job.exit_code is not None and job.exit_code >= 0}
        if job.error:
            result["error"] = job.error
        if include_output:
            result.update(stdout=bytes(job.stdout).decode("utf-8", "replace"), stderr=bytes(job.stderr).decode("utf-8", "replace"))
        return result


def _start_remote(executor, connection, argv, cwd, timeout):
    _deadline(executor, timeout)
    if connection.protocol not in {"ssh", "sftp"}:
        raise ToolError("UNSUPPORTED_OPERATION", "Remote commands require an SSH/SFTP connection")
    if any("\x00" in item for item in argv):
        raise ValueError("Command arguments cannot contain NUL")
    # SSH protocol accepts a string; quote each argument for a POSIX remote shell.
    command = shlex.join(argv)
    if cwd:
        command = "cd " + shlex.quote(_remote_path(cwd)) + " && " + command
    with connection.lock:
        if len(connection.jobs) >= 64:
            finished = next((key for key, job in connection.jobs.items() if job.done.is_set()), None)
            if finished is None:
                raise ToolError("LIMIT_EXCEEDED", "Maximum of 64 active remote jobs reached")
            connection.jobs.pop(finished)
        channel = connection.adapter.client.get_transport().open_session(timeout=timeout)
        channel.settimeout(timeout)
        try:
            channel.exec_command(command)
            channel.shutdown_write()
        except Exception:
            channel.close()
            raise
        job = _RemoteJob(channel, "rjob_" + uuid4().hex[:16], time.time(), executor.limits.max_output_bytes, timeout)
        connection.jobs[job.job_id] = job
    threading.Thread(target=_remote_monitor, args=(job,), daemon=True).start()
    return job


def _remote_job(executor, connection_id, job_id):
    connection = _connection(executor, connection_id)
    with connection.lock:
        job = connection.jobs.get(job_id)
    if job is None:
        raise ToolError("JOB_NOT_FOUND", "Unknown job for this remote connection")
    return job


@register("RemoteJobs", "system_remote_start_job", RemoteCommandArgs, mutates=True)
def remote_start_job(executor, connection_id, argv, cwd=None, timeout=60):
    """Start bounded SSH argv, quoted for a POSIX remote shell. Timeout closes the channel but may leave remote effects/processes."""
    connection = _connection(executor, connection_id)
    return _remote_summary(_start_remote(executor, connection, argv, cwd, timeout))


@register("RemoteJobs", "system_remote_run_command", RemoteCommandArgs, mutates=True)
def remote_run_command(executor, connection_id, argv, cwd=None, timeout=60):
    """Run SSH argv using POSIX shell quoting; nonzero exit and unconfirmed timeout are errors, with bounded output evidence."""
    connection = _connection(executor, connection_id)
    job = _start_remote(executor, connection, argv, cwd, timeout)
    job.done.wait(timeout + 1)
    result = _remote_summary(job, include_output=True)
    if result["status"] != "completed":
        raise ToolError("REMOTE_COMMAND_FAILED", "Remote command did not complete successfully; effects may have occurred", details=result)
    return result


@register("RemoteJobs", "system_remote_job_status", RemoteJobArgs)
def remote_job_status(executor, connection_id, job_id):
    """Observe SSH job status and whether a remote exit status has actually been received."""
    return _remote_summary(_remote_job(executor, connection_id, job_id))


@register("RemoteJobs", "system_remote_job_output", RemoteJobOutputArgs)
def remote_job_output(executor, connection_id, job_id, stream="stdout", offset=0, limit=65536):
    """Read a byte-offset page of bounded captured output from an SSH job."""
    job = _remote_job(executor, connection_id, job_id)
    with job.lock:
        value = bytes(getattr(job, stream))
        end = min(len(value), offset + min(limit, executor.limits.max_output_bytes))
        return {"job_id": job_id, "stream": stream, "offset": offset, "next_offset": end,
                "text": value[offset:end].decode("utf-8", "replace"),
                "truncated": job.totals[stream] > len(value), "complete": job.done.is_set()}


@register("RemoteJobs", "system_remote_cancel_job", RemoteJobArgs, mutates=True)
def remote_cancel_job(executor, connection_id, job_id):
    """Close an SSH job channel; explicitly does not guarantee that its remote process terminated."""
    job = _remote_job(executor, connection_id, job_id)
    if not job.done.is_set():
        job.cancelled = True
        job.channel.close()
        job.done.wait(timeout=1)
    return {**_remote_summary(job), "channel_closed": True}
