/* 100xPrism Factory dashboard.
 *
 * Pure helpers (layout, blocker diffing, formatting) are exported for tests;
 * the renderer polls the authenticated loopback API, applies committed events
 * after the snapshot cursor, and keeps selection and keyboard focus stable.
 */
(function (root) {
  "use strict";

  const LABEL_ORDER = ["Running", "Waiting", "Failed", "Stopped", "Retired", "Passed", "Draft"];

  /** Rank tasks into columns by dependency depth; the orchestrator is column 0. */
  function layout(snapshot) {
    const tasks = snapshot.tasks.filter((t) => !t.removed);
    const byId = Object.fromEntries(tasks.map((t) => [t.task_id, t]));
    const depth = {};
    const visit = (id, seen) => {
      if (depth[id] !== undefined) return depth[id];
      if (seen.has(id)) return 1; // defensive: plans are validated acyclic
      seen.add(id);
      const deps = (byId[id] ? byId[id].depends_on : []).filter((d) => byId[d]);
      depth[id] = deps.length ? 1 + Math.max(...deps.map((d) => visit(d, seen))) : 1;
      return depth[id];
    };
    tasks.forEach((t) => visit(t.task_id, new Set()));
    const columns = {};
    tasks.forEach((t) => (columns[depth[t.task_id]] = columns[depth[t.task_id]] || []).push(t.task_id));
    const nodes = [{ id: "orchestrator", column: 0, row: 0 }];
    Object.keys(columns).sort((a, b) => a - b).forEach((col) => {
      columns[col].forEach((id, row) => nodes.push({ id, column: Number(col), row }));
    });
    const edges = [];
    tasks.forEach((t) => {
      const deps = t.depends_on.filter((d) => byId[d]);
      if (!deps.length) edges.push({ from: "orchestrator", to: t.task_id, satisfied: true, root: true });
    });
    snapshot.edges.forEach((e) => { if (byId[e.from] && byId[e.to]) edges.push({ ...e, root: false }); });
    return { nodes, edges, columns: Object.keys(columns).length + 1 };
  }

  /** Blockers that changed since the previous snapshot (announced politely, once). */
  function changedBlockers(previous, next) {
    const before = Object.fromEntries((previous ? previous.tasks : []).map((t) => [t.task_id, t]));
    const changes = [];
    next.tasks.forEach((t) => {
      const old = before[t.task_id];
      if (!old) return;
      if (old.label !== t.label || old.reason !== t.reason) {
        if (t.label === "Failed" || t.label === "Waiting" || old.label === "Failed" || t.label === "Passed") {
          changes.push(`${t.task_id} ${t.label}: ${t.reason}`);
        }
      }
    });
    return changes;
  }

  function shortSha(sha) { return sha ? String(sha).slice(0, 12) : "—"; }

  function providerName(provider) {
    if (provider === "codex") return "Codex";
    if (provider === "claude") return "Claude";
    return "";
  }

  function activity(task) {
    const name = providerName(task.session?.provider);
    return name ? `${name} · ${task.reason}` : task.reason;
  }

  function usd(value) {
    if (value === null || value === undefined) return "unavailable";
    const n = Number(value);
    if (n > 0 && n < 0.01) return `$${n.toLocaleString("en-US", { maximumFractionDigits: 12 })}`;
    return Number.isFinite(n) ? `$${n.toFixed(2)}` : "unavailable";
  }

  function seconds(value) {
    if (value === null || value === undefined) return "unavailable";
    const s = Math.round(Number(value));
    return s >= 3600 ? `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`
      : s >= 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s}s`;
  }

  function tokens(value) {
    if (value === null || value === undefined) return "unavailable";
    return Number(value).toLocaleString("en-US");
  }

  /** Spend rows for the PR / feature / product view. */
  function spendRows(spend, view) {
    if (view === "product") {
      return [
        { key: "Product (all features)", ...spend.product },
        { key: "Product-wide work", ...spend.product.product_wide },
        { key: "Unattributed", ...spend.unattributed },
      ];
    }
    const table = view === "pr" ? spend.pr : spend.feature;
    return Object.keys(table).map((k) => ({ key: view === "pr" ? `PR #${k}` : k, ...table[k] }));
  }

  /** Requirement → evidence rows for the Evidence view. */
  function evidenceRows(snapshot) {
    const rows = [];
    snapshot.tasks.forEach((t) => {
      ["local_check", "review", "ci", "merge", "regression"].forEach((gate) => {
        const ev = t.evidence[gate];
        rows.push({ task: t.task_id, requirements: t.requirement_ids.join(", "), gate,
          result: ev ? ev.result : "missing", sha: ev ? ev.sha : null, kind: ev ? ev.sha_kind : null,
          url: ev ? ev.url : null, revision: ev ? ev.revision : null });
      });
    });
    return rows;
  }

  const api = { activity, layout, changedBlockers, shortSha, usd, seconds, tokens, spendRows, evidenceRows, LABEL_ORDER };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.FactoryDashboard = api;

  // ------------------------------------------------------------------ renderer
  if (typeof document === "undefined") return;

  const state = { token: null, snapshot: null, cursor: 0, selected: null, view: "graph", spendView: "pr",
    lastRefresh: null, stale: false, worktree: null };

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (k === "class") node.className = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else if (v !== null && v !== undefined && v !== false) node.setAttribute(k, v === true ? "" : v);
    });
    children.flat(Infinity).forEach((c) => node.append(c instanceof Node ? c : document.createTextNode(String(c))));
    return node;
  }

  async function call(path) {
    const resp = await fetch(path, { headers: { Authorization: `Bearer ${state.token}` }, cache: "no-store" });
    if (!resp.ok) throw new Error(`${resp.status}`);
    return resp.json();
  }

  function announce(lines) {
    if (!lines.length) return;
    document.getElementById("announcer").textContent = lines.join(". ");
  }

  async function refresh() {
    try {
      // First load (or reconnect without a snapshot): take a snapshot and its cursor.
      // Afterwards, resume from the last applied cursor and re-read only on change.
      const page = state.snapshot ? await call(`/api/events?after=${state.cursor}`) : { cursor: 0, events: [] };
      if (state.snapshot && !page.events.length) {
        state.stale = false;
        state.lastRefresh = new Date();
        renderStatus();
        return;
      }
      const snap = await call("/api/status");
      announce(changedBlockers(state.snapshot, snap));
      state.snapshot = snap;
      state.cursor = Math.max(page.cursor, snap.cursor);
      state.stale = false;
      state.lastRefresh = new Date();
      render();
    } catch (err) {
      state.stale = true; // keep the last reported status, say it may be out of date
      renderStatus();
    }
  }

  function renderStatus() {
    const status = document.getElementById("status");
    const when = state.lastRefresh ? state.lastRefresh.toLocaleTimeString() : "never";
    status.textContent = state.stale ? `Data may be stale — last successful refresh ${when}. Retrying…`
      : `Live · last refresh ${when} · event ${state.cursor}`;
    status.className = state.stale ? "status stale" : "status";
  }

  function header(snap) {
    const e = snap.epic;
    return el("header", { class: "epic" },
      el("div", {}, el("h1", {}, `${e.epic_id} · ${e.title}`),
        el("p", { class: "muted" }, `${snap.repo} → ${e.target_branch} · plan revision ${e.revision} · owner ${e.owner}`
          + (e.last_event_at ? ` · last change ${new Date(e.last_event_at).toLocaleString()}` : ""))),
      el("ol", { class: "progress", "aria-label": "Delivery progress" },
        snap.progress.map((p) => el("li", { class: `phase ${p.state}` }, el("strong", {}, p.phase), " ",
          el("span", {}, p.state + (p.blocker ? ` — ${p.blocker}` : ""))))));
  }

  function nodeCard(task, selected) {
    return el("button", {
      class: `node ${task.color}${selected ? " selected" : ""}`, "data-task": task.task_id,
      "aria-pressed": selected ? "true" : "false",
      onclick: () => { state.selected = task.task_id; render(); focusTask(task.task_id); },
    }, el("span", { class: "badge" }, task.label), el("strong", {}, `${task.task_id}`),
    el("span", { class: "title" }, task.title),
    el("span", { class: "reason" }, `${task.attempt ? `attempt ${task.attempt} · ` : ""}${activity(task)}`));
  }

  function graph(snap) {
    const geo = layout(snap);
    const tasks = Object.fromEntries(snap.tasks.map((t) => [t.task_id, t]));
    const colWidth = 260, rowHeight = 150, pad = 20;
    const rows = Math.max(1, ...geo.nodes.map((n) => n.row + 1));
    const width = geo.columns * colWidth + pad, height = rows * rowHeight + pad;
    const pos = Object.fromEntries(geo.nodes.map((n) => [n.id, { x: pad + n.column * colWidth, y: pad + n.row * rowHeight }]));
    const svgNS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(svgNS, "svg");
    svg.setAttribute("class", "edges");
    svg.setAttribute("width", width); svg.setAttribute("height", height);
    svg.setAttribute("aria-hidden", "true");
    geo.edges.forEach((e) => {
      const a = pos[e.from], b = pos[e.to];
      const line = document.createElementNS(svgNS, "path");
      line.setAttribute("d", `M${a.x + 220},${a.y + 50} C${a.x + 240},${a.y + 50} ${b.x - 20},${b.y + 50} ${b.x},${b.y + 50}`);
      line.setAttribute("class", e.satisfied ? "edge ok" : "edge waiting");
      svg.append(line);
    });
    const canvas = el("div", { class: "canvas", style: `width:${width}px;height:${height}px` }, svg);
    const orch = snap.orchestrator;
    const root = el("div", { class: "node root", style: `left:${pos.orchestrator.x}px;top:${pos.orchestrator.y}px` },
      el("span", { class: "badge" }, "Orchestrator"), el("strong", {}, `Plan r${orch.plan_revision}`),
      el("span", { class: "title" }, `${orch.active_workers} of ${orch.max_parallel} workers active`),
      el("span", { class: "reason" }, orch.last_decision ? `last: ${orch.last_decision.type} ${orch.last_decision.task || ""}` : "no decisions yet"),
      el("span", { class: "reason" }, `next: ${orch.next_action}`));
    canvas.append(root);
    geo.nodes.filter((n) => n.id !== "orchestrator").forEach((n) => {
      const card = nodeCard(tasks[n.id], state.selected === n.id);
      card.style.left = `${pos[n.id].x}px`; card.style.top = `${pos[n.id].y}px`;
      canvas.append(card);
    });
    return el("section", { class: "graph", "aria-label": "Task graph" }, canvas);
  }

  function taskList(snap) {
    return el("section", { class: "tasklist" }, el("h2", {}, "Tasks"),
      el("table", {}, el("caption", { class: "sr-only" }, "Tasks, states, and dependencies"),
        el("thead", {}, el("tr", {}, ["Task", "State", "Depends on", "Reason"].map((h) => el("th", { scope: "col" }, h)))),
        el("tbody", {}, snap.tasks.map((t) => el("tr", { class: state.selected === t.task_id ? "selected" : "" },
          el("td", {}, el("button", { class: "link", "data-task-row": t.task_id,
            onclick: () => { state.selected = t.task_id; render(); focusTask(t.task_id, true); } }, `${t.task_id} ${t.title}`)),
          el("td", {}, el("span", { class: `pill ${t.color}` }, t.label), ` ${t.state}`),
          el("td", {}, t.depends_on.length ? t.depends_on.join(", ") : "—"),
          el("td", {}, activity(t)))))));
  }

  function testRuns(title, runs) {
    return el("section", {}, el("h3", {}, title), runs.length
      ? el("ul", {}, runs.map((run) => el("li", {},
        /^https:\/\//i.test(run.url || "") ? el("a", { href: run.url, rel: "noreferrer" }, run.name) : run.name,
        ` · ${run.conclusion || run.status}${run.pr_number ? ` · PR #${run.pr_number}` : ""} · ${shortSha(run.sha)}`,
        run.at ? ` · ${new Date(run.at).toLocaleString()}` : "")))
      : el("p", {}, "No runs recorded."));
  }

  function evidencePanel(snap) {
    const t = snap.tasks.find((x) => x.task_id === state.selected) || snap.tasks[0];
    if (!t) return el("aside", { class: "evidence" }, "No tasks.");
    const gates = ["local_check", "review", "ci", "merge", "regression"];
    return el("aside", { class: "evidence", "aria-label": `Evidence for ${t.task_id}` },
      el("h2", {}, `${t.task_id} · ${t.label}`), el("p", {}, t.reason),
      el("dl", {},
        el("dt", {}, "Requirements"), el("dd", {}, t.requirement_ids.join(", ") || "—"),
        el("dt", {}, "PR"), el("dd", {}, t.pr ? el("a", { href: t.pr.url, rel: "noreferrer" }, `#${t.pr.number}`) : "not published"),
        el("dt", {}, "PR head"), el("dd", { class: "mono" }, shortSha(t.head_sha)),
        el("dt", {}, "Merge candidate"), el("dd", { class: "mono" }, shortSha(t.candidate_sha)),
        el("dt", {}, "Merged commit"), el("dd", { class: "mono" }, shortSha(t.merge_sha)),
        el("dt", {}, "Fix budget"), el("dd", {}, `${t.fix_attempts} of ${t.fix_budget} used${t.fix_budget_exhausted ? " — exhausted" : ""}`),
        el("dt", {}, "Session"), el("dd", {}, t.session ? `${[providerName(t.session.provider), t.session.role, t.session.model].filter(Boolean).join(" · ")} since ${new Date(t.session.since).toLocaleTimeString()}` : "none running"),
        el("dt", {}, "Spend"), el("dd", {}, `${usd(t.usage.spend_usd)}${Number(t.usage.estimated_usd) > 0 ? ` (${usd(t.usage.estimated_usd)} estimated)` : ""} · ${tokens(t.usage.tokens)} tokens${t.usage.unknown_cost_invocations ? ` · ${t.usage.unknown_cost_invocations} unknown-cost` : ""}`),
        el("dt", {}, "Next action"), el("dd", {}, t.blocked ? `${t.blocked.action} (owner ${t.blocked.owner})` : (t.next_action || "—"))),
      el("h3", {}, "Gates"),
      el("ul", { class: "gates" }, gates.map((g) => {
        const ev = t.evidence[g];
        return el("li", { class: ev ? ev.result : "missing" }, el("strong", {}, g.replace("_", " ")), " ",
          ev ? [`${ev.result} on ${ev.sha_kind || "sha"} `, el("span", { class: "mono" }, shortSha(ev.sha)),
            ev.url ? [" ", el("a", { href: ev.url, rel: "noreferrer" }, "evidence")] : ""] : "no evidence yet");
      })),
      testRuns("Local test runs", t.test_runs?.local || []),
      testRuns("GitHub CI runs", t.test_runs?.github || []),
      t.worktrees.length ? el("p", {}, "Worktrees: ", t.worktrees.map((id) =>
        el("button", { class: "link", onclick: () => openWorktree(id) }, `W${id} `))) : "");
  }

  async function openWorktree(id) {
    try {
      state.worktree = await call(`/api/worktrees/${id}`);
      state.view = "worktrees";
      render();
    } catch (err) { state.stale = true; renderStatus(); }
  }

  function worktreeView() {
    const w = state.worktree;
    if (!w) return el("section", { class: "panel" }, el("h2", {}, "Worktrees"), el("p", {}, "Select a worktree from a task's evidence panel."));
    return el("section", { class: "panel" }, el("h2", {}, `Worktree W${w.worktree_id} · ${w.name} (${w.status})`),
      el("p", {}, `${w.task_id} · branch ${w.branch} · base `, el("span", { class: "mono" }, shortSha(w.base_sha)),
        " · head ", el("span", { class: "mono" }, shortSha(w.head_sha)), w.removed_at ? ` · removed ${new Date(w.removed_at).toLocaleString()}` : ""),
      w.attempts.map((a) => el("div", { class: "attempt" }, el("h3", {}, `Attempt ${a.attempt} · ${a.status}${a.outcome ? ` (${a.outcome})` : ""}`),
        el("table", {}, el("thead", {}, el("tr", {}, ["Invocation", "Role", "Activity", "Provider", "Model", "Input", "Output", "Cache read", "Cache write", "Active", "Waiting", "Cost", "Outcome"].map((h) => el("th", { scope: "col" }, h)))),
          el("tbody", {}, a.invocations.map((i) => el("tr", {},
            el("td", { class: "mono" }, i.invocation_id), el("td", {}, i.role), el("td", {}, (i.activity || "other").replaceAll("_", " ")),
            el("td", {}, providerName(i.provider) || "unavailable"), el("td", {}, i.model || "unavailable"),
            el("td", {}, tokens(i.tokens.input_tokens)), el("td", {}, tokens(i.tokens.output_tokens)),
            el("td", {}, tokens(i.tokens.cache_read_tokens)), el("td", {}, tokens(i.tokens.cache_creation_tokens)),
            el("td", {}, seconds(i.active_seconds)), el("td", {}, seconds(i.waiting_seconds)),
            el("td", {}, `${usd(i.cost_usd)} (${i.cost_source}${i.usage_status === "partial" ? ", partial" : ""})`),
            el("td", {}, i.outcome ? `${i.outcome.result}` : i.status))))))));
  }

  function evidenceView(snap) {
    return el("section", { class: "panel" }, el("h2", {}, "Evidence"),
      el("table", {}, el("thead", {}, el("tr", {}, ["Task", "Requirements", "Gate", "Result", "Covers", "Revision", "Link"].map((h) => el("th", { scope: "col" }, h)))),
        el("tbody", {}, evidenceRows(snap).map((r) => el("tr", { class: r.result },
          el("td", {}, r.task), el("td", {}, r.requirements), el("td", {}, r.gate), el("td", {}, r.result),
          el("td", { class: "mono" }, r.sha ? `${r.kind || ""} ${shortSha(r.sha)}` : "—"), el("td", {}, r.revision ?? "—"),
          el("td", {}, r.url ? el("a", { href: r.url, rel: "noreferrer" }, "open") : "—"))))));
  }

  function sessionBreakdown(sessions) {
    if (!sessions?.length) return sessions?.length ?? 0;
    return el("details", {}, el("summary", {}, `${sessions.length} sessions`),
      el("ul", {}, sessions.map((session) => {
        const label = [session.invocation_id, providerName(session.provider) || session.provider,
          session.model, session.activity.replaceAll("_", " ")].filter(Boolean).join(" · ");
        const usage = [`${tokens(session.fields.input_tokens)} input`, `${tokens(session.fields.output_tokens)} output`,
          `${tokens(session.fields.cache_read_tokens)} cache reads`, `${tokens(session.fields.cache_creation_tokens)} cache writes`,
          `${usd(session.fields.cost_usd)} (${session.cost_source})`].join(" · ");
        const breakdown = Object.entries(session.activity_breakdown || {});
        return el("li", {}, el("strong", {}, label), el("div", {}, usage),
          breakdown.length ? el("ul", {}, breakdown.map(([activity, fields]) => {
            const count = ["input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"]
              .reduce((total, key) => total + Number(fields[key] || 0), 0);
            return el("li", {}, `${activity.replaceAll("_", " ")} · ${tokens(count)} tokens · ${usd(fields.cost_usd)}`);
          })) : "");
      })));
  }

  function spendView(snap) {
    const views = [["pr", "Per PR"], ["feature", "Per feature"], ["product", "Product"]];
    return el("section", { class: "panel" }, el("h2", {}, "Spend"),
      el("p", { class: "muted" }, `Period: ${snap.spend.period.since || "all time"} → ${snap.spend.period.until || "now"}. ${snap.spend.note}`),
      el("div", { role: "tablist", "aria-label": "Spend view" }, views.map(([k, label]) =>
        el("button", { role: "tab", "aria-selected": state.spendView === k ? "true" : "false",
          onclick: () => { state.spendView = k; render(); } }, label))),
      el("table", {}, el("thead", {}, el("tr", {}, ["Scope", "Provider-reported", "Estimated", "Known total", "Unknown-cost calls", "Invocations"].map((h) => el("th", { scope: "col" }, h)))),
        el("tbody", {}, spendRows(snap.spend, state.spendView).map((r) => el("tr", {},
          el("td", {}, r.key), el("td", {}, usd(r.provider_usd)), el("td", {}, usd(r.estimated_usd)),
          el("td", {}, usd(r.total_usd)), el("td", {}, r.unknown_cost_invocations),
          el("td", {}, r.sessions ? sessionBreakdown(r.sessions) : r.invocations.length))))),
      snap.spend.infrastructure.length ? el("div", {}, el("h3", {}, "CI and infrastructure (separate)"),
        el("ul", {}, snap.spend.infrastructure.map((c) => el("li", {}, `${c.kind} · ${c.scope} ${c.scope_ref || ""} · ${usd(c.amount_usd)} (${c.source})`)))) : "");
  }

  function nav() {
    const views = [["graph", "Task graph"], ["worktrees", "Worktrees"], ["evidence", "Evidence"], ["spend", "Spend"]];
    return el("nav", { "aria-label": "Views" }, views.map(([k, label]) =>
      el("button", { "aria-current": state.view === k ? "page" : "false", onclick: () => { state.view = k; render(); } }, label)));
  }

  function focusTask(id, fromList) {
    const selector = fromList ? `[data-task-row="${id}"]` : `[data-task="${id}"]`;
    const target = document.querySelector(selector);
    if (target) target.focus();
  }

  function render() {
    const snap = state.snapshot;
    if (!snap) return;
    const active = document.activeElement;
    const keep = active && (active.dataset.task || active.dataset.taskRow);
    const keepRow = active && active.dataset.taskRow;
    const app = document.getElementById("app");
    const main = state.view === "graph"
      ? el("div", { class: "layout" }, el("div", { class: "left" }, graph(snap), taskList(snap)), evidencePanel(snap))
      : state.view === "worktrees" ? worktreeView() : state.view === "evidence" ? evidenceView(snap) : spendView(snap);
    app.replaceChildren(header(snap), nav(), main);
    renderStatus();
    if (keep) focusTask(keep, Boolean(keepRow));
  }

  async function boot() {
    const match = /token=([^&]+)/.exec(window.location.hash);
    state.token = match ? decodeURIComponent(match[1]) : (sessionStorage.getItem("factory-token") || "");
    try { sessionStorage.setItem("factory-token", state.token); } catch (e) { /* storage may be blocked */ }
    if (window.location.hash) history.replaceState(null, "", window.location.pathname);
    await refresh();
    setInterval(refresh, 3000);
  }

  document.addEventListener("DOMContentLoaded", boot);
})(typeof window !== "undefined" ? window : globalThis);
