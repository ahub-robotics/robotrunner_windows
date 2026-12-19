/* Estudio RPA: robots por fases (Diseño → Pruebas → Publicación), ejecución en vivo, validaciones y recetas. */
(function () {
  const esc = Flow.esc;
  const $view = document.getElementById("view");
  const STATUS = {
    draft: "Borrador", queued: "En cola", planning: "Planificando", planned: "Plan listo", plan_failed: "Plan fallido",
    running: "Ejecutando", waiting: "Esperando validación", completed: "Completado", failed: "Fallido",
    blocked: "Bloqueado", aborted: "Detenido", scheduled: "Reintento programado",
  };
  const PHASE = { starting: "Arrancando…", recon: "Reconociendo las fuentes…", planning: "Generando el plan…",
    executing: "Ejecutando el flujo…", plan: "Preparando…", run: "Preparando la ejecución…", resume: "Reanudando…" };
  let page = { cleanup: () => {} };

  // ---------------------------------------------------------------- utilidades
  async function api(path, opts = {}) {
    const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts,
      body: opts.body ? JSON.stringify(opts.body) : undefined });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || res.statusText);
    return data;
  }
  function toast(text) {
    const t = document.getElementById("toast");
    t.textContent = text; t.hidden = false;
    clearTimeout(toast.timer); toast.timer = setTimeout(() => (t.hidden = true), 4500);
  }
  const st = s => `<span class="st ${esc(s)}">${esc(STATUS[s] || s)}</span>`;
  const when = ts => ts ? new Date(ts * 1000).toLocaleString("es-ES", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "";
  const hhmm = iso => { try { return new Date(iso).toLocaleTimeString("es-ES", { hour: "2-digit", minute: "2-digit", second: "2-digit" }); } catch { return ""; } };
  const usd = v => v == null ? "—" : (Number(v) < 0.01 && Number(v) > 0 ? "<0,01" : Number(v).toFixed(2).replace(".", ",")) + " USD";
  const secs = s => s == null ? "—" : s < 90 ? Math.round(s) + " s" : Math.round(s / 60) + " min";

  function setNav(name) {
    document.querySelectorAll(".nav").forEach(a => a.classList.toggle("on", a.dataset.nav === name));
  }

  async function refreshBadge() {
    try {
      const [v, h] = await Promise.all([api("/api/validations"), api("/api/health")]);
      const b = document.getElementById("val-badge");
      b.textContent = v.pending.length; b.hidden = !v.pending.length;
      const pill = document.getElementById("engine-pill");
      pill.className = "pill " + (h.active ? "busy" : "ok");
      pill.textContent = h.active ? "Motor ocupado" : "Motor libre";
    } catch {
      const pill = document.getElementById("engine-pill");
      pill.className = "pill err"; pill.textContent = "Sin conexión con el servidor";
    }
  }
  setInterval(refreshBadge, 4000); refreshBadge();

  // ---------------------------------------------------------------- router
  function route() {
    page.cleanup(); page = { cleanup: () => {} };
    closeDrawer();
    const parts = (location.hash || "#/robots").slice(2).split("/");
    if (parts[0] === "new") return viewNew();
    if (parts[0] === "job" && parts[1]) return viewJob(parts[1], parts[2] === "flow");
    if (parts[0] === "validations") return viewValidations();
    if (parts[0] === "recipes") return viewRecipes();
    if (parts[0] === "connections") return viewConnections();
    return viewRobots();
  }
  window.addEventListener("hashchange", route);

  // ---------------------------------------------------------------- Mis robots
  async function viewRobots() {
    setNav("robots");
    $view.innerHTML = `<div class="row"><h1 class="grow">Mis robots</h1><a class="btn" href="#/new">+ Crear robot</a></div><div class="card" id="list"><div class="pad muted">Cargando…</div></div>`;
    const draw = async () => {
      const jobs = await api("/api/jobs").catch(() => []);
      const box = document.getElementById("list");
      if (!box) return;
      if (!jobs.length) {
        box.innerHTML = `<div class="pad"><div class="empty">Aún no has creado robots desde la web.<br><br><a class="btn" href="#/new">Crear el primero</a></div></div>`;
        return;
      }
      box.innerHTML = `<table class="tbl"><thead><tr><th>Robot</th><th>Fase</th><th>Estado</th><th>Plan</th><th>Ejecuciones</th><th>Última actividad</th></tr></thead><tbody>${jobs.map(j => {
        const s = (j.meta && j.meta.stats) || {};
        const runs = (j.runs || []);
        const ok = runs.filter(r => r.status === "completed").length;
        return `<tr class="click" data-id="${esc(j.id)}"><td><a href="#/job/${esc(j.id)}"><b>${esc(j.title)}</b></a><div class="small muted">${esc((j.last_message || "").slice(0, 120))}</div></td>
          <td><span class="phase ${esc(j.phase || "design")}">${{ design: "Diseño", test: "Pruebas", publish: "Publicación" }[j.phase || "design"]}</span></td><td>${st(j.status)}</td><td class="small">${j.meta ? `${s.steps || 0} pasos · ${s.conditions || 0} cond. · ${s.loops || 0} bucles${j.meta.source === "recipe" ? " · receta" : ""}` : "—"}</td>
          <td class="small">${runs.length ? `${ok}/${runs.length} completadas` : "—"}</td><td class="small muted">${when(j.updated_at)}</td></tr>`;
      }).join("")}</tbody></table>`;
      box.querySelectorAll("tr.click").forEach(tr => tr.addEventListener("click", e => {
        if (e.target.tagName !== "A") location.hash = "#/job/" + tr.dataset.id;
      }));
    };
    await draw();
    const timer = setInterval(draw, 3000);
    page.cleanup = () => clearInterval(timer);
  }

  // ---------------------------------------------------------------- Crear robot
  function viewNew() {
    setNav("new");
    const examples = [
      "Ve a https://the-internet.herokuapp.com/dropdown, selecciona 'Option 2' y comprueba que queda seleccionada.",
      "Lee el Excel tests/fixtures/data/objetivos.xlsx y dime qué comerciales superan su objetivo; guarda el resultado en un CSV en el escritorio.",
      "Consulta la base de datos tests/fixtures/data/ventas.db, calcula el total pagado por cliente en noviembre y genera un informe PDF.",
    ];
    $view.innerHTML = `<div class="welcome card pad">
      <h1>Crear robot</h1>
      <p class="muted" style="margin:0">Cuéntame el proceso como se lo explicarías a una persona: de dónde salen los datos, qué hay que hacer con ellos y qué resultado esperas. Prepararé el plan y lo verás como flujograma antes de ejecutar nada.</p>
      <label><span class="lbl">Qué debe hacer el robot</span><textarea id="req" class="inp" placeholder="Ej.: entra en la web del reto, descarga cada factura, quédate con las vencidas, guárdalas en un CSV y súbelo."></textarea></label>
      <div class="row"><span class="small muted grow">Ctrl/⌘ + Enter para enviar. Planificar no ejecuta acciones: solo observa las fuentes.</span><button class="btn" id="go">Preparar plan</button></div>
      <div class="ex"><span class="lbl">Ejemplos</span>${examples.map(e => `<button type="button">${esc(e)}</button>`).join("")}</div></div>`;
    const req = document.getElementById("req");
    req.focus();
    document.querySelectorAll(".ex button").forEach(b => b.addEventListener("click", () => { req.value = b.textContent; req.focus(); }));
    const go = async () => {
      const text = req.value.trim();
      if (!text) return req.focus();
      document.getElementById("go").disabled = true;
      try {
        const job = await api("/api/jobs", { method: "POST", body: { text } });
        location.hash = "#/job/" + job.id;
      } catch (e) { toast(e.message); document.getElementById("go").disabled = false; }
    };
    document.getElementById("go").addEventListener("click", go);
    req.addEventListener("keydown", e => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) go(); });
  }

  // ---------------------------------------------------------------- Estado en vivo desde eventos
  function emptyLive() { return { tasks: {}, loops: {}, branches: {}, events: [], cost: 0 }; }
  function applyEvents(live, events) {
    for (const e of events) {
      const id = e.task_id;
      const t = id ? (live.tasks[id] = live.tasks[id] || { status: "pending", ends: 0, errors: 0 }) : null;
      switch (e.code) {
        case "TASK_START": t.status = "running"; t.started = e.timestamp; t.attempt = e.attempt; break;
        case "TASK_END": t.status = "done"; t.ends++; t.duration = e.duration_s; t.result = e.result; t.message = e.message; break;
        case "TASK_ERROR": t.status = "error"; t.errors++; t.error = e.message; break;
        case "TASK_RETRY": t.status = "retry"; break;
        case "WAIT_PREPARED": t.status = "waiting"; break;
        case "ITERATION_START": {
          const l = live.loops[id] = live.loops[id] || { done: 0, failed: 0 };
          l.total = e.total; l.index = e.index; if (t) t.status = "running"; break;
        }
        case "ITERATION_END": { const l = live.loops[id] = live.loops[id] || { done: 0, failed: 0 }; l.done++; break; }
        case "ITERATION_SKIPPED": { const l = live.loops[id] = live.loops[id] || { done: 0, failed: 0 }; l.failed++; break; }
        case "BRANCH_SELECTED": {
          const b = live.branches[id] = live.branches[id] || {};
          const k = e.is_default === true || e.is_default === "true" ? "__default__" : JSON.stringify(e.case);
          b[k] = (b[k] || 0) + 1; if (t) { t.status = "done"; t.ends++; } break;
        }
      }
      if (e.code !== "TOOL_END") live.events.push(e);
      else if (t) t.lastTool = e.name;
    }
    // Un bucle o condición abiertos cuando ya terminó el resto: cierra los "running" colgados al final.
    if (events.some(e => e.code === "WORKFLOW_END" || e.code === "WORKFLOW_ABORTED")) {
      Object.values(live.tasks).forEach(t => { if (t.status === "running") t.status = "done"; });
    }
    if (live.events.length > 1500) live.events = live.events.slice(-1500);
  }

  // ---------------------------------------------------------------- Robot: Diseño → Pruebas → Publicación
  function viewJob(id, big) {
    setNav("robots");
    let job = null, live = emptyLive(), tab = "story", detail = "events", zoom = 1, logText = "", ws = null, closed = false, sending = false;
    let view = null, summaryRun = null, lastPhase = null;
    const summaries = {};
    $view.innerHTML = `<div class="pad muted">Cargando…</div>`;
    const BUSY = ["queued", "planning", "running", "waiting", "scheduled"];
    const busyNow = () => BUSY.includes(job.status);
    const designRuns = () => (job.runs || []).filter(r => (r.phase || "design") === "design");
    const completedDesign = () => designRuns().filter(r => r.status === "completed");
    const stats = () => (job.meta && job.meta.stats) || {};

    function header() {
      const ph = job.phase || "design";
      const reached = { design: true, test: ph !== "design", publish: ph === "publish" || ph === "test" };
      const done = { design: ph !== "design", test: ph === "publish", publish: false };
      const steps = [["design", "Diseño"], ["test", "Pruebas"], ["publish", "Publicación"]].map(([p, label], i) =>
        `<button class="step ${view === p ? "on" : done[p] ? "done" : ""}" data-view="${p}" ${reached[p] ? "" : "disabled"}
          title="${p === "test" && !reached.test ? "Se abre cuando el robot funcione de principio a fin y lo pases a pruebas" : p === "publish" && !reached.publish ? "Después de las pruebas" : ""}">${done[p] ? "✓" : i + 1} · ${label}</button>`).join('<span class="arrow" aria-hidden="true">›</span>');
      return `<div class="card jobhead"><a href="#/robots">← Robots</a><h2 class="grow" style="min-width:200px">${esc(job.title)}</h2>
        <nav class="steps" aria-label="Fases del robot">${steps}</nav>${view === "design" || busyNow() ? st(job.status) : ""}${actions()}</div>`;
    }
    function actions() {
      const s = job.status;
      let h = "";
      if (BUSY.includes(s)) return `<button class="btn red" data-act="stop">${s === "queued" ? "Quitar de la cola" : s === "scheduled" ? "Cancelar reintento" : "Detener"}</button>`;
      if (view !== "design") return h;
      if (job.plan) h += `<button class="btn ${job.first_success ? "o" : "green"}" data-act="run">▶ Ejecutar${job.first_success ? " otra vez" : ""}</button>`;
      if (job.result && ["failed", "blocked", "waiting"].includes(job.result.status)) h += `<button class="btn o" data-act="resume">Reintentar donde falló</button>`;
      if (job.plan_validated && (job.phase || "design") === "design") h += `<button class="btn green" data-phase="test">Pasar a pruebas →</button>`;
      return h;
    }

    function msgHtml(m) {
      if (m.role === "user") return `<div class="me">${esc(m.text)}</div>`;
      let cls = "bot", extra = "";
      if (m.kind === "error") cls += " err";
      if (m.kind === "plan") {
        const s = m.stats || {};
        extra += `<div class="small" style="margin-top:6px"><b>${s.steps || 0}</b> pasos · <b>${(s.steps || 0) - (s.without_ai || 0)}</b> con IA · <b>${s.without_ai || 0}</b> sin IA${s.loops ? ` · <b>${s.loops}</b> repeticiones` : ""}${s.human ? ` · <b>${s.human}</b> te preguntará` : ""}</div>`;
        if ((m.blockers || []).length) extra += `<div class="small" style="margin-top:6px;color:#8a5a00"><b>Bloqueos detectados:</b><br>${m.blockers.map(esc).join("<br>")}</div>`;
        if (m.cost_usd) extra += `<div class="small muted">Coste de planificar: ${usd(m.cost_usd)}</div>`;
        if (isLastPlan(m)) extra += `<div class="opts"><button class="opt" data-tab-go="story">Ver qué hará</button><button class="opt pri" data-act="run">▶ Ejecutar ahora</button><button class="opt" data-act="focus">Quiero cambiar algo</button></div>`;
      }
      if (m.kind === "result") {
        cls += m.status === "completed" ? " ok" : m.status === "aborted" ? "" : " err";
        extra += `<div class="small muted" style="margin-top:4px">${secs(m.duration_s)} · ${usd(m.cost_usd)}</div>`;
        const outs = Object.entries(m.outputs || {});
        if (m.run_id && m.status !== "aborted") extra += `<div class="opts"><button class="opt" data-sum="${esc(m.run_id)}">Ver resultado y resumen</button></div>`;
        if (m.failure && isLast(m) && !busyNow()) {
          extra += `<div class="opts" style="flex-direction:column;align-items:stretch">${m.failure.options.map((o, i) =>
            `<button class="opt${i === 0 ? " pri" : ""}" data-act="${esc(o.act)}" title="${esc(o.help)}" style="text-align:left;border-radius:10px"><b>${esc(o.label)}</b><br><span style="font-weight:400;font-size:12px">${esc(o.help)}</span></button>`).join("")}</div>`;
        }
      }
      if (m.kind === "summary") {
        cls += " ok";
        extra += `<div class="opts"><button class="opt pri" data-sum="${esc(m.run_id)}">Ver el resumen</button>${(job.phase || "design") === "design" && job.plan_validated ? `<button class="opt" data-phase="test">Pasar a pruebas →</button>` : ""}</div>`;
      }
      if (m.kind === "unblock" && isLast(m) && !busyNow()) {
        cls += " ask";
        extra += `${m.url ? `<div class="small" style="word-break:break-all">${esc(m.url)}</div>` : ""}<div class="opts"><button class="opt pri" data-act="resume">Ya está, continúa</button><button class="opt" data-act="replan_alternative">Mejor buscar otra vía</button></div>`;
      }
      return `<div class="${cls}">${esc(m.text)}${extra}<span class="when">${when(m.at)}</span></div>`;
    }
    function isLast(m) {
      const msgs = (job.messages || []).filter(x => x.role === "bot" && ["result", "unblock", "error", "plan"].includes(x.kind));
      return msgs.length && msgs[msgs.length - 1].id === m.id;
    }
    function isLastPlan(m) {
      const plans = (job.messages || []).filter(x => x.kind === "plan");
      return plans.length && plans[plans.length - 1].id === m.id && !(job.runs || []).length && job.status === "planned";
    }
    function pendingHtml() {
      return (job.pending || []).map(p => `<div class="bot ask">${validationForm(p, job.state && job.state.run_id)}</div>`).join("");
    }
    function thinkingHtml() {
      const s = job.status;
      if (!["queued", "planning", "running", "waiting"].includes(s)) return "";
      const phase = s === "queued" ? "En cola: el motor está ocupado con otro robot." : (PHASE[(job.state || {}).phase] || "Trabajando…");
      return `<div class="bot"><span class="typing" aria-hidden="true"><i></i><i></i><i></i></span> ${esc(phase)}</div>`;
    }

    function layout() {
      if (big) {
        $view.innerHTML = header() + `<div class="card flowcard"><div class="flowbar"><strong>Flujograma</strong>${legend()}<span class="grow"></span>
          <button class="btn o" data-zoom="-">−</button><button class="btn o" data-zoom="+">+</button><a class="btn o" href="#/job/${esc(id)}">Volver</a></div>
          <div class="canvas big"><div class="zoomwrap" id="flow"></div></div></div>`;
      } else if (view === "design") {
        $view.innerHTML = header() + `<div class="split">
          <section class="card chat" aria-label="Conversación"><div class="msgs" id="msgs"></div>
            <div class="compose"><label class="grow"><span class="lbl" style="position:absolute;left:-9999px">Mensaje</span><textarea id="msg" class="inp" rows="2" placeholder="Añade detalles o cambia el flujo con tus palabras…"></textarea></label>
            <button class="send" id="send" aria-label="Enviar"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 2L11 13M22 2l-7 20-4-9-9-4z"/></svg></button></div></section>
          <section class="card flowcard"><div class="tabs" role="tablist" id="tabs"></div><div id="pane"></div></section></div>`;
        const msg = document.getElementById("msg");
        document.getElementById("send").addEventListener("click", send);
        msg.addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } });
      } else {
        $view.innerHTML = header() + `<div class="phasebody" id="phasebody"></div>`;
      }
      bind();
      drawAll();
    }
    function legend() {
      return `<span class="legend"><span><i style="background:#f5f8ff;border-color:#9db4ee"></i>con IA</span><span><i style="background:#e6f6ee;border-color:#8fcfac"></i>sin IA</span><span><i style="background:#fff6dd;border-color:#e7b84a"></i>condición / humano</span><span><i style="background:#f1ebfb;border-color:#b9a3e3"></i>evento</span></span>`;
    }
    function bind() {
      $view.querySelectorAll("[data-zoom]").forEach(b => b.addEventListener("click", () => {
        zoom = Math.min(1.6, Math.max(0.4, zoom + (b.dataset.zoom === "+" ? 0.1 : -0.1)));
        document.getElementById("flow").style.transform = `scale(${zoom})`;
      }));
      $view.addEventListener("click", onAction);
    }
    async function post(path, body) {
      job = await api(`/api/jobs/${id}/${path}`, { method: "POST", body });
      drawAll();
    }
    async function onAction(e) {
      const v = e.target.closest("[data-view]");
      if (v && !v.disabled) { view = v.dataset.view; return layout(); }
      const t = e.target.closest("[data-tab]");
      if (t) { tab = t.dataset.tab; return drawPane(); }
      const go = e.target.closest("[data-tab-go]");
      if (go) { tab = go.dataset.tabGo; return drawPane(); }
      const d = e.target.closest("[data-detail]");
      if (d) { detail = d.dataset.detail; return drawPane(); }
      const file = e.target.closest("[data-file]");
      if (file) return openFile(file.dataset.filerun, file.dataset.file);
      const sum = e.target.closest("[data-sum]");
      if (sum) { summaryRun = sum.dataset.sum; tab = "summary"; return drawPane(); }
      const ph = e.target.closest("[data-phase]");
      if (ph && !ph.disabled) {
        ph.disabled = true;
        try { await post("phase", { phase: ph.dataset.phase }); view = job.phase; layout(); }
        catch (err) { toast(err.message); ph.disabled = false; }
        return;
      }
      const rec = e.target.closest("[data-record]");
      if (rec && !rec.disabled) {
        rec.disabled = true;
        try { await post("record"); toast("Grabando los pasos con IA…"); }
        catch (err) { toast(err.message); rec.disabled = false; }
        return;
      }
      const test = e.target.closest("[data-test]");
      if (test && !test.disabled) {
        test.disabled = true;
        try { await post("test", { mode: test.dataset.test }); toast("Prueba lanzada."); }
        catch (err) { toast(err.message); test.disabled = false; }
        return;
      }
      const run = e.target.closest("[data-runid]");
      if (run) {
        if (view === "design") { summaryRun = run.dataset.runid; tab = "summary"; return drawPane(); }
        return openSummary(run.dataset.runid);
      }
      if (e.target.closest("form.vform")) return;
      const b = e.target.closest("[data-act]");
      if (b) {
        const act = b.dataset.act;
        if (act === "focus") { const m = document.getElementById("msg"); if (m) m.focus(); return; }
        if (act === "stop" && !["queued", "scheduled"].includes(job.status) && !confirm("¿Detener el robot? Se para entre tareas; lo ya hecho fuera (envíos, subidas) no se deshace.")) return;
        b.disabled = true;
        try { await post(act); }
        catch (err) { toast(err.message); b.disabled = false; }
        return;
      }
      const node = e.target.closest("[data-id]");
      if (node && job.plan) openTask(node.dataset.id);
    }
    async function send() {
      const box = document.getElementById("msg");
      const text = box.value.trim();
      if (!text || sending) return;
      sending = true;
      try { job = await api(`/api/jobs/${id}/messages`, { method: "POST", body: { text } }); box.value = ""; drawAll(); }
      catch (err) { toast(err.message); }
      sending = false;
    }

    function drawAll() {
      if ((job.phase || "design") !== lastPhase) {
        const changed = lastPhase !== null;
        lastPhase = job.phase || "design";
        if (changed && !big) { view = lastPhase === "publish" ? "test" : lastPhase; return layout(); }
      }
      const head = $view.querySelector(".jobhead");
      if (head) head.outerHTML = header();
      const msgs = document.getElementById("msgs");
      if (msgs) {
        const atBottom = msgs.scrollHeight - msgs.scrollTop - msgs.clientHeight < 80;
        msgs.innerHTML = (job.messages || []).map(msgHtml).join("") + pendingHtml() + thinkingHtml();
        bindForms(msgs, () => {});
        if (atBottom || !drawAll.once) msgs.scrollTop = msgs.scrollHeight;
        drawAll.once = true;
        const busy = ["queued", "planning", "running", "waiting"].includes(job.status);
        document.getElementById("send").disabled = busy;
        document.getElementById("msg").placeholder = busy ? "Espera a que el robot termine para cambiar el plan…" : "Añade detalles o cambia el flujo con tus palabras…";
      }
      drawPane();
    }

    function tabsHtml() {
      const runs = designRuns();
      const list = [["story", "Qué hará"], ["flow", "Flujograma"], ["runs", `Ejecuciones${runs.length ? " (" + runs.length + ")" : ""}`]];
      if (completedDesign().length) list.push(["summary", "Resumen"]);
      list.push(["details", "Detalles técnicos"]);
      if (tab === "summary" && !completedDesign().length && !summaryRun) tab = "story";
      return list.map(([k, label]) => `<button class="tab ${tab === k ? "on" : ""}" data-tab="${k}" role="tab" aria-selected="${tab === k}">${label}</button>`).join("");
    }
    function drawPane() {
      if (big) { Flow.render(document.getElementById("flow"), job.plan, live); document.getElementById("flow").style.transform = `scale(${zoom})`; return; }
      if (view !== "design") return drawPhase();
      const tabs = document.getElementById("tabs");
      if (tabs) tabs.innerHTML = tabsHtml();
      const pane = document.getElementById("pane");
      if (!pane) return;
      if (tab === "story") {
        pane.innerHTML = Phases.story(job.plan, live, stats());
      } else if (tab === "flow") {
        if (!pane.querySelector("#flow")) pane.innerHTML = `<div class="flowbar">${legend()}<span class="grow"></span><span class="small muted" id="cost"></span><a href="#/job/${esc(id)}/flow" class="small" style="font-weight:600">Abrir en grande</a></div><div class="canvas"><div class="zoomwrap" id="flow"></div></div>`;
        Flow.render(document.getElementById("flow"), job.plan, live);
        const c = document.getElementById("cost"); if (c) c.textContent = live.cost ? "Coste ejecución: " + usd(live.cost) : "";
      } else if (tab === "runs") {
        const runs = designRuns().slice().reverse();
        pane.innerHTML = runs.length ? `<p class="small muted pad" style="margin:0;padding-bottom:0">Cada intento de diseño queda aquí, también los que fallaron: de cada fallo salió una regla para el siguiente. Pulsa una fila para ver su resumen.</p>
          <table class="tbl"><thead><tr><th>#</th><th>Cuándo</th><th>Resultado</th><th>Coste</th><th>Llamadas IA</th><th>Tiempo</th></tr></thead><tbody>${runs.map((r, i) => `<tr class="click" data-runid="${esc(r.run_id)}">
            <td>${runs.length - i}</td><td class="small">${when(r.started_at)}</td>
            <td>${r.status ? `<span class="st ${esc(r.status)}">${esc(STATUS[r.status] || r.status)}</span>${r.error ? `<div class="small muted">${esc(r.error.slice(0, 160))}</div>` : ""}` : `<span class="st running">En marcha</span>`}${r.run_id === job.first_success ? ` <span class="small" style="color:var(--green-d);font-weight:600">primera completa</span>` : ""}</td>
            <td>${usd(r.cost_usd)}</td><td>${r.llm_calls ?? "—"}</td><td>${secs(r.duration_s)}</td></tr>`).join("")}</tbody></table>`
          : `<div class="pad"><div class="empty">Aún no has ejecutado el robot. Cuando lo hagas, cada intento aparecerá aquí.</div></div>`;
      } else if (tab === "summary") {
        const ok = completedDesign();
        const runId = summaryRun || (ok.length ? ok[ok.length - 1].run_id : null);
        const others = designRuns().filter(r => r.status === "completed");
        const pick = others.length > 1 || (summaryRun && !others.some(r => r.run_id === summaryRun))
          ? `<div class="row small" style="padding:12px 18px 0"><span class="muted">Ejecución:</span><select class="inp" id="sumpick" style="width:auto">${designRuns().slice().reverse().map(r => `<option value="${esc(r.run_id)}" ${r.run_id === runId ? "selected" : ""}>${when(r.started_at)} · ${esc(STATUS[r.status] || "en marcha")}</option>`).join("")}</select></div>` : "";
        const footer = (job.phase || "design") === "design" && job.plan_validated
          ? `<div class="advice ok row"><span class="grow">¿Hace lo que querías? Pasa a pruebas para comprobar que funciona siempre y con cuánta IA.</span><button class="btn green" data-phase="test">Pasar a pruebas →</button></div>` : "";
        const paint = s => { const box = document.getElementById("sumbox"); if (box) box.innerHTML = Phases.summary(s, { first: runId === job.first_success, footer }); };
        const cached = summaries[runId];
        pane.innerHTML = pick + `<div id="sumbox">${Phases.summary(cached || null, { first: runId === job.first_success, footer })}</div>`;
        const sel = document.getElementById("sumpick");
        if (sel) sel.addEventListener("change", () => { summaryRun = sel.value; drawPane(); });
        if (!cached || !((job.runs || []).find(r => r.run_id === runId) || {}).status) loadSummary(runId).then(paint);
      } else {
        const sub = `<div class="subtabs"><button class="opt ${detail === "events" ? "pri" : ""}" data-detail="events">Progreso del motor</button><button class="opt ${detail === "log" ? "pri" : ""}" data-detail="log">Registro</button></div>`;
        if (detail === "events") {
          const rows = live.events.slice(-400).reverse().map(e => `<div class="ev ${esc(e.level || "")}"><time>${hhmm(e.timestamp)}</time><div><b>${esc(e.code)}</b> ${esc(e.message || "")}${e.task_path ? ` <span class="muted small">· ${esc(e.task_path)}</span>` : ""}</div></div>`).join("");
          pane.innerHTML = sub + `<div class="activity">${rows || '<div class="pad muted">Sin eventos todavía. Aparecen al ejecutar.</div>'}</div>`;
        } else {
          pane.innerHTML = sub + `<pre class="log" id="logpre">${esc(logText.slice(-60000)) || "Sin actividad todavía."}</pre>`;
          const pre = document.getElementById("logpre"); pre.scrollTop = pre.scrollHeight;
        }
      }
    }
    function drawPhase() {
      const body = document.getElementById("phasebody");
      if (!body) return;
      const y = window.scrollY;
      const pending = (job.pending || []).map(p => `<div class="vcard">${validationForm(p, job.state && job.state.run_id)}</div>`).join("");
      body.innerHTML = (pending ? `<div class="card pad"><h2 style="margin-bottom:10px">La prueba te necesita</h2>${pending}</div>` : "")
        + (view === "test" ? Phases.testView(job, stats(), live, busyNow()) : Phases.publishView(job, stats()));
      bindForms(body, () => {});
      window.scrollTo(0, y);
    }
    async function loadSummary(runId) {
      if (!runId) return null;
      const run = (job.runs || []).find(r => r.run_id === runId);
      const cached = summaries[runId];
      if (cached && run && run.status) return cached;
      try { summaries[runId] = await api(`/api/jobs/${id}/runs/${runId}/summary`); }
      catch (e) { return { status: "failed", steps: [], agents: [], tools: [], llm_calls: 0, input_tokens: 0, output_tokens: 0, tool_calls: 0 }; }
      return summaries[runId];
    }
    async function openFile(runId, path) {
      const viewer = document.getElementById("viewer");
      viewer.innerHTML = `<div class="vbox" role="dialog" aria-modal="true" aria-label="Archivo"><div class="row"><h2 class="grow">${esc(path.split("/").pop())}</h2>
        <a class="btn o" href="/api/jobs/${encodeURIComponent(id)}/runs/${encodeURIComponent(runId)}/file?path=${encodeURIComponent(path)}&download=1">Descargar</a>
        <button class="btn o" data-close>Cerrar</button></div><div class="small muted">${esc(path)}</div><div id="vbody"><div class="pad muted">Abriendo…</div></div></div>`;
      viewer.hidden = false;
      viewer.querySelector("[data-close]").focus();
      try {
        const p = await api(`/api/jobs/${id}/runs/${runId}/file?path=${encodeURIComponent(path)}`);
        document.getElementById("vbody").innerHTML = Phases.filePreview(p);
      } catch (err) { document.getElementById("vbody").innerHTML = `<div class="small err">${esc(err.message)}</div>`; }
    }
    async function openSummary(runId) {
      openDrawer(`<button class="x" aria-label="Cerrar">×</button><div id="drsum">${Phases.summary(null)}</div>`);
      document.getElementById("drawer").onclick = e => {
        const file = e.target.closest("[data-file]");
        if (file) openFile(file.dataset.filerun, file.dataset.file);
      };
      const s = await loadSummary(runId);
      const box = document.getElementById("drsum");
      if (box) box.innerHTML = Phases.summary(s, {});
    }

    function openTask(taskId) {
      const t = Flow.find(job.plan, taskId);
      if (!t) return;
      const s = live.tasks[taskId] || {};
      const loopLive = live.loops[taskId];
      const rows = [];
      if (t.kind === "simple") rows.push(["Agente", (Flow.AGENT_NAMES[t.agent] || t.agent) + (t.agent === "transform" ? " (sin IA)" : " (con IA)")]);
      if (t.kind === "conditional") rows.push(["Condición", Flow.condText(t)]);
      if (t.kind === "loop") rows.push(["Recorre", `${t.item_name} ∈ ${JSON.stringify(t.collection)}${t.max_items ? " · máx. " + t.max_items : ""}`]);
      if (t.kind === "human") rows.push(["Responsable", `${t.assignee} · canal ${t.channel}${t.timeout_seconds ? " · plazo " + secs(t.timeout_seconds) : ""}`]);
      const instr = t.agent === "transform" ? prettyJson(t.instructions) : t.instructions;
      openDrawer(`<button class="x" aria-label="Cerrar">×</button><span class="lbl">${esc(t.kind)}</span><h2>${esc(t.title)}</h2>
        ${s.status ? `<div>${st({ running: "running", done: "completed", error: "failed", retry: "waiting", waiting: "waiting" }[s.status] || s.status)} ${s.ends > 1 ? `<span class="small muted">${s.ends} veces</span>` : ""} ${s.duration ? `<span class="small muted">· último ${secs(Number(s.duration))}</span>` : ""}</div>` : ""}
        ${loopLive ? `<div class="small">Elementos: ${loopLive.done}/${loopLive.total ?? "?"} completados${loopLive.failed ? ` · ${loopLive.failed} con fallo` : ""}</div>` : ""}
        ${rows.map(([k, v]) => `<div><span class="lbl">${esc(k)}</span><div>${esc(v)}</div></div>`).join("")}
        <div><span class="lbl">Instrucciones</span><pre>${esc(instr || "—")}</pre></div>
        ${t.expected_results ? `<div><span class="lbl">Resultado esperado</span><div class="small">${esc(t.expected_results)}</div></div>` : ""}
        ${(t.inputs || []).length ? `<div><span class="lbl">Entradas</span><pre>${esc(JSON.stringify(t.inputs, null, 1))}</pre></div>` : ""}
        ${s.result ? `<div><span class="lbl">Último resultado</span><pre>${esc(s.result)}</pre></div>` : ""}
        ${s.error ? `<div><span class="lbl" style="color:#c0392b">Último error</span><pre>${esc(s.error)}</pre></div>` : ""}`);
    }
    function prettyJson(text) { try { return JSON.stringify(JSON.parse(text), null, 1); } catch { return text; } }

    let redraw = null;
    const soon = () => { if (!redraw) redraw = setTimeout(() => { redraw = null; if (job) drawPane(); }, 400); };
    function connect() {
      const proto = location.protocol === "https:" ? "wss" : "ws";
      ws = new WebSocket(`${proto}://${location.host}/ws/jobs/${id}`);
      ws.onmessage = ev => {
        const msg = JSON.parse(ev.data);
        if (msg.type === "job") {
          const first = !job;
          job = msg.job;
          if (first) {
            lastPhase = job.phase || "design";
            view = lastPhase === "publish" ? "test" : lastPhase;
            if (completedDesign().length && !BUSY.includes(job.status) && view === "design") tab = "summary";
            layout();
          } else drawAll();
        } else if (msg.type === "reset_events") {
          live = emptyLive(); if (job) drawPane();
        } else if (msg.type === "events") {
          applyEvents(live, msg.events); live.cost = msg.cost_usd || live.cost;
          if (job && !(view === "design" && ["summary", "runs"].includes(tab))) soon();
        } else if (msg.type === "log") {
          logText += msg.text; if (logText.length > 200000) logText = logText.slice(-150000);
          if (tab === "details" && detail === "log" && view === "design") soon();
        }
      };
      ws.onclose = () => { if (!closed) setTimeout(connect, 1500); };
    }
    connect();
    const onResize = () => document.querySelectorAll("#flow").forEach(Flow.fixBranchLines);
    window.addEventListener("resize", onResize);
    page.cleanup = () => { closed = true; if (ws) ws.close(); window.removeEventListener("resize", onResize); clearTimeout(redraw); };
  }

  // ---------------------------------------------------------------- Validaciones
  function validationForm(p, runId) {
    const run = p.run_id || runId;
    let body = `<span class="lbl" style="color:#8a5a00">Validación pendiente${p.job && p.job.title ? " · " + esc(p.job.title) : ""}</span>
      <strong style="font-size:15px;color:#212529">${esc(p.title)}</strong>
      ${p.instructions ? `<div class="small">${esc(p.instructions)}</div>` : ""}
      ${p.expected_results ? `<div class="small muted">Qué se espera: ${esc(p.expected_results)}</div>` : ""}
      ${p.inputs_preview ? dataHtml(p.inputs_preview) : ""}
      ${p.deadline ? `<div class="small muted">Plazo: ${when(p.deadline)} (${esc(p.on_timeout || "")})</div>` : ""}
      ${p.invalid ? `<div class="small" style="color:#c0392b">Respuesta anterior no válida: ${esc(p.invalid)}</div>` : ""}`;
    if (!p.answerable && p.channel !== "web") {
      return body + `<div class="small">Se responde por <b>${esc(p.channel)}</b> (token ${esc(p.token)}).</div>`;
    }
    const fields = p.fields || [];
    const approval = p.approval_field;
    const data = `data-run="${esc(run)}" data-token="${esc(p.token)}"`;
    if (approval && fields.length <= 2) {
      const extra = fields.find(f => f.name !== approval);
      body += `<form class="vform" ${data} data-mode="approval" data-extra="${esc(extra ? extra.name : "")}">
        ${extra ? `<label><span class="lbl">${esc(extra.name)} (opcional)</span><input class="inp" name="extra"></label>` : ""}
        <div class="opts"><button class="opt pri" value="APROBAR">Aprobar</button><button class="opt red" value="RECHAZAR">Rechazar</button></div></form>`;
    } else if (fields.length) {
      body += `<form class="vform" ${data} data-mode="fields"><div class="fields">${fields.map(f => `<label><span class="lbl">${esc(f.name)}</span>${
        f.type === "boolean" ? `<select class="inp" name="${esc(f.name)}" data-type="boolean"><option value="true">Sí</option><option value="false">No</option></select>`
        : `<input class="inp" name="${esc(f.name)}" data-type="${esc(f.type)}" ${["number", "integer"].includes(f.type) ? 'inputmode="decimal"' : ""}>`}</label>`).join("")}</div>
        <div class="opts"><button class="opt pri" value="send">Enviar respuesta</button></div></form>`;
    } else if (p.output_type === "boolean") {
      body += `<form class="vform" ${data} data-mode="plain"><div class="opts"><button class="opt pri" value="SÍ">Sí</button><button class="opt red" value="NO">No</button></div></form>`;
    } else {
      body += `<form class="vform" ${data} data-mode="text"><textarea class="inp" name="text" rows="2" placeholder="${esc(p.help || "Tu respuesta")}"></textarea><div class="opts"><button class="opt pri" value="send">Enviar respuesta</button></div></form>`;
    }
    return body;
  }
  /* Datos de la validación: un objeto plano se ve como tabla; lo demás, como texto. */
  function dataHtml(text) {
    let data = null;
    try { data = JSON.parse(text); } catch { /* recortado o no JSON */ }
    const flat = data && typeof data === "object" && !Array.isArray(data) &&
      Object.values(data).every(v => v === null || typeof v !== "object");
    if (flat) return `<table class="tbl vdata"><tbody>${Object.entries(data).map(([k, v]) => `<tr><th>${esc(k)}</th><td>${esc(typeof v === "number" ? v.toLocaleString("es-ES") : v)}</td></tr>`).join("")}</tbody></table>`;
    return `<details open><summary class="small">Datos</summary><pre>${esc(text)}</pre></details>`;
  }
  function bindForms(root, after) {
    root.querySelectorAll("form.vform").forEach(form => form.addEventListener("submit", async e => {
      e.preventDefault();
      const value = e.submitter ? e.submitter.value : "send";
      let text = "";
      const mode = form.dataset.mode;
      if (mode === "approval") {
        text = value;
        const extra = form.elements.extra && form.elements.extra.value.trim();
        if (extra) text += `\n${form.dataset.extra}: ${extra}`;
      } else if (mode === "fields") {
        const obj = {};
        for (const el of form.querySelectorAll("[name]")) {
          const t = el.dataset.type, raw = el.value.trim();
          if (t === "boolean") obj[el.name] = raw === "true";
          else if (t === "number" || t === "integer") {
            const n = Number(raw.replace(/\./g, "").replace(",", "."));
            if (raw === "" || Number.isNaN(n)) { toast(`«${el.name}» debe ser un número`); return el.focus(); }
            obj[el.name] = t === "integer" ? Math.trunc(n) : n;
          } else obj[el.name] = raw;
        }
        text = JSON.stringify(obj);
      } else if (mode === "plain") text = value;
      else text = form.elements.text.value.trim();
      if (!text) return toast("Escribe una respuesta.");
      form.querySelectorAll("button").forEach(b => (b.disabled = true));
      try {
        await api(`/api/validations/${form.dataset.run}/${form.dataset.token}`, { method: "POST", body: { text } });
        toast("Respuesta enviada: el robot continúa.");
        form.innerHTML = `<div class="small" style="color:#1f5f3c">Respuesta enviada. El robot la recoge en unos segundos.</div>`;
        after();
      } catch (err) { toast(err.message); form.querySelectorAll("button").forEach(b => (b.disabled = false)); }
    }));
  }

  async function viewValidations() {
    setNav("validations");
    $view.innerHTML = `<h1>Validaciones humanas</h1><section class="card pad" id="pend"></section><section class="card"><div class="pad"><h2>Historial</h2></div><div id="hist"></div></section>`;
    let lastPending = "";
    const draw = async () => {
      const v = await api("/api/validations").catch(() => null);
      if (!v || !document.getElementById("pend")) return;
      const sig = JSON.stringify(v.pending.map(p => [p.token, p.invalid]));
      if (sig !== lastPending) {
        lastPending = sig;
        const pend = document.getElementById("pend");
        pend.innerHTML = `<h2 style="margin-bottom:12px">Pendientes (${v.pending.length})</h2>` + (v.pending.length
          ? `<div style="display:flex;flex-direction:column;gap:12px">${v.pending.map(p => `<div class="vcard">${validationForm(p)}<a class="small" href="#/job/${esc((p.job || {}).id || "")}">Ver el robot →</a></div>`).join("")}</div>`
          : `<div class="empty">No hay validaciones pendientes. Cuando un robot necesite tu aprobación o un dato, aparecerá aquí.</div>`);
        bindForms(pend, () => setTimeout(draw, 1500));
      }
      document.getElementById("hist").innerHTML = v.history.length ? `<table class="tbl"><thead><tr><th>Validación</th><th>Robot</th><th>Canal</th><th>Enviada</th><th>Resultado</th><th>Respuesta</th></tr></thead><tbody>${v.history.map(h => `<tr>
        <td><b>${esc(h.title)}</b></td><td>${h.job && h.job.id ? `<a href="#/job/${esc(h.job.id)}">${esc(h.job.title)}</a>` : `<span class="muted small">${esc(h.run_id.slice(0, 8))}</span>`}</td>
        <td>${esc(h.channel)}</td><td class="small">${when(h.sent_at)}</td><td>${outcome(h.outcome)}${h.repeated ? '<div class="small muted">Repetida: mismos datos que en una prueba anterior</div>' : ""}</td><td class="small">${esc(h.response === undefined || h.response === null ? "—" : typeof h.response === "string" ? h.response : JSON.stringify(h.response))}</td></tr>`).join("")}</tbody></table>`
        : `<div class="pad"><div class="empty">Sin validaciones anteriores.</div></div>`;
    };
    const outcome = o => {
      if (o === "answered") return `<span class="st completed">Respondida</span>`;
      if (String(o || "").startsWith("timeout")) return `<span class="st waiting">Plazo vencido</span>`;
      return `<span class="st">${esc(o || "—")}</span>`;
    };
    await draw();
    const timer = setInterval(draw, 3000);
    page.cleanup = () => clearInterval(timer);
  }

  // ---------------------------------------------------------------- Recetas
  async function viewRecipes() {
    setNav("recipes");
    $view.innerHTML = `<h1>Recetas</h1><p class="muted" style="margin:0">Planes de ejecuciones que terminaron bien. La misma petición se ejecuta después sin reconocimiento ni planificador; si falla dos veces seguidas se retira y se vuelve a planificar.</p><div class="card" id="rl"><div class="pad muted">Cargando…</div></div>`;
    const rows = await api("/api/recipes").catch(() => []);
    const box = document.getElementById("rl");
    box.innerHTML = rows.length ? `<table class="tbl"><thead><tr><th>Petición</th><th>Plan</th><th>Usos</th><th>Estado</th><th></th></tr></thead><tbody>${rows.map(r => `<tr>
      <td><div>${esc((r.request || "").slice(0, 220))}${(r.request || "").length > 220 ? "…" : ""}</div><div class="small muted">${esc(r.updated_at || "")}</div></td>
      <td class="small">${r.stats.steps} pasos · ${r.stats.without_ai} sin IA · ${r.stats.loops} bucles</td><td class="small">${r.successes}/${r.uses} bien</td>
      <td>${r.retired ? `<span class="st failed" title="${esc(r.retired_reason || "")}">Retirada</span>` : `<span class="st completed">Activa</span>`}</td>
      <td>${r.retired ? "" : `<button class="btn o" data-key="${esc(r.key)}">Usar</button>`}</td></tr>`).join("")}</tbody></table>`
      : `<div class="pad"><div class="empty">Todavía no hay recetas. Se guardan solas cuando un robot planificado termina bien.</div></div>`;
    box.querySelectorAll("[data-key]").forEach(b => b.addEventListener("click", async () => {
      b.disabled = true;
      try { const job = await api(`/api/recipes/${b.dataset.key}/use`, { method: "POST" }); location.hash = "#/job/" + job.id; }
      catch (e) { toast(e.message); b.disabled = false; }
    }));
  }

  // ---------------------------------------------------------------- Conexiones
  async function viewConnections() {
    setNav("connections");
    $view.innerHTML = `<h1>Conexiones</h1><p class="muted" style="margin:0">Cuentas que usan los robots para mensajería (avisos y validaciones por Telegram o Slack) y para archivos en la nube o en servidores. Las claves se escriben en un formulario local que las guarda en el .env de este Mac: nunca pasan por el chat ni por esta página.</p>
      <h2 style="margin-top:18px">Mensajería</h2><div class="card" id="cx-messaging"><div class="pad muted">Cargando…</div></div>
      <h2 style="margin-top:18px">Archivos en la nube y servidores</h2><div class="card" id="cx-cloud"><div class="pad muted">Cargando…</div></div>`;
    const draw = async () => {
      const rows = await api("/api/connections").catch(() => []);
      for (const kind of ["messaging", "cloud"]) {
        const box = document.getElementById("cx-" + kind);
        if (!box) return;
        box.innerHTML = `<table class="tbl"><tbody>${rows.filter(r => r.kind === kind).map(r => `<tr>
          <td style="width:30%"><b>${esc(r.title)}</b><div class="small muted">${r.fields.filter(f => f.saved).map(f => esc(f.name)).join(", ") || "Sin datos"}</div></td>
          <td>${r.configured ? `<span class="st completed">Configurada</span>` : `<span class="st draft">Sin configurar</span>`}<div class="small muted" data-result="${esc(r.id)}"></div></td>
          <td style="text-align:right;white-space:nowrap"><button class="btn o" data-form="${esc(r.id)}">${r.configured ? "Cambiar claves" : "Configurar"}</button>
          ${r.configured ? `<button class="btn o" data-check="${esc(r.id)}">Comprobar</button>` : ""}</td></tr>`).join("")}</tbody></table>`;
      }
      document.querySelectorAll("[data-form]").forEach(b => b.addEventListener("click", async () => {
        try { await api(`/api/connections/${b.dataset.form}/form`, { method: "POST" }); toast("Formulario abierto en una pestaña nueva del navegador. Al guardar, vuelve aquí y pulsa «Comprobar»."); }
        catch (e) { toast(e.message); }
      }));
      document.querySelectorAll("[data-check]").forEach(b => b.addEventListener("click", async () => {
        const out = document.querySelector(`[data-result="${b.dataset.check}"]`);
        b.disabled = true; out.textContent = "Comprobando…";
        try { out.innerHTML = describeCheck(b.dataset.check, await api(`/api/connections/${b.dataset.check}/check`, { method: "POST" })); bindChats(out); }
        catch (e) { out.textContent = e.message; }
        b.disabled = false;
      }));
    };
    function describeCheck(id, r) {
      const err = x => x && x.error ? `❌ ${esc(x.error.message)}${x.error.next ? " · " + esc(x.error.next) : ""}` : "";
      if (r.remotes) return r.remotes.length ? r.remotes.map(x => `${esc(x.remote)}: ${x.connected ? "✅ conectada" : err(x) || "sin configurar: " + esc((x.missing || []).join(", "))}`).join("<br>") : "Faltan datos.";
      if (r.error) return err(r);
      let html = r.connected ? `✅ Conectada${r.account ? " como " + esc(r.account) : ""}${r.default ? ` · destino por defecto: ${esc(Array.isArray(r.default) ? r.default.join(", ") : r.default)}` : ""}` : "Faltan datos.";
      if (r.note) html += `<br>${esc(r.note)}`;
      if (id === "telegram" && r.recent_chats) {
        html += r.recent_chats.length ? `<br>Chats que han escrito al bot: ${r.recent_chats.map(c => `<button class="btn o" data-chat="${esc(c.chat_id)}">Usar «${esc(c.name || c.chat_id)}»</button>`).join(" ")}`
          : `<br>Escribe cualquier mensaje a tu bot desde Telegram y vuelve a comprobar para elegir el chat por defecto.`;
      }
      return html;
    }
    function bindChats(box) {
      box.querySelectorAll("[data-chat]").forEach(b => b.addEventListener("click", async () => {
        try { await api("/api/connections/telegram/default_chat", { method: "POST", body: { chat_id: b.dataset.chat } }); toast("Chat por defecto guardado."); draw(); }
        catch (e) { toast(e.message); }
      }));
    }
    await draw();
  }

  // ---------------------------------------------------------------- panel lateral
  function openDrawer(html) {
    const d = document.getElementById("drawer");
    d.innerHTML = html; d.hidden = false;
    d.querySelector(".x").addEventListener("click", closeDrawer);
    d.querySelector(".x").focus();
  }
  function closeDrawer() { document.getElementById("drawer").hidden = true; }
  function closeViewer() { const v = document.getElementById("viewer"); v.hidden = true; v.innerHTML = ""; }
  document.addEventListener("keydown", e => { if (e.key === "Escape") { if (!document.getElementById("viewer").hidden) closeViewer(); else closeDrawer(); } });
  document.getElementById("viewer").addEventListener("click", e => {
    if (e.target.id === "viewer" || e.target.closest("[data-close]")) return closeViewer();
    const tab = e.target.closest("[data-sheet]");
    if (tab) {
      const box = e.target.closest(".vbox");
      box.querySelectorAll("[data-sheet]").forEach(b => b.classList.toggle("pri", b === tab));
      box.querySelectorAll("[data-sheetbox]").forEach(d => { d.hidden = d.dataset.sheetbox !== tab.dataset.sheet; });
    }
  });

  route();
})();
