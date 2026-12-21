"""Persist observed collection progress without sending URL arrays to a model.

These files are partial checkpoints for inspection/recovery, not successful task
outputs or permission to resume a workflow automatically. The destination comes
only from the executor's invocation configuration, never a tool argument.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import tempfile
from threading import RLock
from typing import Any

from toolset.browser.collections import (
    CollectionError, _ordered_union, _records, collection_progress,
)


_WRITE_LOCK = RLock()
_METADATA = (
    "collection_id", "selector", "snapshot_id", "page_url", "base_uri", "scope",
    "total_unique", "snapshot_complete", "snapshot_covered_count", "next_unread_offset",
    "collected_count", "collection_complete",
)


def _directory(config: Mapping | None) -> Path | None:
    if config is None:
        return None
    if not isinstance(config, Mapping):
        raise CollectionError("CollectionCheckpointError", "La configuración de persistencia no es válida.")
    configurable = config.get("configurable", {})
    if not isinstance(configurable, Mapping):
        raise CollectionError("CollectionCheckpointError", "La configuración de persistencia no es válida.")
    path = configurable.get("rpa_artifact_directory")
    if path is None:
        return None
    if not isinstance(path, (str, Path)) or isinstance(path, str) and not path.strip():
        raise CollectionError("CollectionCheckpointError", "El directorio de artefactos no es válido.")
    return Path(path).expanduser().absolute() / "collections"


def _preserves_checkpoint(path: Path, payload: dict) -> bool:
    if not path.exists():
        return True
    with path.open("r", encoding="utf-8") as handle:
        previous = json.load(handle)
    if (not isinstance(previous, dict) or type(previous.get("version")) is not int
            or previous["version"] != 1 or previous.get("status") != "observed_partial"
            or previous.get("site_exhausted") is not False
            or previous.get("collection_id") != payload["collection_id"]
            or previous.get("selector") != payload["selector"]
            or not isinstance(previous.get("urls"), list)
            or any(not isinstance(url, str) for url in previous["urls"])
            or type(previous.get("collected_count")) is not int
            or previous["collected_count"] != len(previous["urls"])
            or len(set(previous["urls"])) != len(previous["urls"])):
        return False
    # Do not import or merge disk data into the runtime. Only allow replacement
    # when the supplied validated history preserves every URL already saved.
    return set(previous["urls"]).issubset(payload["urls"])


def save_collection_checkpoint(messages: Any, collection_id: str,
                               config: Mapping | None) -> str | None:
    """Atomically save the validated ordered URL union, or return None if disabled.

    A failure leaves any previous checkpoint intact and never includes URLs,
    provider configuration or callbacks in the exception delivered to the model.
    """
    directory = _directory(config)
    if directory is None:
        return None
    # Complete validation precedes mkdir/open, including the identifier used as
    # the filename. Public model messages and model-authored URLs are ignored.
    progress = collection_progress(messages, collection_id)
    records = [record for record in _records(messages) if record["collection_id"] == collection_id]
    payload = {"version": 1, "status": "observed_partial", "site_exhausted": False,
               **{key: progress[key] for key in _METADATA}, "urls": _ordered_union(records)}
    serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    destination = directory / f"{collection_id}.json"
    temporary = None
    descriptor = None
    try:
        with _WRITE_LOCK:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            if directory.is_symlink() or destination.is_symlink():
                raise CollectionError("CollectionCheckpointError", "El destino de la colección no puede ser un enlace simbólico.")
            if not _preserves_checkpoint(destination, payload):
                raise CollectionError("CollectionCheckpointError", "No se reemplazó el checkpoint: el historial no conserva los datos guardados o el archivo anterior no es válido.")
            descriptor, temporary = tempfile.mkstemp(prefix=f".{collection_id}-", suffix=".tmp", dir=directory)
            if hasattr(os, "fchmod"):  # no existe en Windows con Python < 3.13
                os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                descriptor = None  # The context manager now owns this descriptor.
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
    except CollectionError:
        raise
    except (OSError, ValueError, TypeError):
        raise CollectionError("CollectionCheckpointError", "No se pudo guardar el progreso de la colección; se conserva el checkpoint anterior si existía.") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary is not None:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass
    return str(destination)


__all__ = ["save_collection_checkpoint"]
