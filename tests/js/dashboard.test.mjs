// T09 · dashboard UI logic against the real fixture snapshot (path in $FACTORY_FIXTURE).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const ui = require(process.env.FACTORY_DASHBOARD_JS);
const snap = JSON.parse(readFileSync(process.env.FACTORY_FIXTURE, "utf8"));
const byTitle = Object.fromEntries(snap.tasks.map((t) => [t.title, t]));

test("orchestrator is the graph root and edges run prerequisite → dependent", () => {
  const geo = ui.layout(snap);
  assert.deepEqual(geo.nodes[0], { id: "orchestrator", column: 0, row: 0 });
  const col = Object.fromEntries(geo.nodes.map((n) => [n.id, n.column]));
  const api = byTitle["Checkout API"].task_id, uiTask = byTitle["Checkout UI"].task_id;
  const e2e = byTitle["End-to-end checkout"].task_id;
  assert.equal(col[api], 1);
  assert.equal(col[e2e], 2);
  assert.ok(geo.edges.some((e) => e.from === "orchestrator" && e.to === api && e.root));
  const waiting = geo.edges.find((e) => e.from === uiTask && e.to === e2e);
  assert.equal(waiting.satisfied, false);
  assert.equal(geo.edges.find((e) => e.from === api && e.to === e2e).satisfied, true);
});

test("all six task states appear with color paired to a text label", () => {
  const labels = new Set(snap.tasks.map((t) => t.label));
  for (const label of ["Running", "Stopped", "Passed", "Failed", "Retired", "Waiting"]) assert.ok(labels.has(label), label);
  for (const t of snap.tasks) assert.ok(t.label && t.color && t.reason, t.task_id);
});

test("failed candidate SHA, exhausted budget, and the waiting downstream task", () => {
  const failed = byTitle["Checkout UI"];
  assert.equal(failed.label, "Failed");
  assert.equal(failed.fix_budget_exhausted, true);
  assert.equal(failed.evidence.ci.result, "fail");
  assert.equal(failed.evidence.ci.sha_kind, "candidate");
  assert.equal(ui.shortSha(failed.evidence.ci.sha), failed.candidate_sha.slice(0, 12));
  const e2e = byTitle["End-to-end checkout"];
  assert.equal(e2e.label, "Waiting");
  assert.match(e2e.reason, new RegExp(`waiting for .*${failed.task_id}`));
  const rows = ui.evidenceRows(snap).filter((r) => r.task === failed.task_id && r.gate === "ci");
  assert.equal(rows[0].result, "fail");
});

test("only changed blockers are announced; ordinary refreshes are silent", () => {
  assert.deepEqual(ui.changedBlockers(snap, snap), []);
  const before = structuredClone(snap);
  const target = before.tasks.find((t) => t.title === "Checkout UI");
  target.label = "Waiting";
  target.reason = "waiting for required CI on the merge candidate";
  const changes = ui.changedBlockers(before, snap);
  assert.equal(changes.length, 1);
  assert.match(changes[0], /Failed: fix_budget_exhausted/);
  assert.deepEqual(ui.changedBlockers(null, snap), []);
});

test("unavailable values are never shown as zero", () => {
  assert.equal(ui.usd(null), "unavailable");
  assert.equal(ui.usd("0"), "$0.00");
  assert.equal(ui.usd("3.005"), "$3.00");
  assert.equal(ui.seconds(undefined), "unavailable");
  assert.equal(ui.seconds(75), "1m 15s");
  assert.equal(ui.seconds(3725), "1h 2m");
  assert.equal(ui.tokens(null), "unavailable");
  assert.equal(ui.tokens("1200"), "1,200");
});

test("spend views for PR, feature, and product", () => {
  const spend = {
    pr: { 12: { total_usd: "6", provider_usd: "6", estimated_usd: "0", unknown_cost_invocations: 0, invocations: ["a"] } },
    feature: { "EPIC-1": { total_usd: "3", provider_usd: "3", estimated_usd: "0", unknown_cost_invocations: 0, invocations: ["a"] } },
    product: { total_usd: "6", provider_usd: "6", estimated_usd: "0", unknown_cost_invocations: 1, invocations: ["a"],
      product_wide: { total_usd: "0", provider_usd: "0", estimated_usd: "0", unknown_cost_invocations: 0, invocations: [] } },
    unattributed: { total_usd: "0.75", provider_usd: "0.75", estimated_usd: "0", unknown_cost_invocations: 0, invocations: ["b"] },
  };
  assert.equal(ui.spendRows(spend, "pr")[0].key, "PR #12");
  assert.equal(ui.spendRows(spend, "feature")[0].key, "EPIC-1");
  assert.deepEqual(ui.spendRows(spend, "product").map((r) => r.key),
    ["Product (all features)", "Product-wide work", "Unattributed"]);
});

test("activity names the provider and preserves older session labels", () => {
  const task = { reason: "reviewer session active", session: { provider: "codex" } };
  assert.equal(ui.activity(task), "Codex · reviewer session active");
  assert.equal(ui.activity({ ...task, session: {} }), task.reason);
  assert.equal(ui.activity({ reason: "waiting" }), "waiting");
});
