"""Scraping por recetas: el LLM aprende los selectores una vez y el código extrae el resto."""
from .executor import ScraperExecutor, ScraperSettings
from .recipe import FieldSpec, Pagination, Recipe, RenderSpec

__all__ = ["ScraperExecutor", "ScraperSettings", "Recipe", "FieldSpec", "Pagination", "RenderSpec"]
