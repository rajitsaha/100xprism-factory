// AI sessions: Claude Code, Codex, Cursor, Pi and Antigravity sessions found by prism-ledger scan.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $ } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);
const charts = await import(`../charts.js${v}`);
const api = await import(`../api.js${v}`);

const SERIES = ["s1", "s2", "s3", "s4"];

const cost = r => r.cost_usd == null ? html`<span class="pill">no listed price</span>`
  : html`${f.usd(r.cost_usd)}${r.unpriced_tokens ? raw(html` <span class="pill">+${f.compact(r.unpriced_tokens)} unpriced</span>`) : null}`;
const share = (value, max) => html`<span class="b" data-w="${Math.round(60 * (Number(value) || 0) / (max || 1))}px"></span>`;
const barCell = (value, max, content) => html`<div class="cell-bar">${raw(share(value, max))}${raw(content)}</div>`;

function colors(A) {
  // Colors follow the model: the four costliest models (lifetime, every project) keep a fixed color.
  const top = (A.model_order || []).slice(0, 4);
  return m => (top.includes(m) ? SERIES[top.indexOf(m)] : "other");
}

function drawDaily(ctx, A, color) {
  const priced = (A.by_day || []).filter(r => r.cost_usd > 0 && f.isDay(r.day));
  const top = (A.model_order || []).slice(0, 4);
  const names = [...top.filter(m => priced.some(r => r.model === m)), ...(priced.some(r => !top.includes(r.model)) ? ["Other"] : [])];
  const values = Object.fromEntries(names.map(n => [n, {}]));
  const perDay = {};
  priced.forEach(r => { const n = top.includes(r.model) ? r.model : "Other"; values[n][r.day] = (values[n][r.day] || 0) + r.cost_usd; });
  (A.by_day || []).forEach(r => (perDay[r.day] ||= []).push(r));
  const body = $("#ai-daily-body");
  setHTML(body, html`${raw(charts.legend(names.map(n => ({ name: n, sw: n === "Other" ? "other" : color(n),
    how: n === "Other" ? "Every model outside the top four by spend, added together." : `Spend on ${n}: its tokens at its API list prices. A model keeps its colour on every chart.` }))))}
    <div class="chart" id="ai-daily-chart"></div><details><summary>Show as table</summary><div id="ai-daily-table"></div></details>`);
  charts.dayBars($("#ai-daily-chart"), {
    days: f.dayRange(ctx.filters.days, A.by_day || []), label: "AI session spend per day, stacked by model",
    series: names.map(n => ({ name: n, cls: "f-" + (n === "Other" ? "other" : color(n)), values: values[n] })), fmt: x => "$" + f.compact(x),
    tip: d => html`${raw((perDay[d] || []).slice().sort((a, b) => (b.cost_usd || 0) - (a.cost_usd || 0) || b.tokens - a.tokens).slice(0, 8)
      .map(r => ui.tipRow(r.model, r.cost_usd || !r.unpriced_tokens ? f.usd(r.cost_usd) : `${f.compact(r.tokens)} tokens, unpriced`, color(r.model))))}`,
  });
  setHTML($("#ai-daily-table"), (A.by_day || []).length ? ui.table({
    name: "ai-daily-table", caption: "AI session spend per day by model", rows: (A.by_day || []).slice().reverse(), columns: [
      { key: "day", label: "Day" }, { key: "model", label: "Model" }, { key: "tokens", label: "Tokens", num: true, render: r => f.num(r.tokens) },
      { key: "cost_usd", label: "Spend", num: true, render: cost }],
  }) : ui.empty("No sessions in this range."));
}

function drawSessions(ctx) {
  const A = ctx.store.data;
  const q = ctx.store.q || "";
  const rows = (A.sessions || []).filter(r => f.matches(q, r.project, f.toolName(r.tool), r.session_key, r.models))
    .map(r => ({ ...r, growth: r.context_growth?.max_context_tokens ?? null }));
  const max = f.maxOf(rows, r => r.cost_usd);
  const columns = [
    { key: "project", label: "Session", wrap: true, render: r => html`${r.project}${r.historical ? raw(html` <span class="pill">history</span>`) : null}
      <div class="sub-line">${f.toolName(r.tool)} · ${String(r.session_key || "").split(":").pop().slice(0, 12)}</div>` },
    { key: "models", label: "Models", wrap: true, sortValue: r => (r.models || []).join(","), render: r => (r.models || []).join(", ") },
    { key: "msgs", label: "Messages", num: true, render: r => f.num(r.msgs) },
    { key: "tokens", label: "Tokens", num: true, render: r => f.compact(r.tokens) },
    { key: "growth", label: "Context", num: true, render: r => r.context_growth ? `${f.compact(r.context_growth.first_context_tokens)} → ${f.compact(r.context_growth.max_context_tokens)}` : "—" },
    { key: "last_activity", label: "Last activity", render: r => f.when(r.last_activity) },
    { key: "cost_usd", label: "Spend", num: true, render: r => barCell(r.cost_usd, max, cost(r)) }];
  const limit = ctx.store.all ? 0 : 25;
  setHTML($("#ai-sessions-body"), rows.length ? html`${raw(ui.table({ name: "ai-sessions", caption: "AI sessions", rows, columns, sort: ctx.store.sorts["ai-sessions"], limit }))}
    ${limit && rows.length > limit ? raw(html`<p><button class="btn small" type="button" id="ai-all">Show all ${f.num(rows.length)} sessions</button></p>`) : null}`
    : ui.empty("No sessions match."));
  $("#ai-all")?.addEventListener("click", () => { ctx.store.all = true; drawSessions(ctx); });
}

async function search(ctx, ev) {
  ev.preventDefault();
  const q = $("#ai-search-q").value.trim(), hits = $("#ai-hits");
  if (!q) { hits.replaceChildren(); return; }
  try {
    const data = await api.get("/api/search", { q, days: ctx.filters.days === "all" ? "all" : ctx.filters.days, project: ctx.store.project });
    if (!data.enabled) {
      setHTML(hits, html`<li class="muted">Content search is off. Turn it on with <code>prism-ledger scan --enable-content-search</code>; matching starts after the next scan.</li>`);
      return;
    }
    setHTML(hits, !(data.results || []).length ? html`<li class="muted">No matches.</li>` : html`${raw(data.results.map(r => html`<li>
      <div class="sub-line">${r.project} · ${f.toolName(r.tool)} · ${r.role} · ${f.when(r.timestamp)}</div>
      ${raw((r.segments || []).map(s => (s.matched ? html`<mark>${s.text}</mark>` : html`${s.text}`)))}</li>`))}`);
    ui.announce(`${f.plural((data.results || []).length, "match", "matches")}`);
  } catch (err) {
    setHTML(hits, html`<li class="muted">Search failed. ${ui.errorText(err)}</li>`);
  }
}

export default {
  title: "AI sessions",
  filters: ["days", "scope"],
  poll: true,
  mount(ctx) {
    const st = ctx.store;
    st.sorts ||= { "ai-sessions": { key: "cost_usd", dir: -1 } };
    setHTML(ctx.view, html`<div class="page-head"><div><h1>AI sessions</h1>
      <p class="sub">Claude Code, Codex, Cursor, Pi and Antigravity sessions from <code>prism-ledger scan</code>, at API list prices</p>
      <p class="sub" id="ai-coverage"></p></div>
      <label class="inline"><span class="small muted">Project</span><select id="ai-project"><option value="">All projects</option></select></label></div>
      <section class="kpis" id="ai-kpis" aria-label="AI session totals">${raw(ui.skeleton())}</section>
      <div class="grid2">
        ${raw(ui.card({ id: "ai-daily", title: "Spend per day by model", sub: "Estimated USD; models without a listed price are left out" }))}
        ${raw(ui.card({ id: "ai-purpose", title: "Spend by token purpose", sub: "Where the estimated spend went, and main agent vs sub-agents" }))}
      </div>
      <div class="grid-even">
        ${raw(ui.card({ id: "ai-models", title: "Models", sub: "Tokens, cache use and estimated spend" }))}
        ${raw(ui.card({ id: "ai-projects", title: "Projects", sub: "Choose a project to filter this page" }))}
      </div>
      ${raw(ui.card({ id: "ai-sessions", title: "Sessions", sub: "Spend and tokens inside the date range; messages and context growth are for the whole session",
        tools: html`<label class="inline"><span class="sr-only">Filter sessions</span><input type="search" id="ai-q" placeholder="Filter by project, tool, model or session" data-key="ai-q" value="${st.q || ""}"></label>` }))}
      <div class="grid-even">
        ${raw(ui.card({ id: "ai-skills", title: "Skills and commands", sub: "Estimated spend while a skill or slash command was active" }))}
        ${raw(ui.card({ id: "ai-context", title: "Context", sub: "Fixed context loaded at session start, and what conversations are made of (estimated from characters)" }))}
      </div>
      <div class="grid-even">
        ${raw(ui.card({ id: "ai-reco", title: "Recommendations", sub: "Ranked by estimated impact; estimates, not promised savings" }))}
        ${ctx.local ? raw(ui.card({ id: "ai-search", title: "Search prompts and prose", sub: "Searches this machine's transcripts (local dashboard only)", body: html`
          <form id="ai-search-form" role="search"><label class="sr-only" for="ai-search-q">Search prompts and prose</label>
          <input type="search" id="ai-search-q" placeholder="Search…" maxlength="512" data-key="ai-search-q"></form><ul class="hits" id="ai-hits"></ul>` })) : null}
      </div>`);
    $("#ai-project").addEventListener("change", ev => { st.project = ev.target.value; ctx.refresh(); });
    $("#ai-q").addEventListener("input", ev => { st.q = ev.target.value; st.data && drawSessions(ctx); });
    $("#ai-search-form")?.addEventListener("submit", ev => search(ctx, ev));
    ctx.view.addEventListener("click", ev => {
      const b = ev.target.closest("button[data-project]");
      if (b) { st.project = b.dataset.project; ctx.refresh(); }
    });
    ui.sortable(ctx.view, st.sorts, () => drawSessions(ctx));
  },
  load(ctx, signal) {
    return ctx.get("/api/sessions", { days: ctx.filters.days, project: ctx.store.project || "" }, signal);
  },
  render(ctx, A) {
    const st = ctx.store;
    st.data = A;
    const t = A.totals || {}, p = A.period_cost || {}, c = A.coverage || {};
    const sel = $("#ai-project");
    setHTML(sel, html`<option value="">All projects</option>${raw((A.projects || []).map(x => html`<option value="${x}">${x}</option>`))}`);
    sel.value = st.project || "";
    setHTML($("#ai-kpis"), html`${raw([
      ["AI session spend", f.usd(t.cost_usd), `API list prices, in the date range · all time ${f.usd(p.lifetime)}`, false,
        "Each session's input, output, cache-read and cache-write tokens times its model's API list price (per million tokens). Includes sessions that orchestrated Factory; the Overview counts those under Factory instead."],
      ["Today", f.usd(p.today), `7 days ${f.usd(p.week)} · 30 days ${f.usd(p.month)}`, false,
        "The same list-price estimate for today (UTC), the last 7 days and the last 30 days, whatever range is selected."],
      ["Tokens", f.compact(t.tokens), "Incl. cache reads/writes", false, "Input + output + cache reads + cache writes across the sessions in the range."],
      ["Sessions", f.num(t.sessions), `${f.num(t.messages)} messages`, false, "Distinct sessions with activity in the range, and the assistant messages they produced."],
      ["Cache hit rate", f.pct(t.cache?.hit_ratio), `Saved about ${f.usd(t.cache?.saving_usd)}`, false,
        "Cache reads ÷ (input + cache reads). Saved: cache-read tokens times the difference between the model's input price and its cache-read price."],
      ["Unpriced tokens", f.compact(t.unpriced_tokens), "Models without a listed price", t.unpriced_tokens > 0,
        "Tokens from models missing from the price table. They count in Tokens but in no spend figure; nothing is guessed."],
    ].map(ui.kpi))}`);
    const unpriced = (A.by_model || []).filter(m => m.cost_usd == null).map(m => m.model);
    $("#ai-coverage").textContent = `${c.priced_pct ?? 100}% of tokens priced (prices as of ${c.pricing_as_of || "—"})` +
      (unpriced.length ? ` · no listed price: ${unpriced.join(", ")}` : "") +
      ` · sources: ${Object.entries(c.usage_sources || {}).map(([k, n]) => `${f.toolName(k)} ${n}`).join(", ") || "none"}` +
      (Object.keys(c.activity_only || {}).length ? ` · activity only (no token counts): ${Object.entries(c.activity_only).map(([k, x]) => `${f.toolName(k)} ${x.sessions}`).join(", ")}` : "");
    const color = colors(A);
    drawDaily(ctx, A, color);

    const purposes = [["input", "Input"], ["output", "Output"], ["cache_read", "Cache reads"], ["cache_write", "Cache writes"]];
    const pmax = f.maxOf(purposes, ([k]) => A.purpose?.[k]);
    const ag = A.agents || { main: 0, subagent: 0 }, agTotal = (ag.main || 0) + (ag.subagent || 0);
    setHTML($("#ai-purpose-body"), html`${raw(ui.table({ name: "purpose", caption: "Spend by token purpose", rows: purposes, columns: [
      { key: "0", label: "Purpose", render: ([, l]) => l }, { key: "t", label: "Tokens", num: true, render: ([k]) => f.compact(t[k]) },
      { key: "s", label: "Spend", num: true, render: ([k]) => barCell(A.purpose?.[k], pmax, html`${f.usd(A.purpose?.[k])}`) }] }))}
      <h3>Main agent vs sub-agents</h3>
      ${raw(ui.table({ name: "agents", caption: "Main agent vs sub-agents", rows: [["Main agent", ag.main], ["Sub-agents", ag.subagent]], columns: [
        { key: "0", label: "Agent", render: ([l]) => l }, { key: "1", label: "Share", num: true, render: ([, x]) => agTotal ? f.pct(x / agTotal) : "—" },
        { key: "2", label: "Spend", num: true, render: ([, x]) => barCell(x, agTotal, html`${f.usd(x)}`) }] }))}`);

    setHTML($("#ai-models-body"), !(A.by_model || []).length ? ui.empty("No sessions in this range.") : ui.table({
      name: "ai-models", caption: "Models", rows: A.by_model, columns: [
        { key: "model", label: "Model", render: m => html`<i class="sw ${color(m.model)}"></i>${m.model}` },
        { key: "tokens", label: "Tokens", num: true, render: m => f.compact(m.tokens) },
        { key: "hit", label: "Cache hit", num: true, render: m => f.pct(m.cache?.hit_ratio) },
        { key: "saving", label: "Cache saving", num: true, render: m => m.cost_usd == null ? "—" : f.usd(m.cache?.saving_usd) },
        { key: "cost_usd", label: "Spend", num: true, render: cost }] }));
    const prmax = f.maxOf(A.by_project || [], r => r.cost_usd);
    setHTML($("#ai-projects-body"), !(A.by_project || []).length ? ui.empty("No sessions in this range.") : html`
      ${st.project ? raw(html`<p><button class="btn small" type="button" data-project="">Show all projects</button></p>`) : null}
      ${raw(ui.table({ name: "ai-projects", caption: "Projects", rows: A.by_project, columns: [
        { key: "project", label: "Project", wrap: true, render: r => html`<button class="linkish" type="button" data-project="${r.project}" data-key="proj-${r.project}">${r.project}</button>
          <div class="sub-line">${(r.tools || []).map(f.toolName).join(", ")} · ${r.first_day === r.last_day ? f.fmtDay(r.first_day) : `${f.fmtDay(r.first_day)} – ${f.fmtDay(r.last_day)}`}</div>` },
        { key: "sessions", label: "Sessions", num: true, render: r => f.num(r.sessions) },
        { key: "tokens", label: "Tokens", num: true, render: r => f.compact(r.tokens) },
        { key: "cost_usd", label: "Spend", num: true, render: r => barCell(r.cost_usd, prmax, cost(r)) }] }))}`);
    drawSessions(ctx);

    const smax = f.maxOf(A.skills || [], r => r.cost_usd);
    setHTML($("#ai-skills-body"), !(A.skills || []).length ? ui.empty("No skills or commands in this range.") : ui.table({
      name: "ai-skills", caption: "Skills and commands", rows: A.skills.slice(0, 25), columns: [
        { key: "skill", label: "Skill", render: r => html`${r.skill}${r.exact ? null : raw(html` <span class="pill">estimated</span>`)}
          <div class="sub-line">${(r.tools || []).map(f.toolName).join(", ")} · ${f.plural((r.projects || []).length, "project")}</div>` },
        { key: "invocations", label: "Uses", num: true, render: r => f.num(r.invocations) },
        { key: "per", label: "Per use", num: true, render: r => r.invocations ? f.usd(r.cost_usd / r.invocations) : "—" },
        { key: "cost_usd", label: "Spend", num: true, render: r => barCell(r.cost_usd, smax, html`${f.usd(r.cost_usd)}`) }] }));
    const b = A.bloat || {}, comp = A.composition || [], cmax = f.maxOf(comp, r => r.tokens);
    setHTML($("#ai-context-body"), html`<dl class="facts"><dt>Median fixed context</dt><dd>${f.compact(b.median)} tokens</dd>
      <dt>Average</dt><dd>${f.compact(b.average)} tokens</dd><dt>Sessions measured</dt><dd>${f.num(b.samples)}</dd></dl>
      ${raw(!comp.length ? ui.empty("No content measured in this range.") : ui.table({ name: "ai-comp", caption: "Conversation content", rows: comp, columns: [
        { key: "category", label: "Content" }, { key: "share", label: "Share", num: true, render: r => `${r.share}%` },
        { key: "tokens", label: "Tokens (est.)", num: true, render: r => barCell(r.tokens, cmax, html`${f.compact(r.tokens)}`) }] }))}`);
    setHTML($("#ai-reco-body"), !(A.suggestions || []).length ? ui.empty("Nothing stands out in this range.")
      : html`<ul class="reco">${raw(A.suggestions.map(r => html`<li><strong>${r.title}</strong> <span class="pill">about ${f.usd(r.impact_usd)}</span>
        <div>${r.message}</div><div class="muted">${r.action}</div></li>`))}</ul>`);
  },
};
