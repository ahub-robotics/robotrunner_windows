// Fixed read-only observation for an explicitly protected workflow document.
(function (query) {
  const fail = (error) => ({ok: false, error});
  if (window !== window.top) return fail('Cannot certify the protected main document from an iframe');
  const roots = [document];
  let visited = 0;
  for (let index = 0; index < roots.length; index++) {
    for (const node of roots[index].querySelectorAll('*')) {
      if (++visited > 100000) return fail('Document exceeds the state inspection limit');
      if (/^(IFRAME|FRAME)$/.test(node.tagName)) return fail('Frame context cannot be certified for state protection');
      if (node.shadowRoot) roots.push(node.shadowRoot);
    }
  }
  const checks = [];
  for (const check of query.checks) {
    const matches = [];
    try { for (const root of roots) matches.push(...root.querySelectorAll(check.selector)); }
    catch (_) { return fail('Invalid CSS selector in state check'); }
    if (matches.length !== 1) {
      // Ambiguous or missing element: reported per check, never certified.
      checks.push({passed: false, unresolved: true,
        actual: {selector: check.selector, matches: matches.length,
                 error: 'State check must resolve exactly one element'}});
      continue;
    }
    const node = matches[0];
    const actual = {selector: check.selector};
    let passed = true;
    if ('text' in check) {
      actual.text = (node.textContent || '').trim();
      passed = passed && actual.text === check.text;
    }
    if ('attribute' in check) {
      actual.attribute = check.attribute;
      actual.value = node.getAttribute(check.attribute);
      passed = passed && actual.value === check.value;
    }
    if ('visible' in check) {
      const style = getComputedStyle(node);
      actual.visible = node.getClientRects().length > 0 && style.display !== 'none' &&
        style.visibility !== 'hidden' && style.visibility !== 'collapse';
      passed = passed && actual.visible === check.visible;
    }
    checks.push({passed, actual});
  }
  const result = {ok: true, inspection_complete: true, document_url: location.href,
    time_origin: performance.timeOrigin, checks, conditions_match: checks.every(item => item.passed)};
  if (JSON.stringify(result).length > query.max_result_chars) return fail('State observation exceeds output budget');
  return result;
})(__STATE_GUARD_QUERY__)
