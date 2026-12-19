// Fixed control inspection in the current document and its open shadow roots.
// Inspection never focuses; only the range tool selects the guarded focus action.
(function (query) {
  const short = value => String(value || '').trim().slice(0, 500);
  const parent = element => element.parentElement || element.getRootNode().host || null;
  const ancestors = element => {
    const result = [];
    for (let node = element; node; node = parent(node)) result.push(node);
    return result;
  };
  const closest = (element, selector) => ancestors(element).find(node => node.matches(selector));
  const contains = (container, element) => ancestors(element).includes(container);
  const nearbyText = element => {
    let node = parent(element);
    for (let hops = 0; node && hops < 4; hops++, node = parent(node)) {
      if (typeof node.innerText === 'string' && node.innerText.trim()) return short(node.innerText);
    }
    return '';
  };
  const roots = [document];
  let visited = 0;
  for (let index = 0; index < roots.length; index++) {
    for (const node of roots[index].querySelectorAll('*')) {
      // Every open root has a host counted in this shared node budget. A
      // separate root cap rejects otherwise small component-based pages.
      if (++visited > 100000)
        return {ok: false, error_type: 'InspectionLimitExceeded', error: 'El documento supera el límite de inspección.'};
      if (node.shadowRoot) roots.push(node.shadowRoot);
    }
  }
  const activeElement = () => {
    let element = document.activeElement;
    while (element && element.shadowRoot && element.shadowRoot.activeElement)
      element = element.shadowRoot.activeElement;
    return element;
  };
  const rendered = element => element.isConnected && !ancestors(element).some(node => {
    const style = getComputedStyle(node);
    return node.hidden || node.hasAttribute('inert') || node.getAttribute('aria-hidden') === 'true' ||
      style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse' ||
      Number(style.opacity === undefined || style.opacity === '' ? 1 : style.opacity) === 0;
  });
  const renderedBox = element => {
    const box = element.getBoundingClientRect();
    return rendered(element) && element.getClientRects().length > 0 && box.width > 0 && box.height > 0;
  };
  const nativeRange = element => element instanceof HTMLInputElement && element.type === 'range';
  // Some dual ranges deliberately collapse the lower input's native track to
  // height zero. Accept it only against a rendered sibling track, never merely
  // because the hidden input has a value or can receive programmatic focus.
  const keyboardTrack = element => {
    const box = element.getBoundingClientRect();
    if (!nativeRange(element) || !rendered(element) || !element.parentElement ||
        getComputedStyle(element).pointerEvents !== 'none' || !element.getClientRects().length ||
        box.width <= 0 || box.height !== 0) return null;
    const tracks = Array.from(element.parentElement.children).filter(sibling => {
      if (sibling === element || !nativeRange(sibling) || !renderedBox(sibling) ||
          ['min', 'max', 'step'].some(name => sibling.getAttribute(name) !== element.getAttribute(name))) return false;
      const other = sibling.getBoundingClientRect();
      return Math.abs(box.x - other.x) <= 1 && Math.abs(box.width - other.width) <= 1 &&
        box.y >= other.y - 1 && box.y <= other.y + other.height + 1;
    });
    return tracks.length === 1 ? tracks[0] : null;
  };
  const visible = element => renderedBox(element) || Boolean(keyboardTrack(element));
  const viewport = {width: window.innerWidth, height: window.innerHeight};
  const inViewport = box => box.width > 0 && box.height > 0 &&
    box.x < viewport.width && box.y < viewport.height && box.x + box.width > 0 && box.y + box.height > 0;
  const describe = element => ({
    tag_name: element.tagName.toLowerCase(), id: element.id || null,
    input_type: element instanceof HTMLInputElement ? element.type : null,
    role: element.getAttribute('role'), name: short(element.getAttribute('aria-label') ||
      Array.from(element.labels || []).map(label => label.textContent).join(' ') ||
      element.getAttribute('name')), visible: visible(element)
  });
  const identity = (element, host = false) => {
    const result = {tag: element.tagName.toLowerCase()};
    for (const name of ['id', 'name', 'type', 'role', 'slot', ...(host ? ['aria-label'] : [])])
      result[name] = element.getAttribute(name);
    return result;
  };
  // CLI JSON roundtrips may reorder keys. These signatures contain primitive
  // fields, so compare their complete key sets and values rather than text.
  const sameIdentity = (actual, expected) => actual && expected &&
    typeof actual === 'object' && typeof expected === 'object' &&
    !Array.isArray(actual) && !Array.isArray(expected) &&
    Object.keys(actual).length === Object.keys(expected).length &&
    Object.entries(actual).every(([key, value]) =>
      Object.prototype.hasOwnProperty.call(expected, key) && expected[key] === value);
  const localSelector = (element, root) => {
    if (element.id && Array.from(root.querySelectorAll('[id]')).filter(node => node.id === element.id).length === 1)
      return '#' + CSS.escape(element.id);
    const parts = [];
    for (let node = element; node; node = node.parentElement) {
      const siblings = Array.from(node.parentElement ? node.parentElement.children : root.children)
        .filter(sibling => sibling.tagName === node.tagName);
      parts.unshift(node.tagName.toLowerCase() + ':nth-of-type(' + (siblings.indexOf(node) + 1) + ')');
    }
    return parts.join(' > ');
  };
  // Applications may update query/hash after every key. Those changes do not
  // replace the document; a navigation/reload changes its performance origin.
  const documentIdentity = () => {
    const url = new URL(location.href);
    return {origin: url.origin, pathname: url.pathname, time_origin: performance.timeOrigin};
  };
  const makeLocator = element => {
    const path = [];
    for (let node = element; node;) {
      const root = node.getRootNode();
      path.unshift({selector: localSelector(node, root), identity: identity(node, node !== element)});
      node = root.host || null;
    }
    return {document_url: location.href, document_identity: documentIdentity(), path};
  };
  let matches;
  try {
    if (query.locator) {
      const locator = query.locator;
      if (!sameIdentity(locator.document_identity, documentIdentity()) || !Array.isArray(locator.path) ||
          !locator.path.length || locator.path.length > 512)
        return {ok: false, error_type: 'ControlChanged', error: 'El documento o la ruta del componente cambió.'};
      let root = document;
      for (let index = 0; index < locator.path.length; index++) {
        const part = locator.path[index];
        matches = Array.from(root.querySelectorAll(part.selector));
        const host = index < locator.path.length - 1;
        if (matches.length !== 1 || !sameIdentity(identity(matches[0], host), part.identity) ||
            (host && !matches[0].shadowRoot))
          return {ok: false, error_type: 'ControlChanged', error: 'La identidad del componente o del control cambió.'};
        if (host) root = matches[0].shadowRoot;
      }
    } else {
      matches = roots.flatMap(root => query.id !== undefined
        ? Array.from(root.querySelectorAll('[id]')).filter(el => el.id === query.id)
        : Array.from(root.querySelectorAll(query.selector)));
      if (query.reference) {
        const observed = query.reference;
        const validBox = observed.box && ['x', 'y', 'width', 'height'].every(key =>
          Number.isFinite(observed.box[key])) && observed.box.width > 0 && observed.box.height >= 0;
        matches = validBox ? matches.filter(element => {
          const box = element.getBoundingClientRect();
          return (box.height > 0 || Boolean(keyboardTrack(element))) &&
            ['x', 'y', 'width', 'height'].every(key => Number.isFinite(box[key]) &&
              Math.abs(box[key] - observed.box[key]) <= 1) &&
            typeof element.value === 'string' && element.value === observed.value &&
            Object.entries(observed.attributes || {}).every(([name, value]) => element.getAttribute(name) === value);
        }) : [];
      }
    }
  } catch (error) {
    return {ok: false, error_type: 'InvalidSelector', error: String(error.message)};
  }
  if (matches.length !== 1) {
    return {ok: false, error_type: matches.length ? 'AmbiguousControl' : 'ControlNotFound',
      error: matches.length ? 'El selector no identifica un único control.' :
        'No se encontró el control en el documento actual.',
      count: matches.length, candidates: matches.slice(0, 5).map(describe)};
  }
  const element = matches[0];
  const tag = element.tagName.toLowerCase();
  const inputType = element instanceof HTMLInputElement ? element.type : null;
  const attributes = {};
  for (const name of ['id', 'name', 'type', 'min', 'max', 'step', 'value', 'role',
    'aria-label', 'aria-labelledby', 'aria-valuemin', 'aria-valuemax', 'aria-valuenow',
    'aria-valuetext', 'aria-disabled']) attributes[name] = element.getAttribute(name);
  const box = element.getBoundingClientRect();
  const keyboardTrackElement = keyboardTrack(element);
  const interactionBox = keyboardTrackElement ? keyboardTrackElement.getBoundingClientRect() : box;
  const in_viewport = inViewport(interactionBox);
  const center = {x: (Math.max(0, interactionBox.x) + Math.min(viewport.width, interactionBox.x + interactionBox.width)) / 2,
    y: (Math.max(0, interactionBox.y) + Math.min(viewport.height, interactionBox.y + interactionBox.height)) / 2};
  let hit = in_viewport ? document.elementFromPoint(center.x, center.y) : null;
  while (hit && hit.shadowRoot && typeof hit.shadowRoot.elementFromPoint === 'function') {
    const next = hit.shadowRoot.elementFromPoint(center.x, center.y);
    if (!next || next === hit) break;
    hit = next;
  }
  const covered = in_viewport && (!hit || !(contains(element, hit) || hit.control === element));
  const nativeModal = item => item.tagName.toLowerCase() === 'dialog' && item.matches(':modal');
  const modals = roots.flatMap(root => Array.from(root.querySelectorAll('dialog[open], [role="dialog"][aria-modal="true"]')))
    .filter(item => nativeModal(item) || item.getAttribute('aria-modal') === 'true' &&
      renderedBox(item) && inViewport(item.getBoundingClientRect()));
  const blockingModals = modals.filter(item => !contains(item, element));
  const modal = closest(element, 'dialog[open], [role="dialog"], [aria-modal="true"]');
  const result = {
    ok: true, inspection_complete: true, count: 1,
    selector: query.selector || (query.locator ? query.locator.path[query.locator.path.length - 1].selector : '#' + CSS.escape(query.id)),
    locator: makeLocator(element),
    ...describe(element), input_type: inputType,
    kind: tag === 'input' && inputType === 'range' ? 'native_range' :
      element.getAttribute('role') === 'slider' ? 'aria_slider' : tag,
    value: typeof element.value === 'string' ? element.value : null,
    text: short(element.textContent), attributes,
    enabled: !element.matches(':disabled') && !ancestors(element).some(node =>
      node.getAttribute('aria-disabled') === 'true' || node.hasAttribute('inert')),
    focused: activeElement() === element,
    pointer_events: getComputedStyle(element).pointerEvents,
    covered, covered_by: covered && hit ? describe(hit) : null,
    in_viewport, viewport,
    keyboard_only_native_range: Boolean(keyboardTrackElement),
    interaction_box: {x: interactionBox.x, y: interactionBox.y, width: interactionBox.width, height: interactionBox.height},
    box: {x: box.x, y: box.y, width: box.width, height: box.height},
    context: {scope: 'main_document_and_open_shadow_roots',
      document_url: location.href, in_iframe: window !== window.top,
      in_shadow_root: element.getRootNode() !== document,
      nearby_text: nearbyText(element),
      modal: modal ? describe(modal) : null,
      blocking_modal: blockingModals.length > 0,
      blocking_modals: blockingModals.slice(0, 5).map(item => {
        const bounds = item.getBoundingClientRect();
        return {...describe(item), modal_type: nativeModal(item) ? 'native_modal' : 'aria_modal',
          in_viewport: inViewport(bounds), box: {x: bounds.x, y: bounds.y, width: bounds.width, height: bounds.height}};
      }), blocking_modals_count: blockingModals.length},
    application_verified: false
  };
  if (result.kind === 'native_range') {
    const number = (raw, fallback) => raw !== null && raw !== '' && Number.isFinite(Number(raw))
      ? Number(raw) : fallback;
    const min = number(attributes.min, 0);
    const max = number(attributes.max, 100);
    const rawStep = number(attributes.step, 1);
    result.range = {min: String(min), max: String(max),
      step: attributes.step === 'any' ? 'any' : String(rawStep > 0 ? rawStep : 1),
      step_base: String(number(attributes.min, number(attributes.value, 0)))};
  }
  // Twin native thumbs may overlap, or a pointer-events:none input may expose
  // its own track/ancestor. Neither case authorizes bypassing unrelated overlays.
  const twinRange = nativeRange(hit) && hit.parentElement === element.parentElement &&
    hit.getRootNode() === element.getRootNode();
  const ownTrack = Boolean(hit && result.pointer_events === 'none' && contains(hit, element));
  result.keyboard_adjustable_when_covered = Boolean(covered && result.kind === 'native_range' &&
    (twinRange || ownTrack) && !result.context.blocking_modal);
  result.obstruction_reason = !result.visible ? 'not_visible' : !in_viewport ? 'outside_viewport' :
    result.context.blocking_modal ? 'blocking_modal' : covered && !result.keyboard_adjustable_when_covered ? 'covered' : null;
  if (query.action === 'focus_native_range') {
    if (result.kind !== 'native_range' || !result.visible || !result.enabled || !result.in_viewport ||
        (result.covered && !result.keyboard_adjustable_when_covered) || result.context.blocking_modal)
      return {ok: false, error_type: 'ControlNotInteractable', error: 'El rango no admite foco seguro en el estado observado.'};
    element.focus();
    result.focused = activeElement() === element;
  }
  return result;
})(__CONTROL_QUERY__)
