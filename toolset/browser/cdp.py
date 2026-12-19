"""Resolve an explicit local CDP port without discovering another browser."""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit


class CDPTargetResolutionError(ValueError):
    failure_scope = "resource"


def configured_target(environment, arguments) -> str | None:
    target = environment.get("AGENT_BROWSER_CDP") or None
    for index, argument in enumerate(arguments):
        if argument == "--cdp":
            target = arguments[index + 1] if index + 1 < len(arguments) else ""
        elif argument.startswith("--cdp="):
            target = argument.split("=", 1)[1]
    return target


def _candidate_files():
    # Same standard user-data roots as agent-browser 0.42's Chrome discovery.
    # These are metadata reads only, performed lazily by the executor.
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
        roots = ("Google/Chrome", "Google/Chrome Canary", "Chromium", "BraveSoftware/Brave-Browser")
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if not local:
            return ()
        base = Path(local)
        roots = ("Google/Chrome/User Data", "Google/Chrome SxS/User Data", "Chromium/User Data",
                 "BraveSoftware/Brave-Browser/User Data")
    else:
        base = Path.home() / ".config"
        roots = ("google-chrome", "google-chrome-unstable", "chromium", "BraveSoftware/Brave-Browser")
    return tuple(base / root / "DevToolsActivePort" for root in roots)


def resolve_local_target(target: str) -> str:
    """Pin metadata only when its port exactly matches the requested loopback.

    Explicit WebSocket targets, remote endpoints, proxies with paths/credentials,
    and TLS settings are preserved byte for byte. Missing or unrelated metadata
    retains ordinary CLI discovery of the original target; conflicting metadata
    never selects a browser arbitrarily.
    """
    if not isinstance(target, str) or not target.strip() or target.startswith("-"):
        raise CDPTargetResolutionError("The configured CDP target is invalid")
    host = "127.0.0.1"
    if re.fullmatch(r"[0-9]+", target):
        port = int(target)
    else:
        try:
            parsed = urlsplit(target)
            if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                    or parsed.username is not None or parsed.password is not None
                    or parsed.query or parsed.fragment or parsed.path not in {"", "/"}
                    or parsed.port is None):
                return target
            port = parsed.port
            host = f"[{parsed.hostname}]" if parsed.hostname == "::1" else parsed.hostname
        except ValueError:
            return target  # Let the CLI validate unsupported URL forms unchanged.
    if not 1 <= port <= 65535:
        raise CDPTargetResolutionError("The configured CDP port is outside the valid range")
    candidates = set()
    for path in _candidate_files():
        try:
            with path.open(encoding="utf-8") as stream:
                contents = stream.read(4097)
        except (OSError, UnicodeError):
            continue
        lines = contents.splitlines()
        if not lines or lines[0] != str(port):
            continue
        if (len(contents) > 4096 or len(lines) != 2
                or not re.fullmatch(r"/devtools/browser/[A-Za-z0-9_-]+", lines[1])):
            raise CDPTargetResolutionError("Matching CDP metadata has an invalid browser endpoint")
        candidates.add(f"ws://{host}:{port}{lines[1]}")
    if len(candidates) > 1:
        raise CDPTargetResolutionError("Conflicting browser metadata matches the configured CDP port")
    return next(iter(candidates), target)


def transport_arguments(arguments, target):
    if target is None:
        return list(arguments)
    resolved = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--cdp":
            index += 2
        elif argument.startswith("--cdp="):
            index += 1
        else:
            resolved.append(argument)
            index += 1
    return [*resolved, "--cdp", target]
