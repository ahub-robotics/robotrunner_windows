// Fixed read-only inspection: no navigation, click, network request or DOM edit.
(function (query) {
  const fail = (error_type, error) => ({ok: false, error_type, error});
  const roots = [document];
  const matches = [];
  let visited = 0;
  let hasFrames = false;
  const ref = query.reference;
  const equalBox = (a, b) => ['x', 'y', 'width', 'height'].every(
    key => Number.isFinite(a[key]) && Number.isFinite(b[key]) && Math.abs(a[key] - b[key]) <= 0.5);
  try {
    if (!ref) document.querySelectorAll(query.selector); // Validate even an empty document.
    for (let index = 0; index < roots.length; index++) {
      const root = roots[index];
      for (const node of root.querySelectorAll('*')) {
        if (++visited > 100000)
          return fail('InspectionLimitExceeded', 'El documento supera 100000 elementos; no se acepta una inspección parcial.');
        const tag = String(node.tagName).toLowerCase();
        if (tag === 'iframe' || tag === 'frame') hasFrames = true;
        if (node.shadowRoot) roots.push(node.shadowRoot);
        if (ref && node.getAttribute('href') === ref.href && equalBox(node.getBoundingClientRect(), ref.box))
          matches.push(node);
      }
      if (!ref) {
        for (const node of root.querySelectorAll(query.selector)) matches.push(node);
      }
    }
  } catch (error) {
    return fail('InvalidSelector', 'No se pudo inspeccionar el selector: ' + String(error.message).slice(0, 300));
  }
  // Native eval can inspect the main document while native selector commands
  // address a selected frame. Neither CSS nor @e observations certify that
  // these are the same document; never resolve a URL against a guessed base.
  if (hasFrames || window !== window.top)
    return fail('AmbiguousDownloadFrame', 'El CLI no permite certificar el frame del selector en una página con frames. Usa strategy=click o browser_save_resource con una URL absoluta ya observada.');
  if (matches.length !== 1)
    return fail(matches.length ? 'AmbiguousDownloadSelector' : 'DownloadSelectorNotFound',
      'La inspección debe identificar exactamente un elemento; coincidencias: ' + matches.length + '. Obtén un selector o una referencia actual.');
  const node = matches[0];
  const href = node.getAttribute('href');
  const download = node.getAttribute('download');
  const baseURI = node.baseURI;
  const documentURL = node.ownerDocument.URL;
  if ([href, download, baseURI, documentURL].some(value => value !== null &&
      (typeof value !== 'string' || value.length > 16384)))
    return fail('InspectionValueTooLong', 'La URL o los atributos del enlace superan el límite de 16384 caracteres.');
  let url = null;
  if (href !== null && href.trim() && !href.trim().startsWith('#')) {
    try { url = new URL(href, baseURI).href; }
    catch (_) { return fail('InvalidDownloadURL', 'El href observado no puede resolverse con el baseURI del elemento.'); }
  }
  const rect = node.getBoundingClientRect();
  const result = {ok: true, inspection_complete: true, matched_count: 1,
    scope: 'current_document_and_open_shadow_roots',
    tag_name: String(node.tagName).toLowerCase(), href, url, download,
    has_onclick: node.hasAttribute('onclick') || typeof node.onclick === 'function',
    base_uri: baseURI, document_url: documentURL,
    has_child_frames: hasFrames, is_frame_document: window !== window.top,
    box: {x: rect.x, y: rect.y, width: rect.width, height: rect.height}};
  if (JSON.stringify(result).length > query.max_result_chars)
    return fail('OutputBudgetExceeded', 'El descriptor completo del enlace no cabe en el presupuesto de salida.');
  return result;
})(__DOWNLOAD_LINK_QUERY__)
