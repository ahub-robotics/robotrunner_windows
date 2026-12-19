"""Bring the session's tab to the foreground before input reaches the page.

In a visible, shared Chrome other tabs can cover the session's tab (e.g. the
"New Tab" page Chrome opens on launch, which agent-browser does not list, or
tabs left by earlier runs). Chrome throttles hidden tabs: input sent there may
stall (~5 s) or be lost while the CLI still reports success. Every command
that sends input first checks visibility and, if hidden, re-selects the
session's own tab, which raises it in the window. If it stays hidden the
input is not sent.

Used by both executors (toolset.browser.executor and runtime_executor); they
share the same ``_run`` envelope: {"ok": bool, "stdout": "<CLI JSON>"}.
"""
from __future__ import annotations

import json


# Commands that send input to the page without a positional target. Semantic
# "find ... <action>" locators are included when the action interacts.
_TARGETED_COMMANDS = {"click", "dblclick", "fill", "type", "check", "uncheck", "select", "hover", "focus",
                      "upload", "drag"}
_INPUT_COMMANDS = {"press", "key", "keydown", "keyup", "keyboard", "mouse", "scroll", "scrollintoview", "swipe", "tap"}
_FIND_INPUT_ACTIONS = {"click", "dblclick", "fill", "type", "check", "uncheck", "hover", "focus", "select", "tap"}


def _dispatches_input(argv) -> bool:
    """True for every CLI form that sends input to the page (needs a visible tab)."""
    if not argv:
        return False
    if argv[0] in _TARGETED_COMMANDS or argv[0] in _INPUT_COMMANDS:
        return True
    # find <kind> <locator> <action> [value]; find nth <index> <locator> <action>
    return argv[0] == "find" and any(token in _FIND_INPUT_ACTIONS for token in argv[2:5])



class ForegroundMixin:
    def _cli_data(self, argv: list[str]):
        """Return ``data`` of a successful structured CLI response, else None."""
        try:
            envelope = json.loads(self._run(argv))
            response = json.loads(envelope.get("stdout", ""))
        except (TypeError, ValueError, AttributeError):
            return None
        if envelope.get("ok") is not True or not isinstance(response, dict) or response.get("success") is not True:
            return None
        return response.get("data")

    def _foreground_preflight(self) -> str | None:
        """Bring the session's tab to the foreground before input is dispatched.

        In a shared, visible browser other tabs (left over from earlier runs, or
        opened by the user) can cover the session's tab. Chrome throttles hidden
        tabs: input dispatched there may stall or be lost while the CLI still
        reports success. Returns None when the page is visible (or visibility is
        unknown), otherwise a reason and the interaction is not sent.
        """
        def state():
            data = self._cli_data(["eval", "document.visibilityState"])
            return data.get("result") if isinstance(data, dict) else None

        if state() != "hidden":
            return None
        data = self._cli_data(["tab"])
        tabs = data.get("tabs") if isinstance(data, dict) else None
        active = [tab for tab in tabs or [] if isinstance(tab, dict) and tab.get("active") is True]
        if len(active) == 1 and isinstance(active[0].get("tabId"), str):
            # Selecting the session's own tab again raises it in the window.
            self._cli_data(["tab", active[0]["tabId"]])
            if state() != "hidden":
                return None
        return ("The session's tab is hidden behind another tab and could not be brought to the "
                "foreground; the action was not dispatched")


def reported_not_dispatched(raw) -> bool:
    """True when a command reply proves the input never reached the page.

    Both the foreground preflight and the state guard attach
    ``dispatch_evidence.state == "not_dispatched"`` when they refuse a command
    before it is sent. Anything else (success, unparsable or uncertain replies)
    keeps the conservative assumption that the action may have been dispatched.
    """
    try:
        reply = json.loads(raw)
    except (TypeError, ValueError):
        return False
    evidence = reply.get("dispatch_evidence") if isinstance(reply, dict) else None
    return (isinstance(evidence, dict) and evidence.get("state") == "not_dispatched"
            and reply.get("ok") is False)


_ACTIVATING_FIND_ACTIONS = {"click", "dblclick", "check", "uncheck", "tap"}
_ACTIVATING_COMMANDS = {"click", "dblclick", "check", "uncheck", "tap"}
# Upper bound for the post-action settle: long enough for a slow server to answer
# a navigation or form post, short enough not to stall pages that never go idle.
SETTLE_SECONDS = 4.0


def activates_page(argv) -> bool:
    """True for input that can start a navigation or submission (click, Enter...)."""
    if not argv:
        return False
    if argv[0] in _ACTIVATING_COMMANDS:
        return True
    if argv[0] in {"press", "key"} and any(token.lower() in {"enter", "return", "space"}
                                          for token in argv[1:2]):
        return True
    return argv[0] == "find" and any(token in _ACTIVATING_FIND_ACTIONS for token in argv[2:5])


def settle_after_activation(executor, argv, result: str) -> None:
    """After a dispatched click/Enter, wait (bounded) until the page's network is idle.

    A click on a link or submit button returns as soon as the input is sent. The
    navigation or request it starts may still be in flight, so an immediate
    observation sees the old page and the model wrongly concludes that the click
    did nothing (and may click again). Waiting for network idle, capped at
    SETTLE_SECONDS, makes the next observation reflect the outcome. A timeout is
    harmless: pages with constant background traffic simply continue.
    """
    if not activates_page(argv) or reported_not_dispatched(result):
        return
    try:
        if json.loads(result).get("ok") is not True:
            return
    except (TypeError, ValueError, AttributeError):
        return
    state = getattr(executor, "_transaction_state", None)
    previous = getattr(state, "deadline", None) if state is not None else None
    import time
    limit = time.monotonic() + SETTLE_SECONDS
    if state is not None:
        state.deadline = limit if previous is None else min(previous, limit)
    try:
        executor._run(["wait", "--load", "networkidle"])
    except Exception:  # noqa: BLE001 - settling is best effort
        pass
    finally:
        if state is not None:
            state.deadline = previous


def foreground_block(executor, argv) -> str | None:
    """JSON error to return instead of dispatching, or None to proceed."""
    if not _dispatches_input(argv):
        return None
    hidden = executor._foreground_preflight()
    if hidden is None:
        return None
    return json.dumps({
        "ok": False,
        "error": hidden,
        "technical_error": {"code": "tab_not_foreground", "scope": "item", "cause": hidden, "action": "observe"},
        "dispatch_evidence": {"version": 1, "state": "not_dispatched",
                              "stage": "foreground_preflight", "command": argv[0]},
    }, ensure_ascii=False)
