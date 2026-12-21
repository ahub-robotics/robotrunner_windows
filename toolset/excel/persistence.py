"""Trusted, resource-scoped append-once persistence for saved Excel records.

The marker and the visible row share one atomic workbook replacement. Markers
prove a durable effect, not completion of the enclosing business objective.
SQLite may index these receipts, but is never the sole source for reconciliation.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, time, timedelta
from toolset.file_lock import lock_file, unlock_file
import hashlib
import json
import math
from pathlib import Path
from threading import Lock

from openpyxl import load_workbook
from openpyxl.utils.cell import column_index_from_string

from .common import cell_value, validate_sheet_name

METADATA_SHEET = "__rpa_idempotency_v1"
_MAGIC = "RPA durable record metadata"
_VERSION = 1
_HEADER = ("kind", "sheet", "key", "row", "hash", "columns")
_LOCKS: dict[str, Lock] = {}
_LOCKS_GUARD = Lock()


class PersistenceError(ValueError):
    """An unsafe or unverifiable durable-resource state must block that resource."""

    failure_scope = "resource"


class PersistenceBusyError(PersistenceError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _value(value):
    # Preserve the distinction between boolean, numeric and text values while
    # allowing Excel's equivalent integer/float storage representations.
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise PersistenceError("Nonfinite values cannot identify saved records")
        return int(value) if value == int(value) else value
    if isinstance(value, date) and not isinstance(value, datetime):
        # Excel dates reload as midnight datetimes; keep the durable hash
        # stable across that lossless storage conversion.
        return {"type": "datetime", "value": datetime.combine(value, time()).isoformat()}
    if isinstance(value, (datetime, time)):
        return {"type": type(value).__name__, "value": value.isoformat()}
    if isinstance(value, timedelta):
        return {"type": "timedelta", "seconds": value.total_seconds()}
    raise PersistenceError(f"Unsupported persisted cell value: {type(value).__name__}")


def _key(value):
    if type(value) not in (str, int) or isinstance(value, str) and not value:
        raise PersistenceError("Durable record keys must be nonempty strings or integers")
    encoded = _json(value)
    if len(encoded) > 32767:
        raise PersistenceError("Durable record keys exceed Excel metadata cell capacity")
    return encoded


def _hash(values):
    return hashlib.sha256(_json([_value(value) for value in values]).encode()).hexdigest()


def _signature(path):
    if not path.exists():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, digest.hexdigest())


def _close(book):
    book.close()
    if book.vba_archive is not None:
        book.vba_archive.close()


def _load(path):
    try:
        return load_workbook(path, data_only=False, read_only=False,
                             keep_vba=path.suffix.lower() == ".xlsm", keep_links=True, rich_text=True)
    except Exception as exc:
        raise PersistenceError(f"Cannot inspect the saved workbook: {type(exc).__name__}: {exc}") from exc


def _literal_cell(cell):
    """A formula/error cell is not the same stored value as matching text.

    Hashing the value remains stable across Excel's numeric/date conversions;
    this separate type check prevents that hash from certifying executable
    formulas or Excel errors as literal accepted record values.
    """
    value = cell.value
    if value is None:
        return
    allowed = ({"b"} if isinstance(value, bool) else
               {"s", "inlineStr"} if isinstance(value, str) else
               {"n"} if isinstance(value, (int, float)) else
               {"d"} if isinstance(value, (date, datetime, time, timedelta)) else set())
    if cell.data_type not in allowed:
        raise PersistenceError("Managed record headers and values must be literal cells, not formulas or errors")


def _visible(sheet, columns, positions):
    if (sheet.sheet_format.zeroHeight or sheet.sheet_format.defaultRowHeight == 0
            or sheet.sheet_format.defaultColWidth == 0):
        raise PersistenceError("Requested result rows and columns must remain visible")
    for index, dimension in sheet.column_dimensions.items():
        first = dimension.min or column_index_from_string(index)
        last = dimension.max or first
        if first <= len(columns) and last >= 1 and (dimension.hidden or dimension.width == 0):
            raise PersistenceError("Requested result columns must remain visible")
    for row in {1, *positions}:
        dimension = sheet.row_dimensions.get(row)
        if dimension is not None and (dimension.hidden or dimension.height == 0):
            raise PersistenceError("Result headers and saved record rows must remain visible")


def _rows(sheet, columns):
    header = [sheet.cell(1, index + 1).value for index in range(len(columns))]
    if header != columns:
        raise PersistenceError("Saved headers differ from the requested visible columns")
    positions = set()
    for (row, column), cell in sheet._cells.items():
        if cell.value is None:
            continue
        if column > len(columns):
            raise PersistenceError("Saved content extends beyond the requested visible columns")
        _literal_cell(cell)
        if row > 1:
            positions.add(row)
    _visible(sheet, columns, positions)
    return {row: [sheet.cell(row, column + 1).value for column in range(len(columns))]
            for row in sorted(positions)}


def _dimensions(dimensions, *, columns=False):
    result = {}
    for index, dimension in dimensions.items():
        attributes = dict(dimension)
        attributes.pop("s", None)
        attributes.pop("style", None)
        if columns:
            first = dimension.min or column_index_from_string(index)
            attributes.update(min=str(first), max=str(dimension.max or first))
        if attributes or dimension.has_style:
            result[index] = (tuple(sorted(attributes.items())),
                             tuple(dimension._style) if dimension.has_style else None)
    return result


def _sheet_snapshot(sheet):
    # Include existing values/formulas and presentation of occupied cells. Empty
    # reads may create cells and must not look like a modification.
    cells = {}
    for position, cell in sheet._cells.items():
        if cell.value is not None or cell.has_style or cell.comment or cell.hyperlink:
            cells[position] = (_value(cell.value), cell.data_type,
                               tuple(cell._style) if cell.has_style else None,
                               (cell.comment.text, cell.comment.author) if cell.comment else None,
                               cell.hyperlink.target if cell.hyperlink else None)
    return {"cells": cells, "state": sheet.sheet_state,
            "merged": sorted(str(ref) for ref in sheet.merged_cells.ranges),
            "format": tuple(sorted(dict(sheet.sheet_format).items())),
            "row_dimensions": _dimensions(sheet.row_dimensions),
            "column_dimensions": _dimensions(sheet.column_dimensions, columns=True)}


def _preserves_existing(old, new):
    return (all(old[field] == new[field] for field in ("state", "merged", "format"))
            and all(new[field].get(position) == value
                    for field in ("cells", "row_dimensions", "column_dimensions")
                    for position, value in old[field].items()))


def _metadata(book):
    names = [name for name in book.sheetnames if name.casefold() == METADATA_SHEET.casefold()]
    if not names:
        return None
    if names != [METADATA_SHEET]:
        raise PersistenceError("Reserved persistence metadata sheet has an unexpected name")
    sheet = book[METADATA_SHEET]
    rows = list(sheet.iter_rows(values_only=True))
    while rows and all(value is None for value in rows[-1]):
        rows.pop()
    if (sheet.sheet_state != "veryHidden" or len(rows) < 2
            or tuple(rows[0][:2]) != (_MAGIC, _VERSION)
            or any(value is not None for value in rows[0][2:])
            or tuple(rows[1]) != _HEADER):
        raise PersistenceError("Persistence metadata is malformed or its version is unsupported")
    return [list(row) for row in rows[2:]]


def _check_metadata(book, entries):
    resources, records = {}, {}
    if entries is None:
        return resources, records
    for entry in entries:
        if len(entry) != len(_HEADER):
            raise PersistenceError("Malformed persistence metadata entry")
        kind, sheet, key, row, digest, columns = entry
        if not isinstance(sheet, str) or not sheet or sheet == METADATA_SHEET:
            raise PersistenceError("Invalid worksheet identity in persistence metadata")
        if kind == "resource":
            if sheet in resources or key is not None or row is not None or digest is not None:
                raise PersistenceError("Duplicate or malformed resource metadata")
            try:
                parsed = json.loads(columns)
            except (TypeError, ValueError) as exc:
                raise PersistenceError("Invalid resource schema metadata") from exc
            if not isinstance(parsed, list) or not parsed or any(type(c) is not str or not c for c in parsed) or len(set(parsed)) != len(parsed):
                raise PersistenceError("Invalid resource columns metadata")
            resources[sheet] = parsed
        elif kind == "record":
            try:
                decoded = json.loads(key)
                if _key(decoded) != key:
                    raise PersistenceError("Noncanonical persisted record key")
            except (TypeError, ValueError) as exc:
                raise PersistenceError("Invalid persisted record key") from exc
            if (sheet, key) in records or type(row) is not int or row < 2 or columns is not None or not isinstance(digest, str):
                raise PersistenceError("Duplicate or malformed record metadata")
            records[sheet, key] = {"row": row, "hash": digest}
        else:
            raise PersistenceError("Unknown persistence metadata entry")
    for sheet, columns in resources.items():
        if sheet not in book.sheetnames:
            raise PersistenceError("Persistence metadata references a missing worksheet")
        rows = _rows(book[sheet], columns)
        referenced = set()
        for (name, _), record in records.items():
            if name != sheet:
                continue
            position = record["row"]
            if position in referenced or position not in rows or _hash(rows[position]) != record["hash"]:
                raise PersistenceError("Saved record content no longer matches its durable identity")
            referenced.add(position)
        if referenced != set(rows):
            raise PersistenceError("Saved rows lack complete durable identity metadata")
    if any(sheet not in resources for sheet, _ in records):
        raise PersistenceError("Record metadata references an undeclared resource")
    return resources, records


class ExcelPersistenceContext:
    """Keep the resource lock through observation and the caller's checkpoint.

    ``existing_receipt`` is read-only evidence suitable for reconstruction, not
    permission to bypass objective verification. ``verify`` always reopens disk.
    Optional ``resource.key_column`` enables unambiguous adoption of legacy rows;
    it must be an explicitly provided visible column, never guessed from values.
    """

    def __init__(self, executor, *, phase, resource, key=None, values=None):
        if phase not in {"prepare", "record"}:
            raise PersistenceError("Unknown persistence phase")
        if not isinstance(resource, dict) or set(resource) - {"path", "sheet", "columns", "key_column"}:
            raise PersistenceError("Excel resource requires path, sheet and columns")
        if not isinstance(resource.get("path"), str) or not resource["path"].strip():
            raise PersistenceError("A saved resource path is required")
        self.path = executor.resolve_path(resource["path"])
        if self.path.suffix.lower() not in {".xlsx", ".xlsm"}:
            raise PersistenceError("Durable Excel resources require .xlsx or .xlsm")
        self.sheet = resource.get("sheet")
        if not isinstance(self.sheet, str):
            raise PersistenceError("A resource worksheet name is required")
        validate_sheet_name(self.sheet)
        if self.sheet.casefold() == METADATA_SHEET.casefold():
            raise PersistenceError("The metadata sheet cannot be a visible resource")
        self.columns = deepcopy(resource.get("columns"))
        if (not isinstance(self.columns, list) or not self.columns
                or any(type(c) is not str or not c for c in self.columns)
                or len(set(self.columns)) != len(self.columns)):
            raise PersistenceError("Resource columns must be distinct nonempty strings")
        if len(_json(self.columns)) > 32767:
            raise PersistenceError("Resource schema exceeds Excel metadata cell capacity")
        self.key_column = resource.get("key_column")
        if self.key_column is not None and self.key_column not in self.columns:
            raise PersistenceError("The adoption key column must be a requested visible column")
        self.executor, self.phase, self.key = executor, phase, key
        self.key_json = _key(key) if phase == "record" else None
        if phase == "prepare" and (key is not None or values is not None):
            raise PersistenceError("Preparation does not have a record key or values")
        if phase == "record" and (not isinstance(values, dict) or set(values) != set(self.columns)):
            raise PersistenceError("A record must provide exactly the requested visible columns")
        self.values = {c: cell_value(values[c]) for c in self.columns} if values is not None else None
        if phase == "record" and self.key_column is not None and _key(self.values[self.key_column]) != self.key_json:
            raise PersistenceError("The visible natural key differs from the transaction key")
        self.resource_id = _json({"path": str(self.path), "sheet": self.sheet})
        self.existing_receipt = None
        self._entered = False
        self._saved = False
        self._poisoned = False
        self._handle = None
        self._owns_lock = False
        self._baseline_book = None
        self._baseline_signature = None
        self._baseline_metadata = None
        self._baseline_rows = {}
        self._baseline_sheets = {}
        self._adopted = []
        with _LOCKS_GUARD:
            self._lock = _LOCKS.setdefault(str(self.path), Lock())

    def __enter__(self):
        if self._entered or getattr(self.executor, "persistence_context", None) is not None:
            raise PersistenceError("Persistence contexts cannot be nested")
        if not self._lock.acquire(blocking=False):
            raise PersistenceBusyError("Another writer owns this workbook")
        self._owns_lock = True
        try:
            if not self.path.parent.is_dir():
                raise PersistenceError("The destination directory does not exist")
            self._handle = open(self.path.with_name(self.path.name + ".rpa.lock"), "a+b")
            try:
                lock_file(self._handle, blocking=False)
            except BlockingIOError as exc:
                raise PersistenceBusyError("Another process owns this workbook") from exc
            self._baseline_signature = _signature(self.path)
            if self._baseline_signature is not None:
                self._baseline_book = _load(self.path)
                self._read_baseline(self._baseline_book)
                if _signature(self.path) != self._baseline_signature:
                    raise PersistenceError("Workbook changed while obtaining its saved baseline")
            elif self.phase == "record":
                raise PersistenceError("The destination must be prepared before recording an item")
            self._entered = True
            self.executor.persistence_context = self
            return self
        except BaseException:
            self._release()
            raise

    def _read_baseline(self, book):
        if self.sheet not in book.sheetnames:
            raise PersistenceError("The existing destination lacks the requested worksheet")
        if book[self.sheet].sheet_state != "visible":
            raise PersistenceError("The requested result worksheet is not visible")
        self._baseline_rows = _rows(book[self.sheet], self.columns)
        self._baseline_metadata = _metadata(book)
        resources, records = _check_metadata(book, self._baseline_metadata)
        if self.sheet in resources and resources[self.sheet] != self.columns:
            raise PersistenceError("The destination schema differs from its durable schema")
        if self.sheet not in resources and self._baseline_rows:
            if self.key_column is None:
                raise PersistenceError("Existing rows have no durable keys; legacy adoption is ambiguous")
            column = self.columns.index(self.key_column)
            seen = set()
            for row, values in self._baseline_rows.items():
                encoded = _key(values[column])
                if encoded in seen:
                    raise PersistenceError("Legacy adoption requires unique natural keys")
                seen.add(encoded)
                digest = _hash(values)
                self._adopted.append(["record", self.sheet, encoded, row, digest, None])
                records[self.sheet, encoded] = {"row": row, "hash": digest}
        self._baseline_sheets = {sheet.title: _sheet_snapshot(sheet) for sheet in book
                                 if sheet.title != METADATA_SHEET}
        if self.phase == "prepare":
            self.existing_receipt = self._receipt(None, self._baseline_rows, reused=True)
        elif (self.sheet, self.key_json) in records:
            self.existing_receipt = self._receipt(records[self.sheet, self.key_json], self._baseline_rows, reused=True)

    def _receipt(self, record, rows, *, reused):
        result = {"path": str(self.path), "sheet": self.sheet, "columns": deepcopy(self.columns),
                  "resource_id": self.resource_id, "phase": self.phase,
                  "reused_existing": reused, "persisted": True}
        if record is not None:
            result.update(key=self.key, row=record["row"], content_hash=record["hash"],
                          values={name: _value(value) for name, value in zip(self.columns, rows[record["row"]])})
        return result

    def before_tool(self, spec, arguments):
        if self._poisoned:
            raise PersistenceError("This persistence context has an unresolved failed mutation")
        if spec.name == "excel_export_csv":
            raise PersistenceError("A durable workbook step cannot export a separate untracked file")
        if spec.mutates:
            if self.existing_receipt is not None or self._saved:
                raise PersistenceError("The existing confirmed resource must be reused without mutation")
            if any(isinstance(arguments.get(name), str) and arguments[name].casefold() == METADATA_SHEET.casefold()
                   for name in ("sheet", "target_sheet", "title")):
                raise PersistenceError("Persistence metadata is owned by the runtime")
        workbook_id = arguments.get("workbook_id")
        if workbook_id and workbook_id in self.executor._workbooks:
            entry = self.executor._workbooks[workbook_id]
            if (spec.mutates or spec.name == "excel_save_workbook") and entry.path not in (None, self.path):
                raise PersistenceError("This objective cannot mutate a different saved resource")

    def before_save(self, entry, target):
        if not self._entered or self._poisoned:
            raise PersistenceError("No healthy trusted persistence context is active")
        if target != self.path:
            raise PersistenceError("The save destination differs from the declared resource")
        if self.existing_receipt is not None or self._saved:
            raise PersistenceError("A confirmed resource must not be written again")
        self.check_baseline()
        book = entry.workbook
        if self.sheet not in book.sheetnames or book[self.sheet].sheet_state != "visible":
            raise PersistenceError("The requested result worksheet must exist and remain visible")
        if _metadata(book) != self._baseline_metadata:
            raise PersistenceError("The specialist modified runtime-owned persistence metadata")
        rows = _rows(book[self.sheet], self.columns)
        current_sheets = {sheet.title: _sheet_snapshot(sheet) for sheet in book if sheet.title != METADATA_SHEET}
        if self._baseline_sheets:
            if set(current_sheets) != set(self._baseline_sheets):
                raise PersistenceError("A record write must preserve the existing worksheet set")
            for name, old in self._baseline_sheets.items():
                new = current_sheets[name]
                if name != self.sheet:
                    if old != new:
                        raise PersistenceError("A record write modified another worksheet")
                elif not _preserves_existing(old, new):
                    raise PersistenceError("A record write modified existing cells or dimensions")
        if any(row not in rows or _hash(rows[row]) != _hash(values) for row, values in self._baseline_rows.items()):
            raise PersistenceError("The save would replace or alter existing records")
        added = set(rows) - set(self._baseline_rows)
        new_entry = None
        if self.phase == "prepare":
            if added or rows:
                raise PersistenceError("Preparation cannot add records")
        else:
            if len(added) != 1:
                raise PersistenceError("A record write must add exactly one new row")
            row = added.pop()
            if row <= max(self._baseline_rows, default=1) or _hash(rows[row]) != _hash(list(self.values.values())):
                raise PersistenceError("The appended row differs from the accepted input values")
            new_entry = ["record", self.sheet, self.key_json, row, _hash(rows[row]), None]
        entries = deepcopy(self._baseline_metadata or [])
        if not any(entry[0] == "resource" and entry[1] == self.sheet for entry in entries):
            entries.append(["resource", self.sheet, None, None, None, _json(self.columns)])
        entries.extend(self._adopted)
        if new_entry is not None:
            entries.append(new_entry)
        if METADATA_SHEET in book.sheetnames:
            del book[METADATA_SHEET]
        metadata = book.create_sheet(METADATA_SHEET)
        metadata.sheet_state = "veryHidden"
        metadata.append([_MAGIC, _VERSION])
        metadata.append(list(_HEADER))
        for row in entries:
            metadata.append(row)
        for row in metadata:
            for cell in row:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
        _check_metadata(book, entries)

    def check_baseline(self):
        if _signature(self.path) != self._baseline_signature:
            raise PersistenceError("The destination changed outside this persistence operation")

    def after_save(self):
        self._saved = True
        return self.verify()

    def verify(self):
        if not self._entered or not self.path.is_file():
            raise PersistenceError("No saved resource is available for independent verification")
        before = _signature(self.path)
        book = _load(self.path)
        try:
            if self.sheet not in book.sheetnames or book[self.sheet].sheet_state != "visible":
                raise PersistenceError("The saved result worksheet is missing or hidden")
            rows = _rows(book[self.sheet], self.columns)
            metadata = _metadata(book)
            resources, records = _check_metadata(book, metadata)
            if self.sheet not in resources:
                # A legacy key column remains a durable lookup source. It may
                # be adopted without mutation when simply reusing its records.
                if not self._saved and self.existing_receipt is not None:
                    preservation = self._check_preservation(book, rows)
                    receipt = deepcopy(self.existing_receipt)
                else:
                    raise PersistenceError("The saved resource lacks its durable identity schema")
            else:
                if resources[self.sheet] != self.columns:
                    raise PersistenceError("Saved durable schema differs from the expected columns")
                preservation = self._check_preservation(book, rows)
                record = records.get((self.sheet, self.key_json)) if self.phase == "record" else None
                if self.phase == "record" and record is None:
                    raise PersistenceError("The saved record lacks its durable key")
                if self.phase == "record" and self.existing_receipt is None:
                    if _hash(rows[record["row"]]) != _hash(list(self.values.values())):
                        raise PersistenceError("The saved record differs from the accepted values")
                    if set(rows) - set(self._baseline_rows) != {record["row"]}:
                        raise PersistenceError("The saved resource contains unexpected records")
                elif set(rows) != set(self._baseline_rows):
                    raise PersistenceError("The saved resource contains unexpected records")
                receipt = self._receipt(record, rows, reused=self.existing_receipt is not None)
            if _signature(self.path) != before:
                raise PersistenceError("The destination changed during independent verification")
            # Only this fresh-file comparison can issue preservation evidence.
            # Lookup receipts and specialist-provided results cannot certify it.
            receipt["preservation"] = preservation
            return receipt
        finally:
            _close(book)

    def _check_preservation(self, book, rows):
        if any(row not in rows or _hash(rows[row]) != _hash(values) for row, values in self._baseline_rows.items()):
            raise PersistenceError("Previously saved rows were modified")
        if self._baseline_sheets and {name for name in book.sheetnames if name != METADATA_SHEET} != set(self._baseline_sheets):
            raise PersistenceError("The saved worksheet set changed")
        for name, snapshot in self._baseline_sheets.items():
            if name not in book.sheetnames:
                raise PersistenceError("A previously saved worksheet was removed")
            current = _sheet_snapshot(book[name])
            if name != self.sheet and current != snapshot:
                raise PersistenceError("Another saved worksheet was modified")
            if name == self.sheet and not _preserves_existing(snapshot, current):
                raise PersistenceError("Previously saved cells or dimensions were modified")
        positions = sorted(self._baseline_rows)
        prior_sheets = sorted(self._baseline_sheets)

        def digest(value):
            return "sha256:" + hashlib.sha256(_json(value).encode()).hexdigest()

        def record_digest(records):
            # Both aggregates cover the identical saved row indices, including
            # gaps. Newly appended records are intentionally outside this proof.
            return digest([[row, _hash(records[row])] for row in positions])

        return {
            "comparison": "saved_baseline_to_fresh_file",
            "baseline_present": self._baseline_signature is not None,
            "existing_record_count": len(positions),
            "baseline_records_hash": record_digest(self._baseline_rows),
            "observed_existing_records_hash": record_digest(rows),
            "existing_sheet_count": len(prior_sheets),
            "baseline_sheet_set_hash": digest(prior_sheets),
            "observed_existing_sheet_set_hash": digest(sorted(
                name for name in book.sheetnames if name in self._baseline_sheets)),
            "exact_sheet_set_checked": bool(self._baseline_sheets),
            "other_sheet_count": sum(name != self.sheet for name in prior_sheets),
            "existing_cell_count": sum(len(snapshot["cells"]) for snapshot in self._baseline_sheets.values()),
            "checked_components": [
                "existing_row_positions_and_values", "existing_cell_values_and_types",
                "existing_cell_styles", "existing_comments", "existing_hyperlink_targets",
                "sheet_visibility", "merged_ranges", "sheet_format",
                "existing_row_dimensions", "existing_column_dimensions", "other_sheet_snapshots",
            ],
        }

    def _release(self):
        if getattr(self.executor, "persistence_context", None) is self:
            self.executor.persistence_context = None
        if self._baseline_book is not None:
            _close(self._baseline_book)
            self._baseline_book = None
        if self._handle is not None:
            unlock_file(self._handle)
            self._handle.close()
            self._handle = None
        if self._owns_lock:
            self._lock.release()
            self._owns_lock = False
        self._entered = False

    def __exit__(self, *exc):
        self._release()
