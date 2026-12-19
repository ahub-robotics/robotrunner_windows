// Fixed read-only observation of a listing's continuation and scroll boundary.
(function (query) {
  const fail = (error_type, error) => ({ok: false, error_type, error});
  const parent = element => element.parentElement || element.getRootNode().host || null;
  const lineage = element => { const values = []; for (let node = element; node; node = parent(node)) values.push(node); return values; };
  const contains = (container, element) => lineage(element).includes(container);
  const roots = [document];
  let visited = 0;
  for (let index = 0; index < roots.length; index++) {
    for (const element of roots[index].querySelectorAll('*')) {
      if (++visited > 100000) return fail('InspectionLimitExceeded', 'La comprobación del listado supera 100000 elementos.');
      if (element.shadowRoot) roots.push(element.shadowRoot);
    }
  }
  const select = selector => roots.flatMap(root => Array.from(root.querySelectorAll(selector)));
  const normalized = text => String(text || '').replace(/\s+/g, ' ').trim();
  const rendered = element => {
    const box = element.getBoundingClientRect();
    return element.isConnected && box.width > 0 && box.height > 0 && element.getClientRects().length > 0 &&
      !lineage(element).some(node => { const style = getComputedStyle(node); return node.hidden ||
        node.hasAttribute('inert') || node.getAttribute('aria-hidden') === 'true' ||
        style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse' ||
        Number(style.opacity === '' || style.opacity === undefined ? 1 : style.opacity) === 0; });
  };
  const inViewport = element => {
    if (!rendered(element)) return false;
    const box = element.getBoundingClientRect();
    let left = Math.max(0, box.x), top = Math.max(0, box.y);
    let right = Math.min(window.innerWidth, box.x + box.width), bottom = Math.min(window.innerHeight, box.y + box.height);
    const clips = value => /^(auto|scroll|overlay|hidden|clip)$/.test(value);
    for (const ancestor of lineage(element).slice(1)) {
      const style = getComputedStyle(ancestor), bounds = ancestor.getBoundingClientRect();
      const clipLeft = bounds.x + (ancestor.clientLeft || 0), clipTop = bounds.y + (ancestor.clientTop || 0);
      const width = Number.isFinite(ancestor.clientWidth) ? ancestor.clientWidth : bounds.width;
      const height = Number.isFinite(ancestor.clientHeight) ? ancestor.clientHeight : bounds.height;
      if (clips(style.overflowX || style.overflow || 'visible')) {
        left = Math.max(left, clipLeft); right = Math.min(right, clipLeft + width);
      }
      if (clips(style.overflowY || style.overflow || 'visible')) {
        top = Math.max(top, clipTop); bottom = Math.min(bottom, clipTop + height);
      }
      if (right <= left || bottom <= top) return false;
    }
    return right > left && bottom > top;
  };
  const localPath = element => {
    const parts = [];
    for (let node = element; node; node = node.parentElement) {
      const root = node.getRootNode();
      if (node.id && Array.from(root.querySelectorAll('[id]')).filter(other => other.id === node.id).length === 1) {
        parts.unshift('#' + CSS.escape(node.id)); break;
      }
      const siblings = Array.from(node.parentElement ? node.parentElement.children : root.children)
        .filter(sibling => sibling.tagName === node.tagName);
      parts.unshift(node.tagName.toLowerCase() + ':nth-of-type(' + (siblings.indexOf(node) + 1) + ')');
    }
    return parts.join(' > ');
  };
  const describe = element => ({tag: element.tagName.toLowerCase(), id: element.id || null,
    selector: localPath(element), in_shadow_root: element.getRootNode() !== document});
  const documentScroller = document.scrollingElement || document.documentElement;
  const continuationControl = element => ['button', 'a'].includes(element.tagName.toLowerCase()) ||
    element.tagName.toLowerCase() === 'input' && ['button', 'submit'].includes(element.getAttribute('type')) ||
    ['button', 'link'].includes(element.getAttribute('role'));
  const scrollable = element => {
    const style = getComputedStyle(element);
    return /^(auto|scroll|overlay)$/.test(style.overflowY) && element.clientHeight > 0 &&
      element.scrollHeight > element.clientHeight + 2 && rendered(element);
  };
  let anchors, continuation, markers, loaders, scrollers;
  try {
    anchors = select(query.selector).filter(element => element.tagName.toLowerCase() === 'a');
    continuation = query.continuation_selector ? select(query.continuation_selector) : query.continuation_text
      ? select('button, a, [role="button"], [role="link"]').filter(element =>
        normalized(element.getAttribute('aria-label') || element.innerText || element.textContent) === normalized(query.continuation_text)) : [];
    markers = query.end_selector ? select(query.end_selector) : [];
    loaders = select(query.loading_selector || '[aria-busy="true"], [role="progressbar"]');
    if (query.scroll_container_selector) {
      const explicit = select(query.scroll_container_selector);
      scrollers = explicit.length === 1 && anchors.every(anchor => contains(explicit[0], anchor)) ? explicit : [];
    } else {
      scrollers = [...new Set(anchors.map(anchor => lineage(anchor).slice(1).find(node =>
        node !== documentScroller && node !== document.body && node !== document.documentElement && scrollable(node)) || documentScroller))];
      if (!anchors.length) scrollers = [documentScroller];
    }
  } catch (error) { return fail('InvalidSelector', 'Selector de comprobación inválido: ' + String(error.message).slice(0, 250)); }
  if (continuation.some(element => !continuationControl(element)))
    return fail('InvalidContinuationTarget', 'La continuación debe identificar botones o enlaces observados, no contenedores ni texto aislado.');
  const invalidMarkers = markers.filter(element => ['html', 'body', 'main', 'footer', 'header', 'nav'].includes(element.tagName.toLowerCase()) ||
    lineage(element).some(node => node.tagName.toLowerCase() === 'footer' || node.getAttribute('role') === 'contentinfo') ||
    ['main', 'banner', 'navigation', 'contentinfo'].includes(element.getAttribute('role')) ||
    anchors.some(anchor => contains(element, anchor)));
  const validMarkers = markers.filter(element => !invalidMarkers.includes(element) && inViewport(element) &&
    normalized(element.innerText || element.textContent));
  const visibleContinuation = continuation.filter(rendered);
  const disabled = element => element.matches(':disabled') || lineage(element).some(node => node.getAttribute('aria-disabled') === 'true');
  const disabledContinuation = visibleContinuation.filter(disabled);
  const enabledContinuation = visibleContinuation.filter(element => !disabled(element));
  const scroll = {ambiguous: scrollers.length !== 1, selector: null, document: false,
    scroll_top: 0, client_height: 0, scroll_height: 0, at_bottom: false, visible: false,
    candidates: scrollers.slice(0, 5).map(describe)};
  if (scrollers.length === 1) {
    const element = scrollers[0], isDocument = element === documentScroller;
    const height = isDocument ? window.innerHeight : element.clientHeight;
    Object.assign(scroll, {selector: isDocument ? null : localPath(element), document: isDocument,
      scroll_top: element.scrollTop, client_height: height, scroll_height: element.scrollHeight,
      visible: isDocument || inViewport(element),
      at_bottom: height > 0 && element.scrollTop + height >= element.scrollHeight - 2});
  }
  const visibleLoaders = loaders.filter(rendered);
  return {ok: true, data: {
    inspection_complete: true, page_url: location.href, base_uri: document.baseURI,
    document_time_origin: performance.timeOrigin,
    viewport: {width: window.innerWidth, height: window.innerHeight}, scroll,
    loading: {active: visibleLoaders.length > 0, count: visibleLoaders.length},
    continuation: {configured: Boolean(query.continuation_selector || query.continuation_text),
      matched_count: continuation.length, visible_count: visibleContinuation.length,
      enabled_count: enabledContinuation.length, disabled_count: disabledContinuation.length,
      disabled_in_viewport_count: disabledContinuation.filter(inViewport).length},
    end_marker: {configured: Boolean(query.end_selector), matched_count: markers.length,
      invalid_count: invalidMarkers.length, visible_count: validMarkers.length,
      text: validMarkers.length === 1 ? normalized(validMarkers[0].innerText || validMarkers[0].textContent).slice(0, 250) : null}
  }};
})(__END_QUERY__)
