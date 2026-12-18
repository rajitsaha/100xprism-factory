import test from "node:test";
import assert from "node:assert/strict";
import * as g from "../../src/prism_ledger/web/static/graph-layout.js";

const n = (task, depends_on = [], label = "Waiting", extra = {}) => ({ task, depends_on, label, title: task + " title", ...extra });

test("split folds removed tasks and isolates independent ones", () => {
  const s = g.split([n("A"), n("B", ["A"]), n("C"), n("D", [], "Waiting", { removed: true }), n("A"), { task: "" }]);
  assert.deepEqual(s.removed.map(x => x.task), ["D"]);
  assert.deepEqual(s.independent.map(x => x.task), ["C"]);
  assert.deepEqual(s.connected.map(x => x.task), ["A", "B"]);
});

test("layers follow the longest chain of prerequisites", () => {
  const nodes = [n("A"), n("B", ["A"]), n("C", ["B"]), n("D", ["A", "C"])];
  const { depth } = g.layers(nodes.map(x => x.task), g.edgesOf(nodes));
  assert.deepEqual(depth, { A: 0, B: 1, C: 2, D: 3 });
  const lay = g.layout(nodes);
  assert.deepEqual(lay.columns, [["A"], ["B"], ["C"], ["D"]]);
  const long = lay.edges.find(e => e.from === "A" && e.to === "D");
  assert.equal(long.kind, "long");
  // the long edge runs in the gap between rows, never through a node
  const y = long.points[2][1];
  for (const id of ["B", "C"]) {
    const p = lay.pos[id];
    assert.ok(y < p.y || y > p.y + g.NODE.H, `lane ${y} crosses ${id}`);
  }
  assert.ok(lay.width > 0 && lay.height > 0);
});

test("barycenter ordering removes avoidable crossings", () => {
  const columns = [["A", "B"], ["Y", "X"]];
  const edges = [{ from: "A", to: "X" }, { from: "B", to: "Y" }];
  assert.equal(g.crossings(columns, edges), 1);
  const ordered = g.barycenterOrder(columns, edges);
  assert.equal(g.crossings(ordered, edges), 0);
  assert.deepEqual(ordered[1], ["X", "Y"]);
});

test("cycles terminate and same-column edges route beside the column", () => {
  const nodes = [n("A", ["C"]), n("B", ["A"]), n("C", ["B"]), n("S", ["S"]), n("T", ["S"])];
  const t0 = Date.now();
  const lay = g.layout(nodes);
  assert.ok(Date.now() - t0 < 1000);
  assert.equal(Object.keys(lay.pos).length, 5);
  assert.ok(lay.edges.every(e => e.points.length >= 4));
  assert.equal(g.routeEdge({ col: 1, row: 0, x: 10, y: 10 }, { col: 1, row: 2, x: 10, y: 200 }).kind, "side");
  assert.equal(g.routeEdge({ col: 2, row: 0, x: 400, y: 10 }, { col: 0, row: 0, x: 10, y: 10 }).kind, "back");
  const big = Array.from({ length: 400 }, (_, i) => n("T" + i, [`T${(i + 1) % 400}`, `T${(i * 7) % 400}`]));
  const t1 = Date.now();
  g.layout(big);
  assert.ok(Date.now() - t1 < 3000);
});

test("critical path is the longest unfinished chain", () => {
  const nodes = [n("A", [], "Passed"), n("B", ["A"], "Failed"), n("C", ["B"]), n("D", ["C"]), n("E", ["A"])];
  assert.deepEqual(g.criticalPath(nodes, g.edgesOf(nodes)), ["B", "C", "D"]);
  const lay = g.layout(nodes);
  assert.deepEqual(lay.critical, ["B", "C", "D"]);
  assert.equal(lay.edges.filter(e => e.critical).length, 2);
  assert.deepEqual(g.criticalPath([n("A", [], "Passed")], []), []);
  const loop = [n("A", ["B"]), n("B", ["A"])];
  assert.equal(g.criticalPath(loop, g.edgesOf(loop)).length, 2);
});

test("summary line and accessible names", () => {
  const nodes = [n("TASK-56", [], "Passed"), n("TASK-57", [], "Passed"), n("TASK-59", ["TASK-56", "TASK-57"], "Failed"),
    n("TASK-61", ["TASK-59"]), n("TASK-70", [], "Draft", { removed: true })];
  assert.equal(g.summarize(nodes).text, "2/4 passed · 1 failed · 1 waiting — TASK-61 blocked by TASK-59");
  const blocks = g.dependents(nodes).get("TASK-59");
  assert.equal(g.accessibleName({ ...nodes[2], title: "Fix it", pr: 603 }, blocks),
    "TASK-59, Failed, Fix it, PR #603, depends on TASK-56, TASK-57; blocks TASK-61");
});

test("titles wrap to two lines with an ellipsis", () => {
  assert.deepEqual(g.wrapTitle("short"), ["short"]);
  assert.deepEqual(g.wrapTitle("one two three four", 9), ["one two", "three…"]);
  assert.deepEqual(g.wrapTitle("abcdefghijklmnop", 5), ["abcde", "fghi…"]);
  assert.deepEqual(g.wrapTitle(null), []);
  for (const line of g.wrapTitle("word ".repeat(40), 30)) assert.ok(line.length <= 30);
});

test("arrow keys move between prerequisites, dependents and the column", () => {
  const nodes = [n("A"), n("B"), n("C", ["A"]), n("D", ["B"])];
  const lay = g.layout(nodes);
  assert.equal(g.navigate(lay, nodes, "A", "ArrowRight"), "C");
  assert.equal(g.navigate(lay, nodes, "D", "ArrowLeft"), "B");
  assert.equal(g.navigate(lay, nodes, "A", "ArrowDown"), "B");
  assert.equal(g.navigate(lay, nodes, "A", "ArrowUp"), "A");
  assert.equal(g.navigate(lay, nodes, "D", "Home"), "A");
  assert.equal(g.navigate(lay, nodes, "A", "End"), "D");
  assert.equal(g.navigate(lay, nodes, "A", "x"), "A");
  assert.equal(g.navigate(lay, nodes, "missing", "ArrowDown"), "A");
});

test("a task is timed from its live session, or from its last state change", () => {
  const at = "2026-12-18T11:00:00Z", live = "2026-12-18T11:20:00Z";
  assert.equal(g.since({ label: "Running", state_changed_at: at, session: { since: live } }), live);
  assert.equal(g.since({ label: "Waiting", state_changed_at: at }), at);
  assert.equal(g.since({ label: "Failed", state_changed_at: at }), at);
  assert.equal(g.since({ label: "Waiting", state_changed_at: null }), null);
  for (const label of ["Passed", "Retired", "Draft"]) assert.equal(g.since({ label, state_changed_at: at }), null);
});

test("only sessions and CI count as slow, and only after the limit", () => {
  const now = Date.parse("2026-12-18T12:00:00Z"), old = "2026-12-18T11:00:00Z", recent = "2026-12-18T11:30:00Z";
  assert.equal(g.isSlow({ label: "Waiting", state: "waiting_ci", state_changed_at: old }, now), true);
  assert.equal(g.isSlow({ label: "Waiting", state: "waiting_ci", state_changed_at: recent }, now), false);
  assert.equal(g.isSlow({ label: "Waiting", state: "awaiting_human_merge", state_changed_at: old }, now), false);
  assert.equal(g.isSlow({ label: "Passed", state: "verified", state_changed_at: old }, now), false);
  assert.equal(g.isSlow({ label: "Waiting", state: "waiting_ci", state_changed_at: null }, now), false);
});
