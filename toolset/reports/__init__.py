"""Documentos de salida (Word, PDF, HTML) desde plantillas o bloques."""
from .render import ReportError, read_document_text, render_document

__all__ = ["ReportError", "read_document_text", "render_document"]
