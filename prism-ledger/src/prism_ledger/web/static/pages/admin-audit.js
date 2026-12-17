// Admin: the audit log (newest 500 entries).
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $ } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);

const detailText = d => {
  if (d == null || d === "") return "—";
  if (typeof d === "string") return d;
  try { return JSON.stringify(d); } catch { return "—"; }
};

function draw(ctx) {
  const q = ctx.store.q || "";
  const rows = (ctx.store.data || []).filter(r => f.matches(q, r.action, r.target, r.actor, detailText(r.detail)));
  setHTML($("#audit-body"), rows.length ? ui.table({ name: "audit", caption: "Audit log", rows, sort: ctx.store.sorts.audit, limit: ctx.store.all ? 0 : 200, columns: [
    { key: "at", label: "When", render: r => f.when(r.at) },
    { key: "actor", label: "Who", render: r => r.actor || "system" },
    { key: "action", label: "Action", render: r => html`<code>${r.action || "—"}</code>` },
    { key: "target", label: "Target", wrap: true, render: r => r.target === "all" ? "everyone" : r.target ? (ctx.emails[r.target] || r.target) : "—" },
    { key: "detail", label: "Detail", wrap: true, sortable: false, render: r => detailText(r.detail).slice(0, 300) }] })
    : ui.empty(q ? "No entries match." : "The audit log is empty."));
}

export default {
  title: "Audit log",
  filters: [],
  poll: true,
  mount(ctx) {
    ctx.store.sorts ||= { audit: { key: "at", dir: -1 } };
    setHTML(ctx.view, html`<div class="page-head"><div><h1>Audit log</h1><p class="sub">Sign-in decisions, role changes, deletions, machine changes and every admin view of others' data</p></div></div>
      ${raw(ui.card({ id: "audit", title: "Latest entries", tools: html`<label class="inline"><span class="sr-only">Filter the audit log</span>
        <input type="search" id="audit-q" placeholder="Filter by action, person or target" data-key="audit-q" value="${ctx.store.q || ""}"></label>` }))}`);
    $("#audit-q").addEventListener("input", ev => { ctx.store.q = ev.target.value; draw(ctx); });
    ui.sortable(ctx.view, ctx.store.sorts, () => draw(ctx));
  },
  load(ctx, signal) {
    return ctx.get("/api/admin/audit", {}, signal);
  },
  render(ctx, data) {
    ctx.store.data = data.audit || [];
    draw(ctx);
  },
};
