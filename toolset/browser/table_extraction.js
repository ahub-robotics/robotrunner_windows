// Fixed read-only table observation. No clicks, page mutations or network calls.
(function (query) {
  const fail = (error_type, error, data = {}) => ({ok: false, error_type, error, data});
  const tableSelector = 'table,[role="table"],[role="grid"]';
  const MAX_ROWS = 10000, MAX_COLUMNS = 256, MAX_CELLS = 50000;
  const visible = node => {
    for (let ancestor = node; ancestor; ancestor = ancestor.parentElement) {
      const style = getComputedStyle(ancestor);
      if (ancestor.hidden || ancestor.getAttribute('aria-hidden') === 'true'
          || style.display === 'none' || ['hidden', 'collapse'].includes(style.visibility)) return false;
    }
    return node.getClientRects().length > 0;
  };
  let matches;
  try { matches = Array.from(document.querySelectorAll(query.selector)).filter(visible); }
  catch (error) { return fail('InvalidSelector', 'The table CSS selector is invalid: ' + String(error.message).slice(0, 200)); }
  if (matches.length !== 1)
    return fail(matches.length ? 'AmbiguousTable' : 'TableNotFound',
      'Select exactly one visible table or ARIA table/grid.', {visible_matches: matches.length});
  const table = matches[0];
  if (!table.matches(tableSelector))
    return fail('TableSelectorRequired', 'The selector must identify a table or an element with role=table/grid.');
  let native = String(table.tagName).toLowerCase() === 'table';
  const allRows = Array.from(table.querySelectorAll(native ? 'tr' : '[role="row"]'))
    .filter(row => row.closest(tableSelector) === table);
  if (allRows.length > MAX_ROWS)
    return fail('InspectionLimitExceeded', 'The selected table has more than 10000 DOM rows.');
  const rows = allRows.filter(row => visible(row)
    && !(native && row.closest('tfoot') && row.closest('tfoot').closest(tableSelector) === table));
  const directCells = row => Array.from(row.querySelectorAll(native ? 'th,td' : '[role="columnheader"],[role="rowheader"],[role="cell"],[role="gridcell"]'))
    .filter(cell => cell.closest(native ? 'tr' : '[role="row"]') === row
      && cell.closest(tableSelector) === table && visible(cell));
  let cellCount = 0, characters = 0;
  const cellRows = [];
  for (const row of rows) {
    const cells = directCells(row);
    cellCount += cells.length;
    if (cells.length > MAX_COLUMNS || cellCount > MAX_CELLS)
      return fail('InspectionLimitExceeded', 'The table exceeds the supported column/cell limit.');
    if (!cells.length) continue;
    for (const cell of cells) {
      const colspan = cell.getAttribute(native ? 'colspan' : 'aria-colspan');
      const rowspan = cell.getAttribute(native ? 'rowspan' : 'aria-rowspan');
      if ((colspan !== null && Number(colspan) !== 1) || (rowspan !== null && Number(rowspan) !== 1))
        return fail('UnsupportedTableLayout', 'Merged/spanning table cells need an explicit mapping; no flattened rows were returned.');
    }
    const isHead = native
      ? Boolean(row.closest('thead')) || cells.every(cell => String(cell.tagName).toLowerCase() === 'th' && cell.getAttribute('scope') !== 'row')
      : cells.every(cell => cell.getAttribute('role') === 'columnheader');
    cellRows.push({row, cells, isHead});
  }
  const headers = cellRows.filter(item => item.isHead);
  if (headers.length > 1)
    return fail('UnsupportedTableLayout', 'Multiple header rows need an explicit mapping; no ambiguous column names were inferred.');
  const body = cellRows.filter(item => !item.isHead);
  const width = headers[0]?.cells.length || body[0]?.cells.length || 0;
  if (body.some(item => item.cells.length !== width))
    return fail('UnsupportedTableLayout', 'Visible table rows have different widths; no column alignment was guessed.');
  const text = node => {
    const value = String(node.innerText ?? node.textContent ?? '').trim();
    characters += value.length;
    if (value.length > 65536 || characters > 2000000)
      throw new Error('Table text exceeds the bounded inspection size.');
    return value;
  };
  let columns, extracted;
  try {
    columns = headers.length ? headers[0].cells.map(text) : Array(width).fill('');
    extracted = body.map((item, row_index) => ({row_index, cells: item.cells.map(cell => {
      const links = [];
      for (const anchor of cell.querySelectorAll('a[href]')) {
        if (!visible(anchor) || anchor.closest(tableSelector) !== table) continue;
        const raw = anchor.getAttribute('href');
        if (!raw || !raw.trim() || raw.trim().startsWith('#')) continue;
        if (raw.length > 16384) throw new Error('A table href exceeds 16384 characters.');
        let url;
        try { url = new URL(raw, document.baseURI); } catch (_) { continue; }
        if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) continue;
        characters += url.href.length;
        if (characters > 2000000) throw new Error('Table links exceed the bounded inspection size.');
        links.push({href: url.href, text: text(anchor)});
      }
      return {text: text(cell), links};
    })}));
  } catch (error) { return fail('InspectionLimitExceeded', String(error.message)); }
  let digest = 14695981039346656037n;
  const material = JSON.stringify([location.href, document.baseURI, query.selector, columns, extracted]);
  for (let index = 0; index < material.length; index++) {
    digest ^= BigInt(material.charCodeAt(index));
    digest = BigInt.asUintN(64, digest * 1099511628211n);
  }
  const snapshot_id = 'table-v1-' + digest.toString(16).padStart(16, '0');
  const context = {snapshot_id, page_url: location.href, base_uri: document.baseURI,
    scope: 'current_document', site_exhausted: null};
  if (query.expected_snapshot_id && query.expected_snapshot_id !== snapshot_id)
    return fail('SnapshotChanged', 'The table or page changed between batches; restart at offset=0.', context);
  if (query.offset > extracted.length)
    return fail('OffsetOutOfRange', 'The offset exceeds the current table rows; restart at offset=0.', context);
  const data = {...context, inspection_complete: true, columns, headers_observed: headers.length === 1,
    total_rows: extracted.length, offset: query.offset, rows: [], next_offset: null, has_more: false};
  const finish = () => {
    const next = query.offset + data.rows.length;
    data.has_more = next < extracted.length;
    data.next_offset = data.has_more ? next : null;
    return {ok: true, data};
  };
  const budget = Math.max(0, query.max_result_chars - JSON.stringify(location.href).length);
  if (JSON.stringify(finish()).length > budget)
    return fail('OutputBudgetExceeded', 'Table headers and metadata do not fit the output budget.');
  for (let index = query.offset; index < Math.min(extracted.length, query.offset + query.limit); index++) {
    data.rows.push(extracted[index]);
    if (JSON.stringify(finish()).length > budget) {
      data.rows.pop();
      if (!data.rows.length)
        return fail('OutputBudgetExceeded', 'One complete table row does not fit the output budget; no cell was truncated.',
          {offset: query.offset, max_result_chars: budget});
      break;
    }
  }
  return finish();
})(__TABLE_QUERY__)
