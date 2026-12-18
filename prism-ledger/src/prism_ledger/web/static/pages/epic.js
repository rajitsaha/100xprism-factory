// One epic: its task graph (or list), the selected task's details, its spend and test runs.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $, $$, safeGithubUrl, safePrUrl, ghLink } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);
const L = await import(`../graph-layout.js${v}`);
const G = await import(`../graph.js${v}`);
const S = await import(`./shared.js${v}`);

const TOOLS = ["all", "Claude Code", "Codex"];
const PANEL = "task-panel";

function findEpic(ctx, D) {
  const host = ctx.query.get("host");
  const rows = (D.work || []).filter(w => w.epic === ctx.params.epic && ctx.sameRepo(w.repo, ctx.params.repo) && (!host || w.host === host));
  rows.sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
  return { w: rows[0] || null, others: rows.length - 1 };
}

function prLink(n, repo) {
  const url = safePrUrl(n.pr_url) || safeGithubUrl(repo, "pull", n.pr);
  return n.pr ? ghLink(url, `PR #${n.pr}`) : html`—`;
}

/** What happened to a task, step by step, with how long each step took. */
function steps(n) {
  const list = n.steps || [];
  if (!list.length) return html`<p class="muted">Nothing has run yet.</p>`;
  const took = s => s.end === s.start ? "" : f.elapsed(s.start, s.end ? new Date(s.end).getTime() : undefined);
  return html`<ol class="steps">${raw(list.map(s => html`<li class="${s.kind === "wait" ? "wait" : ""}${s.end ? "" : " now"}">
      <span class="step-name">${s.name}${s.attempt ? ` · attempt ${s.attempt}` : ""}</span>
      <span class="step-took">${took(s)}${s.end ? "" : " so far"}</span>
      <span class="muted">${f.when(s.start)}${s.result ? ` · ${s.result}` : ""}</span></li>`))}</ol>`;
}

function panel(ctx, w, n, deps) {
  const tools = Object.entries(n.tools || {});
  const ev = Object.entries(n.evidence || {});
  const blocks = deps.get(n.task) || [];
  return html`<h2 id="${PANEL}-h"><span>${raw(G.statusIcon(n.label))}${n.task} · ${n.label || n.state || "—"}</span>
      <button class="btn small" type="button" id="panel-close" data-key="panel-close">Close<span class="sr-only"> task details</span></button></h2>
    <p><strong>${n.title || "Untitled task"}</strong></p>
    <p class="reason muted">${n.reason || ""}</p>
    <dl class="facts">
      <dt>State</dt><dd>${String(n.state || "—").replaceAll("_", " ")}${n.removed ? " (removed from plan)" : ""}</dd>
      ${L.since(n) ? raw(html`<dt>${n.session ? "Running for" : "In this state for"}</dt><dd>${f.elapsed(L.since(n))}${L.isSlow(n) ? ` (slow: over ${L.SLOW_MINUTES} min)` : ""}</dd>`) : null}
      <dt>Depends on</dt><dd>${(n.depends_on || []).join(", ") || "nothing"}</dd>
      <dt>Blocks</dt><dd>${blocks.join(", ") || "nothing"}</dd>
      <dt>Pull request</dt><dd>${raw(prLink(n, w.repo))}</dd>
      ${n.issue ? raw(html`<dt>Issue</dt><dd>${raw(S.ghNumber(w.repo, "issues", n.issue))}</dd>`) : null}
      <dt>Attempts</dt><dd>${f.num(n.attempts)}${n.fix_attempts ? ` · ${n.fix_attempts} fixes` : ""}</dd>
      ${n.session ? raw(html`<dt>Live session</dt><dd>${[n.session.provider, n.session.role, n.session.model].filter(Boolean).join(" · ")}</dd>`) : null}
      ${raw(tools.map(([k, t]) => html`<dt>${k}</dt><dd>${f.plural(t.sessions, "session")} · ${f.usd(t.cost_usd)} · ${f.compact(t.tokens)} tokens</dd>`))}
      ${raw(ev.map(([k, e]) => html`<dt>${k.replaceAll("_", " ")}</dt><dd>${e.result || "—"}${e.check ? ` (${e.check})` : ""}</dd>`))}
      <dt>Spend</dt><dd>${f.usd(n.spend?.cost_usd)}${n.spend?.unknown ? ` +${n.spend.unknown} unknown` : ""}</dd>
      <dt>Tokens</dt><dd>${f.compact(n.spend?.tokens)}</dd>
      <dt>Changed</dt><dd>${f.when(n.state_changed_at)}</dd>
    </dl>
    <h3>Step by step</h3>${raw(steps(n))}`;
}

function chips(list, selected, prefix) {
  return html`<ul class="strip">${raw(list.map(n => html`<li><button class="chip" type="button" data-task="${n.task}" data-key="${prefix}-${n.task}" title="${n.task}: ${n.title || ""}"
      aria-expanded="${selected === n.task ? "true" : "false"}" aria-controls="${PANEL}">${raw(G.statusIcon(n.label))}<strong>${n.task}</strong>
      <span class="t">${n.title || ""}</span><span class="sr-only">, </span><span data-timer="${n.task}">${G.timedStatus(n)}</span></button></li>`))}</ul>`;
}

function listView(ctx, w, nodes, deps, selected) {
  const rows = nodes.map(n => ({ ...n, blocks: deps.get(n.task) || [], spendUsd: n.spend?.cost_usd ?? null }));
  return ui.table({
    name: "tasks-list", caption: `Tasks of ${w.epic}`, rows, sort: ctx.store.sorts.list, columns: [
      { key: "task", label: "Task", render: n => html`<button class="linkish" type="button" data-task="${n.task}" data-key="row-${n.task}"
          aria-expanded="${selected === n.task ? "true" : "false"}" aria-controls="${PANEL}">${n.task}</button>${n.removed ? raw(html` <span class="pill neutral">removed</span>`) : null}` },
      { key: "label", label: "Status", render: n => html`${raw(G.statusIcon(n.label))}<span data-timer="${n.task}">${G.timedStatus(n)}</span>` },
      { key: "title", label: "Title", wrap: true, render: n => n.title || "—" },
      { key: "reason", label: "Why", wrap: true, render: n => n.reason || "—" },
      { key: "depends_on", label: "Depends on", sortValue: n => (n.depends_on || []).length, render: n => (n.depends_on || []).join(", ") || "—" },
      { key: "blocks", label: "Blocks", sortValue: n => n.blocks.length, render: n => n.blocks.join(", ") || "—" },
      { key: "pr", label: "PR", render: n => prLink(n, w.repo) },
      { key: "tools", label: "Ran on", sortable: false, render: n => Object.keys(n.tools || {}).join(", ") || "—" },
      { key: "attempts", label: "Attempts", num: true, render: n => f.num(n.attempts) },
      { key: "spendUsd", label: "Spend", num: true, render: n => f.usd(n.spendUsd) }],
  });
}

function drawGraphCard(ctx) {
  const { w } = ctx.store.found || {};
  const body = $("#epic-graph-body");
  if (!body) return;
  if (!w) { setHTML(body, ui.empty("This epic was not found in the data you can see.")); return; }
  const nodes = (w.graph?.nodes || []).filter(n => n && typeof n.task === "string");
  if (!nodes.length) { setHTML(body, ui.empty("This epic has no tasks yet.")); return; }
  const st = ctx.store;
  const deps = L.dependents(nodes);
  const parts = L.split(nodes);
  const summary = L.summarize(nodes);
  const lay = L.layout(nodes);
  if (st.selected && !nodes.some(n => n.task === st.selected)) st.selected = null;
  const counts = summary.counts;
  const critical = lay.critical.length >= 2 ? `Critical path: ${lay.critical.join(" → ")}` : "";
  const view = st.view;
  setHTML(body, html`
    <p class="graph-summary" id="graph-summary">${summary.text}</p>
    ${critical ? raw(html`<p class="sub">${critical} (thicker outline)</p>`) : null}
    <div class="legend graph-legend">${raw(G.LABELS.filter(l => counts[l]).map(l => html`<span>${raw(G.statusIcon(l))}${l} ${counts[l]}</span>`))}
      <span>── prerequisite passed</span><span>- - - not yet</span>
      ${w.graph.plan ? raw(html`<span>plan revision ${w.graph.revision}${w.graph.target_branch ? ` → ${w.graph.target_branch}` : ""}</span>`) : raw(html`<span>plan not uploaded yet: no dependency edges</span>`)}</div>
    <div class="graph-layout${st.selected ? " with-panel" : ""}" id="graph-layout">
      <div>
        ${view === "graph" ? raw(html`
          ${parts.connected.length ? raw(html`<div class="graph-scroll" data-keep-scroll="graph" id="graph-scroll"><div id="graph-host"></div></div>`) : raw(html`<p class="sub">No task depends on another, so there is no graph to draw.</p>`)}
          ${parts.independent.length ? raw(html`<h3>Independent (${parts.independent.length})</h3><p class="sub">Tasks with no prerequisites and no dependents.</p>${raw(chips(parts.independent, st.selected, "ind"))}`) : null}
          ${parts.removed.length ? raw(html`<details id="removed" ${raw(st.removedOpen ? html`open` : null)}><summary>Removed from plan (${parts.removed.length})</summary>${raw(chips(parts.removed, st.selected, "rm"))}</details>`) : null}`)
          : raw(listView(ctx, w, nodes.filter(n => !n.removed).concat(parts.removed), deps, st.selected))}
      </div>
      <aside class="panel" id="${PANEL}" aria-labelledby="${PANEL}-h" ${raw(st.selected ? null : html`hidden`)}></aside>
    </div>`);
  if (view === "graph" && parts.connected.length) {
    const host = $("#graph-host");
    const scroller = $("#graph-scroll");
    let zoom = st.zoom;
    if (zoom === "fit") zoom = Math.max(0.3, Math.min(1, (scroller.clientWidth - 4) / Math.max(1, lay.width)));
    st.graph = G.drawGraph(host, {
      nodes, name: w.epic, tool: st.tool, zoom, selected: st.selected, focusId: st.focusId, panelId: PANEL,
      onOpen: task => select(ctx, task), onFocus: task => { st.focusId = task; }, onEscape: () => select(ctx, null),
    });
    $$("g.node", host).forEach(g => g.setAttribute("data-key", `node-${g.dataset.task}`));
  }
  $("#removed")?.addEventListener("toggle", ev => { st.removedOpen = ev.target.open; });
  drawPanel(ctx);
}

/** Move the timers on without redrawing the graph, so focus and scroll stay put. */
function updateTimers(ctx) {
  const nodes = new Map((ctx.store.found?.w?.graph?.nodes || []).map(n => [n.task, n]));
  $$("#epic-graph-body [data-timer]").forEach(el => {
    const n = nodes.get(el.dataset.timer);
    if (n) el.textContent = G.timedStatus(n);
  });
}

function drawPanel(ctx) {
  const st = ctx.store, aside = $(`#${PANEL}`);
  if (!aside) return;
  const { w } = st.found || {};
  const n = w && (w.graph?.nodes || []).find(x => x.task === st.selected);
  $("#graph-layout")?.classList.toggle("with-panel", !!n);
  if (!n) { aside.hidden = true; aside.replaceChildren(); return; }
  aside.hidden = false;
  setHTML(aside, panel(ctx, w, n, L.dependents(w.graph.nodes || [])));
  $("#panel-close").addEventListener("click", () => select(ctx, null));
}

function select(ctx, task) {
  const st = ctx.store;
  const previous = st.selected;
  st.selected = task || null;
  $$("[aria-controls=task-panel]").forEach(el => el.setAttribute("aria-expanded", String(el.dataset.task === st.selected)));
  $$("g.node").forEach(g => g.classList.toggle("selected", g.dataset.task === st.selected));
  drawPanel(ctx);
  if (!st.selected && previous) {
    // Esc or Close: focus returns to the task that opened the panel
    const back = document.querySelector(`[data-key="node-${CSS.escape(previous)}"]`) || document.querySelector(`[data-task="${CSS.escape(previous)}"]`);
    back?.focus({ preventScroll: true });
  }
}

function drawSpend(ctx) {
  const D = ctx.store.data, { w } = ctx.store.found || {};
  if (!D || !w) return;
  const rows = (D.by_task || []).filter(r => r.epic === w.epic && (r.repo || null) === (w.repo || null));
  const total = rows.reduce((s, r) => s + (r.cost_usd || 0), 0);
  const tasks = rows.filter(r => !r.orchestration).length, orchestrated = rows.filter(r => r.orchestration).reduce((x, r) => x + (r.cost_usd || 0), 0);
  setHTML($("#epic-spend-sub"), html`${f.usd(total)} across ${f.plural(tasks, "task")}${orchestrated ? ` and ${f.usd(orchestrated)} of orchestration` : ""} in the selected date range${raw(ui.how(S.HOW.factory))}`);
  setHTML($("#epic-spend-body"), rows.length ? S.taskTable(rows, { sort: ctx.store.sorts.spend, name: "spend", showRepo: false }) : ui.empty("No spend for this epic in this range."));
  const runs = r => r.epic === w.epic && (r.repo || null) === (w.repo || null);
  const owner = ctx.scoped() ? ctx.ownerOfHost : null;
  setHTML($("#epic-tests-body"), html`<h3>Local checks</h3>${raw(S.testRunsTable((D.test_runs?.local || []).filter(runs), { name: "local-runs", owner }))}
    <h3>GitHub CI</h3>${raw(S.testRunsTable((D.test_runs?.github || []).filter(runs), { name: "ci-runs", owner }))}`);
}

export default {
  title: ctx => `${ctx.params.epic} · Work`,
  filters: ["days", "scope"],
  poll: true,
  mount(ctx) {
    const st = ctx.store;
    if (st.key !== `${ctx.params.repo}/${ctx.params.epic}`) {
      Object.assign(st, { key: `${ctx.params.repo}/${ctx.params.epic}`, selected: ctx.query.get("task") || null, focusId: ctx.query.get("task") || null, removedOpen: false, data: null, found: null });
    }
    st.view = localStorage.getItem("prism-epic-view") === "list" ? "list" : "graph";
    st.tool ||= "all";
    st.zoom ||= "fit";  // a wide plan opens fitted to the card; Fit again or +/− for 100%
    st.sorts ||= { list: { key: "task", dir: 1 }, spend: { key: "cost_usd", dir: -1 } };
    const seg = (id, label, items, current) => html`<div class="seg" role="group" aria-label="${label}" id="${id}">${raw(items.map(([val, text]) =>
      html`<button type="button" data-value="${val}" aria-pressed="${String(val) === String(current) ? "true" : "false"}">${text}</button>`))}</div>`;
    setHTML(ctx.view, html`<p class="crumbs"><a href="${ctx.href("/work")}" data-nav>Work</a> / <span>${ctx.params.epic}</span></p>
      <div class="page-head"><div><h1 id="epic-h">${ctx.params.epic}</h1><p class="sub" id="epic-sub"></p>
        <p class="epic-desc" id="epic-desc" hidden></p></div></div>
      ${raw(ui.card({ id: "epic-graph", title: "Task graph", tools: html`
        ${raw(seg("view-toggle", "View", [["graph", "Graph"], ["list", "List"]], st.view))}
        ${raw(seg("tool-filter", "Highlight tasks run with", TOOLS.map(t => [t, t === "all" ? "All tools" : t]), st.tool))}
        <div class="seg" role="group" aria-label="Zoom" id="zoom">
          <button type="button" data-zoom="out" aria-label="Zoom out">−</button><button type="button" data-zoom="in" aria-label="Zoom in">+</button>
          <button type="button" data-zoom="fit" aria-pressed="${st.zoom === "fit" ? "true" : "false"}">Fit</button></div>
        <button class="btn small" type="button" id="full-width" aria-pressed="${st.fullWidth ? "true" : "false"}">Full width</button>` }))}
      ${raw(ui.card({ id: "epic-spend", title: "Spend for this epic", sub: " " }))}
      ${raw(ui.card({ id: "epic-tests", title: "Test runs for this epic" }))}`);
    $("#view-toggle").addEventListener("click", ev => {
      const b = ev.target.closest("button[data-value]");
      if (!b) return;
      st.view = b.dataset.value;
      localStorage.setItem("prism-epic-view", st.view);
      $$("#view-toggle button").forEach(x => x.setAttribute("aria-pressed", String(x === b)));
      $("#zoom").hidden = st.view !== "graph";
      drawGraphCard(ctx);
    });
    $("#zoom").hidden = st.view !== "graph";
    $("#tool-filter").addEventListener("click", ev => {
      const b = ev.target.closest("button[data-value]");
      if (!b) return;
      st.tool = b.dataset.value;
      $$("#tool-filter button").forEach(x => x.setAttribute("aria-pressed", String(x === b)));
      ui.keepFocus(() => drawGraphCard(ctx));
    });
    $("#zoom").addEventListener("click", ev => {
      const b = ev.target.closest("button[data-zoom]");
      if (!b) return;
      const scroller = $("#graph-scroll");
      const lay = st.graph?.lay;
      const current = st.zoom === "fit" && lay && scroller ? Math.min(1, (scroller.clientWidth - 4) / lay.width) : Number(st.zoom) || 1;
      st.zoom = b.dataset.zoom === "fit" ? (st.zoom === "fit" ? 1 : "fit")
        : Math.max(0.3, Math.min(2, current * (b.dataset.zoom === "in" ? 1.25 : 0.8)));
      $("#zoom [data-zoom=fit]").setAttribute("aria-pressed", String(st.zoom === "fit"));
      drawGraphCard(ctx);
      b.focus();
    });
    $("#full-width").addEventListener("click", ev => {
      st.fullWidth = !st.fullWidth;
      ev.currentTarget.setAttribute("aria-pressed", String(st.fullWidth));
      document.body.classList.toggle("full-width", st.fullWidth);
      if (st.zoom === "fit") drawGraphCard(ctx);
    });
    // Chips, list rows: open the details panel; Esc anywhere in the card closes it.
    $("#epic-graph").addEventListener("click", ev => {
      const b = ev.target.closest("button[data-task]");
      if (b) select(ctx, b.dataset.task === st.selected ? null : b.dataset.task);
    });
    $("#epic-graph").addEventListener("keydown", ev => {
      if (ev.key === "Escape" && st.selected && !ev.target.closest("g.node")) { ev.preventDefault(); select(ctx, null); }
    });
    ui.sortable(ctx.view, st.sorts, name => (name === "spend" ? drawSpend(ctx) : drawGraphCard(ctx)));
  },
  load(ctx, signal) {
    return ctx.get("/api/summary", { days: ctx.filters.days }, signal);
  },
  render(ctx, D, { background }) {
    const st = ctx.store;
    const found = findEpic(ctx, D);
    const graphChanged = JSON.stringify(found.w?.graph) !== JSON.stringify(st.found?.w?.graph) || !background;
    st.data = D;
    st.found = found;
    const w = found.w;
    if (w) {
      ctx.setTitle(`${w.epic} · Work`);
      const head = f.headline(w.title);
      $("#epic-h").textContent = `${w.epic}${head ? " · " + head : ""}`;
      const desc = $("#epic-desc"), full = String(w.title || "").trim();
      desc.textContent = full;  // the whole description, whenever the heading had to shorten it
      desc.hidden = !full || full.replace(/\s+/g, " ") === head;
      setHTML($("#epic-sub"), html`<span class="state">${String(w.status || "—").replaceAll("_", " ")}</span>
        ${w.repo ? ` ${f.repoShort(w.repo)}` : ""} · ${f.plural(w.tasks || 0, "task")} · last activity ${f.when(w.active_at)}
        ${ctx.scoped() ? ` · owner ${ctx.ownerOfHost(w.host)}` : ""}${found.others > 0 ? ` · ${found.others} older copy hidden` : ""}`);
    }
    if (graphChanged) drawGraphCard(ctx);
    else { updateTimers(ctx); drawPanel(ctx); }
    drawSpend(ctx);
  },
};
