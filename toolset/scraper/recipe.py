"""Recetas de extracción: selectores aprendidos una vez y ejecutados sin LLM."""
from __future__ import annotations

import re
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
SelectorType = Literal["css", "xpath"]
FieldSelectorType = Literal["css", "xpath", "json"]


class FieldSpec(BaseModel):
    """Un campo de la tabla y cómo obtenerlo de cada elemento o página."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="Nombre de la columna, p. ej. 'precio'.")
    selector: str = Field(description="Selector relativo al elemento (item_selector) o a la página. "
                                      "Admite CSS (también ::text y ::attr(x)), XPath o una ruta JSON "
                                      "(selector_type='json', p. ej. 'price.amount' o 'tags[*].name').")
    selector_type: FieldSelectorType = "css"
    attribute: str = Field("text", description="'text' (texto visible), 'html', u otro atributo: "
                                               "'href', 'src', 'class', 'title', 'content', 'data-id'...")
    many: bool = Field(False, description="True para recoger todas las coincidencias como lista.")
    join: str | None = Field(None, description="Con many=True, une la lista con este separador.")
    regex: str | None = Field(None, description="Expresión aplicada al texto; usa el primer grupo si existe.")
    value_map: dict[str, Any] | None = Field(None, description="Traducción exacta tras regex, "
                                                                "p. ej. {'Three': 3}.")
    type: Literal["string", "integer", "number", "url", "boolean"] = "string"
    required: bool = True
    default: Any = None
    fill_down: bool = Field(False, description="En listados: si el elemento no trae el valor, hereda el del "
                                               "elemento anterior de la misma página (filas agrupadas bajo "
                                               "un mismo encabezado, celdas combinadas con rowspan).")

    @field_validator("name")
    @classmethod
    def _name(cls, value):
        value = value.strip()
        if not value or value.startswith("_"):
            raise ValueError("El nombre del campo no puede estar vacío ni empezar por '_'.")
        return value

    @field_validator("selector")
    @classmethod
    def _selector(cls, value):
        if not value.strip():
            raise ValueError("El selector no puede estar vacío.")
        return value.strip()

    @field_validator("regex")
    @classmethod
    def _regex(cls, value):
        if value is not None:
            re.compile(value)
        return value


class Pagination(BaseModel):
    """Cómo pasar de una página de listado a la siguiente."""

    model_config = ConfigDict(extra="forbid")

    next_selector: str | None = Field(None, description="Enlace 'siguiente'; se lee su href.")
    next_selector_type: SelectorType = "css"
    url_template: str | None = Field(None, description="Plantilla con {page}, p. ej. "
                                                       "'https://x.com/catalogue/page-{page}.html'.")
    page_param: str | None = Field(None, description="Parámetro de consulta con el número de página "
                                                     "(p. ej. 'page' o 'pg'); se añade a cualquier URL inicial, "
                                                     "también a búsquedas filtradas. Se para al no haber elementos nuevos.")
    start: int = Field(1, ge=0)
    end: int | None = Field(None, ge=0, description="Última página de la plantilla, incluida.")
    max_pages: int = Field(50, ge=1, le=5000)

    @model_validator(mode="after")
    def _one_strategy(self):
        if sum(bool(value) for value in (self.next_selector, self.url_template, self.page_param)) != 1:
            raise ValueError("Indica una sola estrategia: next_selector, url_template o page_param.")
        if self.url_template and "{page}" not in self.url_template:
            raise ValueError("url_template debe contener {page}.")
        return self


class RenderSpec(BaseModel):
    """Opciones de obtención de la página."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["http", "browser"] = Field("http", description="'browser' solo si el contenido "
                                                                  "se genera con JavaScript.")
    wait_selector: str | None = Field(None, description="Con browser: CSS que debe existir antes de leer.")
    scroll: bool = Field(False, description="Con browser: desplazar hasta que no cargue más (scroll infinito).")
    max_scrolls: int = Field(40, ge=1, le=500)
    delay_seconds: float | None = Field(None, ge=0, le=120, description="Pausa mínima entre páginas de este "
                                                                         "sitio; prevalece si es mayor que la general.")
    concurrency: int | None = Field(None, ge=1, le=16, description="Páginas a la vez para este sitio; "
                                                                   "prevalece si es menor que la general.")


class EmptyMarker(BaseModel):
    """Cómo reconoce la receta una página legítimamente vacía (p. ej. 'sin disponibilidad', '0 resultados')."""

    model_config = ConfigDict(extra="forbid")

    selector: str | None = Field(None, description="Elemento que solo aparece cuando no hay resultados.")
    selector_type: SelectorType = "css"
    text: str | None = Field(None, description="Texto visible que solo aparece cuando no hay resultados "
                                               "(se busca sin distinguir mayúsculas).")
    url_pattern: str | None = Field(None, description="Regex de la URL final cuando el sitio redirige al "
                                                      "no haber resultados.")

    @field_validator("url_pattern")
    @classmethod
    def _pattern(cls, value):
        if value is not None:
            re.compile(value)
        return value

    @model_validator(mode="after")
    def _some(self):
        if not (self.selector or self.text or self.url_pattern):
            raise ValueError("empty_marker necesita selector, text o url_pattern.")
        return self


class Recipe(BaseModel):
    """Receta reutilizable para un tipo de página de un sitio."""

    model_config = ConfigDict(extra="forbid")

    recipe_id: str = Field(description="Identificador corto: minúsculas, dígitos, '-' o '_'.")
    domain: str = Field(description="Dominio del sitio, p. ej. 'books.toscrape.com'.")
    description: str = ""
    page_type: Literal["list", "detail"] = Field(description="'list': varios elementos por página; "
                                                           "'detail': una fila por página.")
    item_selector: str | None = Field(None, description="Obligatorio en 'list': cada elemento repetido. "
                                                        "Con item_selector_type='json', ruta dentro de json_blob "
                                                        "que devuelve los elementos, p. ej. 'props.items[*]'.")
    item_selector_type: FieldSelectorType = "css"
    json_blob: str | None = Field(None, description="Nombre del bloque JSON incrustado (de scraper_fetch_sample) "
                                                    "del que se leen los campos con selector_type='json'.")
    fields: list[FieldSpec] = Field(min_length=1)
    pagination: Pagination | None = None
    render: RenderSpec = Field(default_factory=RenderSpec)
    url_pattern: str | None = Field(None, description="Regex de las URLs a las que se aplica.")
    key_fields: list[str] = Field(default_factory=list, description="Campos que identifican una fila única.")
    empty_marker: EmptyMarker | None = Field(None, description="Señal de página vacía legítima. Con ella, una "
                                                                "página sin elementos y sin la señal es un fallo "
                                                                "de carga (se reintenta), y una con la señal "
                                                                "cuenta como vacía, no como error ni drift.")
    version: int = 1
    validated: bool = False
    validation: dict[str, Any] | None = None

    @field_validator("recipe_id")
    @classmethod
    def _recipe_id(cls, value):
        value = value.strip().lower()
        if not _SLUG.fullmatch(value):
            raise ValueError("recipe_id: 2-64 caracteres en minúsculas, dígitos, '-' o '_'.")
        return value

    @field_validator("domain")
    @classmethod
    def _domain(cls, value):
        value = value.strip().lower()
        if "://" in value:
            value = urlsplit(value).hostname or ""
        value = value.removeprefix("www.")
        if not value or "/" in value:
            raise ValueError("domain debe ser un nombre de host, p. ej. 'example.com'.")
        return value

    @field_validator("url_pattern")
    @classmethod
    def _pattern(cls, value):
        if value is not None:
            re.compile(value)
        return value

    @model_validator(mode="after")
    def _consistency(self):
        names = [item.name for item in self.fields]
        if len(names) != len(set(names)):
            raise ValueError("Los nombres de campo deben ser únicos.")
        if self.page_type == "list" and not self.item_selector:
            raise ValueError("Una receta 'list' necesita item_selector.")
        uses_json = self.item_selector_type == "json" or any(item.selector_type == "json" for item in self.fields)
        if uses_json and not self.json_blob:
            raise ValueError("Los selectores 'json' necesitan json_blob.")
        if self.item_selector_type == "json" and any(item.selector_type != "json" for item in self.fields):
            raise ValueError("Con item_selector_type='json' todos los campos deben ser selector_type='json'.")
        unknown = set(self.key_fields) - set(names)
        if unknown:
            raise ValueError(f"key_fields desconocidos: {sorted(unknown)}")
        return self

    def matches(self, url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        if host != self.domain and not host.endswith("." + self.domain):
            return False
        return self.url_pattern is None or re.search(self.url_pattern, url) is not None
