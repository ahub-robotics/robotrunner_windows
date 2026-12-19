"""Un check adicional que no coincide no debe invalidar la protección.

Caso real (run 198d86c0...): el agente añadió un check con el texto completo de la
tabla; no coincidió por formato y el guard pasó a 'changed' para siempre, así que
el CSV válido no se subió.
"""
import json
from types import SimpleNamespace

import pytest

from toolset.browser import state_guard

GUARD_CHECKS = [{"selector": "#start", "text": "In Progress", "visible": True}]


def make_guard():
    return SimpleNamespace(state="active", endpoint="e", target_id="T", document_url="u", time_origin=1.0,
                           checks=GUARD_CHECKS, last_error=None,
                           metadata=lambda: {"guard_id": "g"})


@pytest.fixture
def observe(monkeypatch):
    def factory(passed, url="u"):
        monkeypatch.setattr(state_guard, "_observe", lambda ex, checks, d: {
            "document_url": url, "time_origin": 1.0,
            "checks": [{"passed": p, "actual": "x"} for p in passed],
            "conditions_match": all(passed)})
        monkeypatch.setattr(state_guard, "_same_browser", lambda a, b: True)
    return factory


CTX = {"endpoint": "e", "target_id": "T"}
EXTRA = [{"selector": "[role=grid]", "text": "whole table"}]


def test_failed_extra_check_keeps_guard_active(observe):
    observe([True, False])
    guard = make_guard()
    with pytest.raises(state_guard.StateGuardError) as info:
        state_guard._verify(None, guard, CTX, 0, EXTRA)
    assert info.value.code == "state_check_mismatch"
    assert guard.state == "active"
    assert info.value.evidence["failed_checks"][0]["check"] == EXTRA[0]
    assert json.loads(state_guard._response(False, {}, info.value))["technical_error"]["scope"] == "item"


def test_failed_guard_invariant_still_marks_changed(observe):
    observe([False, True])
    guard = make_guard()
    with pytest.raises(state_guard.StateGuardError) as info:
        state_guard._verify(None, guard, CTX, 0, EXTRA)
    assert info.value.code == "protected_state_changed" and guard.state == "changed"


def test_document_change_still_marks_changed(observe):
    observe([True, True], url="other")
    guard = make_guard()
    with pytest.raises(state_guard.StateGuardError):
        state_guard._verify(None, guard, CTX, 0, EXTRA)
    assert guard.state == "changed"


def test_all_checks_pass(observe):
    observe([True, True])
    guard = make_guard()
    assert state_guard._verify(None, guard, CTX, 0, EXTRA)["conditions_match"] is True
    assert guard.state == "active"
