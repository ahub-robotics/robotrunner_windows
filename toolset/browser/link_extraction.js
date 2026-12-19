// Fixed, read-only link observation. No navigation, network requests or page edits.
(function (query) {
  const fail = (error_type, error, data = {}) => ({ok: false, error_type, error, data});
  const roots = [document];
  let visited = 0;
  const matching = new Set();
  try {
    // Validate even on an empty document, without executing selector text as code.
    document.querySelectorAll(query.selector);
    for (let index = 0; index < roots.length; index++) {
      const root = roots[index];
      for (const node of root.querySelectorAll('*')) {
        if (++visited > 100000)
          return fail('InspectionLimitExceeded',
            'La inspección del documento y sus raíces abiertas supera 100000 elementos. El selector filtra enlaces, pero no reduce este recorrido. No se ha aceptado una colección parcial.',
            {max_elements: 100000, inspected_elements: visited, discovered_open_shadow_roots: roots.length - 1});
        if (node.shadowRoot) {
          // Each open root has a host counted in the shared element budget.
          // A separate root cap rejects ordinary component-heavy pages even
          // when their complete DOM is comfortably within that budget.
          roots.push(node.shadowRoot);
        }
      }
      for (const node of root.querySelectorAll(query.selector)) matching.add(node);
    }
  } catch (error) {
    return fail('InvalidSelector', 'El selector CSS no es válido: ' + String(error.message).slice(0, 300));
  }
  const urls = [];
  const seen = new Set();
  let anchorCount = 0;
  let skippedCount = 0;
  let urlCharacters = 0;
  // A deterministic preorder includes each open shadow subtree at its host.
  // This does not follow iframes or pretend that selectors cross shadow boundaries.
  const stack = Array.from(document.children).reverse();
  while (stack.length) {
    const node = stack.pop();
    const children = Array.from(node.children || []);
    for (let index = children.length - 1; index >= 0; index--) stack.push(children[index]);
    if (node.shadowRoot) {
      const shadow = Array.from(node.shadowRoot.children || []);
      for (let index = shadow.length - 1; index >= 0; index--) stack.push(shadow[index]);
    }
    if (!matching.has(node) || String(node.tagName).toLowerCase() !== 'a') continue;
    anchorCount++;
    const raw = node.getAttribute('href');
    if (raw === null || !raw.trim() || raw.trim().startsWith('#')) {
      skippedCount++;
      continue;
    }
    if (raw.length > 16384)
      return fail('URLTooLong', 'Un href supera 16384 caracteres; no se ha cortado ni omitido silenciosamente.');
    let url;
    try {
      url = new URL(raw, document.baseURI);
    } catch (_) {
      skippedCount++;
      continue;
    }
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
      skippedCount++;
      continue;
    }
    if (seen.has(url.href)) continue;
    seen.add(url.href);
    urls.push(url.href);
    urlCharacters += url.href.length;
    if (urlCharacters > 2000000)
      return fail('LinkCollectionLimitExceeded', 'La colección del DOM supera 2000000 caracteres; limita el selector o el listado.');
  }
  if (matching.size > 0 && anchorCount === 0)
    return fail('LinkSelectorRequired', 'El selector debe identificar enlaces a, no solo su contenedor.');
  // A change token, not a security digest. Include baseURI because it changes
  // the meaning of relative links even when the page URL is unchanged.
  let digest = 14695981039346656037n;
  const hash = text => {
    for (let index = 0; index < text.length; index++) {
      digest ^= BigInt(text.charCodeAt(index));
      digest = BigInt.asUintN(64, digest * 1099511628211n);
    }
  };
  for (const value of [location.href, document.baseURI, query.selector, ...urls]) hash(JSON.stringify(value));
  const snapshotId = 'links-v1-' + digest.toString(16).padStart(16, '0');
  const context = {snapshot_id: snapshotId, page_url: location.href,
    base_uri: document.baseURI, scope: 'main_document_and_open_shadow_roots', site_exhausted: null};
  if (query.expected_snapshot_id && query.expected_snapshot_id !== snapshotId)
    return fail('SnapshotChanged', 'El listado o su contexto cambió entre lotes. Reinicia offset=0 y deduplica con las URLs ya observadas.', context);
  if (query.offset > urls.length)
    return fail('OffsetOutOfRange', 'El offset supera la colección actual. Reinicia offset=0.', context);
  const data = {...context, inspection_complete: true, matched_count: matching.size,
    anchor_count: anchorCount, skipped_count: skippedCount, total_unique: urls.length,
    offset: query.offset, urls: [], next_offset: null, has_more: false};
  const finish = () => {
    const next = query.offset + data.urls.length;
    data.has_more = next < urls.length;
    data.next_offset = data.has_more ? next : null;
    return {ok: true, data};
  };
  // The CLI content boundary can repeat the current page URL outside result.
  // Python already reserved fixed envelope space; also reserve this variable part.
  const maxResult = Math.max(0, query.max_result_chars - JSON.stringify(location.href).length);
  if (JSON.stringify(finish()).length > maxResult)
    return fail('OutputBudgetExceeded', 'Los metadatos de la página no caben en el presupuesto de salida.');
  for (let index = query.offset; index < Math.min(urls.length, query.offset + query.limit); index++) {
    data.urls.push(urls[index]);
    if (JSON.stringify(finish()).length > maxResult) {
      data.urls.pop();
      if (!data.urls.length)
        return fail('OutputBudgetExceeded', 'Una URL completa no cabe en el presupuesto de salida; no se ha cortado.',
          {offset: query.offset, max_result_chars: maxResult});
      break;
    }
  }
  return finish();
})(__LINK_QUERY__)
