"""Inspect, render and OCR real local documents; no model is invoked here."""
from __future__ import annotations

import io
from pathlib import Path
import shutil
import tempfile

from .. import backend
from ..catalog import register
from ..executor import ImageResult
from ..schemas import DocumentArgs, InspectArgs, OCRArgs, ReadOCRArgs, ViewArgs


@register("Inspection", "document_capabilities", DocumentArgs)
def capabilities(executor):
    """Inspect local OCR/rendering backend availability without launching a model or process."""
    try:
        backend.pillow()
        pillow_available = True
    except backend.DocumentError:
        pillow_available = False
    return {"pillow": pillow_available, "tesseract": shutil.which(executor.tesseract),
            "pdftoppm": shutil.which(executor.pdftoppm), "pdfinfo": shutil.which(executor.pdfinfo),
            "limits": executor.limits.model_dump(), "base_dir": str(executor.base_dir),
            "ocr_available": pillow_available and bool(shutil.which(executor.tesseract)),
            "pdf_available": pillow_available and bool(shutil.which(executor.pdftoppm)) and bool(shutil.which(executor.pdfinfo))}


@register("Inspection", "document_inspect", InspectArgs)
def inspect(executor, path, timeout_seconds=15):
    """Inspect the real file format, page count, dimensions and SHA-256 before OCR; extension is not trusted."""
    deadline = executor.deadline(timeout_seconds)
    _, data, metadata = backend.source(executor, path)
    with tempfile.TemporaryDirectory(prefix="rpa-document-inspect-") as directory:
        metadata.update(backend.inspect(executor, data, deadline, directory))
    return metadata


@register("Reading", "document_ocr", OCRArgs)
def ocr(executor, path, pages=None, language="eng", psm=3, dpi=200, timeout_seconds=60):
    """OCR selected image/PDF pages locally with Tesseract; return text, word boxes/confidence and an opaque evidence document_id. Confidence is an OCR score, not proof of correctness."""
    deadline = executor.deadline(timeout_seconds)
    _, data, metadata = backend.source(executor, path)
    with tempfile.TemporaryDirectory(prefix="rpa-document-ocr-") as directory:
        metadata.update(backend.inspect(executor, data, deadline, directory))
        if pages is None and metadata["page_count"] > executor.limits.max_pages:
            raise backend.DocumentError("PageLimitExceeded", "Select fewer pages; document exceeds configured max_pages")
        pages = list(range(1, metadata["page_count"] + 1)) if pages is None else pages
        if len(pages) > executor.limits.max_pages:
            raise backend.DocumentError("PageLimitExceeded", "Select fewer pages; document exceeds configured max_pages")
        if any(page > metadata["page_count"] for page in pages):
            raise backend.DocumentError("PageNotFound", "Requested OCR page exceeds the document page count")
        page_results = backend.recognize(executor, data, pages, language, psm, dpi, deadline, directory)
    result = {**metadata, "language": language, "engine": "tesseract", "psm": psm,
              "pages": page_results, "text": "\n\f\n".join(page["text"] for page in page_results),
              "requested_pages": pages, "complete": True, "all_pages": len(pages) == metadata["page_count"],
              "word_count": sum(page["word_count"] for page in page_results)}
    executor.remember(result)
    # Inline word evidence is bounded separately from the cached full result.
    # document_read_ocr exposes remaining words without repeating recognition.
    previews = [{**page, "words": page["words"][:500], "lines": page["lines"],
                 "next_word_offset": 500 if page["word_count"] > 500 else None} for page in page_results]
    return {**result, "pages": previews}


@register("Reading", "document_read_ocr", ReadOCRArgs)
def read_ocr(executor, document_id, page, offset=0, limit=500):
    """Read a bounded batch of cached OCR words with exact text offsets and boxes; no second OCR is performed."""
    document = executor.document(document_id)
    selected = next((item for item in document["pages"] if item["page"] == page), None)
    if selected is None:
        raise backend.DocumentError("PageNotFound", "This page was not recognized in the selected OCR document")
    words = selected["words"][offset:offset + limit]
    start = words[0]["start"] if words else len(selected["text"])
    end = words[-1]["end"] if words else start
    return {"document_id": document_id, "sha256": document["sha256"], "page": page,
            "words": words, "text": selected["text"][start:end], "text_offset": start,
            "offset": offset, "total_words": selected["word_count"],
            "next_offset": offset + len(words) if offset + len(words) < selected["word_count"] else None}


@register("Reading", "document_view", ViewArgs, image_result=True)
def view(executor, path, page=1, region=None, dpi=150, max_dimension=1600, timeout_seconds=30):
    """Return an actual document page/region image to the model with source SHA-256. Region coordinates refer to the rendered page; review image scaling is reported."""
    deadline = executor.deadline(timeout_seconds)
    _, data, metadata = backend.source(executor, path)
    with tempfile.TemporaryDirectory(prefix="rpa-document-view-") as directory:
        metadata.update(backend.inspect(executor, data, deadline, directory))
        if page > metadata["page_count"]:
            raise backend.DocumentError("PageNotFound", "Requested image page does not exist")
        image = backend.render(executor, data, page, dpi, deadline, directory)
        try:
            width, height = image.size
            if region:
                if region.left + region.width > width or region.top + region.height > height:
                    raise backend.DocumentError("InvalidRegion", "Requested region extends outside the rendered page")
                crop = image.crop((region.left, region.top, region.left + region.width, region.top + region.height))
                image.close()
                image = crop
            original_size = image.size
            image.thumbnail((max_dimension, max_dimension))
            output = io.BytesIO()
            image.save(output, format="PNG")
            png = output.getvalue()
            if len(png) > executor.limits.max_output_bytes:
                raise backend.DocumentError("OutputLimitExceeded", "Review image exceeds configured max_output_bytes")
            metadata.update(page=page, page_width=width, page_height=height,
                            region=region.model_dump() if region else None,
                            image_width=image.width, image_height=image.height,
                            scale_x=image.width / original_size[0], scale_y=image.height / original_size[1],
                            image_included=True, mime_type="image/png")
            return ImageResult(metadata, png)
        finally:
            image.close()
