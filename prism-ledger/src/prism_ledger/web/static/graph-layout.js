// Layered layout of an epic's task graph. Pure functions, no DOM: tested with node --test.
//
// Columns are dependency depth (the longest chain of prerequisites); rows inside a column
// are ordered by the barycenter of their neighbours so edges cross less. Edges that skip
// columns run along the gaps between rows, so they never cross a node; an edge between two
// tasks of the same column (only possible through a cycle) runs beside that column.

export const NODE = Object.freeze({ W: 224, H: 86, GX: 72, GY: 22, PAD: 18 });
const DONE = new Set(["Passed", "Retired"]);

const edgeKey = (from, to) => `${from}\u0000${to}`;

/** Removed tasks, independent tasks (no prerequisites and no dependents) and the connected rest. */
export function split(nodes) {
  const list = (nodes || []).filter(n => n && typeof n.task === "string" && n.task);
  const seen = new Set();
  const unique = list.filter(n => !seen.has(n.task) && seen.add(n.task));
  const removed = unique.filter(n => n.removed);
  const active = unique.filter(n => !n.removed);
  const ids = new Set(active.map(n => n.task));
  const hasDeps = new Set(), hasDependents = new Set();
  for (const n of active) {
    for (const d of deps(n)) {
      if (ids.has(d) && d !== n.task) { hasDeps.add(n.task); hasDependents.add(d); }
    }
  }
  const independent = active.filter(n => !hasDeps.has(n.task) && !hasDependents.has(n.task));
  const connected = active.filter(n => hasDeps.has(n.task) || hasDependents.has(n.task));
  return { active, removed, independent, connected };
}

const deps = n => (Array.isArray(n.depends_on) ? n.depends_on : []).filter(d => typeof d === "string");

/** Edges among `nodes` (prerequisite -> dependent), without self loops or duplicates. */
export function edgesOf(nodes) {
  const ids = new Set(nodes.map(n => n.task));
  const out = [], seen = new Set();
  for (const n of nodes) {
    for (const d of deps(n)) {
      const k = edgeKey(d, n.task);
      if (ids.has(d) && d !== n.task && !seen.has(k)) { seen.add(k); out.push({ from: d, to: n.task }); }
    }
  }
  return out;
}

/** Edges that close a cycle (found by an iterative depth-first search), so layering always ends. */
export function backEdges(ids, edges) {
  const succ = new Map(ids.map(id => [id, []]));
  for (const e of edges) succ.get(e.from)?.push(e.to);
  const state = new Map(), back = new Set();
  for (const root of ids) {
    if (state.get(root)) continue;
    state.set(root, 1);
    const stack = [[root, 0]];
    while (stack.length) {
      const top = stack[stack.length - 1];
      const next = succ.get(top[0]) || [];
      if (top[1] < next.length) {
        const n = next[top[1]++];
        const s = state.get(n);
        if (s === 1) back.add(edgeKey(top[0], n));
        else if (!s) { state.set(n, 1); stack.push([n, 0]); }
      } else {
        state.set(top[0], 2);
        stack.pop();
      }
    }
  }
  return back;
}

/** Topological order over the acyclic edges (Kahn), input order breaking ties. */
function topo(ids, forward) {
  const indeg = new Map(ids.map(id => [id, 0])), succ = new Map(ids.map(id => [id, []]));
  for (const e of forward) { succ.get(e.from).push(e.to); indeg.set(e.to, indeg.get(e.to) + 1); }
  const queue = ids.filter(id => indeg.get(id) === 0), order = [];
  while (queue.length) {
    const id = queue.shift();
    order.push(id);
    for (const n of succ.get(id)) {
      indeg.set(n, indeg.get(n) - 1);
      if (indeg.get(n) === 0) queue.push(n);
    }
  }
  return order;
}

/** `{id: depth}`: 0 for tasks without prerequisites, else 1 + the deepest prerequisite. */
export function layers(ids, edges) {
  const back = backEdges(ids, edges);
  const forward = edges.filter(e => !back.has(edgeKey(e.from, e.to)));
  const depth = Object.fromEntries(ids.map(id => [id, 0]));
  const preds = new Map(ids.map(id => [id, []]));
  for (const e of forward) preds.get(e.to).push(e.from);
  for (const id of topo(ids, forward)) {
    depth[id] = preds.get(id).reduce((m, p) => Math.max(m, depth[p] + 1), 0);
  }
  return { depth, back, forward };
}

/**
 * Order each column by the average position of its neighbours: prerequisites on the way
 * down the columns, dependents on the way back. Ties keep the current order.
 */
export function barycenterOrder(columns, edges, sweeps = 4) {
  const cols = columns.map(c => c.slice());
  const preds = new Map(), succs = new Map();
  for (const e of edges) {
    if (!preds.has(e.to)) preds.set(e.to, []);
    if (!succs.has(e.from)) succs.set(e.from, []);
    preds.get(e.to).push(e.from);
    succs.get(e.from).push(e.to);
  }
  const rank = new Map();
  const index = () => cols.forEach(c => c.forEach((id, j) => rank.set(id, j)));
  index();
  const reorder = (c, neighbours) => {
    const current = new Map(cols[c].map((id, j) => [id, j]));
    const bary = id => {
      const ns = (neighbours.get(id) || []).filter(n => rank.has(n));
      return ns.length ? ns.reduce((s, n) => s + rank.get(n), 0) / ns.length : current.get(id);
    };
    const value = new Map(cols[c].map(id => [id, bary(id)]));
    cols[c].sort((a, b) => value.get(a) - value.get(b) || current.get(a) - current.get(b));
    cols[c].forEach((id, j) => rank.set(id, j));
  };
  for (let s = 0; s < sweeps; s++) {
    if (s % 2 === 0) for (let c = 1; c < cols.length; c++) reorder(c, preds);
    else for (let c = cols.length - 2; c >= 0; c--) reorder(c, succs);
  }
  return cols;
}

/** Edge crossings between adjacent columns (for tests and to judge the ordering). */
export function crossings(columns, edges) {
  const where = new Map();
  columns.forEach((c, i) => c.forEach((id, j) => where.set(id, [i, j])));
  const spans = edges.map(e => [where.get(e.from), where.get(e.to)]).filter(([a, b]) => a && b && b[0] === a[0] + 1);
  let n = 0;
  for (let i = 0; i < spans.length; i++) {
    for (let j = i + 1; j < spans.length; j++) {
      const [a1, b1] = spans[i], [a2, b2] = spans[j];
      if (a1[0] === a2[0] && (a1[1] - a2[1]) * (b1[1] - b2[1]) < 0) n++;
    }
  }
  return n;
}

/** The longest chain of unfinished tasks (not Passed, not Retired), in order. */
export function criticalPath(nodes, edges) {
  const open = new Set(nodes.filter(n => !DONE.has(n.label)).map(n => n.task));
  const ids = nodes.map(n => n.task).filter(id => open.has(id));
  const inner = edges.filter(e => open.has(e.from) && open.has(e.to));
  const back = backEdges(ids, inner);
  const forward = inner.filter(e => !back.has(edgeKey(e.from, e.to)));
  const preds = new Map(ids.map(id => [id, []]));
  for (const e of forward) preds.get(e.to).push(e.from);
  const best = new Map(), prev = new Map();
  let end = null;
  for (const id of topo(ids, forward)) {
    let len = 1, from = null;
    for (const p of preds.get(id)) {
      if (best.get(p) + 1 > len) { len = best.get(p) + 1; from = p; }
    }
    best.set(id, len);
    prev.set(id, from);
    if (end == null || len > best.get(end)) end = id;
  }
  const path = [];
  for (let id = end; id != null && path.length <= ids.length; id = prev.get(id)) path.unshift(id);
  return path.length >= 2 ? path : [];
}

/** Points for one edge from the right side of `a` to the left side of `b` (see module comment). */
export function routeEdge(a, b, { lane = 0, offset = 0, rows = 1 } = {}) {
  const { W, H, GX, GY, PAD } = NODE;
  const x1 = a.x + W, y1 = a.y + H / 2, x2 = b.x, y2 = b.y + H / 2;
  if (b.col === a.col + 1) {
    const mx = (x1 + x2) / 2;
    return { kind: "curve", points: [[x1, y1], [mx, y1], [mx, y2], [x2 - 2, y2]] };
  }
  if (b.col === a.col) {  // beside the column: out of the right side and back into the right side
    const x = x1 + GX / 3 + offset;
    return { kind: "side", points: [[x1, y1], [x, y1], [x, y2], [x1 + 2, y2]] };
  }
  const r = Math.max(0, Math.min(rows, lane));
  const y = PAD + r * (H + GY) - GY / 2 + offset;
  const out = x1 + GX / 2 + (b.col < a.col ? -GX / 6 : 0), into = x2 - GX / 2 + (b.col < a.col ? GX / 6 : 0);
  return { kind: b.col < a.col ? "back" : "long", points: [[x1, y1], [out, y1], [out, y], [into, y], [into, y2], [x2 - 2, y2]] };
}

/** The whole picture for the connected tasks of an epic. */
export function layout(nodes) {
  const { connected } = split(nodes);
  const ids = connected.map(n => n.task);
  const edges = edgesOf(connected);
  const { depth, back } = layers(ids, edges);
  const columns = [];
  for (const id of ids) (columns[depth[id]] ||= []).push(id);
  const cols = barycenterOrder(columns.filter(Boolean), edges.filter(e => !back.has(edgeKey(e.from, e.to))));
  const { W, H, GX, GY, PAD } = NODE;
  const pos = {};
  cols.forEach((c, i) => c.forEach((id, j) => { pos[id] = { col: i, row: j, x: PAD + i * (W + GX), y: PAD + j * (H + GY) }; }));
  const rows = cols.reduce((m, c) => Math.max(m, c.length), 0);
  const width = cols.length ? 2 * PAD + cols.length * W + (cols.length - 1) * GX : 0;
  const height = rows ? 2 * PAD + rows * H + (rows - 1) * GY : 0;
  const sideCount = new Map(), laneCount = new Map();
  const routed = edges.map(e => {
    const a = pos[e.from], b = pos[e.to];
    let offset = 0;
    if (a.col === b.col) {
      const k = sideCount.get(a.col) || 0;
      sideCount.set(a.col, k + 1);
      offset = (k % 4) * 6;
    }
    const lane = Math.round(((a.row + b.row) / 2) + 0.5);
    if (b.col !== a.col + 1 && b.col !== a.col) {
      const k = laneCount.get(lane) || 0;
      laneCount.set(lane, k + 1);
      offset = ((k % 3) - 1) * 5;
    }
    return { ...e, ...routeEdge(a, b, { lane, offset, rows }) };
  });
  const critical = criticalPath(connected, edges);
  const onPath = new Set();
  for (let i = 1; i < critical.length; i++) onPath.add(edgeKey(critical[i - 1], critical[i]));
  routed.forEach(e => { e.critical = onPath.has(edgeKey(e.from, e.to)); });
  return { columns: cols, pos, width, height, edges: routed, critical };
}

/** "5/14 passed · 1 failed — TASK-61 blocked by TASK-59" (removed tasks are not counted). */
export function summarize(nodes) {
  const { active } = split(nodes);
  const counts = {};
  for (const n of active) counts[n.label] = (counts[n.label] || 0) + 1;
  const byId = new Map(active.map(n => [n.task, n]));
  const blocked = [];
  for (const n of active) {
    if (n.label === "Passed" || n.label === "Retired") continue;
    for (const d of deps(n)) {
      if (byId.get(d)?.label === "Failed") blocked.push({ task: n.task, by: d });
    }
  }
  const parts = [`${counts.Passed || 0}/${active.length} passed`];
  for (const [label, word] of [["Failed", "failed"], ["Running", "running"], ["Waiting", "waiting"],
    ["Draft", "draft"], ["Stopped", "stopped"], ["Retired", "retired"]]) {
    if (counts[label]) parts.push(`${counts[label]} ${word}`);
  }
  let text = parts.join(" · ");
  if (blocked.length) {
    text += ` — ${blocked[0].task} blocked by ${blocked[0].by}`;
    if (blocked.length > 1) text += ` (+${blocked.length - 1} more blocked)`;
  }
  return { text, counts, total: active.length, passed: counts.Passed || 0, blocked };
}

/** "TASK-59, Failed, <title>, depends on TASK-56, TASK-57; blocks TASK-61". */
/** When a task's current wait or session began, or null for tasks that are finished or not started. */
export function since(node) {
  if (!["Running", "Waiting", "Failed", "Stopped"].includes(node.label)) return null;
  return node.session?.since || node.state_changed_at || null;
}

export const SLOW_MINUTES = 30;
const MACHINE_STATES = ["running", "reviewing", "waiting_ci", "merged_waiting_regression"];

/** True when work that needs no person (a session or CI) has lasted more than SLOW_MINUTES. */
export function isSlow(node, now = Date.now()) {
  const start = since(node) && MACHINE_STATES.includes(node.state) ? new Date(since(node)).getTime() : NaN;
  return now - start > SLOW_MINUTES * 6e4;
}

export function accessibleName(node, blocks = []) {
  const parts = [node.task, node.label || node.state || "unknown"];
  if (node.title) parts.push(String(node.title));
  if (node.pr) parts.push(`PR #${node.pr}`);
  let text = parts.join(", ");
  const d = deps(node);
  if (d.length) text += `, depends on ${d.join(", ")}`;
  if (blocks.length) text += `; blocks ${blocks.join(", ")}`;
  return text;
}

/** Dependents of each task among `nodes`. */
export function dependents(nodes) {
  const out = new Map((nodes || []).map(n => [n.task, []]));
  for (const n of nodes || []) for (const d of deps(n)) out.get(d)?.push(n.task);
  return out;
}

/** At most `lines` lines of at most `max` characters, the last one ending in "…" when cut. */
export function wrapTitle(title, max = 30, lines = 2) {
  let rest = String(title ?? "").replace(/\s+/g, " ").trim();
  const out = [];
  while (rest && out.length < lines) {
    if (rest.length <= max) { out.push(rest); rest = ""; break; }
    let cut = rest.lastIndexOf(" ", max);
    if (cut <= 0) cut = max;
    out.push(rest.slice(0, cut).trim());
    rest = rest.slice(cut).trim();
  }
  if (rest && out.length) {
    const last = out[out.length - 1];
    out[out.length - 1] = (last.length >= max ? last.slice(0, max - 1) : last) + "…";
  }
  return out;
}

/** Arrow-key movement: Left to a prerequisite, Right to a dependent, Up/Down within the column. */
export function navigate(lay, nodes, id, key) {
  const pos = lay.pos, here = pos[id];
  const all = Object.keys(pos);
  if (!all.length) return id;
  if (!here) return lay.columns[0]?.[0] ?? id;
  const closest = list => list.filter(x => pos[x]).sort((a, b) =>
    Math.abs(pos[a].row - here.row) - Math.abs(pos[b].row - here.row) || pos[a].row - pos[b].row)[0];
  const byId = new Map((nodes || []).map(n => [n.task, n]));
  const col = lay.columns[here.col] || [];
  switch (key) {
    case "ArrowUp": return col[here.row - 1] ?? id;
    case "ArrowDown": return col[here.row + 1] ?? id;
    case "ArrowLeft": return closest(deps(byId.get(id) || {})) ?? closest(lay.columns[here.col - 1] || []) ?? id;
    case "ArrowRight": return closest(dependents(nodes).get(id) || []) ?? closest(lay.columns[here.col + 1] || []) ?? id;
    case "Home": return lay.columns[0][0];
    case "End": { const last = lay.columns[lay.columns.length - 1]; return last[last.length - 1]; }
    default: return id;
  }
}
