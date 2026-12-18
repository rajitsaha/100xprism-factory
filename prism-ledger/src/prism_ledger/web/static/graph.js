// Draw an epic's task graph (layout from graph-layout.js) as one keyboard stop:
// arrow keys move between tasks, Enter or Space opens the details panel, Esc closes it.
const v = new URL(import.meta.url).search;
const { html, raw, svg, uniqueId } = await import(`./dom.js${v}`);
const L = await import(`./graph-layout.js${v}`);
const f = await import(`./format.js${v}`);

export const LABELS = ["Passed", "Failed", "Running", "Waiting", "Draft", "Stopped", "Retired"];
export const stClass = label => "st-" + (LABELS.includes(label) ? label.toLowerCase() : "unknown");

// 12x12 status icons, so Draft, Stopped and Retired differ by shape, not only by gray.
const ICONS = {
  Passed: ["M2 6.5 5 9.5 10 3"],
  Failed: ["M3 3 9 9", "M9 3 3 9"],
  Running: ["M3.5 2.5 9.5 6 3.5 9.5Z"],
  Waiting: ["M6 1.2a4.8 4.8 0 1 0 0.01 0Z", "M6 3.5V6l2 1.5"],
  Draft: ["M2 10 2.5 7.5 8 2l2 2-5.5 5.5Z"],
  Stopped: ["M4 2.5v7", "M8 2.5v7"],
  Retired: ["M6 1.2a4.8 4.8 0 1 0 0.01 0Z", "M2.6 9.4 9.4 2.6"],
};
const iconPaths = label => ICONS[label] || ["M6 1.2a4.8 4.8 0 1 0 0.01 0Z"];

/** The status icon as markup, for legends, lists and the details panel. */
export const statusIcon = label => html`<svg class="status-icon" viewBox="0 0 12 12" aria-hidden="true" focusable="false"><g class="icon-g ${stClass(label)}">${raw(iconPaths(label).map(d => html`<path d="${d}"></path>`))}</g></svg>`;

/** A task's status with how long it has been there: "Running · 12 min", "Waiting · 41 min, slow". */
export function timedStatus(n, now = Date.now()) {
  const time = f.elapsed(L.since(n), now);
  return `${n.label || n.state || ""}${time ? ` · ${time}${L.isSlow(n, now) ? ", slow" : ""}` : ""}`;
}

function edgePath(e) {
  const p = e.points;
  if (e.kind === "curve") return `M${p[0][0]},${p[0][1]}C${p[1][0]},${p[1][1]} ${p[2][0]},${p[2][1]} ${p[3][0]},${p[3][1]}`;
  return "M" + p.map(([x, y]) => `${x},${y}`).join("L");
}

/**
 * Draw into `host`. opts: {nodes, name, tool ("all" | tool name), zoom (number), selected,
 * focusId, onOpen(id), onFocus(id), onEscape()}. Returns {lay, focus(id)}.
 */
export function drawGraph(host, opts) {
  const { nodes, name } = opts;
  const lay = L.layout(nodes);
  const deps = L.dependents(nodes);
  const byId = new Map(nodes.map(n => [n.task, n]));
  const { W, H } = L.NODE;
  host.replaceChildren();
  if (!lay.columns.length) return { lay, focus() {} };
  const zoom = opts.zoom || 1;
  const id = uniqueId("graph");
  const root = svg("svg", {
    viewBox: `0 0 ${lay.width} ${lay.height}`, width: Math.round(lay.width * zoom), height: Math.round(lay.height * zoom),
    class: "graph", role: "group", id,
    "aria-label": `Task graph of ${name}: ${Object.keys(lay.pos).length} connected tasks. Arrow keys move between prerequisites, dependents and the column; Enter opens a task's details.`,
  }, host);
  const defs = svg("defs", {}, root);
  const arrow = `${id}-arrow`, arrowCrit = `${id}-arrow-critical`;
  for (const [mid, cls] of [[arrow, ""], [arrowCrit, "critical"]]) {
    const mk = svg("marker", { id: mid, viewBox: "0 0 8 8", refX: 7, refY: 4, markerWidth: 7, markerHeight: 7, orient: "auto", class: cls }, defs);
    svg("path", { d: "M0,0L8,4L0,8Z" }, mk);
  }
  const edges = svg("g", { "aria-hidden": "true" }, root);
  const sat = new Map(nodes.map(n => [n.task, n.label === "Passed"]));
  for (const e of lay.edges) {
    const cls = ["edge", sat.get(e.from) ? "" : "unmet", e.critical ? "critical" : ""].join(" ").trim();
    svg("path", { d: edgePath(e), class: cls, "marker-end": `url(#${e.critical ? arrowCrit : arrow})` }, edges);
  }
  const critical = new Set(lay.critical);
  const elements = new Map();
  const first = opts.focusId && lay.pos[opts.focusId] ? opts.focusId : lay.columns[0][0];
  for (const [task, p] of Object.entries(lay.pos)) {
    const n = byId.get(task);
    const ran = Object.keys(n.tools || {});
    const dim = opts.tool && opts.tool !== "all" && !ran.includes(opts.tool);
    const cls = ["node", critical.has(task) ? "critical" : "", dim ? "dim" : "", opts.selected === task ? "selected" : ""].join(" ").replace(/\s+/g, " ").trim();
    const g = svg("g", {
      class: cls, role: "button", tabindex: task === first ? 0 : -1, "data-task": task,
      "aria-label": L.accessibleName(n, deps.get(task) || []) + (critical.has(task) ? ", on the critical path" : "") + (dim ? `, not run with ${opts.tool}` : ""),
      "aria-expanded": opts.selected === task ? "true" : "false", "aria-controls": opts.panelId || null,
    }, root);
    svg("rect", { x: p.x - 4, y: p.y - 4, width: W + 8, height: H + 8, rx: 11, class: "ring" }, g);
    svg("rect", { x: p.x, y: p.y, width: W, height: H, rx: 8, class: "box" }, g);
    svg("rect", { x: p.x, y: p.y, width: 5, height: H, rx: 2, class: stClass(n.label) }, g);
    const icon = svg("g", { class: `icon-g ${stClass(n.label)}`, transform: `translate(${p.x + 13},${p.y + 10})` }, g);
    for (const d of iconPaths(n.label)) svg("path", { d }, icon);
    svg("text", { x: p.x + 31, y: p.y + 20, class: "id" }, g).textContent = n.task;
    svg("text", { x: p.x + W - 10, y: p.y + 20, "text-anchor": "end", class: `status ${stClass(n.label)}`, "data-timer": task }, g).textContent = timedStatus(n);
    L.wrapTitle(n.title, 32, 2).forEach((line, i) => {
      svg("text", { x: p.x + 13, y: p.y + 40 + i * 15, class: "title" }, g).textContent = line;
    });
    // The card has room for about 40 characters: name the first tool and count the rest; the panel lists them all.
    const tools = ran.length > 1 ? `${ran[0]} +${ran.length - 1}` : ran[0] || "";
    const attempts = n.attempts ? `${n.attempts} attempt${n.attempts === 1 ? "" : "s"}` : "";
    const meta = [n.pr ? `PR #${n.pr}` : "", tools, attempts].filter(Boolean).join(" · ");
    svg("text", { x: p.x + 13, y: p.y + H - 10, class: "meta" }, g).textContent = meta.length > 40 ? meta.slice(0, 39) + "…" : meta;
    // Hover shows what the card had to shorten: the whole title and every tool.
    svg("title", {}, g).textContent = [`${n.task}: ${n.title || "Untitled task"}`,
      [n.pr ? `PR #${n.pr}` : "", ran.join(" + "), attempts].filter(Boolean).join(" · ")].filter(Boolean).join("\n");
    elements.set(task, g);
  }
  const focus = (task, scroll = true) => {
    const g = elements.get(task);
    if (!g) return;
    elements.forEach(e => e.setAttribute("tabindex", "-1"));
    g.setAttribute("tabindex", "0");
    g.focus({ preventScroll: !scroll });
    opts.onFocus?.(task);
  };
  root.addEventListener("click", ev => {
    const g = ev.target.closest("g.node");
    if (g) { focus(g.dataset.task, false); opts.onOpen?.(g.dataset.task); }
  });
  root.addEventListener("keydown", ev => {
    const g = ev.target.closest("g.node");
    if (!g) return;
    const task = g.dataset.task;
    if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); opts.onOpen?.(task); return; }
    if (ev.key === "Escape") { opts.onEscape?.(); return; }
    const next = L.navigate(lay, nodes, task, ev.key);
    if (next !== task || ["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End"].includes(ev.key)) {
      ev.preventDefault();
      focus(next);
    }
  });
  return { lay, focus };
}
