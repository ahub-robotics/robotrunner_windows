"""Recetas: planes validados que se reutilizan sin volver a planificar.

Una receta es el plan de una ejecución que terminó bien, guardado con la petición
que lo produjo. La siguiente vez que llega la misma petición se ejecuta ese plan
directamente: sin reconocimiento previo ni planificador, que es la parte cara y la
única que varía de una vez a otra. Los especialistas siguen funcionando igual, con
sus reintentos y el respaldo de los pasos sin modelo.

Reglas:
- La clave es la petición normalizada (espacios y mayúsculas no cuentan). Otra
  petición, otros parámetros o un dossier distinto dan otra receta.
- Al cargarla se valida contra el modelo de plan ACTUAL: si los agentes, las
  herramientas o los validadores cambiaron y el plan ya no es válido, se descarta
  y se planifica desde cero.
- Solo se guarda un plan que el planificador generó y que terminó en completed.
- Una receta que falla max_failures veces seguidas se retira y la siguiente
  ejecución planifica desde cero (y, si termina bien, la sustituye).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DIRECTORY = Path(".rpa") / "recipes"
_SETTINGS = {"enabled", "directory", "max_failures"}
FORMAT = 1


def resolve_recipe_settings(config: Mapping | None) -> dict[str, Any]:
    configurable = (config or {}).get("configurable") or {}
    settings = configurable.get("recipes", {})
    if not isinstance(settings, Mapping):
        raise ValueError("configurable.recipes debe ser un objeto.")
    unknown = set(settings) - _SETTINGS
    if unknown:
        raise ValueError(f"Opciones desconocidas en configurable.recipes: {sorted(unknown)}")
    enabled = settings.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("configurable.recipes.enabled debe ser true o false.")
    failures = settings.get("max_failures", 2)
    if type(failures) is not int or failures < 1:
        raise ValueError("configurable.recipes.max_failures debe ser un entero mayor o igual que 1.")
    directory = settings.get("directory", DEFAULT_DIRECTORY)
    return {"enabled": enabled, "directory": Path(directory).expanduser(), "max_failures": failures}


def normalize_request(request: str) -> str:
    return re.sub(r"\s+", " ", str(request)).strip().casefold()


def recipe_key(request: str) -> str:
    return hashlib.sha256(normalize_request(request).encode("utf-8")).hexdigest()[:20]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RecipeStore:
    def __init__(self, directory: Path | str = DEFAULT_DIRECTORY, *, max_failures: int = 2):
        self.directory = Path(directory)
        self.max_failures = max_failures

    def path(self, request: str) -> Path:
        return self.directory / f"{recipe_key(request)}.json"

    def _read(self, request: str) -> dict | None:
        path = self.path(request)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("format") != FORMAT:
            return None
        if normalize_request(data.get("request", "")) != normalize_request(request):
            return None  # colisión de clave: no es esta petición
        return data

    def _write(self, request: str, data: dict) -> Path:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.path(request)
        handle, temporary = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=self.directory)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
            os.replace(temporary, path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        return path

    def load(self, request: str, plan_model) -> tuple[Any, dict] | None:
        """Devuelve (plan validado, metadatos) o None si no hay receta utilizable."""
        data = self._read(request)
        if data is None or data.get("retired"):
            return None
        try:
            plan = plan_model.model_validate(data["plan"])
        except Exception as exc:  # El catálogo cambió: la receta ya no vale.
            data.update(retired=True, retired_reason=f"Ya no valida: {str(exc)[:300]}", updated_at=_now())
            self._write(request, data)
            return None
        return plan, data

    def save(self, request: str, plan, *, run_id: str) -> Path:
        plan_data = plan.model_dump(mode="json") if hasattr(plan, "model_dump") else plan
        previous = self._read(request) or {}
        data = {
            "format": FORMAT, "key": recipe_key(request), "request": request, "plan": plan_data,
            "created_at": _now(), "created_by_run": run_id, "updated_at": _now(),
            "uses": 0, "successes": 0, "consecutive_failures": 0, "retired": False,
            "replaces": previous.get("created_by_run"),
        }
        return self._write(request, data)

    def record(self, request: str, *, ok: bool, run_id: str) -> dict | None:
        """Anota el resultado de una ejecución que usó la receta; la retira si falla seguido."""
        data = self._read(request)
        if data is None:
            return None
        data["uses"] = data.get("uses", 0) + 1
        data["last_run"] = run_id
        data["updated_at"] = _now()
        if ok:
            data["successes"] = data.get("successes", 0) + 1
            data["consecutive_failures"] = 0
        else:
            data["consecutive_failures"] = data.get("consecutive_failures", 0) + 1
            if data["consecutive_failures"] >= self.max_failures:
                data.update(retired=True, retired_reason=f"{data['consecutive_failures']} fallos seguidos")
        self._write(request, data)
        return data
