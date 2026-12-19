"""Bounded local decoding, Poppler rendering and Tesseract OCR."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
import warnings


class DocumentError(Exception):
    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code, self.details = code, details


def pillow():
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise DocumentError("Unavailable", "Install the document extra (Pillow) to read document images") from exc
    return Image, ImageOps


def source(executor, path):
    target = executor.resolve_path(path)
    initial = target.stat()
    if not stat.S_ISREG(initial.st_mode):
        raise DocumentError("UnsupportedFile", "Document source must be a regular file")
    # O_NONBLOCK prevents a raced-in FIFO/device from blocking before fstat.
    # O_NOFOLLOW rejects a final symlink substituted after path resolution.
    descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise DocumentError("UnsupportedFile", "Document source must be a regular file")
        if (initial.st_dev, initial.st_ino) != (info.st_dev, info.st_ino):
            raise DocumentError("SourceChanged", "Document changed before its snapshot was opened")
        if info.st_size > executor.limits.max_file_bytes:
            raise DocumentError("FileLimitExceeded", "Document exceeds configured max_file_bytes")
        data = stream.read(executor.limits.max_file_bytes + 1)
        after = os.fstat(stream.fileno())
        if len(data) > executor.limits.max_file_bytes:
            raise DocumentError("FileLimitExceeded", "Document exceeds configured max_file_bytes")
        if (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise DocumentError("SourceChanged", "Document changed while its snapshot was being read")
    return target, data, {"path": str(target), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def remaining(deadline):
    value = deadline - time.monotonic()
    if value <= 0:
        raise DocumentError("Timeout", "Document operation exhausted its time budget")
    return value


def command(executor, argv, deadline, directory):
    executable = shutil.which(argv[0])
    if not executable:
        raise DocumentError("Unavailable", f"Required local executable is unavailable: {argv[0]}")
    # Keep command output on disk until bounded; a corrupt backend cannot fill
    # the Python process heap through capture_output=True.
    with tempfile.TemporaryFile(dir=directory) as out, tempfile.TemporaryFile(dir=directory) as err:
        try:
            result = subprocess.run([executable, *argv[1:]], stdout=out, stderr=err,
                                    timeout=remaining(deadline), check=False,
                                    cwd=directory, env={**executor.environment, "LC_ALL": "C"})
        except subprocess.TimeoutExpired as exc:
            raise DocumentError("Timeout", "Document backend exceeded the operation time budget") from exc
        out.seek(0, 2)
        if out.tell() > executor.limits.max_output_bytes:
            raise DocumentError("OutputLimitExceeded", "Document backend exceeded max_output_bytes")
        err.seek(0)
        diagnostic = err.read(4096).decode("utf-8", errors="replace").strip()
        if result.returncode:
            raise DocumentError("BackendFailed", diagnostic or f"Document backend exited with {result.returncode}",
                                exit_code=result.returncode)
        out.seek(0)
        return out.read()


def is_pdf(data):
    return data.lstrip()[:5] == b"%PDF-"


def _image(executor, data, page=1):
    Image, ImageOps = pillow()
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            original = Image.open(io.BytesIO(data))
            frames = getattr(original, "n_frames", 1)
            if not 1 <= page <= frames:
                original.close()
                raise DocumentError("PageNotFound", f"Document has {frames} page(s), requested {page}")
            original.seek(page - 1)
            if original.width * original.height > executor.limits.max_pixels:
                original.close()
                raise DocumentError("PixelLimitExceeded", "Document image exceeds configured max_pixels")
            result = ImageOps.exif_transpose(original).convert("RGB")
            original.close()
            return result, frames
        except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
            raise DocumentError("PixelLimitExceeded", "Document image is too large to decode") from exc


def inspect(executor, data, deadline, folder):
    if is_pdf(data):
        temporary = Path(folder) / "source.pdf"
        temporary.write_bytes(data)
        info = command(executor, [executor.pdfinfo, str(temporary)], deadline, folder).decode("utf-8", errors="replace")
        pages = re.search(r"^Pages:\s*(\d+)\s*$", info, re.M)
        if not pages or int(pages[1]) < 1:
            raise DocumentError("InvalidDocument", "Poppler could not determine the PDF page count")
        if re.search(r"^Encrypted:\s*yes", info, re.M):
            raise DocumentError("EncryptedDocument", "Password-protected PDFs are not supported by this adapter")
        return {"format": "PDF", "mime_type": "application/pdf", "page_count": int(pages[1])}
    Image, _ = pillow()
    with Image.open(io.BytesIO(data)) as opened:
        format_name = opened.format
    image, frames = _image(executor, data)
    try:
        return {"format": format_name, "mime_type": Image.MIME.get(format_name, "application/octet-stream"),
                "page_count": frames, "width": image.width, "height": image.height}
    finally:
        image.close()


def render(executor, data, page, dpi, deadline, folder):
    if not is_pdf(data):
        return _image(executor, data, page)[0]
    original = Path(folder) / "source.pdf"
    original.write_bytes(data)
    prefix = Path(folder) / f"page-{page}"
    # Bound rasterization before decoding (a PDF can have an enormous MediaBox),
    # but do not upscale every normal page to the maximum pixel allowance.
    page_info = command(executor, [executor.pdfinfo, "-f", str(page), "-l", str(page), str(original)],
                        deadline, folder).decode("utf-8", errors="replace")
    size = re.search(r"^Page(?:\s+\d+)?\s+size:\s*([\d.]+)\s+x\s+([\d.]+)\s+pts", page_info, re.M)
    if size is None:
        raise DocumentError("InvalidDocument", "Poppler could not determine the requested PDF page dimensions")
    width_points, height_points = float(size[1]), float(size[2])
    if not all(math.isfinite(value) and value > 0 for value in (width_points, height_points)):
        raise DocumentError("InvalidDocument", "PDF page dimensions must be finite and positive")
    requested = max(width_points, height_points) * dpi / 72
    ratio = max(width_points, height_points) / min(width_points, height_points)
    # Bound both area and maximum axis to avoid pathological thin pages.
    limit = min(math.sqrt(executor.limits.max_pixels * ratio), 32000)
    dimension = max(1, min(math.ceil(requested), int(limit)))
    command(executor, [executor.pdftoppm, "-f", str(page), "-l", str(page),
                       "-singlefile", "-r", str(dpi), "-scale-to", str(dimension),
                       "-png", str(original), str(prefix)], deadline, folder)
    target = prefix.with_suffix(".png")
    if not target.is_file() or target.stat().st_size > executor.limits.max_file_bytes:
        raise DocumentError("InvalidRender", "Poppler did not produce a bounded page image")
    return _image(executor, target.read_bytes())[0]


def parse_tsv(raw, *, page, width, height, max_words):
    """Create OCR text and exact spans while retaining the backend's reading order."""
    try:
        text = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE)
        required = {"level", "block_num", "par_num", "line_num", "left", "top", "width", "height", "conf", "text"}
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            raise ValueError("Missing TSV columns")
        words, lines = [], []
        chunks = []
        cursor = 0
        previous_line = None
        current_line = None
        for record in reader:
            if record.get("level") != "5" or not (record.get("text") or "").strip():
                continue
            if len(words) >= max_words:
                raise DocumentError("WordLimitExceeded", "OCR exceeded configured max_ocr_words")
            confidence = float(record["conf"])
            if not 0 <= confidence <= 100:
                raise ValueError("Invalid word confidence")
            box = {key: int(record[key]) for key in ("left", "top", "width", "height")}
            if (min(box.values()) < 0 or box["width"] == 0 or box["height"] == 0
                    or box["left"] + box["width"] > width or box["top"] + box["height"] > height):
                raise ValueError("Word box lies outside the rendered page")
            line_id = tuple(int(record[name]) for name in ("block_num", "par_num", "line_num"))
            if words:
                separator = "\n" if line_id != previous_line else " "
                chunks.append(separator)
                cursor += len(separator)
            value = record["text"].strip()
            word = {"index": len(words), "text": value, "confidence": confidence,
                    "box": box, "start": cursor, "end": cursor + len(value),
                    "line_id": list(line_id)}
            if line_id != previous_line:
                current_line = {"text": value, "start": cursor, "end": word["end"],
                                "word_start": len(words), "word_end": len(words) + 1,
                                "line_id": list(line_id)}
                lines.append(current_line)
            else:
                current_line.update(text=current_line["text"] + " " + value,
                                    end=word["end"], word_end=len(words) + 1)
            words.append(word)
            chunks.append(value)
            cursor = word["end"]
            previous_line = line_id
        return {"page": page, "width": width, "height": height, "text": "".join(chunks),
                "words": words, "lines": lines, "word_count": len(words)}
    except (ValueError, TypeError, KeyError, UnicodeError, csv.Error) as exc:
        raise DocumentError("InvalidOCR", "Tesseract returned invalid TSV evidence") from exc


def recognize(executor, data, pages, language, psm, dpi, deadline, folder):
    results = []
    total_words = 0
    for page in pages:
        image = render(executor, data, page, dpi, deadline, folder)
        try:
            target = Path(folder) / f"ocr-{page}.png"
            image.save(target, format="PNG")
            raw = command(executor, [executor.tesseract, str(target), "stdout", "-l", language,
                                     "--psm", str(psm), "tsv"], deadline, folder)
            result = parse_tsv(raw, page=page, width=image.width, height=image.height,
                               max_words=executor.limits.max_ocr_words - total_words)
        finally:
            image.close()
        total_words += result["word_count"]
        results.append(result)
    return results
