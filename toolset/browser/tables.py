"""Structured, bounded table rows with their observed cell links intact."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import time
from typing import Annotated
from urllib.parse import urlsplit

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


_SCRIPT = Path(__file__).with_name('table_extraction.js').read_text(encoding='utf-8')
_SNAPSHOT = re.compile(r'table-v1-[0-9a-f]{16}\Z')


class ReadTableArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    selector: Annotated[str, Field(strict=True, min_length=1, max_length=8192,
        description='Observed CSS selector identifying one visible table or ARIA table/grid; no @e refs.')]
    offset: Annotated[int, Field(strict=True, ge=0)] = 0
    limit: Annotated[int, Field(strict=True, ge=1, le=200)] = 100
    expected_snapshot_id: Annotated[str | None, Field(strict=True,
        description='Previous snapshot_id, required for offset > 0. Restart at offset=0 after page/table changes.')] = None
    timeout_seconds: Annotated[float, Field(strict=True, gt=0, le=60, allow_inf_nan=False)] = 30

    @field_validator('selector')
    @classmethod
    def observed_selector(cls, value):
        value = value.strip()
        if not value or value.startswith('@'):
            raise ValueError('Use an observed CSS selector for the table, not an @e reference.')
        return value

    @field_validator('expected_snapshot_id')
    @classmethod
    def actual_snapshot(cls, value):
        if value is not None and not _SNAPSHOT.fullmatch(value):
            raise ValueError('expected_snapshot_id must be a previously returned table snapshot_id.')
        return value

    @model_validator(mode='after')
    def continuation_guard(self):
        if self.offset and self.expected_snapshot_id is None:
            raise ValueError('offset > 0 requires expected_snapshot_id.')
        return self


class TableError(Exception):
    def __init__(self, kind, message, data=None):
        super().__init__(message)
        self.kind, self.data = kind, data or {}


def _incomplete(payload):
    marker = payload.get('_rpa_output')
    return (payload.get('truncated') is True or payload.get('output_truncated') is True
            or payload.get('output_complete') is False
            or isinstance(marker, dict) and marker.get('complete') is False)


def _decode(raw):
    try:
        outer = json.loads(raw)
        if not isinstance(outer, dict):
            raise ValueError('Not an object')
        if _incomplete(outer):
            raise TableError('IncompleteOutput', 'The table transport was truncated; no partial rows were accepted.')
        try:
            inner = json.loads(outer.get('stdout', ''))
        except (TypeError, ValueError):
            inner = None
        if outer.get('ok') is not True or outer.get('exit_code', 0) != 0:
            detail = inner.get('error') if isinstance(inner, dict) else None
            raise TableError('BrowserCommandError', str(outer.get('error') or detail or outer.get('stderr') or 'Browser command failed.'))
        if not isinstance(inner, dict):
            raise ValueError('Invalid CLI metadata')
        if _incomplete(inner):
            raise TableError('IncompleteOutput', 'The CLI table result was truncated.')
        if inner.get('success') is not True or inner.get('error'):
            raise TableError('BrowserCommandError', str(inner.get('error') or 'Browser did not confirm the read.'))
        metadata = inner.get('data')
        if not isinstance(metadata, dict) or _incomplete(metadata):
            raise ValueError('Invalid data metadata')
        result = metadata.get('result')
        if not isinstance(result, dict) or type(result.get('ok')) is not bool:
            raise ValueError('Invalid structured result')
        if _incomplete(result):
            raise TableError('IncompleteOutput', 'The table result is incomplete.')
        if not result['ok']:
            raise TableError(result.get('error_type', 'TableReadError'),
                             str(result.get('error') or 'Could not read the table.'), result.get('data'))
        return result.get('data')
    except (TypeError, ValueError, AttributeError) as exc:
        raise TableError('ToolProtocolError', 'Browser table command returned invalid JSON metadata.') from exc


def _validate(data, args):
    def reject():
        raise TableError('ToolProtocolError', 'Table rows, context or continuation metadata are inconsistent.')
    if not isinstance(data, dict) or _incomplete(data):
        reject()
    if (data.get('inspection_complete') is not True or data.get('scope') != 'current_document'
            or 'site_exhausted' not in data or data['site_exhausted'] is not None
            or not all(isinstance(data.get(k), str) and data[k] for k in ('page_url', 'base_uri'))
            or not isinstance(data.get('snapshot_id'), str) or not _SNAPSHOT.fullmatch(data['snapshot_id'])
            or type(data.get('headers_observed')) is not bool
            or not isinstance(data.get('columns'), list) or len(data['columns']) > 256
            or any(not isinstance(value, str) for value in data['columns'])
            or not isinstance(data.get('rows'), list) or len(data['rows']) > args.limit
            or any(type(data.get(key)) is not int or data[key] < 0 for key in ('total_rows', 'offset'))
            or type(data.get('has_more')) is not bool):
        reject()
    rows = data['rows']
    next_index = args.offset + len(rows)
    if (data['offset'] != args.offset or args.offset > data['total_rows']
            or next_index > data['total_rows']
            or data['has_more'] != (next_index < data['total_rows'])
            or data.get('next_offset') != (next_index if data['has_more'] else None)
            or data.get('next_offset') is not None and type(data['next_offset']) is not int
            or data['has_more'] and not rows
            or args.expected_snapshot_id and data['snapshot_id'] != args.expected_snapshot_id):
        reject()
    for index, row in enumerate(rows, args.offset):
        if (not isinstance(row, dict) or type(row.get('row_index')) is not int or row['row_index'] != index
                or not isinstance(row.get('cells'), list) or len(row['cells']) != len(data['columns'])):
            reject()
        for cell in row['cells']:
            if (not isinstance(cell, dict) or not isinstance(cell.get('text'), str)
                    or not isinstance(cell.get('links'), list)):
                reject()
            for link in cell['links']:
                if not isinstance(link, dict) or not isinstance(link.get('href'), str) or not isinstance(link.get('text'), str):
                    reject()
                try:
                    parsed = urlsplit(link['href'])
                    if parsed.scheme not in {'http', 'https'} or not parsed.netloc or parsed.username or parsed.password:
                        reject()
                except ValueError:
                    reject()
    return data


@contextmanager
def _transaction(executor, timeout):
    if hasattr(executor, 'transaction'):
        with executor.transaction(timeout_seconds=timeout):
            yield
    else:
        # The preserved runtime executor exposes an RLock instead of transaction().
        deadline = time.monotonic() + timeout
        if not executor.lock.acquire(timeout=timeout):
            raise TimeoutError('Timed out waiting for the browser session.')
        previous_timeout = executor.timeout
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Table read time budget exhausted.')
            executor.timeout = min(previous_timeout, remaining)
            yield
        finally:
            executor.timeout = previous_timeout
            executor.lock.release()


def make_table_tools(executor):
    def read_table(selector, offset=0, limit=100, expected_snapshot_id=None, timeout_seconds=30):
        args = ReadTableArgs(selector=selector, offset=offset, limit=limit,
                             expected_snapshot_id=expected_snapshot_id, timeout_seconds=timeout_seconds)
        try:
            budget = min(int(getattr(executor, 'max_output', 24000)) - 2048, 20000)
            if budget < 512:
                raise TableError('OutputBudgetExceeded', 'max_output is too small for a complete table batch.')
            query = {**args.model_dump(exclude={'timeout_seconds'}), 'max_result_chars': budget}
            script = _SCRIPT.replace('__TABLE_QUERY__', json.dumps(query, ensure_ascii=True))
            with _transaction(executor, args.timeout_seconds):
                data = _validate(_decode(executor.run(['eval', script])), args)
            result = {'ok': True, 'data': data}
        except TableError as exc:
            result = {'ok': False, 'error_type': exc.kind, 'error': str(exc), 'data': exc.data}
        except TimeoutError as exc:
            result = {'ok': False, 'error_type': 'TableReadTimeout', 'error': str(exc), 'data': {}}
        return json.dumps(result, ensure_ascii=False, allow_nan=False)

    return [StructuredTool.from_function(read_table, name='browser_read_table', args_schema=ReadTableArgs,
        infer_schema=False, description=(
            'Read visible rows of one observed HTML table or ARIA table/grid, preserving column order, '
            'cell text and each cell\'s absolute HTTP(S) links without deduplicating rows or URLs. '
            'Use this for records that combine IDs/dates with download links. Read-only; no clicks, '
            'navigation or iframe switching. Returns columns, rows and a snapshot_id. Follow next_offset '
            'with expected_snapshot_id for remaining rows in this DOM. site_exhausted=null: after reading '
            'a page, use observed pagination controls and start at offset=0. It does not claim coverage of '
            'hidden, virtualized or unvisited pages. Merged cells or ambiguous header layouts fail explicitly.'
        ))]
