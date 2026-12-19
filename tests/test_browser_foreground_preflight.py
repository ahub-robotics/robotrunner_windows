"""Antes de enviar una interacción, la pestaña de la sesión debe estar en primer plano.

Caso real (run 23a8945d...): el clic en START fue a una pestaña oculta detrás de
otras del mismo sitio; tardó 5 s, se informó como éxito y la página no cambió.
Sin navegador: se simulan las respuestas del CLI.
"""
import json

from toolset.browser.runtime_executor import BrowserExecutor


class FakeExecutor(BrowserExecutor):
    def __init__(self, states, tabs=None):
        super().__init__(session="fg-test")
        self.states, self.tabs, self.calls = list(states), tabs, []

    def _cli_data(self, argv):
        self.calls.append(argv)
        if argv[0] == "eval":
            return {"result": self.states.pop(0)}
        if argv == ["tab"]:
            return {"tabs": self.tabs} if self.tabs is not None else None
        return {}


TABS = [{"tabId": "t1", "active": False}, {"tabId": "t3", "active": True}]


def test_visible_tab_needs_nothing():
    ex = FakeExecutor(["visible"])
    assert ex._foreground_preflight() is None
    assert ex.calls == [["eval", "document.visibilityState"]]


def test_unknown_visibility_does_not_block():
    ex = FakeExecutor([None])
    assert ex._foreground_preflight() is None


def test_hidden_tab_is_raised_before_input():
    ex = FakeExecutor(["hidden", "visible"], TABS)
    assert ex._foreground_preflight() is None
    assert ["tab", "t3"] in ex.calls


def test_still_hidden_blocks_dispatch():
    ex = FakeExecutor(["hidden", "hidden"], TABS)
    ex._run = lambda argv, stdin=None: (_ for _ in ()).throw(AssertionError("must not dispatch"))
    result = json.loads(ex._target_preflight(["click", "#start"]))
    assert result["ok"] is False
    assert result["technical_error"]["code"] == "tab_not_foreground"
    assert result["dispatch_evidence"]["state"] == "not_dispatched"


def test_ambiguous_active_tab_blocks():
    ex = FakeExecutor(["hidden"], [{"tabId": "t1", "active": True}, {"tabId": "t2", "active": True}])
    assert ex._foreground_preflight() is not None


def test_non_input_commands_skip_check():
    ex = FakeExecutor([])
    assert ex._target_preflight(["snapshot"]) is None
    assert ex.calls == []


def test_semantic_find_click_is_checked_before_dispatch():
    # Caso real (run 590b904d...): START se pulsó con browser_find_role en una pestaña oculta.
    ex = FakeExecutor(["hidden", "hidden"], TABS)
    ex._run = lambda argv, stdin=None: (_ for _ in ()).throw(AssertionError("must not dispatch"))
    result = json.loads(ex._target_preflight(["find", "role", "button", "click", "--name", "START", "--exact"]))
    assert result["technical_error"]["code"] == "tab_not_foreground"


def test_find_text_read_and_press_classification():
    from toolset.browser.runtime_executor import _dispatches_input
    assert not _dispatches_input(["find", "role", "heading", "text"])
    assert _dispatches_input(["find", "nth", "2", ".item", "click"])
    assert _dispatches_input(["press", "Enter"])
    assert _dispatches_input(["mouse", "down", "left"])
    assert not _dispatches_input(["snapshot"])
    assert not _dispatches_input(["get", "text", "#x"])


def test_production_executor_checks_foreground_before_dispatch(monkeypatch):
    # El agente usa toolset.browser.executor, no runtime_executor (run bdff0909...).
    from toolset.browser.executor import BrowserExecutor as ProductionExecutor
    ex = ProductionExecutor(session="fg-prod")
    states = ["hidden", "hidden"]
    sent = []

    def fake_run(argv, stdin=None):
        sent.append(argv)
        if argv[0] == "eval":
            return json.dumps({"ok": True, "stdout": json.dumps({"success": True, "data": {"result": states.pop(0)}})})
        if argv == ["tab"]:
            return json.dumps({"ok": True, "stdout": json.dumps({"success": True, "data": {"tabs": TABS}})})
        return json.dumps({"ok": True, "stdout": json.dumps({"success": True, "data": {}})})

    monkeypatch.setattr(ex, "_run", fake_run)
    result = json.loads(ex.run(["find", "role", "button", "click", "--name", "START"]))
    assert result["technical_error"]["code"] == "tab_not_foreground"
    assert not any(a[0] == "find" for a in sent)
