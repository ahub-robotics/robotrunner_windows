"""Read repeated cards or list items (quotes, products, results) in one bounded call.

Reading a long list one element at a time (``.quote:nth-of-type(n)``) costs one
model step per item and exhausts the agent's step budget on lists of ~100
items. This read-only tool returns every item matched by ``item_selector`` with
named fields taken from relative selectors inside each item, in document order,
paginated with offset/limit so the output stays within budget.
"""
from __future__ import annotations

import json
import time
from typing import Annotated

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, field_validator

from toolset.browser.tables import TableError, _decode, _transaction


class ItemField(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: Annotated[str, Field(min_length=1, max_length=128)]
    selector: Annotated[str, Field(max_length=4096, description=(
        'CSS selector relative to each item; empty string means the item itself.'))] = ''
    attribute: Annotated[str | None, Field(max_length=128, description=(
        'Read this attribute (e.g. href, title, class) instead of the text. href/src are absolute URLs.'))] = None
    all: Annotated[bool, Field(description='Return every match inside the item as a list (e.g. tags).')] = False


class ReadItemsArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    item_selector: Annotated[str, Field(min_length=1, max_length=4096, description=(
        'Observed CSS selector matching each repeated item (card, row, list item); no @e refs.'))]
    fields: Annotated[list[ItemField], Field(min_length=1, max_length=30)]
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=500)] = 200
    timeout_seconds: Annotated[float, Field(gt=0, le=60, allow_inf_nan=False)] = 30
    dedupe_by: Annotated[str | None, Field(max_length=128, description=(
        'Name of a field (e.g. url or id) that identifies an item; repeated items (featured cards shown '
        'twice) are returned once. Defaults to the first field read from href, if any.'))] = None

    @field_validator('item_selector')
    @classmethod
    def observed_selector(cls, value):
        value = value.strip()
        if not value or value.startswith('@'):
            raise ValueError('Use an observed CSS selector, not an @e reference.')
        return value


_SCRIPT = r"""
(function (query) {
  const clean = value => (value || '').replace(/\s+/g, ' ').trim();
  let items;
  try { items = Array.from(document.querySelectorAll(query.item_selector)); }
  catch (_) { return {ok: false, error_type: 'InvalidSelector', error: 'Invalid item_selector'}; }
  const read = (node, field) => {
    if (field.attribute) {
      const prop = field.attribute === 'href' || field.attribute === 'src';
      return prop && node[field.attribute] ? String(node[field.attribute]) : node.getAttribute(field.attribute);
    }
    return clean(node.innerText !== undefined ? node.innerText : node.textContent);
  };
  const all = [];
  const seen = new Set();
  let duplicates = 0;
  for (const item of items) {
    const row = {};
    for (const field of query.fields) {
      let nodes;
      try { nodes = field.selector ? Array.from(item.querySelectorAll(field.selector)) : [item]; }
      catch (_) { return {ok: false, error_type: 'InvalidSelector', error: 'Invalid field selector: ' + field.name}; }
      row[field.name] = field.all ? nodes.map(node => read(node, field)) : (nodes.length ? read(nodes[0], field) : null);
    }
    const key = query.dedupe_by ? row[query.dedupe_by] : null;
    if (key !== null && key !== undefined && key !== '') {
      const text = JSON.stringify(key);
      if (seen.has(text)) { duplicates += 1; continue; }
      seen.add(text);
    }
    all.push(row);
  }
  const rows = all.slice(query.offset, query.offset + query.limit);
  const empty = all.filter(row => query.fields.every(field => row[field.name] === null || row[field.name] === '')).length;
  const end = query.offset + rows.length;
  const data = {total_items: all.length, matched_elements: items.length, duplicates_removed: duplicates,
    items_without_data: empty, dedupe_by: query.dedupe_by || null, offset: query.offset, returned: rows.length,
    next_offset: end < all.length ? end : null, rows};
  if (JSON.stringify(data).length > query.max_result_chars)
    return {ok: false, error_type: 'OutputBudgetExceeded',
            error: 'Too much text for one call; use a smaller limit and follow next_offset.',
            data: {total_items: items.length}};
  return {ok: true, data};
})(__ITEMS_QUERY__)
"""


# Un paso de desplazamiento: baja casi una pantalla (en la ventana y en el contenedor con scroll
# que contiene los elementos) y lleva el último elemento a la vista para disparar la carga diferida.
_SCROLL_STEP = r"""
(function (selector) {
  let items = [];
  try { items = Array.from(document.querySelectorAll(selector)); } catch (_) { return {ok: false}; }
  const last = items[items.length - 1];
  let box = last ? last.parentElement : null;
  while (box && box !== document.body) {
    const style = getComputedStyle(box);
    if (/(auto|scroll)/.test(style.overflowY) && box.scrollHeight > box.clientHeight + 4) break;
    box = box.parentElement;
  }
  const scroller = box && box !== document.body ? box : (document.scrollingElement || document.documentElement);
  scroller.scrollTop = scroller.scrollTop + Math.max(200, Math.floor((scroller.clientHeight || innerHeight) * 0.85));
  if (scroller !== document.scrollingElement) window.scrollBy(0, Math.floor(innerHeight * 0.85));
  const root = document.scrollingElement || document.documentElement;
  const atBottom = scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 4
    && root.scrollTop + innerHeight >= root.scrollHeight - 4;
  return {ok: true, data: {count: items.length, at_bottom: atBottom, height: scroller.scrollHeight}};
})(__SELECTOR__)
"""


def _load_all(executor, selector, deadline):
    """Desplaza hasta que no aparecen más elementos ni crece la página (dos pasadas estables abajo)."""
    script = _SCROLL_STEP.replace('__SELECTOR__', json.dumps(selector, ensure_ascii=True))
    previous, stable, steps = None, 0, 0
    while time.monotonic() < deadline and steps < 120:
        steps += 1
        state = _decode(executor.run(['eval', script]))
        key = (state.get('count'), state.get('height'))
        stable = stable + 1 if state.get('at_bottom') and key == previous else 0
        previous = key
        if stable >= 3:
            return {'scroll_steps': steps, 'complete': True}
        time.sleep(0.7)
    return {'scroll_steps': steps, 'complete': False}


def make_item_tools(executor):
    def read_items(item_selector, fields, offset=0, limit=200, timeout_seconds=30, dedupe_by=None):
        # La carga diferida no es opcional para el modelo: leer solo lo ya pintado da listas incompletas.
        try:
            args = ReadItemsArgs(item_selector=item_selector, fields=fields, offset=offset, limit=limit,
                                 timeout_seconds=timeout_seconds, dedupe_by=dedupe_by)
            if args.dedupe_by is None:
                args.dedupe_by = next((field.name for field in args.fields
                                       if field.attribute == 'href' and not field.all), None)
            elif args.dedupe_by not in {field.name for field in args.fields}:
                raise ValueError('dedupe_by must be the name of one of the fields')
            budget = min(int(getattr(executor, 'max_output', 24000)) - 2048, 20000)
            query = {**args.model_dump(exclude={'timeout_seconds'}), 'max_result_chars': budget}
            script = _SCRIPT.replace('__ITEMS_QUERY__', json.dumps(query, ensure_ascii=True))
            loading = None
            with _transaction(executor, args.timeout_seconds + (45 if args.offset == 0 else 0)):
                if args.offset == 0:
                    loading = _load_all(executor, args.item_selector, time.monotonic() + 45)
                data = _decode(executor.run(['eval', script]))
            if loading is not None:
                data['lazy_loading'] = loading
            result = {'ok': True, 'data': data}
        except TableError as exc:
            result = {'ok': False, 'error_type': exc.kind, 'error': str(exc), 'data': exc.data}
        except TimeoutError as exc:
            result = {'ok': False, 'error_type': 'ReadTimeout', 'error': str(exc), 'data': {}}
        except ValueError as exc:
            result = {'ok': False, 'error_type': 'InvalidArguments', 'error': str(exc), 'data': {}}
        return json.dumps(result, ensure_ascii=False, allow_nan=False)

    return [StructuredTool.from_function(read_items, name='browser_read_items', args_schema=ReadItemsArgs,
        infer_schema=False, description=(
            'Read many repeated items (cards, quotes, products, list rows) in ONE call: item_selector matches '
            'each item and fields gives named relative selectors (text, or an attribute such as href). '
            'Returns rows in document order with total_items and next_offset; follow next_offset if not null. '
            'On the first call it scrolls to the end so lazily loaded cards are included (lazy_loading reports '
            'it) and returns repeated items once (dedupe_by, by default the href field). Compare total_items '
            'with the count the page announces. Use it instead of reading items one by one with nth-of-type '
            'selectors. For real HTML tables use browser_read_table.'))]
