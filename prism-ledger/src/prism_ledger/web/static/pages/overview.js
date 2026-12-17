// Overview: totals, what needs attention, the spend trend and how fresh each machine's data is.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $ } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);
const { settle } = await import(`../api.js${v}`);
const S = await import(`./shared.js${v}`);

const STALE_HOURS = 24;

function hasNoData(d) {
  const s = d.summary, a = d.sessions;
  if (s instanceof Error || a instanceof Error) return false;
  return !(s.work || []).length && !s.kpi?.invocations && !(s.sessions || []).length && !a.totals?.sessions;
}

function checklist(ctx, d) {
  const m = d.machines && !(d.machines instanceof Error) ? d.machines : { devices: [], uploads: [] };
  const steps = ctx.local ? [
    [!(d.sessions instanceof Error) && d.sessions.totals?.sessions > 0, html`Scan this machine's AI tool logs: <code>prism-ledger scan</code>`],
    [!(d.summary instanceof Error) && (d.summary.work || []).length > 0, html`Run Factory work on this machine (its epics and tasks appear here)`],
    [!(d.summary instanceof Error) && (d.summary.runs || []).length > 0, html`Keep it current in the background: <code>prism-ledger service install</code>`],
  ] : [
    [(m.devices || []).some(x => !x.revoked_at), html`Connect a machine: <code>prism-ledger login --portal ${ctx.origin}</code>`],
    [(m.uploads || []).some(u => u.source === "tokens"), html`Keep the scanner and uploads running: <code>prism-ledger service install</code>`],
    [(m.uploads || []).length > 0, html`First upload: <code>prism-ledger push</code> (or wait for the hourly sync)`],
  ];
  return html`<section class="card" aria-labelledby="start-h"><h2 id="start-h">Get started</h2>
    <p class="sub">No data yet. These steps tick themselves as data arrives.</p>
    <ol class="checklist">${raw(steps.map(([done, text]) => html`<li class="${done ? "done" : ""}">${raw(text)}<span class="sr-only">${done ? " (done)" : " (not done yet)"}</span></li>`))}</ol></section>`;
}

function attention(ctx, d) {
  const items = [];
  const s = d.summary;
  if (!(s instanceof Error)) {
    for (const w of s.work || []) {
      const failed = (w.graph?.nodes || []).filter(n => n.label === "Failed" && !n.removed);
      for (const n of failed.slice(0, 5)) {
        items.push(html`<li><span class="pill bad">Failed</span><span><a href="${ctx.href(ctx.epicPath(w.repo, w.epic), { task: n.task })}" data-nav>${n.task}</a>
          in ${w.epic}${w.repo ? ` (${f.repoShort(w.repo)})` : ""}: ${n.reason || "blocked"}</span></li>`);
      }
      if (w.status === "awaiting_approval") {
        items.push(html`<li><span class="pill">Approval</span><span><a href="${ctx.href(ctx.epicPath(w.repo, w.epic))}" data-nav>${w.epic}</a> is waiting for plan approval</span></li>`);
      }
    }
    if (s.kpi?.unknown_cost_invocations > 0) {
      items.push(html`<li><span class="pill">Cost</span><span>${f.plural(s.kpi.unknown_cost_invocations, "Factory agent run")} without a reported or estimated cost. <a href="${ctx.href("/spend")}" data-nav>See spend</a></span></li>`);
    }
  }
  if (!(d.sessions instanceof Error) && d.sessions.totals?.unpriced_tokens > 0) {
    items.push(html`<li><span class="pill">Prices</span><span>${f.compact(d.sessions.totals.unpriced_tokens)} tokens from models without a listed price. <a href="${ctx.href("/ai")}" data-nav>See AI sessions</a></span></li>`);
  }
  for (const m of stale(ctx, d)) {
    items.push(html`<li><span class="pill">Stale</span><span>${m.name} last uploaded ${f.ago(m.at)}. <a href="${ctx.href("/machines")}" data-nav>See machines</a></span></li>`);
  }
  return items;
}

function stale(ctx, d) {
  if (ctx.local) {
    const run = !(d.summary instanceof Error) && d.summary.runs?.[0];
    return run && f.hoursSince(run.finished_at || run.started_at) > STALE_HOURS ? [{ name: "The ledger", at: run.finished_at || run.started_at }] : [];
  }
  if (!d.machines || d.machines instanceof Error) return [];
  const latest = {};
  for (const u of d.machines.uploads || []) if (!latest[u.host] || u.last_seen > latest[u.host]) latest[u.host] = u.last_seen;
  const out = [];
  for (const dev of d.machines.devices || []) {
    if (dev.revoked_at) continue;
    const at = [dev.last_used_at, latest[dev.name]].filter(Boolean).sort().pop();
    if (f.hoursSince(at) > STALE_HOURS) out.push({ name: dev.name || "A machine", at });
  }
  return out;
}

function freshness(ctx, d, body) {
  if (ctx.local) {
    const s = d.summary;
    if (s instanceof Error) { setHTML(body, ui.failed(s, "freshness")); return; }
    const run = s.runs?.[0];
    const src = s.source === "local" ? "This machine's own data, read live" : "The Postgres ledger";
    setHTML(body, html`<dl class="facts"><dt>Source</dt><dd>${src}${s.live_factory ? " + live data from this machine" : ""}</dd>
      <dt>Last collection</dt><dd>${run ? `${f.when(run.finished_at || run.started_at)} (${f.ago(run.finished_at || run.started_at)}) · ${run.host} · ${run.status}` : "None recorded"}</dd></dl>
      ${s.fallback ? raw(html`<p class="banner">${s.fallback}</p>`) : null}`);
    return;
  }
  const m = d.machines;
  if (m instanceof Error) { setHTML(body, ui.failed(m, "machines")); return; }
  const rows = m.uploads || [];
  if (!rows.length) { setHTML(body, html`${raw(ui.empty("No uploads yet."))}<p><a href="${ctx.href("/connect")}" data-nav>Connect a machine</a></p>`); return; }
  const columns = [
    { key: "host", label: "Machine", render: r => ctx.scoped() ? html`${r.host}<div class="sub-line">${ctx.ownerLabel(r.owner)}</div>` : r.host },
    { key: "source", label: "Data", render: r => ({ factory: "Factory", tokens: "AI sessions" }[r.source] || r.source) },
    { key: "last_seen", label: "Last upload", render: r => html`${f.ago(r.last_seen)}${f.hoursSince(r.last_seen) > STALE_HOURS ? raw(html`<div class="sub-line"><span class="pill">stale</span></div>`) : null}` }];
  setHTML(body, ui.table({ name: "fresh", caption: "Last upload per machine", rows: rows.slice(0, 20), columns }));
}

export default {
  title: "Overview",
  filters: ["days", "repo", "scope"],
  poll: true,
  mount(ctx) {
    setHTML(ctx.view, html`<div class="page-head"><div><h1>Overview</h1>
      <p class="sub" id="ov-sub">Factory work, spend and AI sessions</p></div></div>
      <div id="ov-start"></div>
      <section class="kpis" id="ov-kpis" aria-label="Totals">${raw(ui.skeleton())}</section>
      <div class="grid2">
        ${raw(ui.card({ id: "ov-attention", title: "Needs attention", sub: "Failed tasks, epics waiting for approval, missing prices and stale machines" }))}
        ${raw(ui.card({ id: "ov-fresh", title: ctx.local ? "Data freshness" : "Machine freshness", sub: ctx.local ? "Where this page reads from" : "Last upload from each machine" }))}
      </div>
      ${raw(ui.card({ id: "ov-trend", title: "Factory spend per day", sub: "Reported and estimated USD by agent role" }))}
      <div id="ov-members"></div>`);
  },
  load(ctx, signal) {
    const tasks = {
      summary: () => ctx.get("/api/summary", { days: ctx.filters.days, repo: ctx.filters.repo }, signal),
      sessions: () => ctx.get("/api/sessions", { days: ctx.filters.days }, signal),
    };
    if (!ctx.local) tasks.machines = () => ctx.get("/api/machines", {}, signal);
    return settle(tasks);
  },
  render(ctx, d) {
    const s = d.summary;
    if (!(s instanceof Error)) ctx.setRepos(s.repos);
    setHTML($("#ov-start"), hasNoData(d) ? checklist(ctx, d) : html``);
    // Local mode reads Factory data from the shared ledger when one is configured, and AI sessions from this machine.
    $("#ov-sub").textContent = !ctx.local ? "Factory work, spend and AI sessions"
      : s instanceof Error || s.source !== "postgres" ? "Factory work, spend and AI sessions on this machine"
      : "Factory work from the shared ledger, and AI sessions on this machine";
    setHTML($("#ov-kpis"), s instanceof Error ? ui.failed(s, "totals") : html`${raw(S.overviewKpis(s.kpi || {}, d.sessions))}`);
    const items = attention(ctx, d);
    setHTML($("#ov-attention-body"), items.length ? html`<ul class="attention">${raw(items.slice(0, 15))}</ul>${items.length > 15 ? raw(html`<p class="sub">and ${items.length - 15} more</p>`) : null}`
      : html`<p class="empty"><span class="pill good">All clear</span> Nothing needs attention.</p>`);
    freshness(ctx, d, $("#ov-fresh-body"));
    ui.fill("ov-trend", s, (body, D) => S.drawDailySpend(body, D, ctx.filters.days, "ov-daily"), { what: "spend" });
    const members = $("#ov-members");
    if (ctx.admin && ctx.filters.scope === "all") {
      setHTML(members, ui.card({ id: "ov-cmp", title: "Members", sub: "Open a member to see only their data", body: ui.table({
        name: "members-cmp", caption: "Members", rows: ctx.members.filter(m => m.status === "active"), columns: [
          { key: "email", label: "Member", render: m => html`<a href="${ctx.href(location.pathname, { scope: m.id })}" data-nav data-scope="${m.id}">${m.email || m.id}</a>` },
          { key: "role", label: "Role" }, { key: "machines", label: "Machines", num: true, render: m => f.num(m.machines) },
          { key: "last_upload", label: "Last upload", render: m => f.ago(m.last_upload) }],
      }) }));
    } else members.replaceChildren();
  },
};
