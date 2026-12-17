// Request handling (api.js) and routes (router.js), run with `node --test tests/js/`.
import { test } from "node:test";
import assert from "node:assert/strict";

// Node's BroadcastChannel would keep the test process alive; the tab-sync path is checked in
// the browser. Stub it before api.js loads.
globalThis.BroadcastChannel = undefined;
const STATIC = new URL("../../src/prism_ledger/web/static/", import.meta.url);
const api = await import(new URL("api.js", STATIC));
const router = await import(new URL("router.js", STATIC));

function respond(status, body) {
  globalThis.fetch = async (path, init) => {
    respond.last = { path, init };
    return { ok: status >= 200 && status < 300, status, json: async () => { if (body === undefined) throw new SyntaxError("no json"); return body; } };
  };
}

test("GET sends no body or CSRF header and builds the query", async () => {
  respond(200, { ok: 1 });
  api.session.signedOut = false;
  assert.deepEqual(await api.get("/api/summary", { days: 30, repo: "", scope: null }), { ok: 1 });
  assert.equal(respond.last.path, "/api/summary?days=30");
  assert.equal(respond.last.init.method, "GET");
  assert.equal(respond.last.init.body, undefined);
  assert.equal(respond.last.init.headers["X-CSRF-Token"], undefined);
  assert.equal(respond.last.init.credentials, "same-origin");
});

test("POST sends JSON and the CSRF token", async () => {
  respond(200, { done: true });
  api.session.csrf = "tok";
  await api.post("/api/machines/m1", { action: "revoke" });
  assert.equal(respond.last.init.method, "POST");
  assert.equal(respond.last.init.headers["X-CSRF-Token"], "tok");
  assert.equal(respond.last.init.headers["Content-Type"], "application/json");
  assert.equal(respond.last.init.body, JSON.stringify({ action: "revoke" }));
});

test("error statuses become ApiError with the server's code and notify the shell", async () => {
  const seen = [];
  const off = api.on((type, detail) => seen.push([type, detail]));
  respond(403, { error: "pending" });
  await assert.rejects(api.get("/api/summary"), e => e instanceof api.ApiError && e.status === 403 && e.code === "pending");
  respond(503, { error: "database_unavailable" });
  await assert.rejects(api.get("/api/summary"), e => e.code === "database_unavailable");
  respond(500, undefined);
  await assert.rejects(api.get("/api/summary"), e => e.code === "http_500");
  respond(200, undefined);
  await assert.rejects(api.get("/api/summary"), e => e.code === "bad_json");
  globalThis.fetch = async () => { throw new TypeError("offline"); };
  await assert.rejects(api.get("/api/summary"), e => e.code === "network");
  assert.deepEqual(seen.filter(([t]) => t !== "ok"), [["forbidden", { to: "/pending", code: "pending" }], ["database_unavailable", undefined]]);
  off();
});

test("a 401 signs the tab out, clears the token, and later calls fail without a request", async () => {
  const seen = [];
  const off = api.on(type => seen.push(type));
  api.session.csrf = "tok";
  respond(401, { error: "signed_out" });
  await assert.rejects(api.get("/api/summary"), e => e.status === 401);
  assert.equal(api.session.signedOut, true);
  assert.equal(api.session.csrf, "");
  assert.deepEqual(seen, ["signed_out"]);
  respond.last = null;
  await assert.rejects(api.get("/api/summary"), e => e.code === "signed_out");
  assert.equal(respond.last, null);
  api.session.signedOut = false;
  off();
});

test("loadMe tells local from hosted", async () => {
  respond(200, { mode: "local" });
  await api.loadMe();
  assert.equal(api.session.mode, "local");
  respond(200, { email: "a@example.com", role: "user", csrf: "c1" });
  await api.loadMe();
  assert.equal(api.session.mode, "hosted");
  assert.equal(api.session.csrf, "c1");
});

test("checkScope refuses an answer for another scope", () => {
  assert.doesNotThrow(() => api.checkScope({ viewing: "all" }, "all"));
  assert.doesNotThrow(() => api.checkScope({ a: { viewing: "me" } }, null));
  assert.doesNotThrow(() => api.checkScope({ rows: [] }, "me"));
  assert.throws(() => api.checkScope({ viewing: "me" }, "all"), e => e.code === "scope_mismatch");
  assert.throws(() => api.checkScope({ summary: { viewing: "u1" } }, "u2"), e => e.code === "scope_mismatch");
});

test("settle keeps partial results and fails only when everything failed", async () => {
  const out = await api.settle({ a: async () => 1, b: async () => { throw new api.ApiError(500, "x"); } });
  assert.equal(out.a, 1);
  assert.ok(out.b instanceof api.ApiError);
  await assert.rejects(api.settle({ a: async () => { throw new api.ApiError(500, "x"); } }), e => e.code === "x");
  const abort = Object.assign(new Error("aborted"), { name: "AbortError" });
  await assert.rejects(api.settle({ a: async () => 1, b: async () => { throw abort; } }), e => e.name === "AbortError");
  const odd = await api.settle({ a: async () => 1, b: async () => { throw "string"; } });
  assert.ok(odd.b instanceof api.ApiError);
});

test("routes", () => {
  assert.equal(router.match("/").name, "overview");
  assert.equal(router.match("/work/").name, "work");
  assert.deepEqual(router.match("/work/acme/portal/EPIC-7"), { name: "epic", params: { repo: "acme/portal", epic: "EPIC-7" } });
  assert.deepEqual(router.match("/work/-/EPIC-1"), { name: "epic", params: { repo: null, epic: "EPIC-1" } });
  assert.deepEqual(router.match("/work/a%2/E%ZZ"), { name: "epic", params: { repo: "a%2", epic: "E%ZZ" } });
  assert.equal(router.match("/admin/members").name, "admin-members");
  assert.equal(router.match("/admin").name, "not-found");
  assert.equal(router.match("/static/app.js").name, "not-found");
});

test("epic paths round-trip and repos compare with or without the host", () => {
  const p = router.epicPath("github.com/acme/portal", "EPIC 7");
  assert.equal(p, "/work/acme/portal/EPIC%207");
  assert.deepEqual(router.match(p).params, { repo: "acme/portal", epic: "EPIC 7" });
  assert.equal(router.epicPath(null, "E1"), "/work/-/E1");
  assert.ok(router.sameRepo("github.com/acme/portal", "acme/portal"));
  assert.ok(router.sameRepo("acme/portal", "acme/portal"));
  assert.ok(router.sameRepo(null, null));
  assert.ok(!router.sameRepo("github.com/acme/other", "acme/portal"));
  assert.ok(!router.sameRepo("x", null));
});

test("href carries only non-default filters", () => {
  assert.equal(router.href("/spend", { scope: "me", days: "30", repo: "" }), "/spend");
  assert.equal(router.href("/spend", { scope: "all", days: "7", repo: "acme/portal" }), "/spend?scope=all&days=7&repo=acme%2Fportal");
  assert.equal(router.href("/spend?days=90", { days: "7" }), "/spend?days=90");
  assert.equal(router.href("/work/a/b/E1", {}, { task: "T-1", x: "" }), "/work/a/b/E1?task=T-1");
});
