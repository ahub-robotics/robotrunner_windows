"""Resolve observed file links without clicking or making a network request.

Automatic routing is intentionally conservative. A failed inspection is an error,
not permission to click. The caller must preserve that distinction from ``None``
(a valid element which needs the ordinary click/download-event route).
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import time
from urllib.parse import unquote, urlsplit


_SCRIPT = Path(__file__).with_name("download_link_inspection.js").read_text()
_REF = re.compile(r"@e\d+\Z")
_FILE_EXTENSIONS = frozenset({
    ".7z", ".avif", ".bmp", ".bz2", ".csv", ".db", ".doc", ".docx", ".epub",
    ".flac", ".gif", ".gz", ".heic", ".ico", ".ini", ".jpeg", ".jpg", ".json",
    ".jsonl", ".log", ".m4a", ".mkv", ".mov", ".mp3", ".mp4", ".odp", ".ods",
    ".odt", ".ogg", ".parquet", ".pdf", ".png", ".ppt", ".pptx", ".rar", ".rtf",
    ".sql", ".sqlite", ".svg", ".tar", ".tgz", ".tif", ".tiff", ".toml",
    ".tsv", ".txt", ".wav", ".webm", ".webp", ".xls", ".xlsb", ".xlsm",
    ".xlsx", ".xml", ".xz", ".yaml", ".yml", ".zip",
})


def _incomplete(value):
    marker = value.get("_rpa_output")
    return (value.get("truncated") is True or value.get("output_truncated") is True
            or value.get("output_complete") is False
            or isinstance(marker, dict) and marker.get("complete") is False)


def _decode(raw):
    # Validate every envelope; a syntactically valid but truncated observation
    # must never be used as the reason to dispatch a resource request.
    from toolset.browser.downloads import DownloadError, _cli_data

    try:
        outer = json.loads(raw)
        if not isinstance(outer, dict) or not isinstance(outer.get("ok"), bool):
            raise ValueError("Invalid browser command response")
        if _incomplete(outer):
            raise ValueError("Incomplete browser command response")
        if outer["ok"]:
            inner = json.loads(outer.get("stdout", ""))
            if not isinstance(inner, dict) or _incomplete(inner):
                raise ValueError("Invalid or incomplete browser CLI response")
        data = _cli_data(raw)
        if _incomplete(data):
            raise ValueError("Incomplete browser command metadata")
        return data
    except (DownloadError, TypeError, AttributeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Download link inspection failed: {exc}") from exc


def _box(value):
    if (not isinstance(value, dict) or any(type(value.get(key)) not in (int, float)
            or not math.isfinite(value[key]) for key in ("x", "y", "width", "height"))
            or value["width"] < 0 or value["height"] < 0):
        raise ValueError("Download link inspection returned invalid element bounds")
    return {key: value[key] for key in ("x", "y", "width", "height")}


def _descriptor(data):
    result = data.get("result")
    if not isinstance(result, dict) or type(result.get("ok")) is not bool or _incomplete(result):
        raise ValueError("Download link inspection returned an invalid or incomplete descriptor")
    if not result["ok"]:
        raise ValueError(f"{result.get('error_type', 'DownloadLinkInspectionError')}: "
                         f"{result.get('error', 'Could not identify the observed link')}")
    if (result.get("inspection_complete") is not True or type(result.get("matched_count")) is not int
            or result["matched_count"] != 1
            or result.get("scope") != "current_document_and_open_shadow_roots"
            or any(type(result.get(key)) is not bool for key in
                   ("has_onclick", "has_child_frames", "is_frame_document"))):
        raise ValueError("Download link inspection did not confirm one complete element")
    for key in ("tag_name", "base_uri", "document_url"):
        if not isinstance(result.get(key), str) or not result[key] or len(result[key]) > 16384:
            raise ValueError(f"Download link inspection returned invalid {key}")
    for key in ("href", "url", "download"):
        if key not in result or result[key] is not None and (
                not isinstance(result[key], str) or len(result[key]) > 16384):
            raise ValueError(f"Download link inspection returned invalid {key}")
    _box(result.get("box"))
    if result["has_child_frames"] or result["is_frame_document"]:
        raise ValueError("AmbiguousDownloadFrame: El CLI no permite certificar el frame del selector "
                         "en una página con frames. Usa strategy=click o browser_save_resource "
                         "con una URL absoluta ya observada.")
    return result


def _eligible(result):
    if (result["tag_name"] not in {"a", "area"} or result["has_onclick"]
            or not result["href"] or not result["href"].strip()
            or result["href"].strip().startswith("#") or not result["url"]):
        return False
    try:
        parts = urlsplit(result["url"])
        if (parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username or parts.password):
            return False
        parts.port  # Reject malformed ports before a resource request is considered.
    except ValueError as exc:
        raise ValueError("Download link inspection returned an invalid URL") from exc
    if any(ord(char) < 32 or ord(char) == 127 for char in result["url"]):
        raise ValueError("Download link inspection returned control characters in URL")
    filename = unquote(parts.path.rsplit("/", 1)[-1])
    # A custom HTML download filename is a browser behavior. Preserve it through
    # the click route rather than silently replacing it with the URL basename.
    if result["download"] not in (None, "", filename):
        return False
    return result["download"] == "" or Path(filename).suffix.lower() in _FILE_EXTENSIONS


def inspect_download_link(executor, selector, timeout_seconds):
    """Return an observed HTTP(S) file descriptor, or None for the click route.

    Reads are serialized under a single timeout budget. References are matched
    against their live href and bounds, then reread to reject changes. Since the
    CLI eval and selector commands do not certify the same frame context, so
    framed document scopes fail closed for both CSS selectors and references.
    """
    from toolset.browser.downloads import _transaction

    if not isinstance(selector, str) or not selector.strip() or len(selector) > 8192:
        raise ValueError("Use a nonempty observed CSS selector or current @e reference")
    selector = selector.strip()
    if selector.startswith("@") and not _REF.fullmatch(selector):
        raise ValueError("Use a current @e reference or an observed CSS selector")
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be a positive finite number")
    deadline = time.monotonic() + timeout_seconds

    def run(argv):
        if time.monotonic() >= deadline:
            raise TimeoutError("Download link inspection time budget exhausted")
        raw = executor.run(argv)
        if time.monotonic() >= deadline:
            raise TimeoutError("Download link inspection time budget exhausted")
        return _decode(raw)

    def href():
        data = run(["get", "attr", selector, "href"])
        value = data.get("value")
        if "value" not in data or value is not None and (not isinstance(value, str) or len(value) > 16384):
            raise ValueError("Download reference returned an invalid href")
        return value

    budget = min(getattr(executor, "max_output", 24000) - 2048, 20000)
    if budget < 1024:
        raise ValueError("Browser output budget is too small for complete link inspection")
    with _transaction(executor, max(.001, deadline - time.monotonic())):
        query = {"selector": selector, "max_result_chars": budget}
        if _REF.fullmatch(selector):
            observed_href = href()
            if observed_href is None:
                # A successful native attribute read established the ref exists;
                # no href means its click semantics cannot be replaced by GET.
                return None
            query["reference"] = {"href": observed_href, "box": _box(run(["get", "box", selector]))}
        script = _SCRIPT.replace("__DOWNLOAD_LINK_QUERY__", json.dumps(query, ensure_ascii=True, allow_nan=False))
        result = _descriptor(run(["eval", script]))
        if "reference" in query:
            if (result["href"] != observed_href or result["has_child_frames"] or result["is_frame_document"]
                    or any(abs(result["box"][key] - query["reference"]["box"][key]) > .5
                           for key in ("x", "y", "width", "height"))):
                raise ValueError("Download reference does not match the inspected element or its frame")
            if href() != observed_href:
                raise ValueError("Download reference href changed during inspection; obtain a fresh reference")
        if not _eligible(result):
            return None
        return {**result, "selector": selector, "source": "observed_download_link",
                "reference_resolution": "href_and_bounds" if "reference" in query else "unique_css"}
