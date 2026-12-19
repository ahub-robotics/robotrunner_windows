"""Operaciones de tabla deterministas con pandas (sin modelo).

Cada operación recibe tablas ya resueltas y argumentos JSON y devuelve una tabla
JSON-serializable ``{"columns", "records", "rows", "count"}`` o, al escribir, el
recibo del archivo. Ninguna adivina: una columna que no existe, un tipo que no
convierte o un join ambiguo fallan con el motivo y las columnas disponibles.

Una "tabla" de entrada puede ser:
- una lista de objetos (registros);
- un objeto con ``records`` (salida de collect, de otra operación de tabla o de sql_query);
- un objeto con ``columns`` y ``rows`` (listas de valores);
- una lista de listas cuya primera fila son los encabezados.
"""
from __future__ import annotations

import datetime as _dt
import decimal
import hashlib
import csv
import json
import math
import re
import unicodedata
from pathlib import Path
from typing import Any, Callable

import pandas as pd

MAX_ROWS = 200_000


class TableError(Exception):
    pass


# --------------------------------------------------------------------------- conversión

def to_frame(value: Any, what: str = "tabla") -> pd.DataFrame:
    if isinstance(value, pd.DataFrame):
        return value.copy()
    if isinstance(value, dict):
        if isinstance(value.get("records"), list):
            frame = pd.DataFrame.from_records(value["records"], columns=value.get("columns") or None)
            return frame
        if isinstance(value.get("columns"), list) and isinstance(value.get("rows"), list):
            return pd.DataFrame(value["rows"], columns=value["columns"])
        if isinstance(value.get("items"), list):  # system_read_csv
            return pd.DataFrame.from_records(value["items"], columns=value.get("columns") or None)
        raise TableError(f"{what}: un objeto debe tener 'records' o 'columns'+'rows' (claves: {sorted(value)[:12]})")
    if isinstance(value, list):
        if not value:
            return pd.DataFrame()
        if all(isinstance(row, dict) for row in value):
            return pd.DataFrame.from_records(value)
        if all(isinstance(row, (list, tuple)) for row in value):
            header, *rows = value
            return pd.DataFrame(rows, columns=[str(c) for c in header])
        raise TableError(f"{what}: la lista debe ser de objetos o de filas (lista de listas con encabezado)")
    raise TableError(f"{what}: se esperaba una tabla (lista de registros u objeto con records), "
                     f"llegó {type(value).__name__}")


def _plain(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (bool, str)) or type(value) is int:
        return value
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else float(value)
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            return None
        # Hasta 15 cifras el float es exacto al mostrarse; más, se conserva como texto.
        return float(value) if len(value.as_tuple().digits) <= 15 else str(value)
    if isinstance(value, pd.Timestamp):
        if pd.isna(value):
            return None
        return value.date().isoformat() if value == value.normalize() and value.tzinfo is None else value.isoformat()
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if value is pd.NaT:
        return None
    if hasattr(value, "item"):  # numpy scalar
        try:
            return _plain(value.item())
        except (ValueError, TypeError):
            pass
    if isinstance(value, bytes):
        return value.hex()
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return str(value)


def from_frame(frame: pd.DataFrame, **extra: Any) -> dict[str, Any]:
    if len(frame) > MAX_ROWS:
        raise TableError(f"la tabla tiene {len(frame)} filas (máximo {MAX_ROWS}); filtra o agrega antes")
    columns = [str(c) for c in frame.columns]
    if len(set(columns)) != len(columns):
        duplicated = sorted({c for c in columns if columns.count(c) > 1})
        raise TableError(f"columnas duplicadas {duplicated}; renómbralas (select con un objeto)")
    rows = [[_plain(v) for v in row] for row in frame.itertuples(index=False, name=None)]
    records = [dict(zip(columns, row)) for row in rows]
    return {"columns": columns, "records": records, "rows": rows, "count": len(rows), **extra}


def _require(frame: pd.DataFrame, columns, what: str) -> list[str]:
    if isinstance(columns, str):
        columns = [columns]
    if not isinstance(columns, list) or not all(isinstance(c, str) for c in columns):
        raise TableError(f"{what}: debe ser un nombre de columna o una lista de nombres")
    missing = [c for c in columns if c not in frame.columns]
    if missing:
        raise TableError(f"{what}: no existen las columnas {missing}; disponibles: {[str(c) for c in frame.columns]}")
    return columns


# --------------------------------------------------------------------------- lectura / escritura

FORMATS = ("csv", "xlsx", "json", "jsonl")


def _format(path: Path, fmt: str | None) -> str:
    fmt = (fmt or path.suffix.lstrip(".")).lower()
    fmt = {"xls": "xlsx", "xlsm": "xlsx", "ndjson": "jsonl", "txt": "csv", "tsv": "csv"}.get(fmt, fmt)
    if fmt not in FORMATS:
        raise TableError(f"formato {fmt!r} no admitido; usa {list(FORMATS)}")
    return fmt


def _sniff_delimiter(path: Path, encoding: str) -> str:
    """Separador entre los habituales (pandas puede tomar una letra como separador en CSV de una columna)."""
    try:
        with path.open(encoding=encoding, newline="") as stream:
            sample = stream.read(65536)
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except (csv.Error, UnicodeDecodeError, OSError):
        return ","


def read_table(path: Path, fmt: str | None = None, sheet: str | int | None = None, delimiter: str | None = None,
               encoding: str = "utf-8-sig", header_row: int = 1, as_text: bool = True) -> dict[str, Any]:
    if not path.is_file():
        raise TableError(f"no existe el archivo {str(path)!r}")
    fmt = _format(path, fmt)
    header = max(int(header_row), 1) - 1
    dtype = str if as_text else None
    if fmt == "csv":
        sep = delimiter or ("\t" if path.suffix.lower() == ".tsv" else _sniff_delimiter(path, encoding))
        frame = pd.read_csv(path, sep=sep, engine="python", encoding=encoding, header=header, dtype=dtype,
                            keep_default_na=False, na_values=[""])
    elif fmt == "xlsx":
        frame = pd.read_excel(path, sheet_name=0 if sheet is None else sheet, header=header, dtype=dtype,
                              engine="openpyxl", keep_default_na=False, na_values=[""])
    elif fmt == "json":
        data = json.loads(path.read_text(encoding=encoding))
        frame = to_frame(data, str(path))
    else:
        frame = pd.read_json(path, lines=True, dtype=False)
    frame.columns = [str(c) for c in frame.columns]
    return from_frame(frame, path=str(path))


def write_table(frame: pd.DataFrame, path: Path, fmt: str | None, sheet: str | None,
                writer: Callable[[Path], Any]) -> dict[str, Any]:
    """``writer`` es un context manager que da un temporal y publica atómicamente."""
    fmt = _format(path, fmt)
    from_frame(frame)  # valida columnas duplicadas y tamaño
    with writer(path) as temporary:
        if fmt == "csv":
            frame.to_csv(temporary, index=False, encoding="utf-8")
        elif fmt == "xlsx":
            with pd.ExcelWriter(temporary, engine="openpyxl") as excel:
                frame.to_excel(excel, sheet_name=(sheet or "Datos")[:31], index=False)
        elif fmt == "json":
            Path(temporary).write_text(json.dumps(from_frame(frame)["records"], ensure_ascii=False, indent=1),
                                       encoding="utf-8")
        else:
            Path(temporary).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                                               for r in from_frame(frame)["records"]), encoding="utf-8")
    _readable(path)
    data = path.read_bytes()
    return {"path": str(path), "format": fmt, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "count": len(frame), "columns": [str(c) for c in frame.columns]}


def _readable(path: Path) -> None:
    """Los temporales atómicos nacen con 0600; un resultado publicado usa los permisos normales (umask)."""
    import os
    mask = os.umask(0)
    os.umask(mask)
    try:
        os.chmod(path, 0o666 & ~mask)
    except OSError:
        pass


# --------------------------------------------------------------------------- operaciones

def select(frame: pd.DataFrame, columns) -> pd.DataFrame:
    """Lista: elige y ordena columnas. Objeto {nuevo: original}: elige y renombra."""
    if isinstance(columns, dict):
        _require(frame, list(columns.values()), "select")
        out = frame[list(columns.values())].copy()
        out.columns = list(columns)
        return out
    if isinstance(columns, list):
        # Mismo nombre con las palabras en otro orden ("free_cancellation" / "cancellation_free"):
        # es la misma columna escrita por otro paso. Solo si la coincidencia es única.
        aliases = {}
        for name in columns:
            if isinstance(name, str) and name not in frame.columns:
                words = sorted(re.split(r"[_\s]+", name))
                found = [str(c) for c in frame.columns
                         if len(words) > 1 and sorted(re.split(r"[_\s]+", str(c))) == words]
                if len(found) == 1 and found[0] not in columns:
                    aliases[name] = found[0]
        if aliases:
            out = frame[_require(frame, [aliases.get(c, c) for c in columns], "select")].copy()
            out.columns = columns
            return out
    return frame[_require(frame, columns, "select")].copy()


def rename(frame: pd.DataFrame, columns: dict[str, str]) -> pd.DataFrame:
    if not isinstance(columns, dict):
        raise TableError("rename.columns es {original: nuevo}")
    _require(frame, list(columns), "rename")
    return frame.rename(columns=columns)


_COMPARATORS = ("eq", "ne", "gt", "ge", "lt", "le", "in", "not_in", "contains", "not_contains", "startswith",
                "endswith", "regex", "is_null", "not_null", "between")


def _comparable(series: pd.Series, value: Any) -> pd.Series:
    """Compara números con números aunque la columna llegue como texto."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and series.dtype == object:
        converted = pd.to_numeric(series, errors="coerce")
        if converted.notna().sum() == series.notna().sum():
            return converted
    return series


def _condition(frame: pd.DataFrame, condition: dict) -> pd.Series:
    if not isinstance(condition, dict) or "column" not in condition or "op" not in condition:
        raise TableError(f"cada condición es {{column, op, value}}: {condition!r}")
    column, op, value = condition["column"], condition["op"], condition.get("value")
    _require(frame, column, "filter")
    series = frame[column]
    if op not in _COMPARATORS:
        raise TableError(f"op {op!r} desconocido; usa {list(_COMPARATORS)}")
    if op == "is_null":
        return series.isna() | (series.astype(str).str.strip() == "")
    if op == "not_null":
        return ~(series.isna() | (series.astype(str).str.strip() == ""))
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            raise TableError(f"{op} necesita value lista")
        result = series.isin(value) | series.astype(str).isin([str(v) for v in value])
        return ~result if op == "not_in" else result
    if op in ("contains", "not_contains", "startswith", "endswith", "regex"):
        text = series.astype(str).where(series.notna(), "")
        case = bool(condition.get("case_sensitive", False))
        if op == "regex":
            result = text.str.contains(str(value), case=case, regex=True)
        elif op in ("contains", "not_contains"):
            result = text.str.contains(str(value), case=case, regex=False)
            result = ~result if op == "not_contains" else result
        else:
            subject, needle = (text, str(value)) if case else (text.str.lower(), str(value).lower())
            result = subject.str.startswith(needle) if op == "startswith" else subject.str.endswith(needle)
        return result.fillna(False)
    if op == "between":
        if not isinstance(value, list) or len(value) != 2:
            raise TableError("between necesita value [mínimo, máximo] (inclusivo)")
        series = _comparable(series, value[0])
        return (series >= value[0]) & (series <= value[1])
    series = _comparable(series, value)
    try:
        return {"eq": series == value, "ne": series != value, "gt": series > value, "ge": series >= value,
                "lt": series < value, "le": series <= value}[op].fillna(False)
    except TypeError as exc:
        raise TableError(f"filter {column} {op} {value!r}: tipos no comparables ({exc}); convierte antes con cast") from None


def filter_rows(frame: pd.DataFrame, where: list[dict], mode: str = "all") -> pd.DataFrame:
    if not isinstance(where, list) or not where:
        raise TableError("filter.where es una lista de condiciones {column, op, value}")
    masks = [_condition(frame, c) for c in where]
    mask = masks[0]
    for other in masks[1:]:
        mask = (mask & other) if mode != "any" else (mask | other)
    return frame[mask.astype(bool)].reset_index(drop=True)


def sort(frame: pd.DataFrame, by) -> pd.DataFrame:
    if isinstance(by, str):
        by = [by]
    columns, ascending = [], []
    for entry in by or []:
        if isinstance(entry, str):
            columns.append(entry)
            ascending.append(True)
        elif (isinstance(entry, dict) and isinstance(entry.get("column"), str)
              and not set(entry) - {"column", "descending", "ascending"}):
            columns.append(entry["column"])
            ascending.append(bool(entry["ascending"]) if "ascending" in entry else not entry.get("descending", False))
        else:
            raise TableError("sort.by es una lista de columnas o de {column, descending}")
    _require(frame, columns, "sort")
    return frame.sort_values(columns, ascending=ascending, kind="stable").reset_index(drop=True)


def limit(frame: pd.DataFrame, n: int, offset: int = 0) -> pd.DataFrame:
    return frame.iloc[int(offset): int(offset) + int(n)].reset_index(drop=True)


JOIN_KINDS = ("inner", "left", "right", "outer", "anti", "semi", "cross")


def join(left: pd.DataFrame, right: pd.DataFrame, *, on=None, left_on=None, right_on=None, how: str = "inner",
         suffixes=("", "_right"), validate: str | None = None, match_text: bool = True) -> pd.DataFrame:
    if how not in JOIN_KINDS:
        raise TableError(f"how {how!r} no válido; usa {list(JOIN_KINDS)}")
    suffixes = _free_suffixes(left, right, tuple(suffixes))
    if how == "cross":  # cada fila de la izquierda con cada fila de la derecha (p. ej. hoteles x semanas)
        if on is not None or left_on is not None or right_on is not None:
            raise TableError("join cross no usa on/left_on/right_on")
        if len(left) * len(right) > MAX_ROWS:
            raise TableError(f"join cross daría {len(left) * len(right)} filas (máximo {MAX_ROWS})")
        return left.merge(right, how="cross", suffixes=tuple(suffixes)).reset_index(drop=True)
    if on is not None:
        left_on = right_on = on
    if left_on is None or right_on is None:
        raise TableError("join necesita on o left_on + right_on")
    left_keys = _require(left, left_on, "join (izquierda)")
    right_keys = _require(right, right_on, "join (derecha)")
    if len(left_keys) != len(right_keys):
        raise TableError("left_on y right_on deben tener el mismo número de columnas")
    # Claves temporales: 7 y "7" (o 7.0) son la misma clave si match_text; las columnas originales no cambian.
    left, right = left.copy(), right.copy()
    temp = [f"__key{i}__" for i in range(len(left_keys))]
    for frame, keys in ((left, left_keys), (right, right_keys)):
        for key, name in zip(keys, temp):
            frame[name] = frame[key].map(_key_text) if match_text else frame[key]
    if how in ("anti", "semi"):
        marker = right[temp].dropna().drop_duplicates()
        merged = left.merge(marker, on=temp, how="left", indicator="__match__")
        keep = merged["__match__"] == ("left_only" if how == "anti" else "both")
        return merged[keep].drop(columns=["__match__", *temp]).reset_index(drop=True)
    try:
        merged = left.merge(right, on=temp, how=how, suffixes=tuple(suffixes), validate=validate)
    except pd.errors.MergeError as exc:
        raise TableError(f"join: {exc}") from None
    merged = merged.drop(columns=temp)
    if on is not None:  # misma columna en ambos lados: una sola, rellenada desde la derecha si falta
        for key in left_keys:
            twin = f"{key}{suffixes[1]}"
            if twin in merged.columns and key in merged.columns:
                merged[key] = merged[key].where(merged[key].notna(), merged[twin])
                merged = merged.drop(columns=[twin])
    return merged.reset_index(drop=True)


def _free_suffixes(left: pd.DataFrame, right: pd.DataFrame, suffixes: tuple) -> tuple:
    """Si un join anterior ya dejó columnas con el sufijo (p. ej. hotel_url_right), el siguiente usa
    _right2, _right3…: así encadenar joins no falla por columnas repetidas."""
    left_suffix, right_suffix = suffixes
    shared = set(left.columns) & set(right.columns)
    taken = set(left.columns) | set(right.columns)
    base, n = right_suffix, 1
    while any(f"{c}{right_suffix}" in taken for c in shared) and right_suffix:
        n += 1
        right_suffix = f"{base}{n}"
    return (left_suffix, right_suffix)


def _key_text(value: Any) -> Any:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


AGG_FUNCS = ("sum", "mean", "min", "max", "count", "size", "nunique", "first", "last", "median", "std", "list",
             "join")


def group(frame: pd.DataFrame, by, aggregations: dict[str, dict], numeric: bool = True) -> pd.DataFrame:
    by = _require(frame, by, "group.by") if by else []
    if not isinstance(aggregations, dict) or not aggregations:
        raise TableError("group.aggregations es {columna_resultado: {column, func}}")
    pieces = {}
    grouped = frame.groupby(by, dropna=False, sort=True) if by else None
    for name, spec in aggregations.items():
        if not isinstance(spec, dict) or spec.get("func") not in AGG_FUNCS:
            raise TableError(f"aggregations.{name}: {{column, func}} con func en {list(AGG_FUNCS)}")
        func = spec["func"]
        if func == "size":
            pieces[name] = grouped.size() if grouped is not None else pd.Series([len(frame)])
            continue
        column = _require(frame, spec.get("column"), f"aggregations.{name}.column")[0]
        source = frame[column]
        if numeric and func in ("sum", "mean", "median", "std", "min", "max"):
            converted = pd.to_numeric(source, errors="coerce")
            bad = source.notna() & converted.isna() & (source.astype(str).str.strip() != "")
            if func in ("sum", "mean", "median", "std") or not bad.any():
                if bad.any():
                    raise TableError(f"aggregations.{name}: {int(bad.sum())} valores de {column!r} no son números "
                                     f"(p. ej. {source[bad].iloc[0]!r}); conviértelos con cast")
                source = converted
        target = (frame.assign(**{"__v__": source}).groupby(by, dropna=False, sort=True)["__v__"]
                  if by else source)
        if func == "list":
            result = target.agg(lambda s: [_plain(v) for v in s])
        elif func == "join":
            separator = spec.get("separator", ", ")
            result = target.agg(lambda s: separator.join(str(v) for v in s if not pd.isna(v)))
        else:
            result = target.agg(func)
        pieces[name] = result if by else pd.Series([result])
    out = pd.DataFrame(pieces)
    return out.reset_index() if by else out.reset_index(drop=True)


def dedupe(frame: pd.DataFrame, subset=None, keep: str = "first") -> pd.DataFrame:
    subset = _require(frame, subset, "dedupe.subset") if subset else None
    if keep not in ("first", "last", "none"):
        raise TableError("dedupe.keep es first, last o none (none quita todas las repetidas)")
    return frame.drop_duplicates(subset=subset, keep=False if keep == "none" else keep).reset_index(drop=True)


def pivot(frame: pd.DataFrame, index, columns: str, values: str, func: str = "sum", fill_value: Any = None) -> pd.DataFrame:
    index = _require(frame, index, "pivot.index")
    _require(frame, [columns, values], "pivot")
    if func not in AGG_FUNCS or func in ("list", "join"):
        raise TableError(f"pivot.func no válido: {func!r}")
    data = frame.copy()
    if func in ("sum", "mean", "median", "std"):
        data[values] = pd.to_numeric(data[values], errors="raise")
    table = pd.pivot_table(data, index=index, columns=columns, values=values,
                           aggfunc="size" if func == "size" else func, fill_value=fill_value, dropna=False)
    table.columns = [str(c) for c in table.columns]
    return table.reset_index()


def unpivot(frame: pd.DataFrame, id_columns, value_columns=None, variable_name: str = "variable",
            value_name: str = "value") -> pd.DataFrame:
    ids = _require(frame, id_columns, "unpivot.id_columns")
    values = _require(frame, value_columns, "unpivot.value_columns") if value_columns else None
    return frame.melt(id_vars=ids, value_vars=values, var_name=variable_name, value_name=value_name)


def _snake(text: str) -> str:
    text = re.sub(r"[^0-9A-Za-z]+", "_", text).strip("_")
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text)
    return text.lower()


def _strip_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def normalize_columns(frame: pd.DataFrame, case: str = "snake", strip_accents: bool = True,
                      rename: dict | None = None) -> pd.DataFrame:
    """Encabezados limpios: espacios, acentos y estilo; rename se aplica después sobre el nombre final."""
    if case not in ("snake", "lower", "upper", "title", "keep"):
        raise TableError("normalize_columns.case es snake, lower, upper, title o keep")
    names = []
    for column in frame.columns:
        name = re.sub(r"\s+", " ", str(column)).strip()
        if strip_accents:
            name = _strip_accents(name)
        if case != "keep":  # nombres utilizables como identificador: palabras unidas por "_"
            words = _snake(name).split("_") if case == "snake" else [
                w for w in re.split(r"[^0-9A-Za-z]+", name) if w]
            name = "_".join({"snake": str.lower, "lower": str.lower, "upper": str.upper,
                             "title": str.title}[case](w) for w in words if w)
        names.append(name or f"col_{len(names) + 1}")
    out = frame.copy()
    out.columns = names
    if rename:
        out = out.rename(columns=rename)
    from_frame(out.head(0))  # duplicados → error claro
    return out


def _parse_decimal(value: Any, decimal_separator: str, group_separator: str | None, currency: list[str]) -> Any:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    text = str(value).strip()
    if not text:
        return None
    for symbol in currency:
        text = text.replace(symbol, "")
    # Unidades y etiquetas alrededor de un único número ("98.000 km", "Precio: 1.200 €", "12 uds")
    # no forman parte del valor: se quitan si fuera del número no queda ninguna otra cifra.
    chunks = re.findall(r"[-+(]?\d[\d.,\s  ']*\)?", text)
    if len(chunks) == 1 and not re.search(r"\d", text.replace(chunks[0], "", 1)):
        text = chunks[0].strip().replace(" ", "")
    text = text.replace(" ", "").replace(" ", "")
    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("()")
    # Un número ya canónico ("8.8", "850.31", "12147.2857") llega así de un paso anterior que lo
    # normalizó: con separadores locales "," y "." no se reinterpreta como miles. Solo un punto
    # seguido de exactamente tres cifras ("1.058") sigue siendo ambiguo y se lee como miles.
    if (decimal_separator != "." and group_separator == "."
            and re.fullmatch(r"[-+]?\d+\.(\d{1,2}|\d{4,})", text)):
        number = float(decimal.Decimal(text))
        return -number if negative else number
    if group_separator:
        text = text.replace(group_separator, "")
    if decimal_separator != ".":
        if "." in text and group_separator != ".":
            raise ValueError(f"{value!r} tiene '.' y el separador decimal es {decimal_separator!r}")
        text = text.replace(decimal_separator, ".")
    number = float(decimal.Decimal(text))
    return -number if negative else number


CAST_TYPES = ("str", "int", "float", "decimal", "bool", "date", "datetime")


def cast(frame: pd.DataFrame, columns: dict[str, str], *, date_formats: list[str] | dict | None = None,
         decimal_separator: str = ".", group_separator: str | None = None, currency_symbols: list[str] | None = None,
         errors: str = "fail", true_values=None, false_values=None) -> pd.DataFrame:
    """Convierte columnas con formatos explícitos; errors=fail (por defecto) informa las filas que no encajan."""
    if not isinstance(columns, dict) or not columns:
        raise TableError("cast.columns es {columna: tipo}")
    if errors not in ("fail", "null"):
        raise TableError("cast.errors es fail o null")
    _require(frame, list(columns), "cast")
    out = frame.copy()
    true_values = [str(v).lower() for v in (true_values or ["true", "1", "si", "sí", "yes", "y", "x"])]
    false_values = [str(v).lower() for v in (false_values or ["false", "0", "no", "n", ""])]
    for column, kind in columns.items():
        if kind not in CAST_TYPES:
            raise TableError(f"cast.{column}: tipo {kind!r}; usa {list(CAST_TYPES)}")
        formats = date_formats.get(column) if isinstance(date_formats, dict) else date_formats
        if isinstance(formats, str):
            formats = [formats]

        def convert(value, kind=kind, formats=formats):
            if value is None or (isinstance(value, float) and math.isnan(value)):
                return None
            if kind == "str":
                return _key_text(value)
            if kind in ("int", "float", "decimal"):
                number = _parse_decimal(value, decimal_separator, group_separator, currency_symbols or [])
                if number is None:
                    return None
                if kind == "int":
                    if float(number) != int(float(number)):
                        raise ValueError(f"{value!r} no es entero")
                    return int(float(number))
                return float(number)
            if kind == "bool":
                text = str(value).strip().lower()
                if text in true_values:
                    return True
                if text in false_values:
                    return False
                raise ValueError(f"{value!r} no es booleano")
            if isinstance(value, (_dt.date, _dt.datetime, pd.Timestamp)):
                stamp = pd.Timestamp(value)
            else:
                text = str(value).strip()
                if not text:
                    return None
                stamp = None
                for fmt in formats or []:
                    try:
                        stamp = pd.Timestamp(_dt.datetime.strptime(text, fmt))
                        break
                    except ValueError:
                        continue
                if stamp is None:
                    if formats:
                        raise ValueError(f"{value!r} no encaja en {formats}")
                    try:
                        stamp = pd.Timestamp(_dt.datetime.fromisoformat(text))
                    except ValueError:
                        raise ValueError(f"{value!r} no es ISO; indica date_formats") from None
            return stamp.date().isoformat() if kind == "date" else stamp.isoformat()

        converted, bad = [], []
        for position, value in enumerate(out[column].tolist()):
            try:
                converted.append(convert(value))
            except (ValueError, ArithmeticError, TypeError) as exc:
                converted.append(None)
                bad.append((position, str(exc)))
        if bad and errors == "fail":
            sample = "; ".join(f"fila {p + 1}: {msg}" for p, msg in bad[:5])
            raise TableError(f"cast.{column} ({kind}): {len(bad)} valores no convierten ({sample}). "
                             "Ajusta formatos/separadores o usa errors='null'")
        out[column] = pd.Series(converted, index=out.index, dtype=object)
    return out


COMPUTE_OPS = ("add", "subtract", "multiply", "divide", "round", "concat", "template", "constant", "copy",
               "upper", "lower", "strip", "replace", "abs", "add_days", "date_format", "url_params")


def compute(frame: pd.DataFrame, column: str, op: str, columns=None, value: Any = None, separator: str = " ",
            template: str | None = None, digits: int = 2, old: str | None = None, new: str = "") -> pd.DataFrame:
    """Columna nueva (o reemplazada) a partir de otras; sin expresiones libres."""
    if op not in COMPUTE_OPS:
        raise TableError(f"compute.op {op!r}; usa {list(COMPUTE_OPS)}")
    out = frame.copy()
    sources = _require(frame, columns, "compute.columns") if columns else []
    if op == "constant":
        out[column] = value
        return out
    if op == "template":
        if not isinstance(template, str):
            raise TableError("compute template necesita template con {columna}")
        names = re.findall(r"{([^{}:]+)(?::[^{}]*)?}", template)
        _require(frame, names, "compute.template")
        out[column] = [template.format(**{k: ("" if v is None or (isinstance(v, float) and math.isnan(v)) else v)
                                          for k, v in row.items()}) for row in out[names].to_dict("records")]
        return out
    if not sources:
        raise TableError(f"compute {op} necesita columns")
    if op in ("add_days", "date_format"):
        dates = [_as_date(v, f"compute {op}: {sources[0]!r}") for v in out[sources[0]]]
        if op == "add_days":
            days = int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
            if days is None and isinstance(value, str) and value in out.columns:
                offsets = [None if pd.isna(v) else int(v) for v in out[value]]
            elif days is not None:
                offsets = [days] * len(dates)
            else:
                raise TableError("compute add_days: value es un número de días o el nombre de una columna numérica")
            out[column] = [None if d is None or n is None else (d + _dt.timedelta(days=n)).isoformat()
                           for d, n in zip(dates, offsets)]
        else:
            if not isinstance(value, str) or "%" not in value:
                raise TableError("compute date_format: value es un formato strftime, p. ej. '%Y-%m' o '%m'")
            out[column] = [None if d is None else d.strftime(value) for d in dates]
        return out
    if op == "url_params":
        if not isinstance(value, dict) or not value:
            raise TableError("compute url_params: value es {parametro: valor o '{columna}'}")
        names = sorted({n for v in value.values() if isinstance(v, str) for n in re.findall(r"{([^{}:]+)}", v)})
        _require(frame, names, "compute.url_params")
        out[column] = [_with_params(row[sources[0]], value, row) for row in out.to_dict("records")]
        return out
    if op == "concat":
        out[column] = out[sources].apply(lambda r: separator.join("" if pd.isna(v) else str(v) for v in r), axis=1)
        return out
    if op in ("upper", "lower", "strip", "replace", "copy"):
        series = out[sources[0]]
        if op == "copy":
            out[column] = series
        elif op == "replace":
            out[column] = series.astype(str).str.replace(str(old), str(new), regex=False).where(series.notna())
        else:
            out[column] = getattr(series.astype(str).str, op)().where(series.notna())
        return out
    numbers = []
    for source in sources:
        converted = pd.to_numeric(out[source], errors="coerce")
        bad = out[source].notna() & converted.isna()
        if bad.any():
            raise TableError(f"compute {op}: {source!r} tiene valores no numéricos (p. ej. {out[source][bad].iloc[0]!r}); "
                             "usa cast antes")
        numbers.append(converted)
    if value is not None:
        numbers.append(pd.Series(float(value), index=out.index))
    if op == "round":
        out[column] = numbers[0].round(int(digits))
    elif op == "abs":
        out[column] = numbers[0].abs()
    else:
        result = numbers[0]
        for other in numbers[1:]:
            result = {"add": result + other, "subtract": result - other, "multiply": result * other,
                      "divide": result / other.where(other != 0)}[op]
        out[column] = result
    return out


def _as_date(value: Any, what: str) -> _dt.date | None:
    if value is None or (isinstance(value, float) and math.isnan(value)) or value is pd.NaT:
        return None
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    text = str(value).strip()
    try:
        return _dt.date.fromisoformat(text[:10])
    except ValueError:
        raise TableError(f"{what}: {text[:40]!r} no es una fecha AAAA-MM-DD; usa cast antes") from None


def _with_params(url: Any, params: dict, row: dict) -> Any:
    """Añade o sustituye parámetros de consulta de una URL conservando los demás."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    if url is None or (isinstance(url, float) and math.isnan(url)):
        return None
    parts = urlsplit(str(url).strip())
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    for key, raw in params.items():
        text = raw if not isinstance(raw, str) else re.sub(
            r"{([^{}:]+)}", lambda m: "" if _missing(row.get(m.group(1))) else _text(row.get(m.group(1))), raw)
        query[str(key)] = _text(text)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _missing(value: Any) -> bool:
    return value is None or (isinstance(value, float) and math.isnan(value))


def _text(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (_dt.date, pd.Timestamp)):
        return value.isoformat()[:10]
    return str(value)


_WEEKDAYS = {"monday": 0, "lunes": 0, "tuesday": 1, "martes": 1, "wednesday": 2, "miercoles": 2, "miércoles": 2,
             "thursday": 3, "jueves": 3, "friday": 4, "viernes": 4, "saturday": 5, "sabado": 5, "sábado": 5,
             "sunday": 6, "domingo": 6}


def _start_date(value: Any, today: _dt.date) -> _dt.date:
    if isinstance(value, str) and value.strip().lower() in ("today", "hoy"):
        return today
    date = _as_date(value, "date_series.start")
    if date is None:
        raise TableError("date_series.start es una fecha AAAA-MM-DD o 'today'")
    return date


def _relative_end(value: Any, start: _dt.date) -> _dt.date:
    if isinstance(value, str) and (match := re.fullmatch(r"\+(\d+)([dwmy])", value.strip().lower())):
        amount, unit = int(match.group(1)), match.group(2)
        if unit == "d":
            return start + _dt.timedelta(days=amount)
        if unit == "w":
            return start + _dt.timedelta(weeks=amount)
        months = amount * (12 if unit == "y" else 1)
        year, month = divmod(start.month - 1 + months, 12)
        year += start.year
        last = (_dt.date(year + (month + 1) // 12, (month + 1) % 12 + 1, 1) - _dt.timedelta(days=1)).day
        return _dt.date(year, month + 1, min(start.day, last))
    date = _as_date(value, "date_series.end")
    if date is None:
        raise TableError("date_series.end es una fecha AAAA-MM-DD o un plazo '+52w', '+12m', '+1y', '+30d'")
    return date


def date_series(*, start: Any = None, count: int | None = None, end: Any = None, step_days: int | None = None,
                span_days: int | None = None, align_weekday: Any = None, align: str = "on_or_after",
                source: pd.DataFrame | None = None, start_column: str | None = None, start_name: str = "start",
                end_name: str = "end", index_name: str = "index", date_format: str | None = None,
                today: _dt.date | None = None) -> pd.DataFrame:
    """Serie de periodos [start, end) cada step_days.

    Sin source: una serie desde start (fecha o 'today'), alineada opcionalmente al siguiente día de la semana
    (align='next' = estrictamente posterior; 'on_or_after' admite el mismo día), hasta count periodos o hasta
    que el inicio alcance end (fecha o plazo '+1y' desde start). Con source: por cada fila, count periodos
    desde su start_column; la fila se repite y gana las columnas de la serie.
    """
    # Sin step_days, periodos consecutivos sin solaparse: cada uno empieza donde acaba el anterior.
    step = int(step_days) if step_days is not None else int(span_days or 1)
    if step < 1:
        raise TableError("date_series.step_days debe ser >= 1")
    span = step if span_days is None else int(span_days)
    if span < 1:
        raise TableError("date_series.span_days debe ser >= 1")
    if align not in ("next", "on_or_after"):
        raise TableError("date_series.align es 'next' u 'on_or_after'")
    fmt = (lambda d: d.strftime(date_format)) if date_format else (lambda d: d.isoformat())

    def periods(first: _dt.date, limit: _dt.date | None, how_many: int | None) -> list[dict]:
        out = []
        current = first
        while (how_many is None or len(out) < how_many) and (limit is None or current < limit):
            out.append({index_name: len(out) + 1, start_name: fmt(current),
                        end_name: fmt(current + _dt.timedelta(days=span))})
            current += _dt.timedelta(days=step)
            if len(out) > MAX_ROWS:
                raise TableError(f"date_series supera {MAX_ROWS} filas")
        return out

    if count is not None and int(count) < 1:
        raise TableError("date_series.count debe ser >= 1")
    how_many = None if count is None else int(count)
    if source is not None:
        if not start_column:
            raise TableError("date_series con from necesita start_column")
        if how_many is None:
            raise TableError("date_series con from necesita count")
        _require(source, [start_column], "date_series.start_column")
        clash = {start_name, end_name, index_name} & set(source.columns)
        # Una columna que ya existe pero está vacía en todas las filas (p. ej. reservada en el CSV
        # para la segunda pasada) se rellena con la serie; solo choca si trae datos.
        empty = {name for name in clash
                 if source[name].isna().all() or source[name].astype(str).str.strip().isin(["", "nan", "None"]).all()}
        if empty:
            source = source.drop(columns=sorted(empty))
            clash -= empty
        if clash:
            raise TableError(f"date_series: las columnas {sorted(clash)} ya existen; usa start_name/end_name/index_name")
        rows = []
        for record in source.to_dict("records"):
            first = _as_date(record[start_column], f"date_series: {start_column!r}")
            if first is None:
                continue
            rows.extend({**record, **period} for period in periods(first, None, how_many))
        return pd.DataFrame.from_records(rows, columns=[*source.columns, index_name, start_name, end_name])
    if start is None:
        raise TableError("date_series necesita start (o from + start_column)")
    if how_many is None and end is None:
        raise TableError("date_series necesita count o end")
    origin = _start_date(start, today or _dt.date.today())
    first = origin
    if align_weekday is not None:
        target = _WEEKDAYS.get(str(align_weekday).strip().lower()) if not isinstance(align_weekday, int) \
            else int(align_weekday)
        if target is None or not 0 <= target <= 6:
            raise TableError("date_series.align_weekday es 0-6 (0 = lunes) o el nombre del día")
        ahead = (target - first.weekday()) % 7
        if ahead == 0 and align == "next":
            ahead = 7
        first = first + _dt.timedelta(days=ahead)
    limit = None if end is None else _relative_end(end, origin)
    return pd.DataFrame.from_records(periods(first, limit, how_many), columns=[index_name, start_name, end_name])


def fill_nulls(frame: pd.DataFrame, values: dict[str, Any]) -> pd.DataFrame:
    if not isinstance(values, dict) or not values:
        raise TableError("fill_nulls.values es {columna: valor}")
    _require(frame, list(values), "fill_nulls")
    out = frame.copy()
    for column, value in values.items():
        out[column] = out[column].where(out[column].notna(), value)
    return out


def concat(frames: list[pd.DataFrame], strict: bool = True) -> pd.DataFrame:
    if not frames:
        raise TableError("concat necesita al menos una tabla")
    # Una tabla sin filas no aporta datos: no se exige que sus columnas coincidan, ni las suyas se
    # añaden (p. ej. una lista de reintentos vacía exportada con otros encabezados).
    filled = [frame for frame in frames if len(frame.index)]
    if filled and len(filled) < len(frames):
        frames = filled
    if strict:
        first = list(frames[0].columns)
        for position, frame in enumerate(frames[1:], start=2):
            if set(frame.columns) != set(first):
                raise TableError(f"concat: la tabla {position} tiene columnas {list(frame.columns)} y la 1 {first}; "
                                 "usa strict=false para unir columnas distintas (rellena vacíos)")
    return pd.concat(frames, ignore_index=True, sort=False)


def summary(frame: pd.DataFrame) -> dict[str, Any]:
    """Recuento, nulos y ejemplos por columna (para comprobar una tabla sin devolverla entera)."""
    profile = {}
    for column in frame.columns:
        series = frame[column]
        numeric = pd.to_numeric(series, errors="coerce")
        info = {"nulls": int(series.isna().sum()), "unique": int(series.nunique(dropna=True)),
                "sample": [_plain(v) for v in series.dropna().head(3).tolist()]}
        if numeric.notna().sum() == series.notna().sum() and series.notna().any():
            info.update({"min": _plain(numeric.min()), "max": _plain(numeric.max()), "sum": _plain(numeric.sum())})
        profile[str(column)] = info
    return {"columns": [str(c) for c in frame.columns], "count": len(frame), "profile": profile}
