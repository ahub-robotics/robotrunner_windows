"""Un guard_id mal copiado debe recibir un error que permita corregirlo.

Caso real (run 0ca1c62a...): el modelo transpuso dos dígitos del guard_id
(...bb3d5a... -> ...bb5d3a...) y la tarea falló como si la protección hubiera expirado.
"""
from types import SimpleNamespace

import pytest

from toolset.browser import state_guard


@pytest.fixture
def guards(monkeypatch):
    registry = {
        "23f6a325c1eb44e3bb3d5a85f4959670": SimpleNamespace(guard_id="23f6a325c1eb44e3bb3d5a85f4959670", session="run"),
        "other": SimpleNamespace(guard_id="other", session="someone-else"),
    }
    monkeypatch.setattr(state_guard, "_GUARDS", registry)
    return registry


def test_lists_only_guards_of_the_same_session(guards):
    error = state_guard._unknown_guard(SimpleNamespace(session="run"), "23f6a325c1eb44e3bb5d3a85f4959670")
    text = str(error)
    assert isinstance(error, state_guard.StateGuardError)
    assert "23f6a325c1eb44e3bb3d5a85f4959670" in text and "copy guard_id exactly" in text
    assert "other" not in text.replace("23f6a325c1eb44e3bb5d3a85f4959670", "")


def test_session_without_guards(guards):
    text = str(state_guard._unknown_guard(SimpleNamespace(session="nobody"), "x"))
    assert "no active guard" in text and "23f6a325" not in text


def test_check_state_reports_active_guard(guards, monkeypatch):
    from contextlib import nullcontext
    monkeypatch.setattr(state_guard, "_transaction", lambda *a, **k: nullcontext())
    monkeypatch.setattr(state_guard, "_guard_lock", lambda *a, **k: nullcontext())
    result = state_guard.check_state(SimpleNamespace(session="run"), "23f6a325c1eb44e3bb5d3a85f4959670")
    assert "23f6a325c1eb44e3bb3d5a85f4959670" in str(result)
