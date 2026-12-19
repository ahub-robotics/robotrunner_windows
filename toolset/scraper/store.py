"""Persistencia de recetas por sitio y de datasets extraídos."""
from __future__ import annotations

import csv
import json
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

from .recipe import Recipe
from .review import public


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


class RecipeStore:
    """recipes/<dominio>/<recipe_id>.json; cada guardado incrementa la versión."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self._lock = threading.Lock()

    def path(self, domain: str, recipe_id: str) -> Path:
        return self.root / domain / f"{recipe_id}.json"

    def save(self, recipe: Recipe) -> Recipe:
        with self._lock:
            target = self.path(recipe.domain, recipe.recipe_id)
            version = 1
            if target.exists():
                try:
                    version = json.loads(target.read_text(encoding="utf-8")).get("version", 0) + 1
                except (OSError, ValueError):
                    version = 1
                history = target.with_name(f"{recipe.recipe_id}.v{version - 1}.json")
                if not history.exists():
                    target.replace(history)
            saved = recipe.model_copy(update={"version": version})
            _atomic_write(target, saved.model_dump_json(indent=2))
            return saved

    def get(self, recipe_id: str, domain: str | None = None) -> Recipe:
        candidates = ([self.path(domain, recipe_id)] if domain else
                      sorted(self.root.glob(f"*/{recipe_id}.json")))
        for path in candidates:
            if path.exists():
                return Recipe.model_validate_json(path.read_text(encoding="utf-8"))
        raise KeyError(f"No existe la receta {recipe_id!r}{' en ' + domain if domain else ''}.")

    def list(self, domain: str | None = None) -> list[Recipe]:
        pattern = f"{domain}/*.json" if domain else "*/*.json"
        recipes = []
        for path in sorted(self.root.glob(pattern)):
            if ".v" in path.stem:
                continue
            try:
                recipes.append(Recipe.model_validate_json(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return recipes


class Dataset:
    """Filas con metadatos (_url, _page, _item) y registro de páginas visitadas."""

    def __init__(self, directory: Path, dataset_id: str, recipe: Recipe, rows=None, pages=None, meta=None):
        self.directory, self.dataset_id, self.recipe = Path(directory), dataset_id, recipe
        self.rows: list[dict] = rows or []
        self.pages: list[dict] = pages or []
        self.meta: dict = meta or {}

    @property
    def columns(self) -> list[str]:
        fields = [spec.name for spec in self.recipe.fields]
        carry = [name for name in self.meta.get("carry_columns") or [] if name not in fields]
        return [*carry, *fields, *(["page_status"] if self.meta.get("page_status_column") else [])]

    def save(self) -> dict[str, str]:
        self.directory.mkdir(parents=True, exist_ok=True)
        rows_path = self.directory / "rows.jsonl"
        _atomic_write(rows_path, "".join(json.dumps(row, ensure_ascii=False, default=str) + "\n"
                                         for row in self.rows))
        csv_path = self.directory / "data.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=[*self.columns, "_url"], extrasaction="ignore")
            writer.writeheader()
            for row in self.rows:
                writer.writerow({key: (json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict))
                                       else value) for key, value in row.items()})
        self.meta.update(updated_at=time.strftime("%Y-%m-%dT%H:%M:%S"), rows=len(self.rows))
        _atomic_write(self.directory / "meta.json", json.dumps({
            "dataset_id": self.dataset_id, "recipe": self.recipe.model_dump(mode="json"),
            "pages": self.pages, "meta": self.meta}, ensure_ascii=False, indent=2, default=str))
        return {"rows_jsonl": str(rows_path), "csv": str(csv_path), "meta": str(self.directory / "meta.json")}

    def public_rows(self, fields: list[str] | None = None) -> list[dict]:
        rows = [public(row) for row in self.rows]
        if fields:
            rows = [{name: row.get(name) for name in fields} for row in rows]
        return rows


class DatasetStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self._open: dict[str, Dataset] = {}

    def create(self, recipe: Recipe) -> Dataset:
        dataset_id = f"ds_{time.strftime('%Y%m%d_%H%M%S')}_{uuid4().hex[:6]}"
        dataset = Dataset(self.root / dataset_id, dataset_id, recipe)
        self._open[dataset_id] = dataset
        return dataset

    def get(self, dataset_id: str) -> Dataset:
        if dataset_id in self._open:
            return self._open[dataset_id]
        directory = self.root / dataset_id
        if not dataset_id.startswith("ds_") or "/" in dataset_id or not (directory / "meta.json").exists():
            raise KeyError(f"No existe el dataset {dataset_id!r}.")
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        rows = [json.loads(line) for line in (directory / "rows.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()]
        dataset = Dataset(directory, dataset_id, Recipe.model_validate(meta["recipe"]), rows,
                          meta.get("pages", []), meta.get("meta", {}))
        self._open[dataset_id] = dataset
        return dataset
