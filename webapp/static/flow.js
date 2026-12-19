/* Flujograma del plan: secuencias, condiciones (rombo y ramas), bucles y esperas.
 * Se dibuja con HTML anidado (flex), así cualquier plan se coloca solo sin calcular coordenadas.
 * El estado en vivo (live) se deriva de los eventos del motor en app.js. */
(function () {
  const AGENT_NAMES = {
    browser: "Navegador", excel: "Excel", system: "Sistema", document: "Documentos", scraper: "Scraper",
    desktop: "Escritorio", console: "Robot Console", mail: "Correo", database: "Base de datos",
    transform: "Transformación",
  };
  const OPS = { eq: "=", ne: "≠", gt: ">", gte: "≥", lt: "<", lte: "≤", is_empty: "está vacío", is_not_empty: "no está vacío" };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  function ref(r) {
    if (r && typeof r === "object" && "key" in r) {
      const path = (r.path || "").replace(/^\//, "").replace(/\//g, ".");
      return (r.source === "item" ? "elemento " : "") + r.key + (path ? "." + path : "");
    }
    return JSON.stringify(r);
  }
  function condText(task) {
    if (task.mode === "switch") return "Según " + ref(task.selector);
    const c = task.condition || {};
    const parts = (c.predicates || []).map(p => {
      const op = OPS[p.operator] || p.operator;
      return ref(p.left) + " " + op + (/empty/.test(p.operator) ? "" : " " + ref(p.right));
    });
    return parts.join(c.mode === "any" ? " o " : " y ") || task.title || "Condición";
  }
  function caseLabel(task, value) {
    if (task.mode === "if") return value === true ? "Sí" : value === false ? "No" : "= " + JSON.stringify(value);
    return "= " + (typeof value === "string" ? value : JSON.stringify(value));
  }
  const key = v => JSON.stringify(v);

  function nodeClass(task) {
    if (task.kind === "human") return "human";
    if (task.kind === "event_wait") return "evt";
    return task.agent === "transform" ? "noai" : "ai";
  }
  function nodeKind(task) {
    if (task.kind === "human") return "Validación humana · " + esc(task.channel || "auto");
    if (task.kind === "event_wait") return "Espera de evento · " + esc(task.event_name || "");
    const name = AGENT_NAMES[task.agent] || task.agent;
    return esc(name) + (task.agent === "transform" ? " · sin IA" : " · IA");
  }
  function liveClass(id, live) {
    const t = live && live.tasks[id];
    if (!t) return "";
    return " st-" + t.status;
  }
  function badge(id, live) {
    const t = live && live.tasks[id];
    if (!t) return "";
    return { running: "…", done: "✓", error: "!", retry: "↻", waiting: "?" }[t.status] || "";
  }
  function counter(id, live) {
    const t = live && live.tasks[id];
    if (!t || t.ends < 2) return "";
    return `<span class="cnt">${t.ends} veces</span>`;
  }

  function seq(tasks, live, opts) {
    let html = '<div class="fseq">';
    (tasks || []).forEach((t, i) => {
      if (i > 0 || opts.leadConn) html += '<div class="fconn"></div>';
      html += task(t, live);
    });
    html += "</div>";
    return html;
  }

  function task(t, live) {
    if (t.kind === "conditional") return cond(t, live);
    if (t.kind === "loop") return loop(t, live);
    return `<button type="button" class="fnode ${nodeClass(t)}${liveClass(t.id, live)}" data-id="${esc(t.id)}" aria-label="${esc(t.title)}">
      <span class="s" aria-hidden="true">${badge(t.id, live)}</span>
      <span class="k">${nodeKind(t)}</span><span class="t">${esc(t.title)}</span>${counter(t.id, live)}</button>`;
  }

  function cond(t, live) {
    const picked = (live && live.branches[t.id]) || {};
    const branches = (t.cases || []).map(c => ({ label: caseLabel(t, c.value), tasks: c.tasks || [], k: key(c.value) }));
    if (t.default_case) branches.push({ label: "Otro caso", tasks: t.default_case.tasks || [], k: "__default__" });
    // Toda condición tiene un camino para lo no previsto: sin rama propia, sigue directo al punto de unión.
    else if (t.mode === "if" && !(t.cases || []).some(c => c.value === false)) branches.push({ label: "No", tasks: [], k: "__default__" });
    else if (t.mode !== "if") branches.push({ label: "Otro caso", tasks: [], k: "__default__" });
    let html = `<div class="fcond"><button type="button" class="fdiamond${liveClass(t.id, live)}" data-id="${esc(t.id)}" title="${esc(t.title)}"><span class="t">${esc(condText(t))}</span></button><div class="fbranches">`;
    branches.forEach(b => {
      const n = picked[b.k] || 0;
      html += `<div class="fbranch${n ? " picked" : ""}"><span class="fblabel">${esc(b.label)}${n ? " · " + n + "×" : ""}</span>`;
      // Cada rama baja hasta la línea de unión; una rama sin pasos es solo la línea.
      html += (b.tasks.length ? seq(b.tasks, live, {}) : "") + '<span class="ftail" aria-hidden="true"></span>';
      html += "</div>";
    });
    html += "</div></div>";
    return html;
  }

  function loop(t, live) {
    const l = live && live.loops[t.id];
    const it = l ? ` <span class="it">${l.done}/${l.total ?? "?"}${l.failed ? " · " + l.failed + " con fallo" : ""}</span>` : "";
    let html = `<div class="floop${liveClass(t.id, live)}"><button type="button" class="floophead" data-id="${esc(t.id)}">↻ Repetir por cada ${esc(t.item_name)} de ${esc(ref(t.collection))}${it}</button>`;
    if ((t.get_transactions || []).length) {
      html += '<div class="fsub">Obtener elementos</div>' + seq(t.get_transactions, live, {}) + '<div class="fsub">Para cada elemento</div>';
    }
    html += seq(t.body, live, {}) + "</div>";
    return html;
  }

  function render(container, plan, live) {
    if (!plan || !plan.tasks) {
      container.innerHTML = '<div class="empty">El flujograma aparecerá cuando el plan esté listo.</div>';
      return;
    }
    container.innerHTML = '<div class="fseq"><span class="fterm">Inicio</span><div class="fconn"></div>' +
      seq(plan.tasks, live, {}) + '<div class="fconn"></div><span class="fterm">Fin</span></div>';
    fixBranchLines(container);
  }

  /* La línea horizontal de cada abanico va del centro de la primera rama al de la última. */
  function fixBranchLines(root) {
    root.querySelectorAll(".fbranches").forEach(box => {
      const kids = [...box.children];
      if (kids.length < 2) { box.style.setProperty("--l", "50%"); box.style.setProperty("--r", "50%"); return; }
      const w = box.offsetWidth;
      const first = kids[0], last = kids[kids.length - 1];
      box.style.setProperty("--l", (first.offsetLeft + first.offsetWidth / 2) + "px");
      box.style.setProperty("--r", (w - last.offsetLeft - last.offsetWidth / 2) + "px");
    });
  }

  function find(plan, id) {
    let found = null;
    (function walk(tasks) {
      for (const t of tasks || []) {
        if (found) return;
        if (t.id === id) { found = t; return; }
        if (t.kind === "loop") { walk(t.get_transactions); walk(t.body); }
        if (t.kind === "conditional") { (t.cases || []).forEach(c => walk(c.tasks)); if (t.default_case) walk(t.default_case.tasks); }
      }
    })(plan && plan.tasks);
    return found;
  }

  window.Flow = { render, find, condText, caseLabel, ref, esc, AGENT_NAMES, fixBranchLines };
})();
