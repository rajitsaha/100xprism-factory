// Spend: Factory spend per day and by model, session tokens, session usage, every task, test runs.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $ } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);
const charts = await import(`../charts.js${v}`);
const S = await import(`./shared.js${v}`);

const TOKEN_COLUMNS = [["input_tokens", "Input"], ["output_tokens", "Output"], ["cache_read_tokens", "Cache read"], ["cache_creation_tokens", "Cache write"]];
const USAGE_VIEWS = [["invocation_usage", "Factory sessions"], ["by_pr", "Pull requests"], ["by_activity", "Activities"], ["external_sessions", "All AI sessions (scanner)"]];

function drawTokens(ctx) {
  const D = ctx.store.data;
  const source = ctx.store.tokenSource || ((D.factory_sessions || []).length ? "factory_sessions" : "sessions");
  $("#token-source").value = source;
  const rows = (D[source] || []).filter(r => f.isDay(r.day));
  $("#tok-sub").textContent = source === "factory_sessions" ? "Factory workers and reviewers by provider and model"
    : "Every session the scanner found, from every machine you can see";
  const days = f.dayRange(ctx.filters.days, rows);
  const tot = {}, models = {};
  rows.forEach(r => { tot[r.day] = (tot[r.day] || 0) + (r.tokens || 0); (models[r.day] ||= []).push(r); });
  const body = $("#tok-body");
  setHTML(body, html`<div class="chart" id="tok-chart"></div><details><summary>Show as table</summary><div id="tok-table"></div></details>`);
  charts.dayBars($("#tok-chart"), {
    days, label: `Session tokens per day, ${source === "factory_sessions" ? "Factory sessions" : "all AI sessions"}`,
    series: [{ name: "Tokens", cls: "f-s1", values: tot }], fmt: f.compact,
    tip: d => html`${raw((models[d] || []).slice().sort((a, b) => b.tokens - a.tokens).slice(0, 8).map(r => ui.tipRow(r.model, f.compact(r.tokens))))}`,
  });
  setHTML($("#tok-table"), rows.length ? ui.table({
    name: "tok-table", caption: "Session tokens per day", rows: rows.slice().reverse(), columns: [
      { key: "day", label: "Day" }, { key: "model", label: "Model" },
      { key: "tokens", label: "Tokens", num: true, render: r => f.num(r.tokens) }],
  }) : ui.empty("No sessions in this range."));
}

function drawUsage(ctx) {
  const D = ctx.store.data;
  const view = ctx.store.usageView || "invocation_usage";
  const q = (ctx.store.usageQ || "").toLowerCase().trim();
  const rows = (D[view] || []).filter(r => f.matches(q, r.repo, r.pr, r.task, r.activity, r.provider, r.model, r.project, r.invocation_id,
    r.session_key, Object.keys(r.activity_breakdown || {})));
  const total = view === "external_sessions" ? D.external_token_totals || {} : D.token_totals || {};
  const totalTokens = TOKEN_COLUMNS.reduce((s, [k]) => s + (total[k] || 0), 0);
  const spend = r => {
    const est = r.estimated_usd ?? (r.cost_source === "estimated" ? r.cost_usd : null);
    return html`${f.usd(r.cost_usd)}${est ? raw(html` <span class="pill">${f.usd(est)} estimated</span>`) : null}${r.unknown ? raw(html` <span class="pill">${f.num(r.unknown)} unknown</span>`) : null}`;
  };
  const heading = r => {
    if (view === "by_activity") return html`${f.activityName(r.activity)}`;
    const pr = r.pr ? `PR #${r.pr}` : "";
    const detail = [f.repoShort(r.repo) || r.project, pr, r.task, r.provider, r.model].filter(Boolean).join(" · ");
    const slices = Object.entries(r.activity_breakdown || {});
    return html`<div>${r.invocation_id || r.session_key || pr || "—"}</div><div class="sub-line">${detail}</div>
      ${r.activity ? raw(html`<div class="sub-line">${f.activityName(r.activity)}</div>`) : null}
      ${slices.length ? raw(html`<details><summary>Measured activities</summary><ul>${raw(slices.map(([name, fields]) => html`<li>${f.activityName(name)} · ${TOKEN_COLUMNS
        .filter(([k]) => fields?.[k] != null).map(([k, label]) => `${f.num(fields[k])} ${label.toLowerCase()}`).join(" · ")}${fields?.cost_usd == null ? "" : ` · ${f.usd(fields.cost_usd)}`}</li>`))}</ul></details>`) : null}`;
  };
  const columns = [{ key: "id", label: "Session or activity", sortable: false, wrap: true, render: heading },
    ...TOKEN_COLUMNS.map(([k, label]) => ({ key: k, label, num: true, render: r => f.num(r[k]) })),
    { key: "cost_usd", label: "Cost", num: true, render: spend }];
  if (ctx.scoped() && (view === "invocation_usage" || view === "external_sessions")) columns.push({ key: "host", label: "Owner", render: r => ctx.ownerOfHost(r.host) });
  const footer = html`<tr><th scope="row">Source total · ${f.num(totalTokens)} tokens</th>${raw(TOKEN_COLUMNS.map(([k]) => html`<td class="num">${f.num(total[k] || 0)}</td>`))}<td class="num">${raw(spend(total))}</td>${columns.length > 6 ? raw(html`<td></td>`) : null}</tr>`;
  const limit = ctx.store.usageAll ? 0 : 25;
  setHTML($("#usage-body"), rows.length ? html`${raw(ui.table({ name: "usage", caption: "Session usage", rows, columns, footer, limit }))}
    ${limit && rows.length > limit ? raw(html`<p><button class="btn small" type="button" id="usage-all">Show all ${f.num(rows.length)} rows</button></p>`) : null}` : ui.empty("No usage matches."));
  $("#usage-all")?.addEventListener("click", () => { ctx.store.usageAll = true; drawUsage(ctx); });
}

function drawTasks(ctx) {
  const D = ctx.store.data;
  const q = ctx.store.taskQ || "";
  const rows = (D.by_task || []).filter(r => f.matches(q, r.repo, r.epic, r.task, r.issue, r.pr));
  const limit = ctx.store.tasksAll ? 0 : 50;
  setHTML($("#tasks-body"), rows.length ? html`${raw(S.taskTable(rows, { sort: ctx.store.sorts.tasks, showRepo: !ctx.filters.repo, limit }))}
    ${limit && rows.length > limit ? raw(html`<p><button class="btn small" type="button" id="tasks-all">Show all ${f.num(rows.length)} tasks</button></p>`) : null}` : ui.empty(q ? "No tasks match." : "No Factory tasks in this range."));
  $("#tasks-all")?.addEventListener("click", () => { ctx.store.tasksAll = true; drawTasks(ctx); });
}

export default {
  title: "Spend",
  filters: ["days", "repo", "scope"],
  poll: true,
  mount(ctx) {
    const st = ctx.store;
    st.sorts ||= { tasks: { key: "cost_usd", dir: -1 } };
    setHTML(ctx.view, html`<div class="page-head"><div><h1>Spend</h1><p class="sub">Factory spend, session tokens and test runs in the selected range</p></div></div>
      <section class="kpis" id="sp-kpis" aria-label="Totals">${raw(ui.skeleton())}</section>
      <div class="grid2">
        ${raw(ui.card({ id: "sp-daily", title: "Factory spend per day", sub: "Reported and estimated USD by session role" }))}
        ${raw(ui.card({ id: "sp-models", title: "Spend by model", sub: "Reported and estimated USD" }))}
      </div>
      ${raw(ui.card({ id: "tok", title: "Session tokens per day", sub: " ", tools: html`<label class="inline"><span class="small muted">Source</span>
        <select id="token-source"><option value="factory_sessions">Factory sessions</option><option value="sessions">All AI sessions (scanner)</option></select></label>` }))}
      ${raw(ui.card({ id: "usage", title: "Session usage", sub: "Tokens and cost per session, pull request or activity", tools: html`
        <label class="inline"><span class="small muted">Breakdown</span><select id="usage-view">${raw(USAGE_VIEWS.map(([k, l]) => html`<option value="${k}">${l}</option>`))}</select></label>
        <label class="inline"><span class="sr-only">Filter usage</span><input type="search" id="usage-q" placeholder="PR, activity, model or session" data-key="usage-q" value="${st.usageQ || ""}"></label>` }))}
      ${raw(ui.card({ id: "tasks", title: "Spend by task", sub: "Every Factory task with its issue, PR, sessions, tokens and cost", tools: html`
        <label class="inline"><span class="sr-only">Filter tasks</span><input type="search" id="task-q" placeholder="Filter tasks, epics, issues…" data-key="task-q" value="${st.taskQ || ""}"></label>` }))}
      <div class="grid-even">
        ${raw(ui.card({ id: "local-runs", title: "Local test runs" }))}
        ${raw(ui.card({ id: "ci-runs", title: "GitHub CI runs" }))}
      </div>`);
    $("#usage-view").value = st.usageView || "invocation_usage";
    $("#token-source").addEventListener("change", ev => { st.tokenSource = ev.target.value; st.data && drawTokens(ctx); });
    $("#usage-view").addEventListener("change", ev => { st.usageView = ev.target.value; st.usageAll = false; st.data && drawUsage(ctx); });
    $("#usage-q").addEventListener("input", ev => { st.usageQ = ev.target.value; st.data && drawUsage(ctx); });
    $("#task-q").addEventListener("input", ev => { st.taskQ = ev.target.value; st.data && drawTasks(ctx); });
    ui.sortable(ctx.view, st.sorts, () => drawTasks(ctx));
  },
  load(ctx, signal) {
    return ctx.get("/api/summary", { days: ctx.filters.days, repo: ctx.filters.repo }, signal);
  },
  render(ctx, D) {
    ctx.setRepos(D.repos);
    ctx.store.data = D;
    setHTML($("#sp-kpis"), html`${raw(S.factoryKpis(D.kpi || {}))}`);
    S.drawDailySpend($("#sp-daily-body"), D, ctx.filters.days, "sp-daily");
    S.drawModels($("#sp-models-body"), D);
    drawTokens(ctx);
    drawUsage(ctx);
    drawTasks(ctx);
    const owner = ctx.scoped() ? ctx.ownerOfHost : null;
    setHTML($("#local-runs-body"), S.testRunsTable(D.test_runs?.local || [], { name: "local-runs", owner }));
    setHTML($("#ci-runs-body"), S.testRunsTable(D.test_runs?.github || [], { name: "ci-runs", owner }));
  },
};
