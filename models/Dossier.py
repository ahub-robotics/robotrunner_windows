"""Dossier de reconocimiento: hechos observados antes de planificar.

Usa listas de pares nombre/valor en lugar de diccionarios libres para que el
esquema sea compatible con salidas estructuradas estrictas.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NamedValue(_Closed):
    name: str
    value: str


class Evidence(_Closed):
    tool: str = Field(description="Herramienta o fuente: system_inspect_csv, browser_read_table, código fuente...")
    ref: str = Field(description="URL, ruta local o selector observado.")
    excerpt: str | None = Field(default=None, description="Fragmento literal breve, sin datos sensibles.")


class Fact(_Closed):
    id: str = Field(description="Identificador corto y único: F1, F2...")
    topic: Literal["site", "format", "document", "data", "environment", "rules"]
    statement: str = Field(description="Hecho concreto y útil para planificar.")
    kind: Literal["observed", "inferred"] = Field(
        description="observed: visto directamente; inferred: deducido de algo observado.")
    evidence: list[Evidence]


class Control(_Closed):
    label: str
    selector: str | None = Field(default=None, description="Selector CSS estable si existe (#id, clase).")
    effect: Literal["navigates", "reveals", "paginates", "downloads", "starts_process", "submits",
                    "login", "destructive", "unknown"]
    preconditions: list[str] = Field(default_factory=list,
                                     description="Cuándo está visible o habilitado, qué estado requiere.")
    consequences: list[str] = Field(default_factory=list,
                                    description="Qué cambia al usarlo (regenera datos, envía, temporizador...).")
    clicked_during_recon: bool = False


class TableInfo(_Closed):
    selector: str
    columns: list[str]
    rows_per_page: int | None = None
    pagination: str | None = Field(default=None, description="Cómo se pasa de página y cómo se detecta el final.")
    notes: list[str] = Field(default_factory=list)


class FormatInfo(_Closed):
    artifact: str = Field(description="Nombre del recurso de referencia (p. ej. example.csv).")
    path: str | None = Field(default=None, description="Ruta local descargada en el sandbox.")
    sha256: str | None = None
    kind: Literal["csv", "xlsx", "json", "xml", "txt", "other"]
    columns: list[str] = Field(default_factory=list)
    dialect: list[NamedValue] = Field(default_factory=list,
                                      description="delimitador, comillas, codificación, BOM, fin de línea...")
    conventions: list[NamedValue] = Field(default_factory=list,
                                          description="Formato de cada columna: fechas, importes, IDs...")
    example_rows: list[list[str]] = Field(default_factory=list)
    defaults_assumed: list[NamedValue] = Field(
        default_factory=list, description="Lo que el ejemplo no permite observar y se asume con el valor estándar.")


class DocumentField(_Closed):
    name: str
    example: str | None = None
    location: str = Field(description="Dónde aparece en el documento y qué etiqueta lo acompaña.")
    normalization: str | None = Field(default=None, description="Cómo convertirlo al formato de salida.")


class DocumentLayout(_Closed):
    layout_id: str
    sample_path: str | None = None
    identification: str = Field(description="Cómo reconocer esta plantilla.")
    fields: list[DocumentField]
    pitfalls: list[str] = Field(default_factory=list, description="Confusiones probables (p. ej. Bill To).")


class Artifact(_Closed):
    path: str
    role: str = Field(description="template, sample, source_code, screenshot...")
    source_url: str | None = None
    sha256: str | None = None


class Assumption(_Closed):
    statement: str
    reason: str


class OpenQuestion(_Closed):
    question: str
    why_it_matters: str
    default_assumption: str = Field(description="Qué se asumirá si nadie responde.")
    blocking: bool = Field(description="True si sin respuesta no se puede planificar con seguridad.")


class Dossier(_Closed):
    """Lo que el planificador necesita saber y no debe adivinar."""

    request_summary: str
    sources: list[NamedValue] = Field(default_factory=list,
                                      description="Fuentes revisadas (URL o ruta) y su estado de acceso.")
    facts: list[Fact] = Field(default_factory=list)
    controls: list[Control] = Field(default_factory=list)
    tables: list[TableInfo] = Field(default_factory=list)
    formats: list[FormatInfo] = Field(default_factory=list)
    document_layouts: list[DocumentLayout] = Field(default_factory=list)
    state_hazards: list[str] = Field(default_factory=list,
                                     description="Acciones que pierden o alteran el estado (recargar, repetir...).")
    recommended_steps: list[str] = Field(default_factory=list,
                                         description="Secuencia sugerida para completar la petición, sin ejecutarla.")
    assumptions: list[Assumption] = Field(default_factory=list)
    open_questions: list[OpenQuestion] = Field(default_factory=list)
    artifacts: list[Artifact] = Field(default_factory=list)
