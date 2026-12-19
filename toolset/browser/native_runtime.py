"""Select the verified application-local CLI for unbounded CDP attachment."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re


CDP_WAIT_ENV = "RPA_AGENT_BROWSER_CDP_WAIT"
CDP_WAIT_VALUE = "unbounded"
PATCH_ID = "rpa-cdp-wait-v3"
NATIVE_VERSION = "agent-browser 0.42.0+rpa-cdp-wait3"
CONNECTION_CAPABILITY = "explicit_connect_unbounded_cdp_wait"
DISPATCH_CAPABILITY = "before_input_actionability_v1"
RESOLUTION_CAPABILITY = "target_resolution_v1"
DISPATCH_NONCE_ENV = "RPA_AGENT_BROWSER_DISPATCH_NONCE"


class NativeRuntimeUnavailable(ValueError):
    """The requested transport cannot guarantee its connection wait contract."""


def _bundled_executable() -> Path:
    return Path(__file__).resolve().parents[2] / ".rpa" / "tools" / "agent-browser-cdp-wait" / "agent-browser"


def verified_connection_executable(configured: str) -> str:
    """Check the pinned build receipt without invoking any process or browser.

    The default command selects this application's build. An explicit executable
    must carry the same verified patch receipt; it is never silently replaced.
    This function is called only on first transport use, never construction.
    """
    return _verified_connection_runtime(configured)[0]


def _verified_connection_runtime(configured: str) -> tuple[str, frozenset[str]]:
    """Return private capabilities from the same hash-verified build receipt."""
    executable = _bundled_executable() if configured == "agent-browser" else Path(configured).expanduser()
    executable = executable.resolve()
    try:
        manifest = json.loads((executable.parent / "manifest.json").read_text(encoding="utf-8"))
        if (not isinstance(manifest, dict) or manifest.get("patch_id") != PATCH_ID
                or manifest.get("version") != NATIVE_VERSION
                or manifest.get("binary") != executable.name
                or not isinstance(manifest.get("binary_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", manifest["binary_sha256"])):
            raise ValueError("the build receipt does not identify the required connection patch")
        capabilities = manifest.get("capabilities")
        if (not isinstance(capabilities, list) or not all(isinstance(value, str) for value in capabilities)
                or not {CONNECTION_CAPABILITY, DISPATCH_CAPABILITY, RESOLUTION_CAPABILITY} <= set(capabilities)):
            raise ValueError("the build receipt does not identify the required native capabilities")
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError("the verified CLI is absent or not executable")
        with executable.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != manifest["binary_sha256"]:
            raise ValueError("the CLI does not match its build receipt")
    except (OSError, ValueError, TypeError) as exc:
        raise NativeRuntimeUnavailable(
            f"Unbounded CDP connection requires the verified application CLI at {executable}: {exc}. "
            "Build it with python toolset/browser/native/build.py, or configure an executable with its matching manifest.json."
        ) from exc
    return str(executable), frozenset(capabilities)
