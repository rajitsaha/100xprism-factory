// Cards used by more than one page: Factory spend per day, spend by task, test runs, KPIs.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, safeGithubUrl, safeCheckUrl, ghLink } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);
const charts = await import(`../charts.js${v}`);

/** "#603" linked to GitHub when the repo and number are safe, else plain text. */
export const ghNumber = (repo, kind, n) => {
  if (!n) return html`—`;
  return ghLink(safeGithubUrl(repo, kind, n), kind === "pull" ? `PR #${n}` : `#${n}`);
};

// How each Factory figure is calculated, shown by the ⓘ beside it.
export const HOW = {
  factory: "Factory agent runs (each run's provider-reported cost, or list-price estimate when none was reported) plus orchestration: the Claude Code or Codex session that drove Factory, priced at API list prices on the days it ran Factory commands.",
  provider: "Sum of the cost the agent CLI reported for each Factory run (Claude Code reports its own cost).",
  estimated: "Runs with no reported cost, priced from their token counts at API list prices, plus orchestration (always list-price estimates).",
  orchestration: "Your Claude Code or Codex session that ran state-changing Factory commands (run, task start/advance/retry, plan, release). Its usage on those days is priced at API list prices and split between epics by their share of its commands. It is removed from AI sessions, so it is never counted twice.",
  unknown: "Factory agent runs with neither a reported cost nor a model with a listed price. They are left out of every spend figure.",
  runs: "Each worker, reviewer or fixer session Factory launched. Tasks counts distinct tasks with at least one run.",
  tokens: "Input + output + cache reads + cache writes of every Factory run and orchestration session in the range.",
  time: "Sum of each Factory run's active time, as Factory measured it.",
  perTask: "Factory spend divided by the number of tasks with spend in the range.",
  total: "Factory spend plus AI sessions spend. The two never overlap: Factory's agents use their own config folders, and orchestration sessions are taken out of AI sessions.",
  ai: "Your own Claude Code, Codex, Cursor, Pi and Antigravity sessions found by `prism-ledger scan`, priced at API list prices, minus the days a session spent orchestrating Factory. Models without a listed price are left out.",
};

// Factory's own work: its agent runs (workers, reviewers, fixers) and the session that orchestrated them.
export function factoryKpis(k) {
  return [
    ["Factory spend", f.usd(k.known_cost_usd), "Agent runs + orchestration", false, HOW.factory],
    ["Provider-reported", f.usd(k.provider_cost_usd), "Cost the agent CLI reported", false, HOW.provider],
    ["Estimated", f.usd(k.estimated_cost_usd), "API list prices", false, HOW.estimated],
    ["Orchestration", f.usd(k.orchestrator_cost_usd), f.plural(k.orchestrator_sessions || 0, "driving session"), false, HOW.orchestration],
    ["Unknown cost", f.num(k.unknown_cost_invocations), "Agent runs with no reported or estimated cost", k.unknown_cost_invocations > 0, HOW.unknown],
    ["Agent runs", f.num(k.invocations), `${f.num(k.tasks)} tasks`, false, HOW.runs],
    ["Tokens", f.compact(k.tokens), "Incl. cache reads/writes", false, HOW.tokens],
    ["Agent time", f.dur(k.active_seconds), "Active run time", false, HOW.time],
    ["Cost per task", k.tasks ? f.usd(k.known_cost_usd / k.tasks) : "—", "Factory spend ÷ tasks", false, HOW.perTask],
  ].map(ui.kpi);
}

// The Overview's headline: everything spent, then its two parts, which never overlap.
export function overviewKpis(k, ai) {
  const factory = k.known_cost_usd || 0;
  const orchestration = k.orchestrator_cost_usd || 0;
  const aiAll = ai && !(ai instanceof Error) ? ai.totals?.cost_usd : null;
  const aiCost = aiAll == null ? null : Math.max(0, aiAll - orchestration);  // orchestration is shown under Factory
  return [
    ["Total spend", aiCost == null ? f.usd(factory) : f.usd(factory + aiCost),
      aiCost == null ? "Factory only: AI sessions unavailable" : "Factory + your other AI sessions", false, HOW.total],
    ["Factory spend", f.usd(factory),
      `${f.plural(k.invocations || 0, "agent run")} · ${f.usd(orchestration)} orchestration`, false, HOW.factory],
    ["AI sessions", aiCost == null ? "—" : f.usd(aiCost),
      aiCost == null ? "Unavailable" : `${f.plural(ai.totals?.sessions || 0, "session")} · API list prices`, false, HOW.ai],
    ["Unknown cost", f.num(k.unknown_cost_invocations), "Factory agent runs with no reported or estimated cost", k.unknown_cost_invocations > 0, HOW.unknown],
    ["Tokens", f.compact(k.tokens), "Factory, incl. cache reads/writes", false, HOW.tokens],
    ["Cost per task", k.tasks ? f.usd(factory / k.tasks) : "—", "Factory spend ÷ tasks", false, HOW.perTask],
  ].map(ui.kpi);
}

const ROLES = [
  { key: "worker", name: "Worker", sw: "s1", cls: "f-s1", how: "Factory worker runs: the agent that writes the code for a task." },
  { key: "reviewer", name: "Reviewer", sw: "s2", cls: "f-s2", how: "Factory reviewer runs: the independent agent that reviews each task's change." },
  { key: "orchestrator", name: "Orchestrator", sw: "s3", cls: "f-s3", how: HOW.orchestration },
  { key: "other", name: "Other", sw: "other", cls: "f-other", how: "Factory runs in any other role, such as a CI fixer." },
];

/** Factory spend per day, stacked by role, with its table view. */
export function drawDailySpend(body, D, days, name = "daily") {
  const rows = (D.by_day || []).filter(r => f.isDay(r.day));
  const range = f.dayRange(days, rows);
  const by = role => Object.fromEntries(rows.filter(r => r.role === role).map(r => [r.day, r.cost_usd]));
  const meta = {};
  rows.forEach(r => { const m = (meta[r.day] ||= { inv: 0, unk: 0 }); m.inv += r.invocations || 0; m.unk += r.unknown || 0; });
  const values = Object.fromEntries(ROLES.map(r => [r.key, by(r.key)]));
  setHTML(body, html`${raw(charts.legend(ROLES.map(({ name: n, sw, how }) => ({ name: n, sw, how }))))}
    <div class="chart" id="${name}-chart"></div>
    <details><summary>Show as table</summary><div id="${name}-table"></div></details>`);
  charts.dayBars(body.querySelector(`#${name}-chart`), {
    days: range, label: "Factory spend per day, stacked by worker, reviewer, orchestrator and other",
    series: ROLES.map(r => ({ name: r.name, cls: r.cls, values: values[r.key] })),
    fmt: x => "$" + f.compact(x),
    tip: d => html`${raw(ROLES.map(r => ui.tipRow(r.name, f.usd(values[r.key][d] || 0), r.sw)))}
      ${raw(ui.tipRow("Runs and sessions", f.num(meta[d]?.inv || 0)))}
      ${meta[d]?.unk ? raw(ui.tipRow("Unknown cost", f.num(meta[d].unk))) : null}`,
  });
  const tableRows = range.filter(d => meta[d]).reverse().map(d => ({
    day: d, ...Object.fromEntries(ROLES.map(r => [r.key, values[r.key][d] || 0])), inv: meta[d].inv }));
  setHTML(body.querySelector(`#${name}-table`), tableRows.length ? ui.table({
    name: `${name}-table`, caption: "Factory spend per day", rows: tableRows, columns: [
      { key: "day", label: "Day", render: r => f.fmtDay(r.day) + ` (${r.day})` },
      ...ROLES.map(r => ({ key: r.key, label: r.name, num: true, render: x => f.usd(x[r.key]) })),
      { key: "inv", label: "Runs and sessions", num: true, render: r => f.num(r.inv) }],
  }) : ui.empty("No spend in this range."));
}

/** Spend by model: horizontal bars and a table view. */
export function drawModels(body, D) {
  const rows = (D.by_model || []).slice(0, 12);
  setHTML(body, html`<div class="chart" id="models-chart"></div><details><summary>Show as table</summary><div id="models-table"></div></details>`);
  charts.hbars(body.querySelector("#models-chart"), {
    rows, label: r => r.model, value: r => r.cost_usd || 0, fmt: f.usd, ariaLabel: "Factory spend by model",
    tip: r => html`${raw(ui.tipRow("Spend", f.usd(r.cost_usd)))}${raw(ui.tipRow("Estimated", f.usd(r.estimated_usd)))}
      ${raw(ui.tipRow("Sessions", f.num(r.invocations)))}${raw(ui.tipRow("Unknown cost", f.num(r.unknown)))}`,
  });
  setHTML(body.querySelector("#models-table"), ui.table({
    name: "models-table", caption: "Factory spend by model", rows: D.by_model || [], columns: [
      { key: "model", label: "Model" }, { key: "invocations", label: "Sessions", num: true, render: r => f.num(r.invocations) },
      { key: "unknown", label: "Unknown cost", num: true, render: r => f.num(r.unknown) },
      { key: "cost_usd", label: "Spend", num: true, render: r => f.usd(r.cost_usd) }],
  }));
}

const spendCell = r => html`<div class="cell-bar">${f.usd(r.cost_usd)}${r.estimated_usd ? raw(html` <span class="pill">${f.usd(r.estimated_usd)} estimated</span>`) : null}${r.unknown ? raw(html` <span class="pill">+${r.unknown} unknown</span>`) : null}</div>`;

/** Every Factory task with its issue, PR, sessions, tokens and cost. */
export function taskTable(rows, { sort, name = "tasks", showRepo = true, limit = 0 }) {
  return ui.table({
    name, caption: "Spend by task", rows, sort, limit, columns: [
      { key: "task", label: "Task", render: r => html`${r.task || (r.orchestration ? "Orchestration" : "unattributed")}${showRepo && r.repo ? raw(html`<div class="sub-line">${f.repoShort(r.repo)}</div>`) : null}` },
      { key: "epic", label: "Epic", render: r => r.epic || "—" },
      { key: "issue", label: "Issue", render: r => ghNumber(r.repo, "issues", r.issue) },
      { key: "pr", label: "PR", render: r => ghNumber(r.repo, "pull", r.pr) },
      { key: "invocations", label: "Sessions", num: true, render: r => f.num(r.invocations) },
      { key: "tokens", label: "Tokens", num: true, render: r => f.compact(r.tokens) },
      { key: "active_seconds", label: "Agent time", num: true, render: r => f.dur(r.active_seconds) },
      { key: "cost_usd", label: "Spend", num: true, render: spendCell },
      { key: "last_at", label: "Last activity", render: r => f.when(r.last_at) }],
  });
}

/** Local checks and GitHub CI runs. */
export function testRunsTable(runs, { name, owner = null }) {
  if (!runs.length) return ui.empty("No runs recorded in this range.");
  const columns = [
    { key: "name", label: "Check", render: r => ghLink(safeCheckUrl(r.url), r.name || "—") },
    { key: "status", label: "Status", render: r => statusPill(r.status) },
    { key: "task", label: "Task / PR", render: r => [f.repoShort(r.repo), r.epic, r.task, r.pr ? `PR #${r.pr}` : ""].filter(Boolean).join(" · ") || "—" },
    { key: "sha", label: "Commit", render: r => html`<code>${String(r.sha || "—").slice(0, 12)}</code>` },
    { key: "at", label: "Time", render: r => f.when(r.at) }];
  if (owner) columns.push({ key: "host", label: "Owner", render: r => owner(r.host) });
  return ui.table({ name, caption: "Test runs", rows: runs.slice(0, 200), columns });
}

export function statusPill(status) {
  const s = String(status || "—");
  const cls = /^(pass|passed|success|ok|green)$/i.test(s) ? "good" : /^(fail|failed|failure|error|timed_out|cancelled)$/i.test(s) ? "bad" : "neutral";
  return html`<span class="pill ${cls}">${s}</span>`;
}

/** Card ids rendered with a skeleton, for mount(). */
export const cards = list => html`${raw(list.map(c => ui.card(c)))}`;
