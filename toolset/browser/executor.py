"""LangChain toolset for agent-browser. Source: https://agent-browser.dev/commands

Each exposed tool has a constrained, documented argument schema. Invoke get_toolset()
for all categories or get_toolset(groups=[...]) for curated agent capabilities.
"""
from __future__ import annotations

from toolset.browser.cli_path import resolve_agent_browser
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, Literal

from langchain_core.tools import StructuredTool

if __name__ == "__main__":  # support `python toolset/browser/executor.py`
    from pathlib import Path

    _root = Path(__file__).resolve().parents[2]
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from toolset.browser.foreground import ForegroundMixin, foreground_block, settle_after_activation
from toolset.browser.chrome_launcher import ChromeLaunchError, autolaunch_enabled, ensure_chrome_cdp
from toolset.browser.catalog import CATALOG, Spec, add, register  # noqa: F401
from toolset import secret_refs
from toolset.browser.output import format_cli_output
from toolset.toolUtils import (
    ARGUMENT_TYPES as _TYPE,
    build_toolsets,
    create_args_schema,
    flatten_toolsets,
    render_argv,
)


_SENSITIVE = {"browser_eval", "browser_wait_fn", "browser_auth_save", "browser_set_credentials", "browser_plugin_add", "browser_plugin_run", "browser_mcp_call", "browser_webmcp_invoke", "browser_doctor", "browser_chat", "browser_batch", "browser_connect", "browser_dashboard_start", "browser_confirm", "browser_state_clear", "browser_state_clean"}

# The CLI uses one active tab/focus per session. Share a reentrant lock across
# Python adapters for that session, including ordinary commands and compound
# tools. This protects this process; external CLI clients remain independent.
_SESSION_LOCKS: dict[str, Any] = {}
_SESSION_LOCKS_GUARD = threading.Lock()

# Allow the CLI to deliver a complete JSON envelope before limiting model
# context structurally. Responses beyond this transport guard still fail
# explicitly if the CLI cannot preserve JSON; they are never treated as complete.
_CLI_OUTPUT_LIMIT = 2_000_000


def _session_lock(session: str):
    with _SESSION_LOCKS_GUARD:
        return _SESSION_LOCKS.setdefault(session, threading.RLock())


class BrowserExecutor(ForegroundMixin):
    """Session-scoped, argv-only CLI adapter. No shell=True and no string interpolation."""

    def __init__(self, session: str = "langchain", executable: str = "agent-browser",
                 timeout: int = 90, allowed_domains: str | None = None,
                 enable_sensitive: bool = False, max_output: int = 24000,
                 extra_global_args: list[str] | None = None,
                 groups=None):
        if type(max_output) is not int or max_output < 1:
            raise ValueError("max_output must be a positive integer")
        if groups is None:
            groups = [
                "Core",
                "Get info",
                "Check state",
                "Find elements",
                "Wait",
                "Navigation",
                "Tabs & frames",
                "Dialogs",
                "Downloads",
                "Mouse",
                "Controls",
                "Extraction",
            ]
        if not re.fullmatch(r"[\w\-]+", session, re.UNICODE):
            raise ValueError("Invalid session name")
        self.session = session
        self._operation_lock = _session_lock(session)
        self._transaction_state = threading.local()
        self.executable = resolve_agent_browser(executable)
        self.timeout = timeout
        self.allowed_domains = allowed_domains
        self.enable_sensitive = enable_sensitive
        self.max_output = max_output
        self.extra_global_args = extra_global_args or []
        self.tools = get_toolset(self, groups=groups,)

    @contextmanager
    def transaction(self, *, timeout_seconds: float | None = None):
        """Keep a compound operation and its observations together in this process."""
        previous = getattr(self._transaction_state, "deadline", None)
        deadline = previous
        if timeout_seconds is not None:
            if isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
                raise ValueError("timeout_seconds must be a positive finite number")
            requested = time.monotonic() + timeout_seconds
            deadline = min(previous, requested) if previous is not None else requested
        acquired = (self._operation_lock.acquire() if deadline is None else
                    self._operation_lock.acquire(timeout=max(0, deadline - time.monotonic())))
        if not acquired:
            raise TimeoutError("Timed out waiting for the browser session")
        try:
            self._transaction_state.deadline = deadline
            yield
        finally:
            self._transaction_state.deadline = previous
            self._operation_lock.release()

    def run(self, argv: list[str], *, stdin: str | None = None) -> str:
        with self.transaction():
            from toolset.browser.state_guard import guarded_run

            def invoke(args, *, stdin=None):
                blocked = foreground_block(self, args)
                if blocked is not None:
                    return blocked
                result = self._run(args, stdin=stdin)
                settle_after_activation(self, args, result)
                return result

            return guarded_run(self, argv, stdin, invoke)

    def _run(self, argv: list[str], *, stdin: str | None = None) -> str:
        deadline = getattr(self._transaction_state, "deadline", None)
        if deadline is not None and time.monotonic() >= deadline:
            return json.dumps({"ok": False, "error": "Browser operation time budget exhausted"})
        if not getattr(self, "_chrome_ready", False) and autolaunch_enabled():
            try:
                ensure_chrome_cdp(os.environ.get("AGENT_BROWSER_CDP"))
                self._chrome_ready = True
            except ChromeLaunchError as exc:
                return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        command = [self.executable, "--session", self.session, "--json", "--content-boundaries",
                   "--max-output", str(max(_CLI_OUTPUT_LIMIT, self.max_output))]
        if self.allowed_domains:
            command.extend(["--allowed-domains", self.allowed_domains])
        command.extend(self.extra_global_args)
        command.extend(argv)
        timeout = self.timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return json.dumps({"ok": False, "error": "Browser operation time budget exhausted"})
            timeout = min(timeout, remaining)
        try:
            # Dialogs stay open until the workflow resolves them explicitly.
            env = {**os.environ, "AGENT_BROWSER_NO_AUTO_DIALOG": os.environ.get("AGENT_BROWSER_NO_AUTO_DIALOG", "1")}
            # agent-browser escribe UTF-8; sin encoding, Windows decodifica con cp1252 y un carácter
            # no representable deja stdout en None (el hilo lector falla en silencio).
            p = subprocess.run(command, input=stdin, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=timeout, check=False, env=env)
        except FileNotFoundError as exc:
            return json.dumps({"ok": False, "error": f"agent-browser not installed: {exc}"})
        except subprocess.TimeoutExpired:
            return json.dumps({"ok": False, "error": f"Timeout after {timeout:g}s"})
        return format_cli_output(p.stdout, p.stderr, p.returncode, self.max_output)


def _render(spec: Spec, values: dict[str, Any]) -> tuple[list[str], str | None]:
    argv = render_argv(spec.command, values)
    stdin = None
    if spec.name == "browser_open" and values.get("headed"):
        argv.insert(0, "--headed")  # actual launch flag, not an 'open' subcommand flag
    if spec.name == "browser_auth_save":
        stdin = str(values["password"]) + "\n"
    if spec.name == "browser_webmcp_invoke":
        idx = argv.index("--params") + 1
        if not argv[idx].startswith("@"):
            argv[idx] = "@" + argv[idx]
    if spec.name == "browser_batch":
        commands = values.get("commands") or []
        if not all(isinstance(c, list) and all(isinstance(v, str) for v in c) for c in commands):
            raise ValueError("commands must be a list of list-of-string arguments")
        stdin = json.dumps(commands)
    return argv, stdin


def _schema(spec: Spec):
    return create_args_schema(spec.name, spec.arguments, types=_TYPE)


def get_toolsets(executor: BrowserExecutor | None = None,
                 groups: list[str] | None = None) -> dict[str, list[StructuredTool]]:
    """Return an ordered mapping of documentation group -> LangChain tools.

    By default sensitive capabilities are excluded unless executor.enable_sensitive=True.
    Repeated commands appearing in multiple documentation sections are reusable.
    """
    executor = executor or BrowserExecutor()

    def invoke(spec: Spec, values: dict[str, Any]) -> str:
        # Referencias secret:... (p. ej. contraseñas de assets de Robot Console) se sustituyen
        # aquí, al ejecutar; el modelo y los registros solo ven la referencia.
        try:
            values = secret_refs.resolve_refs(values)
        except KeyError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        args, stdin = _render(spec, values)
        return secret_refs.redact(executor.run(args, stdin=stdin))

    toolsets = build_toolsets(
        CATALOG,
        invoke,
        groups=groups,
        include=lambda spec: spec.name not in _SENSITIVE or executor.enable_sensitive,
        schema_for=_schema,
    )
    # The upstream CLI and its command catalog remain unchanged. These local
    # adapters compose existing commands and preserve multimodal tool content.
    for group, group_tools in toolsets.items():
        for index, tool in enumerate(group_tools):
            if tool.name == "browser_screenshot":
                from toolset.browser.screenshots import make_screenshot_tool

                spec = next(spec for spec in CATALOG[group] if spec.name == tool.name)
                group_tools[index] = make_screenshot_tool(executor, spec, _schema(spec), _render)
    if groups is None or "Controls" in groups:
        from toolset.browser.controls import get_control_tools

        toolsets["Controls"] = get_control_tools(executor)
    if groups is None or "Extraction" in groups:
        from toolset.browser.links import make_link_tools
        from toolset.browser.collection_end import make_collection_end_tools
        from toolset.browser.tables import make_table_tools

        from toolset.browser.items import make_item_tools

        toolsets["Extraction"] = [*make_link_tools(executor), *make_collection_end_tools(executor),
                                  *make_table_tools(executor), *make_item_tools(executor)]
    from toolset.browser.downloads import adapt_download_tools
    if groups is None or "Core" in groups:
        from toolset.browser.state_guard import make_state_tools
        from toolset.browser.uploads import make_verified_upload_tool

        toolsets.setdefault("Core", []).extend([*make_state_tools(executor), make_verified_upload_tool(executor)])

    return adapt_download_tools(executor, toolsets)


def get_toolset(executor: BrowserExecutor | None = None,
                groups: list[str] | None = None) -> list[StructuredTool]:
    """Return flat, de-duplicated list of tools ready for create_agent(tools=...)."""
    return flatten_toolsets(get_toolsets(executor, groups))


if __name__ == "__main__":
    from toolset.browser import executor as canonical

    for group, specs in canonical.CATALOG.items():
        print(f"{group} ({len(specs)}): {', '.join(s.name for s in specs)}")
