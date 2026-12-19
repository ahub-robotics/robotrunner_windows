/* Fases del robot contadas para una persona: qué hará (paso a paso), resumen de una ejecución,
 * batería de pruebas y entrada a publicación. Solo dibuja HTML; app.js pone los datos y los clics. */
(function () {
  const esc = Flow.esc;
  const ICON = {
    browser: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
    scraper: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
    excel: '<rect x="4" y="4" width="16" height="16" rx="2"/><path d="M4 10h16M4 15h16M10 4v16"/>',
    transform: '<path d="M4 7h10M4 12h16M4 17h7"/><path d="M17 4l3 3-3 3"/>',
    system: '<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4"/>',
    document: '<path d="M6 3h8l4 4v14H6z"/><path d="M9 12h6M9 16h6"/>',
    mail: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 7l9 6 9-6"/>',
    database: '<ellipse cx="12" cy="6" rx="7" ry="3"/><path d="M5 6v12c0 1.7 3.1 3 7 3s7-1.3 7-3V6M5 12c0 1.7 3.1 3 7 3s7-1.3 7-3"/>',
    console: '<rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><path d="M7 7.5h.01M7 16.5h.01"/>',
    desktop: '<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>',
    human: '<circle cx="12" cy="8" r="4"/><path d="M4 21c1.5-4 4.5-6 8-6s6.5 2 8 6"/>',
    event_wait: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    loop: '<path d="M17 2l3 3-3 3"/><path d="M4 11V9a4 4 0 0 1 4-4h12M7 22l-3-3 3-3"/><path d="M20 13v2a4 4 0 0 1-4 4H4"/>',
    conditional: '<path d="M12 3l9 9-9 9-9-9z"/>',
  };
  const WHERE = {
    browser: "En la web", scraper: "Extracción web", excel: "En Excel", transform: "Cálculo automático",
    system: "En el ordenador", document: "Documentos", mail: "Correo", database: "Base de datos",
    console: "Robot Console", desktop: "Aplicación de escritorio",
  };
  const AGENT = {
    browser: "Navegador", scraper: "Scraper", excel: "Excel", transform: "Transformación (sin IA)",
    system: "Sistema", document: "Documentos", mail: "Correo", database: "Base de datos",
    console: "Robot Console", desktop: "Escritorio", captcha_solver: "Captchas", planner: "Planificador", recon: "Reconocimiento",
  };
  const MODE = { design: "Diseño", none: "Sin IA", tiny: "IA mínima", cheap: "IA muy barata", small: "IA económica", large: "IA potente" };
  const MODEL = { none: "sin modelo", tiny: "qwen4-35b-a3b", cheap: "deepseek-v4.1-flash", small: "gpt-6-luna", large: "gpt-6-sol" };
  const ORDER = ["none", "tiny", "cheap", "small", "large"];  // de más barato a más caro

  const icon = (key, cls = "") => `<span class="pic ${cls}" aria-hidden="true"><svg viewBox="0 0 24 24">${ICON[key] || ICON.system}</svg></span>`;
  const usd = v => v == null ? "—" : (Number(v) > 0 && Number(v) < 0.01 ? "<0,01" : Number(v).toFixed(2).replace(".", ",")) + " USD";
  const secs = s => s == null ? "—" : s < 90 ? Math.round(s) + " s" : s < 5400 ? Math.round(s / 60) + " min" : (s / 3600).toFixed(1).replace(".", ",") + " h";
  const num = n => Number(n || 0).toLocaleString("es-ES");
  const when = ts => ts ? new Date(ts * 1000).toLocaleString("es-ES", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "";
  function sentence(text, max = 170) {
    const t = String(text || "").replace(/\s+/g, " ").trim();
    const first = (t.match(/^.*?[.;](\s|$)/) || [t])[0].trim();
    const s = first.length >= 25 ? first : t;
    return s.length > max ? s.slice(0, max - 1).trimEnd() + "…" : s;
  }
  function sites(text) {
    const found = new Set();
    for (const m of String(text || "").matchAll(/https?:\/\/([^\s/'"),]+)/g)) found.add(m[1].replace(/^www\./, ""));
    for (const m of String(text || "").matchAll(/\b([a-z0-9-]+\.(?:com|net|es|org|io|app))\b/gi)) found.add(m[1].toLowerCase().replace(/^www\./, ""));
    return [...found].slice(0, 3);
  }
  function files(text) {
    return [...new Set([...String(text || "").matchAll(/([\w.-]+\.(?:xlsx|xls|csv|pdf|docx|json))\b/gi)].map(m => m[1]))].slice(0, 3);
  }

  // ------------------------------------------------------------ Qué hará (paso a paso)
  function counter(plan) {
    let n = 0;
    const ids = {};
    (function walk(tasks) {
      for (const t of tasks || []) {
        if (t.kind === "loop") { walk(t.get_transactions); walk(t.body); }
        else if (t.kind === "conditional") { (t.cases || []).forEach(c => walk(c.tasks)); if (t.default_case) walk(t.default_case.tasks); }
        else ids[t.id] = ++n;
      }
    })(plan.tasks);
    return ids;
  }
  function liveMark(id, live) {
    const t = live && live.tasks[id];
    if (!t) return "";
    const map = { running: ["run", "En marcha"], done: ["ok", "Hecho"], error: ["bad", "Falló"], retry: ["warn", "Reintentando"], waiting: ["warn", "Esperándote"] };
    const [cls, label] = map[t.status] || ["", ""];
    return cls ? `<span class="mark ${cls}">${label}${t.ends > 1 ? " · " + t.ends + " veces" : ""}</span>` : "";
  }
  function stepHtml(t, n, live) {
    if (t.kind === "human") {
      return `<li class="sstep human" data-id="${esc(t.id)}"><span class="num">${n}</span>${icon("human", "amber")}<div class="body">
        <b>${esc(t.title)}</b><span class="what">Te lo pedirá a ti${t.channel && t.channel !== "terminal" ? " por " + esc(t.channel) : " aquí y en Validaciones"}: ${esc(sentence(t.instructions))}</span></div>
        <span class="tag you">Tú</span>${liveMark(t.id, live)}</li>`;
    }
    if (t.kind === "event_wait") {
      return `<li class="sstep evt" data-id="${esc(t.id)}"><span class="num">${n}</span>${icon("event_wait", "purple")}<div class="body">
        <b>${esc(t.title)}</b><span class="what">Espera a que ocurra algo antes de seguir.</span></div><span class="tag evt">Espera</span>${liveMark(t.id, live)}</li>`;
    }
    const recorded = !!(live && live.recorded && live.recorded.includes(t.id)) || (RECORDED.has(t.id));
    const noai = t.agent === "transform" || recorded;
    const where = WHERE[t.agent] || t.agent;
    const chips = [...sites(t.instructions).map(s => `<span class="chip">${esc(s)}</span>`), ...files(t.instructions).map(f => `<span class="chip file">${esc(f)}</span>`)].join("");
    return `<li class="sstep ${noai ? "noai" : "ai"}" data-id="${esc(t.id)}"><span class="num">${n}</span>${icon(t.agent, noai ? "green" : "blue")}<div class="body">
      <span class="where">${esc(where)}</span><b>${esc(t.title)}</b>
      ${t.expected_results ? `<span class="what">Resultado: ${esc(sentence(t.expected_results))}</span>` : ""}
      ${chips ? `<span class="chips">${chips}</span>` : ""}</div>
      <span class="tag ${noai ? "noai" : "ai"}" ${recorded ? 'title="Grabado de una ejecución buena: se repite sin modelo; la IA solo entra si algo no encaja"' : ""}>${recorded ? "Grabado" : noai ? "Sin IA" : "Con IA"}</span>${liveMark(t.id, live)}</li>`;
  }
  let RECORDED = new Set();
  function list(tasks, nums, live) {
    return `<ol class="story">${(tasks || []).map(t => {
      if (t.kind === "loop") {
        const l = live && live.loops[t.id];
        const prog = l ? `<span class="mark run">${l.done} de ${l.total ?? "?"}${l.failed ? " · " + l.failed + " con fallo" : ""}</span>` : "";
        return `<li class="sgroup loop"><div class="ghead" data-id="${esc(t.id)}">${icon("loop", "blue")}<div><b>Repite para cada ${esc(t.item_name)}</b>
          <span class="what">${esc(t.title)}${t.max_items ? ` · como máximo ${t.max_items}` : ""}</span></div>${prog}</div>
          ${(t.get_transactions || []).length ? `<div class="gsub">Primero obtiene la lista</div>${list(t.get_transactions, nums, live)}<div class="gsub">Después, con cada ${esc(t.item_name)}:</div>` : ""}
          ${list(t.body, nums, live)}</li>`;
      }
      if (t.kind === "conditional") {
        const caseText = v => t.mode === "if" ? (v === true ? "Si se cumple" : v === false ? "Si no se cumple" : "Si vale " + JSON.stringify(v)) : "Si es " + Flow.caseLabel(t, v).replace(/^= /, "");
        const cases = (t.cases || []).map(c => `<div class="gsub">${esc(caseText(c.value))}:</div>${(c.tasks || []).length ? list(c.tasks, nums, live) : '<div class="none">No hace nada más.</div>'}`).join("");
        const def = t.default_case ? `<div class="gsub">En otro caso:</div>${(t.default_case.tasks || []).length ? list(t.default_case.tasks, nums, live) : '<div class="none">No hace nada más.</div>'}` : "";
        return `<li class="sgroup cond"><div class="ghead" data-id="${esc(t.id)}">${icon("conditional", "amber")}<div><b>Decide: ${esc(t.title)}</b>
          </div></div>${cases}${def}</li>`;
      }
      return stepHtml(t, nums[t.id], live);
    }).join("")}</ol>`;
  }
  function story(plan, live, stats) {
    if (!plan) return `<div class="pad"><div class="empty">Todavía no hay plan. En cuanto lo tenga verás aquí, paso a paso, qué hará el robot.</div></div>`;
    const s = stats || {};
    RECORDED = new Set(s.recorded || []);
    const ai = (s.steps || 0) - (s.without_ai || 0);
    const last = (function lastTask(tasks) { const t = (tasks || [])[tasks.length - 1]; return t && t.kind === "loop" ? t : t; })(plan.tasks || []);
    return `<div class="storywrap">
      <div class="goal"><span class="lbl">Lo que conseguirá</span><p>${esc(plan.objective || "")}</p>
        <div class="row small">${s.steps ? `<span><b>${s.steps}</b> pasos</span><span class="dot">·</span><span><b>${ai}</b> con IA</span><span class="dot">·</span><span><b>${s.without_ai || 0}</b> sin IA</span>` : ""}
        ${s.loops ? `<span class="dot">·</span><span><b>${s.loops}</b> repeticiones</span>` : ""}${s.human ? `<span class="dot">·</span><span><b>${s.human}</b> te preguntará</span>` : ""}</div></div>
      ${(plan.blockers || []).length ? `<div class="warnbox"><b>Antes de empezar he visto esto:</b><br>${plan.blockers.map(esc).join("<br>")}</div>` : ""}
      ${list(plan.tasks, counter(plan), live)}
      ${last && last.expected_results ? `<div class="finish">${icon("system", "green")}<div><span class="lbl">Al terminar tendrás</span><div>${esc(sentence(last.expected_results, 260))}</div></div></div>` : ""}
      <p class="small muted">«Con IA» quiere decir que un modelo decide en ese paso; «Sin IA», que se ejecuta siempre igual con un programa; «Grabado», que se repite tal como salió bien sin modelo (la IA solo entra si algo no encaja). Pulsa un paso para ver el detalle técnico.</p>
    </div>`;
  }

  // ------------------------------------------------------------ Resumen de una ejecución
  function bars(rows, value, label, extra) {
    const max = Math.max(1, ...rows.map(value));
    return rows.map(r => `<div class="bar"><span class="bl">${label(r)}</span><span class="bt"><i style="width:${Math.max(3, Math.round(100 * value(r) / max))}%"></i></span><span class="bv">${extra(r)}</span></div>`).join("");
  }
  function toolName(name) {
    return String(name || "").replace(/^(browser|excel|system|mail|database|console|desktop|document|scraper|captcha)_/, "").replace(/_/g, " ");
  }
  // ------------------------------------------------------------ Resultado de la ejecución
  const size = b => b < 1024 ? b + " B" : b < 1048576 ? Math.round(b / 1024) + " KB" : (b / 1048576).toFixed(1).replace(".", ",") + " MB";
  const FILE_KIND = { xlsx: "Excel", xlsm: "Excel", xls: "Excel", csv: "CSV", tsv: "CSV", json: "JSON", pdf: "PDF", docx: "Word", html: "HTML", txt: "Texto", md: "Texto", xml: "XML" };
  function parse(v) {
    if (typeof v !== "string") return v;
    try { return JSON.parse(v); } catch { return v; }
  }
  const cell = v => v == null ? "" : typeof v === "number" ? v.toLocaleString("es-ES", { maximumFractionDigits: 2 }) : typeof v === "object" ? JSON.stringify(v) : String(v);
  function table(rows, max = 50) {
    const cols = [...new Set(rows.slice(0, 200).flatMap(r => Object.keys(r)))].slice(0, 12);
    return `<div class="tscroll"><table class="tbl data"><thead><tr>${cols.map(c => `<th>${esc(c)}</th>`).join("")}</tr></thead><tbody>${rows.slice(0, max).map(r =>
      `<tr>${cols.map(c => `<td>${esc(cell(r[c]))}</td>`).join("")}</tr>`).join("")}</tbody></table></div>${rows.length > max ? `<div class="small muted">Se muestran ${max} de ${rows.length} filas.</div>` : ""}`;
  }
  // Datos finales: listas de objetos como tabla, objetos simples como ficha, lo demás como texto.
  function value(v, depth = 0) {
    v = parse(v);
    if (Array.isArray(v) && v.length && v.every(x => x && typeof x === "object" && !Array.isArray(x))) return table(v);
    if (v && typeof v === "object" && !Array.isArray(v)) {
      const entries = Object.entries(v);
      if (depth < 2 && entries.some(([, x]) => x && typeof x === "object")) {
        return entries.map(([k, x]) => `<div class="okey"><span class="lbl">${esc(k)}</span>${value(x, depth + 1)}</div>`).join("");
      }
      return `<table class="tbl vdata"><tbody>${entries.map(([k, x]) => `<tr><th>${esc(k)}</th><td>${esc(cell(x))}</td></tr>`).join("")}</tbody></table>`;
    }
    return `<pre class="oval">${esc(typeof v === "string" ? v : JSON.stringify(v, null, 1))}</pre>`;
  }
  function results(s) {
    const files = s.files || [];
    const outs = Object.entries(s.outputs || {});
    if (!files.length && !outs.length) return s.status === "running" ? "" : `<section class="result"><h3>Resultado</h3><div class="small muted">Esta ejecución no dejó archivos ni datos finales.</div></section>`;
    return `<section class="result"><h3>Resultado</h3>
      ${files.length ? `<div class="files">${files.map(f => `<div class="file"><span class="fk">${esc(FILE_KIND[f.kind] || f.kind.toUpperCase())}</span>
        <div class="grow"><b>${esc(f.name)}</b><div class="small muted" title="${esc(f.path)}">${esc(f.path.replace(/\/[^/]+$/, ""))} · ${size(f.size)}</div></div>
        ${["xlsx", "xlsm", "csv", "tsv", "json", "txt", "md", "xml", "html"].includes(f.kind) ? `<button class="btn" data-file="${esc(f.path)}" data-filerun="${esc(s.run_id)}">Ver</button>` : ""}
        <a class="btn o" href="${esc(fileUrl(s, f.path, true))}">Descargar</a></div>`).join("")}</div>` : ""}
      ${outs.length ? `<details class="outs" ${files.length ? "" : "open"}><summary>Datos finales del robot (${outs.length})</summary>${outs.map(([k, v]) => `<div class="okey"><span class="lbl">${esc(k)}</span>${value(v)}</div>`).join("")}</details>` : ""}
    </section>`;
  }
  function fileUrl(s, path, download) {
    return `/api/jobs/${encodeURIComponent(s.job_id || "")}/runs/${encodeURIComponent(s.run_id)}/file?path=${encodeURIComponent(path)}${download ? "&download=1" : ""}`;
  }
  function filePreview(p) {
    if (p.type === "table") {
      return `${p.sheets.length > 1 ? `<div class="subtabs">${p.sheets.map((sh, i) => `<button class="opt ${i ? "" : "pri"}" data-sheet="${i}">${esc(sh.name)} (${sh.total_rows})</button>`).join("")}</div>` : ""}
        ${p.sheets.map((sh, i) => `<div class="sheet" data-sheetbox="${i}" ${i ? "hidden" : ""}><div class="small muted">${sh.total_rows} fila${sh.total_rows === 1 ? "" : "s"}${sh.rows.length < sh.total_rows ? ` · se muestran ${sh.rows.length}` : ""}</div>
          <div class="tscroll big"><table class="tbl data"><thead><tr>${sh.header.map(h => `<th>${esc(cell(h))}</th>`).join("")}</tr></thead>
          <tbody>${sh.rows.map(r => `<tr>${sh.header.map((_, j) => `<td>${/^https?:\/\//.test(String(r[j] || "")) ? `<a href="${esc(r[j])}" target="_blank" rel="noopener">${esc(String(r[j]).replace(/^https?:\/\/(www\.)?/, "").slice(0, 60))}…</a>` : esc(cell(r[j]))}</td>`).join("")}</tr>`).join("")}</tbody></table></div></div>`).join("")}`;
    }
    if (p.type === "text") return `<pre class="oval big">${esc(p.text)}</pre>${p.truncated ? '<div class="small muted">Recortado.</div>' : ""}`;
    if (p.type === "error") return `<div class="small err">${esc(p.message)}</div>`;
    return `<div class="small muted">Este tipo de archivo no tiene vista previa: descárgalo para abrirlo.</div>`;
  }

  function summary(s, opts = {}) {
    if (!s) return `<div class="pad muted">Cargando el resumen…</div>`;
    const agents = (s.agents || []).filter(a => a.llm_calls || a.tool_calls);
    const tools = s.tools || [];
    const okSteps = (s.steps || []).filter(x => x.runs > 0).length;
    const title = s.phase === "test" ? `Prueba · ${MODE[s.mode] || ""}: ${s.status === "completed" ? "funcionó de principio a fin" : s.status === "running" ? "en marcha" : "no terminó"}` : s.status === "completed" ? (opts.first ? "Primera ejecución completa de principio a fin" : "Ejecución completa de principio a fin")
      : s.status === "running" ? "Ejecución en marcha" : "Ejecución que no terminó";
    return `<div class="summary">
      <div class="shead ${s.status === "completed" ? "ok" : s.status === "running" ? "" : "bad"}"><b>${esc(title)}</b>
        ${s.attempts_before && s.phase !== "test" ? `<span class="small">Antes hubo ${s.attempts_before} ejecucion${s.attempts_before === 1 ? "" : "es"} de diseño${s.failed_before ? `; ${s.failed_before} fallaron` : ""}. Están en la pestaña Ejecuciones.</span>` : ""}</div>
      ${results(s)}
      <div class="kpis">
        <div class="kpi"><b>${secs(s.duration_s)}</b><span>duración</span></div>
        <div class="kpi"><b>${usd(s.cost_usd)}</b><span>coste de IA</span></div>
        <div class="kpi"><b>${num(s.llm_calls)}</b><span>llamadas a la IA</span></div>
        <div class="kpi"><b>${num(Math.round((s.input_tokens + s.output_tokens) / 1000))} k</b><span>tokens</span></div>
        <div class="kpi"><b>${num(s.tool_calls)}</b><span>acciones con herramientas</span></div>
      </div>
      <section><h3>Qué ha hecho, paso a paso</h3><ol class="done">${(s.steps || []).map(x => `<li class="${x.runs ? "ok" : x.errors ? "bad" : ""}">
        <span class="ico">${x.runs ? "✓" : x.errors ? "!" : "·"}</span><div class="grow"><b>${esc(x.title)}</b>
        <span class="small muted">${x.kind === "loop" ? `Repetido ${x.iterations ?? "?"} veces` : x.kind === "conditional" ? esc(x.result || "Decisión") : `${esc(AGENT[x.agent] || x.agent || "")} · ${secs(x.duration_s)}${x.runs > 1 ? ` · ${x.runs} veces` : ""}${x.llm_calls ? ` · ${x.llm_calls} llamadas a la IA` : x.agent === "transform" ? " · sin IA" : ""}${x.errors ? ` · ${x.errors} reintento${x.errors === 1 ? "" : "s"}` : ""}`}</span>
        ${x.result && x.kind === "simple" ? `<details><summary>Resultado</summary><code>${esc(x.result)}</code></details>` : ""}
        ${!x.runs && x.error ? `<div class="small err">${esc(x.error)}</div>` : ""}</div></li>`).join("")}</ol>
        <div class="small muted">${okSteps} de ${(s.steps || []).length} pasos terminados.</div></section>
      <div class="two">
        <section><h3>Agentes que han intervenido</h3>${agents.length ? bars(agents, a => a.llm_calls + a.tool_calls,
          a => esc(AGENT[a.agent] || a.agent), a => `${a.llm_calls} IA · ${a.tool_calls} acc. · ${usd(a.cost_usd)}`) : '<div class="small muted">Ninguno usó IA.</div>'}
          ${(s.models || []).length ? `<div class="small muted" style="margin-top:6px">Modelos: ${s.models.map(m => esc(m.replace(/^[^/]+\//, ""))).join(", ")}</div>` : ""}</section>
        <section><h3>Herramientas usadas</h3><div class="tools">${tools.slice(0, 24).map(t => `<span class="chip" title="${esc(t.name)}">${esc(toolName(t.name))} <b>×${t.calls}</b>${t.errors ? ` <em>${t.errors} con error</em>` : ""}</span>`).join("") || '<span class="small muted">Ninguna.</span>'}</div></section>
      </div>
      ${opts.footer || ""}
    </div>`;
  }

  // ------------------------------------------------------------ Pruebas
  const BATTERY = [
    { id: "repeat1", mode: "small", title: "Repetir tal cual", help: "¿Vuelve a funcionar de principio a fin, igual que en diseño?", need: 1 },
    { id: "repeat2", mode: "small", title: "Repetir otra vez", help: "Dos ejecuciones buenas seguidas: así sabemos que no fue suerte.", need: 2 },
    { id: "cheap", mode: "cheap", title: "Con una IA más barata", help: "Cuesta la mitad por token que la económica. El coste real por ejecución lo verás en la comparación.", need: 1 },
    { id: "tiny", mode: "tiny", title: "Con la IA más barata", help: "Cuesta 4 veces menos por token. Es la más pequeña: puede fallar en pasos difíciles o necesitar más tokens.", need: 1 },
    { id: "none", mode: "none", title: "Sin IA", help: "El objetivo: que las ejecuciones normales no gasten tokens.", need: 1 },
    { id: "large", mode: "large", title: "Con la IA potente (solo si falla)", help: "20 veces más cara. Úsala solo si las demás no funcionan, para saber si el problema es la IA.", need: 1, optional: true },
  ];
  // Solo cuentan las pruebas del plan vigente: si el robot cambió, las anteriores eran de otro robot.
  function testRuns(job) { return (job.runs || []).filter(r => r.phase === "test" && (r.started_at || 0) >= (job.plan_at || 0)); }
  function oldTestRuns(job) { return (job.runs || []).filter(r => r.phase === "test" && (r.started_at || 0) < (job.plan_at || 0)); }
  function testView(job, stats, live, busy) {
    const runs = testRuns(job);
    const byMode = m => runs.filter(r => r.mode === m);
    const passed = m => byMode(m).filter(r => r.status === "completed").length;
    const rec = job.recording || {};
    const ai = rec.total ? rec.total - rec.recorded - (rec.not_run || 0) : (stats.steps || 0) - (stats.without_ai || 0);
    const noaiReady = rec.total ? !!rec.complete : stats.steps > 0 && ai === 0;
    const running = runs.find(r => !r.status);
    const rows = BATTERY.map((b, i) => {
      const done = passed(b.mode) >= b.need;
      const tried = byMode(b.mode).length;
      const failed = !done && tried >= b.need && byMode(b.mode).slice(-1)[0].status && byMode(b.mode).slice(-1)[0].status !== "completed";
      let state = done ? `<span class="mark ok">Superada</span>` : failed ? `<span class="mark bad">No superada</span>` : `<span class="mark">Pendiente</span>`;
      let action = `<button class="btn ${done ? "o" : ""}" data-test="${b.mode}" ${busy ? "disabled" : ""}>${done ? "Repetir" : "Lanzar"}</button>`;
      if (b.optional && !tried) {
        state = `<span class="mark">Opcional</span>`;
        action = `<button class="btn o" data-test="${b.mode}" ${busy ? "disabled" : ""}>Lanzar</button>`;
      }
      let help = esc(b.help);
      if (b.mode === "none" && !noaiReady) {
        state = `<span class="mark warn">Aún no</span>`;
        action = `<button class="btn o" disabled title="Hay pasos que todavía necesitan IA">Lanzar</button>`;
        help += ` <b>Todavía no se puede:</b> ${ai} de ${stats.steps} pasos necesitan IA. Grábalos arriba, en «Grabar para repetir sin IA».`;
      }
      return `<li class="trow"><span class="num">${i + 1}</span><div class="grow"><b>${esc(b.title)}</b> <span class="small muted">· ${MODE[b.mode]}${MODEL[b.mode] ? " (" + MODEL[b.mode] + ")" : ""}</span><div class="small">${help}</div></div>${state}${action}</li>`;
    }).join("");
    const counted = BATTERY.filter(b => !b.optional && !(b.mode === "none" && !noaiReady));
    const ok = counted.filter(b => passed(b.mode) >= b.need).length;
    const total = counted.length;
    const cost = m => { const r = byMode(m).filter(x => x.status === "completed"); return r.length ? r.reduce((a, x) => a + (x.cost_usd || 0), 0) / r.length : null; };
    const time = m => { const r = byMode(m).filter(x => x.status === "completed"); return r.length ? r.reduce((a, x) => a + (x.duration_s || 0), 0) / r.length : null; };
    const calls = m => { const r = byMode(m).filter(x => x.status === "completed"); return r.length ? Math.round(r.reduce((a, x) => a + (x.llm_calls || 0), 0) / r.length) : null; };
    const cmp = ORDER.filter(m => byMode(m).length).map(m => `<tr><td><b>${MODE[m]}</b><div class="small muted">${MODEL[m]}</div></td>
      <td>${passed(m)} de ${byMode(m).length}</td><td>${cost(m) == null ? "—" : usd(cost(m))}</td><td>${calls(m) == null ? "—" : num(calls(m))}</td><td>${secs(time(m))}</td></tr>`).join("");
    // La recomendación es la opción que ha funcionado con menor coste REAL medido por ejecución
    // (un modelo barato por token puede gastar más tokens); dos veces bien para darla por buena.
    const best = ORDER.filter(m => passed(m) >= 1 && (m !== "none" || noaiReady))
      .sort((a, b) => (cost(a) ?? 0) - (cost(b) ?? 0) || ORDER.indexOf(a) - ORDER.indexOf(b))[0];
    let advice = "Lanza la primera prueba: repite el robot tal cual lo dejaste en diseño.";
    if (best === "none") advice = "Recomendación: ejecutar sin IA. Funciona y no gasta tokens.";
    else if (best) {
      const label = `${MODE[best]} (${MODEL[best]})`;
      const saving = best !== "small" && cost("small") && cost(best) != null ? ` Cuesta ${usd(cost(best))} por ejecución frente a ${usd(cost("small"))} con la económica.` : cost(best) != null ? ` Unos ${usd(cost(best))} por ejecución.` : "";
      advice = passed(best) >= 2 ? `Recomendación: ${label}, la que ha funcionado gastando menos (${passed(best)} veces).${saving}`
        : `La que ha funcionado gastando menos es ${label}.${saving} Repítela una vez más para confirmar que no fue suerte.`;
      if (best === "large") advice += " Solo funciona con la IA potente: conviene revisar en Diseño qué falla con las demás.";
      const cheaperFailed = ORDER.slice(1, ORDER.indexOf(best)).filter(m => byMode(m).length && !passed(m));
      const pricier = ORDER.filter(m => m !== best && m !== "none" && passed(m) && ORDER.indexOf(m) < ORDER.indexOf(best));
      if (pricier.length) advice += ` Ojo: ${pricier.map(m => MODE[m].toLowerCase()).join(" y ")} es más barata por token, pero en este robot gastó más tokens y salió más cara.`;
      if (cheaperFailed.length) advice += ` Con ${cheaperFailed.map(m => MODE[m].toLowerCase()).join(" y ")} no funcionó.`;
    } else if (runs.length) advice = "Ninguna prueba ha salido bien todavía. Abre el resultado para ver dónde se para; si hay que cambiar el robot, vuelve a Diseño.";
    const ready = !!best && passed(best) >= 2;
    return `${recordCard(job, busy)}<div class="card pad tests">
        <div class="row"><h2 class="grow">Batería de pruebas</h2><span class="small muted">${ok} de ${total} superadas</span></div>
        <p class="muted" style="margin:6px 0 12px">Comprobamos que el robot funciona siempre, y con cuánta IA. Hazlas en orden; cada una se ejecuta en el Chrome del robot como en diseño. Si una falla, abre su resultado: verás dónde se paró. Si el robot te pide una validación con los mismos datos que ya respondiste, la prueba repite tu respuesta y no te vuelve a preguntar.</p>
        <div class="progress"><i style="width:${Math.round(100 * ok / Math.max(1, total))}%"></i></div>
        <ol class="battery">${rows}</ol>
      </div>
      ${running || busy ? `<div class="card pad"><div class="row"><h2 class="grow">Prueba en marcha</h2>${running ? `<span class="small muted">${MODE[running.mode] || ""}</span>` : ""}</div>${story(job.plan, live, stats)}</div>` : ""}
      <div class="card"><div class="pad" style="padding-bottom:0"><h2>Resultados</h2></div>
        ${runs.length ? `<table class="tbl"><thead><tr><th>#</th><th>Cuándo</th><th>Cómo</th><th>Resultado</th><th>Coste</th><th>Llamadas IA</th><th>Tiempo</th></tr></thead><tbody>
        ${runs.map((r, i) => `<tr class="click" data-runid="${esc(r.run_id)}"><td>${i + 1}</td><td class="small">${when(r.started_at)}</td><td>${MODE[r.mode] || r.mode}</td>
          <td>${r.status ? `<span class="st ${esc(r.status)}">${r.status === "completed" ? "Bien" : r.status === "aborted" ? "Detenida" : "Falló"}</span>${r.error ? `<div class="small muted">${esc(r.error.slice(0, 140))}</div>` : ""}` : `<span class="st running">En marcha</span>`}</td>
          <td>${usd(r.cost_usd)}</td><td>${r.llm_calls ?? "—"}</td><td>${secs(r.duration_s)}</td></tr>`).join("")}</tbody></table>`
        : `<div class="pad"><div class="empty">Aún no hay pruebas. Empieza por la primera de la batería.</div></div>`}
        ${oldTestRuns(job).length ? `<div class="pad small muted" style="padding-bottom:0">Hay ${oldTestRuns(job).length} prueba${oldTestRuns(job).length === 1 ? "" : "s"} de una versión anterior del robot; no cuentan para la batería.</div>` : ""}
        ${cmp ? `<div class="pad"><h3>Comparación</h3><table class="tbl"><thead><tr><th>Cómo</th><th>Bien</th><th>Coste medio</th><th>Llamadas IA</th><th>Tiempo medio</th></tr></thead><tbody>${cmp}</tbody></table></div>` : ""}
      </div>
      <div class="card pad advice ${ready ? "ok" : ""}"><b>${esc(advice)}</b>
        <div class="row" style="margin-top:10px"><span class="small muted grow">${ready ? "La batería mínima está superada." : "Para publicar hacen falta dos pruebas buenas con la misma opción."}</span>
        <button class="btn" data-phase="publish" ${ready ? "" : "disabled"}>Ir a publicación →</button></div></div>`;
  }

  // ------------------------------------------------------------ Grabar para repetir sin IA
  const REC_STATE = {
    recorded: ["ok", "Grabado"], needs_ai: ["warn", "Sigue con IA"], not_run: ["", "No se usó"], pending: ["", "Sin grabar"], changed: ["", "Cambió: grábalo otra vez"],
  };
  function recordCard(job, busy) {
    const r = job.recording;
    if (!r || !r.total) return "";
    const running = !!r.running;
    const left = r.total - r.recorded - (r.not_run || 0);
    const steps = r.steps.map(s => { const [cls, label] = REC_STATE[s.status] || ["", s.status];
      return `<li><span class="mark ${cls}">${label}</span><div class="grow"><b>${esc(s.title)}</b><span class="small muted"> · ${esc(WHERE[s.agent] || s.agent)}</span>
        ${s.reason ? `<div class="small muted">${esc(s.reason)}</div>` : ""}</div></li>`; }).join("");
    let note, can = !!r.source_run && !running;
    if (running) note = "Grabando… Convierto cada paso con IA en un programa y compruebo que repite exactamente lo que salió bien. Tarda unos minutos.";
    else if (!r.source_run) note = "Para grabar necesito una ejecución completa con IA del plan actual hecha a partir de hoy (las anteriores no guardaban todo lo necesario). Lanza «Repetir tal cual» y, cuando salga bien, pulsa Grabar.";
    else if (r.complete) note = "Todos los pasos con IA están grabados: ya puedes lanzar la prueba «Sin IA».";
    else note = `Grabaré la última ejecución buena (${when((job.runs || []).find(x => x.run_id === r.source_run)?.started_at)}). Cada paso grabado se repetirá sin modelo; si algo no encaja, la IA lo retoma.`;
    return `<div class="card pad record ${r.complete ? "ok" : ""}">
      <div class="row"><h2 class="grow">Grabar para repetir sin IA</h2><span class="small muted">${r.recorded} de ${r.total - (r.not_run || 0)} pasos con IA grabados${r.not_run ? ` · ${r.not_run} no se usó` : ""}</span></div>
      <p class="small" style="margin:6px 0 10px">${esc(note)}${r.error ? ` <span class="err">La última grabación falló: ${esc(r.error)}</span>` : ""}</p>
      <ul class="recsteps">${steps}</ul>
      <div class="row" style="margin-top:10px"><span class="small muted grow">${r.recorded_at ? `Grabado el ${when(r.recorded_at)}${r.cost_usd != null ? ` · costó ${usd(r.cost_usd)} una sola vez` : ""}.` : "Grabar usa la IA una sola vez por paso."}</span>
      <button class="btn ${left ? "" : "o"}" data-record ${can ? "" : "disabled"}>${running ? "Grabando…" : left ? "Grabar la última ejecución buena" : "Volver a grabar"}</button></div></div>`;
  }

  // ------------------------------------------------------------ Publicación (preparada)
  function publishView(job, stats) {
    const ai = (stats.steps || 0) - (stats.without_ai || 0);
    return `<div class="card pad publish"><h2>Publicación</h2>
      <p class="muted">Aquí el robot pasa a producción en Robot Console: elegirás la máquina y cuándo se ejecuta (a mano o con un horario).</p>
      <div class="flowline"><div><b>Ejecución normal</b><span>${ai ? `${stats.without_ai || 0} de ${stats.steps} pasos sin IA hoy` : "Sin IA: siempre igual"}</span></div><i>→</i>
        <div><b>Si un paso falla</b><span>entra la IA de respaldo para recuperarlo</span></div><i>→</i>
        <div><b>Si tampoco lo resuelve</b><span>se para y te avisa con lo que vio</span></div></div>
      <div class="row" style="margin-top:14px"><span class="small muted grow">Esta fase llega en el siguiente paso: la publicación y los horarios se harán con Robot Console.</span>
      <button class="btn" disabled>Publicar en Robot Console</button></div></div>`;
  }

  window.Phases = { story, summary, testView, publishView, filePreview, MODE, AGENT, when };
})();
