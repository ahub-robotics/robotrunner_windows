"""LangChain toolset for agent-browser. Source: https://agent-browser.dev/commands

Each exposed tool has a constrained, documented argument schema. Invoke get_toolset()
for all categories or get_toolset(groups=[...]) for curated agent capabilities.
"""
from __future__ import annotations

from toolset.browser.cli_path import resolve_agent_browser
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from threading import RLock
from typing import Any, Literal
from uuid import uuid4

from langchain_core.tools import StructuredTool

if __name__ == "__main__":  # support `python toolset/browser/executor.py`
    _root = Path(__file__).resolve().parents[2]
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from toolset.browser.catalog import CATALOG, Spec, add, register  # noqa: F401
from toolset.browser.chrome_launcher import ChromeLaunchError, autolaunch_enabled, ensure_chrome_cdp
from toolset.browser.cdp import CDPTargetResolutionError, configured_target, resolve_local_target, transport_arguments
from toolset.browser.native_runtime import (
    CDP_WAIT_ENV, CDP_WAIT_VALUE, DISPATCH_CAPABILITY, DISPATCH_NONCE_ENV, PATCH_ID,
    RESOLUTION_CAPABILITY,
    NativeRuntimeUnavailable, _verified_connection_runtime,
)
from toolset.toolUtils import (
    ARGUMENT_TYPES as _TYPE,
    build_toolsets,
    create_args_schema,
    flatten_toolsets,
    render_argv,
)


from toolset.browser.foreground import ForegroundMixin, _dispatches_input, foreground_block  # noqa: E402

_SENSITIVE = {"browser_eval", "browser_wait_fn", "browser_auth_save", "browser_set_credentials", "browser_plugin_add", "browser_plugin_run", "browser_mcp_call", "browser_webmcp_invoke", "browser_doctor", "browser_chat", "browser_batch", "browser_connect", "browser_dashboard_start", "browser_confirm", "browser_state_clear", "browser_state_clean"}

# Only these installed command forms have known positional element targets.
# Semantic find commands and opaque scripts keep their existing dispatch path.
_TARGET_POSITIONS = {
    **{name: (1,) for name in (
        "click", "dblclick", "fill", "type", "check", "uncheck", "select",
        "hover", "focus", "upload",
    )},
    "drag": (1, 2),
}


class BrowserExecutor(ForegroundMixin):
    """Session-scoped CLI adapter with instance-local connection settings.

    No process is started during construction. Ambient environment settings are
    copied once, then ``cdp`` and ``headed`` override that private copy if given.
    A session name is generated unless the caller supplies one.

    ``owned_session`` is an explicit ownership claim by the caller, not proof
    that an existing named session is unused. It is only supported for local
    sessions without external connection/profile/configuration settings. Closing
    a borrowed executor releases this Python handle without closing a browser.
    Distinct session names do not isolate two connections to the same browser.
    """

    def __init__(self, session: str | None = None, executable: str = "agent-browser",
                 timeout: int = 90, allowed_domains: str | None = None,
                 enable_sensitive: bool = False, max_output: int = 24000,
                 extra_global_args: list[str] | None = None,
                 groups=None, *, cdp: str | None = None,
                 headed: bool | None = None, owned_session: bool = False):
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
            ]
        session = f"rpa_{uuid4().hex}" if session is None else session
        if not isinstance(session, str) or not re.fullmatch(r"[\w\-]+", session, re.UNICODE):
            raise ValueError("Invalid session name")
        if cdp is not None and (not isinstance(cdp, str) or not cdp.strip()):
            raise ValueError("cdp must be a non-empty port or URL string")
        if headed is not None and not isinstance(headed, bool):
            raise ValueError("headed must be a bool or None")
        if not isinstance(owned_session, bool):
            raise ValueError("owned_session must be a bool")
        self.session = session
        self.executable = executable
        self.timeout = timeout
        self.allowed_domains = allowed_domains
        self.enable_sensitive = enable_sensitive
        self.max_output = max_output
        self.extra_global_args = tuple(extra_global_args or ())
        if not all(isinstance(arg, str) for arg in self.extra_global_args):
            raise ValueError("extra_global_args must contain strings")
        if any(arg.split("=", 1)[0] == "--session" for arg in self.extra_global_args):
            raise ValueError("Use session= instead of overriding --session in extra_global_args")
        self._process_env = os.environ.copy()
        # The patched native CLI (rpa-cdp-wait-v3) overflows the default 2 MiB
        # thread stack while connecting over CDP (SIGABRT in connect_cdp_inner),
        # which surfaces as "Invalid response: EOF". The daemon inherits this
        # environment, so give its threads a larger stack.
        self._process_env.setdefault("RUST_MIN_STACK", str(16 * 1024 * 1024))
        # Dialogs stay open until the workflow resolves them. agent-browser
        # otherwise closes alert/beforeunload on its own, racing the agent's
        # explicit accept/dismiss ("No dialog is showing").
        self._process_env.setdefault("AGENT_BROWSER_NO_AUTO_DIALOG", "1")
        if cdp is not None:
            self._process_env["AGENT_BROWSER_CDP"] = cdp.strip()
        if headed is not None:
            self._process_env["AGENT_BROWSER_HEADED"] = "true" if headed else "false"
        self.owned_session = owned_session
        self._closed = False
        self._lock = RLock()
        self._cdp_transport_resolved = False
        self._cdp_transport_source = None
        self._cdp_transport_target = None
        self._transport_executable = None
        self._transport_has_unbounded_connect = False
        self._transport_capabilities = frozenset()
        self._assert_owned_configuration()
        self.tools = get_toolset(self, groups=groups,)

    @property
    def lock(self):
        """Serialize a multi-command capability within this executor session."""
        return self._lock

    @property
    def closed(self) -> bool:
        return self._closed

    def _assert_owned_configuration(self, argv=()) -> None:
        """Refuse to infer ownership through an external or ambiguous config."""
        if not self.owned_session:
            return
        external_flags = {"--cdp", "--profile", "--auto-connect", "--config", "--provider", "-p"}
        flags = {arg.split("=", 1)[0] for arg in (*self.extra_global_args, *argv)}
        external_env = (
            "AGENT_BROWSER_CDP", "AGENT_BROWSER_PROFILE", "AGENT_BROWSER_PROVIDER",
            "AGENT_BROWSER_CONFIG",
        )
        auto_connect = self._process_env.get("AGENT_BROWSER_AUTO_CONNECT", "").lower()
        user_config_exists = (Path.home() / ".agent-browser" / "config.json").exists()
        if (flags & external_flags or any(self._process_env.get(key) for key in external_env)
                or auto_connect not in {"", "0", "false"} or user_config_exists):
            raise ValueError(
                "owned_session=True requires a local session without CDP, profile, "
                "provider, auto-connect or external configuration; use a borrowed executor"
            )
        if argv and argv[0] in {"connect", "batch"}:
            raise ValueError("An owned executor cannot connect externally or run opaque batches")

    def run(self, argv: list[str], *, stdin: str | None = None) -> str:
        with self._lock:
            if self._closed:
                raise RuntimeError("BrowserExecutor is closed")
            self._assert_owned_configuration(argv)
            from toolset.browser.state_guard import guarded_run

            def invoke(args, *, stdin=None):
                blocked = self._target_preflight(args)
                if blocked is not None:
                    return blocked
                return self._run(args, stdin=stdin)

            return guarded_run(self, argv, stdin, invoke)

    def _target_preflight(self, argv: list[str]) -> str | None:
        """Resolve targets without sending the requested interaction.

        ``get text`` uses the CLI's same CSS/XPath/ref resolver, including frame
        context and stale-ref ambiguity checks. ``get count`` does not resolve
        snapshot refs or honor that frame context in the installed CLI. Text may
        be empty: only the complete structured read response establishes success.

        This check cannot reserve a DOM node. If the page changes afterwards or
        the interaction fails, its effects remain uncertain. The certificate is
        emitted only on the branch that never calls the interaction command.
        """
        if not _dispatches_input(argv):
            return None
        blocked = foreground_block(self, argv)
        if blocked is not None:
            return blocked
        if argv[0] not in _TARGET_POSITIONS:
            return None
        for position in _TARGET_POSITIONS[argv[0]]:
            if position >= len(argv):
                # Catalog schemas prevent this; retain CLI validation for raw
                # caller input instead of fabricating a target observation.
                return None
            observation = ["get", "text", argv[position]]
            raw = self._run(observation)
            try:
                envelope = json.loads(raw)
            except (TypeError, ValueError):
                envelope = {"raw": raw}
            try:
                response = json.loads(envelope.get("stdout", "")) if isinstance(envelope, dict) else None
            except (TypeError, ValueError):
                response = None
            data = response.get("data") if isinstance(response, dict) else None
            if (isinstance(envelope, dict) and envelope.get("ok") is True
                    and isinstance(response, dict) and response.get("success") is True
                    and isinstance(data, dict) and isinstance(data.get("text"), str)):
                continue
            cause = "Target preflight did not establish a resolvable element; the action was not dispatched"
            technical = {"code": "target_not_ready", "scope": "item", "cause": cause, "action": "retry"}
            # Only our local _run envelope supplies this metadata. Never promote
            # CLI stdout or its error prose into installed recovery policy.
            detail = envelope.get("technical_error") if isinstance(envelope, dict) else None
            if (isinstance(detail, dict) and detail.get("scope") in {"item", "resource", "run"}
                    and isinstance(detail.get("code"), str) and isinstance(detail.get("cause"), str)
                    and detail.get("action") in {"observe", "retry", "reopen", "reconnect"}):
                technical = {name: detail[name] for name in ("code", "scope", "cause", "action")}
                if detail.get("stage") in {"connection", "execution", "persistence"}:
                    technical["stage"] = detail["stage"]
            return json.dumps({
                "ok": False,
                "error": cause,
                "technical_error": technical,
                "dispatch_evidence": {"version": 1, "state": "not_dispatched",
                                      "stage": "target_preflight", "command": argv[0]},
                "preflight": {"command": observation, "result": envelope},
            }, ensure_ascii=False)
        return None

    def _run(self, argv: list[str], *, stdin: str | None = None) -> str:
        connecting = bool(argv and argv[0] == "connect")
        try:
            if connecting and (len(argv) < 2 or not argv[1].strip() or argv[1].startswith("-")):
                raise CDPTargetResolutionError("An explicit connect command requires a valid CDP target")
            requested = configured_target(self._process_env, self.extra_global_args)
            if (requested is not None and not self._cdp_transport_resolved
                    and autolaunch_enabled(self._process_env)):
                try:
                    ensure_chrome_cdp(requested)
                except ChromeLaunchError as exc:
                    raise CDPTargetResolutionError(str(exc)) from exc
            if not self._cdp_transport_resolved:
                self._cdp_transport_target = resolve_local_target(requested) if requested is not None else None
                self._cdp_transport_source = requested
                self._cdp_transport_resolved = True
            elif requested != self._cdp_transport_source:
                raise CDPTargetResolutionError("The configured CDP target changed within an active executor")
            target = self._cdp_transport_target
            if target is not None and argv and argv[0] == "connect" and (
                len(argv) < 2 or argv[1] not in {requested, target}
            ):
                raise CDPTargetResolutionError("An explicit connect target conflicts with the configured CDP connection")
        except CDPTargetResolutionError as exc:
            return json.dumps({"ok": False, "error": str(exc), "technical_error": {
                "code": "cdp_target_unresolved", "scope": "resource", "cause": str(exc),
                "action": "reconnect", "stage": "connection"}})
        process_env = self._process_env.copy()
        # The daemon can outlive this process. Native code transmits this marker
        # per request; ordinary commands must never inherit it from the caller.
        process_env.pop(CDP_WAIT_ENV, None)
        process_env.pop(DISPATCH_NONCE_ENV, None)
        try:
            needs_connection_runtime = target is not None or connecting
            if self._transport_executable is None:
                if needs_connection_runtime:
                    self._transport_executable, self._transport_capabilities = _verified_connection_runtime(self.executable)
                else:
                    self._transport_executable = resolve_agent_browser(self.executable)
                self._transport_has_unbounded_connect = needs_connection_runtime
            elif needs_connection_runtime and not self._transport_has_unbounded_connect:
                raise NativeRuntimeUnavailable(
                    "This session already started with a CLI without verified unbounded CDP support. "
                    "Create a new BrowserExecutor with the explicit CDP target before its first command."
                )
        except NativeRuntimeUnavailable as exc:
            return json.dumps({"ok": False, "error": str(exc), "technical_error": {
                "code": "connection_runtime_unavailable", "scope": "resource", "cause": str(exc),
                "action": "reconnect", "stage": "connection"}})
        if connecting:
            process_env[CDP_WAIT_ENV] = CDP_WAIT_VALUE
        dispatch_nonce = None
        if (DISPATCH_CAPABILITY in self._transport_capabilities and len(argv) >= 2
                and argv[0] in {"click", "dblclick"}):
            dispatch_nonce = uuid4().hex
            process_env[DISPATCH_NONCE_ENV] = dispatch_nonce
        if target is not None:
            process_env["AGENT_BROWSER_CDP"] = target
            if argv and argv[0] == "connect":
                argv = ["connect", target, *argv[2:]]
        command = [self._transport_executable, "--session", self.session, "--json", "--content-boundaries", "--max-output", str(self.max_output)]
        if self.allowed_domains:
            command.extend(["--allowed-domains", self.allowed_domains])
        command.extend(transport_arguments(self.extra_global_args, target))
        command.extend(argv)
        try:
            p = subprocess.run(command, input=stdin, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=None if connecting else self.timeout, check=False,
                               env=process_env)
        except FileNotFoundError as exc:
            return json.dumps({"ok": False, "error": f"agent-browser not installed: {exc}",
                               "technical_error": {"code": "executable_unavailable", "scope": "resource",
                                                   "cause": str(exc), "action": "reconnect"}})
        except subprocess.TimeoutExpired:
            return json.dumps({"ok": False, "error": f"Timeout after {self.timeout}s",
                               "technical_error": {"code": "operation_timeout", "scope": "item",
                                                   "cause": "The browser command timed out", "action": "retry"}})
        out = p.stdout.strip()
        dispatch_evidence = self._native_dispatch_evidence(out, argv, dispatch_nonce)
        try:
            response = json.loads(out)
        except (ValueError, TypeError):
            response = None
        complete_response = isinstance(response, dict) and type(response.get("success")) is bool
        truncated = len(out) > self.max_output
        if truncated:
            out = out[:self.max_output] + "\n[OUTPUT TRUNCATED]"
        result = {"ok": p.returncode == 0 and complete_response and response["success"] is True and not truncated,
                  "exit_code": p.returncode,
                  "stdout": out, "stderr": p.stderr[:4000]}
        if not complete_response or truncated:
            result["technical_error"] = {
                "code": "browser_response_truncated" if truncated else "invalid_browser_response",
                "scope": "item", "action": "observe",
                "cause": "The browser response is incomplete or malformed; exit code alone cannot establish the action outcome",
            }
        if dispatch_evidence is not None:
            unresolved = dispatch_evidence["reason"] == "target_not_resolved"
            result.update(ok=False, dispatch_evidence=dispatch_evidence, technical_error={
                "code": "target_not_resolved_before_input" if unresolved else "target_not_actionable_before_input",
                "scope": "item", "action": "observe",
                "cause": ("Native target resolution stopped before application input; preparation may have occurred"
                          if unresolved else "Native actionability checks stopped before application input; preparation may have occurred"),
            })
        return json.dumps(result, ensure_ascii=False)

    def _native_dispatch_evidence(self, stdout, argv, nonce):
        """Promote only a failed response from our verified, correlated native call.

        CLI prose and other commands' stdout are never certificates. Preparatory
        scrolling is recorded explicitly and does not establish absence of all
        application effects or authorize replaying the entire objective.
        """
        if (DISPATCH_CAPABILITY not in self._transport_capabilities or nonce is None
                or len(argv) < 2 or argv[0] not in {"click", "dblclick"}):
            return None
        try:
            response = json.loads(stdout)
            evidence = response.get("data", {}).get("rpa_dispatch_evidence")
        except (TypeError, ValueError, AttributeError):
            return None
        if (not isinstance(response, dict) or response.get("success") is not False
                or not isinstance(evidence, dict)
                or set(evidence) != {"version", "state", "stage", "command", "selector", "nonce", "reason", "preparation"}
                or type(evidence.get("version")) is not int or evidence["version"] != 1
                or evidence.get("state") != "input_not_dispatched" or evidence.get("stage") != "before_input"
                or evidence.get("command") != argv[0] or evidence.get("selector") != argv[1]
                or evidence.get("nonce") != nonce
                or evidence.get("reason") not in {"target_not_actionable", "target_not_resolved"}
                or not isinstance(evidence.get("preparation"), dict)
                or set(evidence["preparation"]) != {"viewport_scroll_attempted"}
                or type(evidence["preparation"]["viewport_scroll_attempted"]) is not bool):
            return None
        resolving = evidence["reason"] == "target_not_resolved"
        capability = RESOLUTION_CAPABILITY if resolving else DISPATCH_CAPABILITY
        if capability not in self._transport_capabilities:
            return None
        return {**evidence, "version": 2,
                "source": "verified_native_target_resolution" if resolving else "verified_native_actionability",
                "runtime_patch_id": PATCH_ID, "capability": capability}

    def close(self) -> None:
        """Close an owned session, or detach a borrowed handle; never close all sessions.

        Failed close attempts leave the handle open so the caller can inspect or
        retry. Explicit browser commands remain separate from this lifecycle API.
        """
        with self._lock:
            if self._closed:
                return
            if self.owned_session:
                self._assert_owned_configuration()
                result = json.loads(self._run(["close"]))
                try:
                    payload = json.loads(result.get("stdout", ""))
                except (TypeError, ValueError):
                    payload = None
                reported_failure = isinstance(payload, dict) and (
                    payload.get("success") is False or payload.get("ok") is False
                )
                if result.get("ok") is not True or reported_failure:
                    raise RuntimeError("Browser session close failed; executor remains open")
            self._closed = True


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
        args, stdin = _render(spec, values)
        return executor.run(args, stdin=stdin)

    toolsets = build_toolsets(
        CATALOG,
        invoke,
        groups=groups,
        include=lambda spec: spec.name not in _SENSITIVE or executor.enable_sensitive,
        schema_for=_schema,
    )
    from toolset.browser.downloads import adapt_download_tools
    if groups is None or "Core" in groups:
        from toolset.browser.state_guard import make_state_tools
        from toolset.browser.uploads import make_verified_upload_tool

        toolsets.setdefault("Core", []).extend([*make_state_tools(executor), make_verified_upload_tool(executor)])
    if groups is None or "Extraction" in groups:
        from toolset.browser.tables import make_table_tools

        from toolset.browser.items import make_item_tools

        toolsets["Extraction"] = [*make_table_tools(executor), *make_item_tools(executor)]

    return adapt_download_tools(executor, toolsets)


def get_toolset(executor: BrowserExecutor | None = None,
                groups: list[str] | None = None) -> list[StructuredTool]:
    """Return flat, de-duplicated list of tools ready for create_agent(tools=...)."""
    return flatten_toolsets(get_toolsets(executor, groups))


if __name__ == "__main__":
    from toolset.browser import runtime_executor as canonical

    for group, specs in canonical.CATALOG.items():
        print(f"{group} ({len(specs)}): {', '.join(s.name for s in specs)}")
