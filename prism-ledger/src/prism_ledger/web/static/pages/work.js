// Work: every epic with its progress; each opens its task graph.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $ } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);
const charts = await import(`../charts.js${v}`);

// The bar's segments and the count columns use the same four states, so both add up to the epic's tasks.
const STATES = [
  { key: "done", name: "Done", sw: "good", how: "Tasks verified, merged, released or closed." },
  { key: "failed", name: "Failed", sw: "bad", how: "Tasks blocked on a failure that needs the owner (shown as Failed in the task graph)." },
  { key: "openOnly", name: "Open", sw: "s1", how: "Every other task still in the plan: draft, queued, running, in review, waiting on CI or paused." },
  { key: "stopped", name: "Stopped", sw: "other", how: "Tasks cancelled, abandoned or superseded by a newer plan." },
];

function progress(w) {
  const t = w.tasks || 0;
  const pc = n => t ? `${(100 * (n || 0) / t).toFixed(1)}%` : "0%";
  const said = `${STATES.map(s => `${f.num(w[s.key] || 0)} ${s.name.toLowerCase()}`).join(", ")} of ${f.plural(t, "task")}`;
  return html`<div class="progress" role="img" aria-label="${said}" title="${said}">${raw(STATES.map(s =>
    html`<span class="${s.key}" data-w="${pc(w[s.key])}"></span>`))}</div>`;
}

const key = () => html`<div class="work-key">${raw(charts.legend(STATES))}</div>`;

const failedCount = w => (w.graph?.nodes || []).filter(n => n.label === "Failed" && !n.removed).length;

function draw(ctx) {
  const D = ctx.store.data;
  if (!D) return;
  const q = ctx.store.q || "";
  const rows = (D.work || []).filter(w => f.matches(q, w.epic, w.title, w.repo, w.status, w.host)).map(w => { const failed = failedCount(w); return { ...w, failed, openOnly: Math.max(0, (w.open || 0) - failed) }; });
  const columns = [
    { key: "epic", label: "Epic", wrap: true, render: w => html`<a href="${ctx.href(ctx.epicPath(w.repo, w.epic))}" data-nav>${w.epic || "—"}</a>
      <div class="sub-line clamp2" title="${w.title || ""}">${f.headline(w.title)}</div>${!ctx.filters.repo && w.repo ? raw(html`<div class="sub-line">${f.repoShort(w.repo)}</div>`) : null}` },
    { key: "status", label: "Status", render: w => html`<span class="state">${String(w.status || "—").replaceAll("_", " ")}</span>` },
    { key: "progress", label: "Progress", sortValue: w => (w.tasks ? w.done / w.tasks : 0), render: progress },
    { key: "done", label: "Done", num: true, render: w => f.num(w.done) },
    { key: "openOnly", label: "Open", num: true, render: w => f.num(w.openOnly) },
    { key: "failed", label: "Failed", num: true, render: w => w.failed ? html`<span class="pill bad">${w.failed}</span>` : "0" },
    { key: "stopped", label: "Stopped", num: true, render: w => f.num(w.stopped) },
    { key: "active_at", label: "Last activity", render: w => f.when(w.active_at) }];
  if (ctx.scoped()) columns.push({ key: "host", label: "Owner", render: w => ctx.ownerOfHost(w.host) });
  const body = $("#work-list-body");
  setHTML(body, !(D.work || []).length ? ui.empty("No Factory epics yet.")
    : !rows.length ? ui.empty("No epics match.")
    : html`${raw(key())}${raw(ui.table({ name: "work", caption: "Epics", rows, sort: ctx.store.sorts.work, columns }))}`);
  $("#work-count").textContent = `${f.plural(rows.length, "epic")}${q ? " match" + (rows.length === 1 ? "es" : "") : ""}`;
}

export default {
  title: "Work",
  filters: ["repo", "scope"],
  poll: true,
  mount(ctx) {
    ctx.store.sorts ||= { work: { key: "active_at", dir: -1 } };
    setHTML(ctx.view, html`<div class="page-head"><div><h1>Work</h1><p class="sub">Every Factory epic with its tasks by state. Open an epic for its task graph.</p></div></div>
      ${raw(ui.card({ id: "work-list", title: "Epics", tools: html`<label class="inline"><span class="sr-only">Filter epics</span>
        <input type="search" id="work-q" placeholder="Filter epics…" value="${ctx.store.q || ""}" data-key="work-q"></label>
        <span class="small muted" id="work-count" aria-live="off"></span>` }))}`);
    $("#work-q").addEventListener("input", ev => { ctx.store.q = ev.target.value; draw(ctx); });
    ui.sortable(ctx.view, ctx.store.sorts, () => draw(ctx));
  },
  load(ctx, signal) {
    return ctx.get("/api/summary", { days: ctx.filters.days, repo: ctx.filters.repo }, signal);
  },
  render(ctx, D) {
    ctx.setRepos(D.repos);
    ctx.store.data = D;
    draw(ctx);
  },
};
