"""Recetas: guardar planes buenos y reutilizarlos sin planificar."""
import json

import pytest

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent
from orchestration.recipes import RecipeStore, recipe_key, resolve_recipe_settings

OBJ = {"type": "object", "properties": [{"name": "ok", "schema": {"type": "boolean"}}]}


def _plan_model(*agents):
    registry = AgentRegistry()
    for agent in agents:
        registry.register(agent, FunctionAgent(lambda c, k: {"ok": True}), agent)
    return build_plan_model(registry, require_output_schema=True)


def _plan(model, agent="system"):
    return model.model_validate({"objective": "x", "responsibilities": [], "blockers": [], "tasks": [
        {"id": "paso", "kind": "simple", "title": "p", "instructions": "p", "expected_results": "p",
         "agent": agent, "output_type": "object", "output_schema": OBJ, "inputs": []}]})


def test_key_ignores_spacing_and_case():
    assert recipe_key("Descarga  el\nCSV") == recipe_key("descarga el csv")
    assert recipe_key("Descarga el CSV") != recipe_key("Descarga el XLSX")


def test_save_then_reuse_validated_plan(tmp_path):
    model = _plan_model("system")
    store = RecipeStore(tmp_path)
    assert store.load("pedido", model) is None
    store.save("pedido", _plan(model), run_id="r1")
    plan, data = store.load("Pedido ", model)
    assert plan.tasks[0].id == "paso" and data["created_by_run"] == "r1"


def test_recipe_retired_when_catalog_no_longer_validates(tmp_path):
    store = RecipeStore(tmp_path)
    store.save("pedido", _plan(_plan_model("excel"), "excel"), run_id="r1")
    assert store.load("pedido", _plan_model("system")) is None
    data = json.loads(store.path("pedido").read_text())
    assert data["retired"] and "Ya no valida" in data["retired_reason"]


def test_consecutive_failures_retire_and_success_resets(tmp_path):
    model = _plan_model("system")
    store = RecipeStore(tmp_path, max_failures=2)
    store.save("pedido", _plan(model), run_id="r1")
    store.record("pedido", ok=False, run_id="r2")
    store.record("pedido", ok=True, run_id="r3")
    store.record("pedido", ok=False, run_id="r4")
    assert store.load("pedido", model) is not None
    store.record("pedido", ok=False, run_id="r5")
    assert store.load("pedido", model) is None
    store.save("pedido", _plan(model), run_id="r6")  # una planificación nueva la sustituye
    assert store.load("pedido", model)[1]["replaces"] == "r1"


def test_corrupt_or_foreign_files_are_ignored(tmp_path):
    model = _plan_model("system")
    store = RecipeStore(tmp_path)
    store.path("pedido").parent.mkdir(parents=True, exist_ok=True)
    store.path("pedido").write_text("{no es json")
    assert store.load("pedido", model) is None


def test_settings_validation():
    assert resolve_recipe_settings({})["enabled"] is False
    assert resolve_recipe_settings({"configurable": {"recipes": {"enabled": True}}})["max_failures"] == 2
    with pytest.raises(ValueError):
        resolve_recipe_settings({"configurable": {"recipes": {"enabeld": True}}})
