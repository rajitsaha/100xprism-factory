// Talking to the server, and the view's state machine:
//   loading -> ready <-> refreshing -> signed_out | forbidden | error
// One active view at a time. Each load gets a sequence number and an AbortController, so a
// late answer for an older request (or another scope) is never rendered. Only the active
// view polls, every 60 s, never while the tab is hidden or the person paused it, and with
// back-off after errors. A sign-out or 401 in one tab clears every tab (BroadcastChannel).

export class ApiError extends Error {
  constructor(status, code) {
    super(code);
    this.status = status;
    this.code = code;
  }
}

export const session = { mode: null, csrf: "", me: null, signedOut: false };
const listeners = new Set();
export const on = fn => { listeners.add(fn); return () => listeners.delete(fn); };
const emit = (type, detail) => listeners.forEach(fn => fn(type, detail));

const channel = typeof BroadcastChannel === "function" ? new BroadcastChannel("prism-auth") : null;
channel?.addEventListener("message", ev => {
  if (ev.data?.type === "signed_out") signedOut(false);
});

/** End this tab's session view (and, when `broadcast`, every other tab's). */
export function signedOut(broadcast = true) {
  if (broadcast) channel?.postMessage({ type: "signed_out" });
  if (session.signedOut) return;
  session.signedOut = true;
  session.csrf = "";
  emit("signed_out");
}

/** Tell the other tabs this one is signing out (the sign-out form then navigates). */
export function announceSignOut() {
  channel?.postMessage({ type: "signed_out" });
}

const STATUS_PAGES = { pending: "/pending", suspended: "/suspended", declined: "/suspended", needs_mfa: "/mfa" };

async function call(path, { method = "GET", body, signal } = {}) {
  if (session.signedOut) throw new ApiError(401, "signed_out");
  const init = { method, credentials: "same-origin", cache: "no-store", signal, headers: { Accept: "application/json" } };
  if (method !== "GET") {
    init.headers["Content-Type"] = "application/json";
    init.headers["X-CSRF-Token"] = session.csrf;
    init.body = JSON.stringify(body ?? {});
  }
  let res;
  try {
    res = await fetch(path, init);
  } catch (err) {
    if (err?.name === "AbortError") throw err;
    throw new ApiError(0, "network");
  }
  let data = null;
  try { data = await res.json(); } catch { data = null; }
  if (res.ok && data && typeof data === "object") { emit("ok"); return data; }
  const code = (data && typeof data.error === "string" && data.error) || (res.ok ? "bad_json" : `http_${res.status}`);
  if (res.status === 401) signedOut();
  else if (res.status === 403 && STATUS_PAGES[code]) emit("forbidden", { to: STATUS_PAGES[code], code });
  else if (res.status === 503 && code === "database_unavailable") emit("database_unavailable");
  throw new ApiError(res.status, code);
}

const query = params => {
  const q = new URLSearchParams();
  for (const [k, val] of Object.entries(params || {})) if (val != null && val !== "") q.set(k, String(val));
  const s = q.toString();
  return s ? "?" + s : "";
};

export const get = (path, params, signal) => call(path + query(params), { signal });
export const post = (path, body) => call(path, { method: "POST", body });

/** Who is signed in. The local dashboard answers {mode: "local"}. */
export async function loadMe() {
  const me = await call("/api/me");
  session.me = me;
  session.mode = me.mode === "local" ? "local" : "hosted";
  session.csrf = typeof me.csrf === "string" ? me.csrf : "";
  return me;
}

export const POLL_MS = 60_000;
const MAX_BACKOFF_MS = 600_000;

/**
 * Runs one view: `load(signal)` fetches, `render(data, {background})` draws. `scope()` is the
 * scope the page shows now: a response naming another one (`viewing`) is refused.
 */
export class Runner {
  constructor({ load, render, fail, onState, scope, poll = true }) {
    Object.assign(this, { load, render, fail, onState, scope, poll });
    this.seq = 0;
    this.state = "loading";
    this.controller = null;
    this.timer = null;
    this.errors = 0;
    this.paused = false;
    this.stopped = false;
    this.lastJSON = null;
    this.onVisible = () => { if (!document.hidden && this.due) this.tick(); };
    document.addEventListener("visibilitychange", this.onVisible);
  }

  set(state) {
    this.state = state;
    this.onState?.(state, this);
  }

  async refresh(background = false) {
    if (this.stopped || session.signedOut) return;
    this.controller?.abort();
    const controller = new AbortController();
    this.controller = controller;
    const seq = ++this.seq;
    const scope = this.scope?.();
    this.set(background && this.state !== "loading" ? "refreshing" : "loading");
    try {
      const data = await this.load(controller.signal);
      if (seq !== this.seq || this.stopped) return;  // a newer request owns the view
      checkScope(data, scope);
      if (scope !== this.scope?.()) return;
      const json = JSON.stringify(data);
      const same = background && json === this.lastJSON;
      this.lastJSON = json;
      this.errors = 0;
      if (!same) this.render(data, { background });
      this.set("ready");
    } catch (err) {
      if (err?.name === "AbortError" || seq !== this.seq || this.stopped) return;
      if (session.signedOut) { this.set("signed_out"); return; }
      if (err instanceof ApiError && err.status === 403) { this.set("forbidden"); this.fail?.(err, { background }); return; }
      this.errors++;
      this.set("error");
      this.fail?.(err, { background });
    } finally {
      if (seq === this.seq) this.schedule();
    }
  }

  schedule() {
    clearTimeout(this.timer);
    this.due = false;
    if (!this.poll || this.stopped || session.signedOut || this.state === "forbidden") return;
    const wait = Math.min(MAX_BACKOFF_MS, POLL_MS * 2 ** Math.min(this.errors, 4));
    this.timer = setTimeout(() => { this.due = true; this.tick(); }, wait);
  }

  tick() {
    if (this.stopped || !this.due) return;
    if (document.hidden || this.paused) return;  // picked up again on visibilitychange / resume
    this.due = false;
    this.refresh(true);
  }

  setPaused(paused) {
    this.paused = paused;
    if (!paused) this.tick();
  }

  stop() {
    this.stopped = true;
    this.controller?.abort();
    clearTimeout(this.timer);
    document.removeEventListener("visibilitychange", this.onVisible);
  }
}

/** Every part of `data` that names the scope it shows must name the scope that was asked for. */
export function checkScope(data, scope) {
  if (scope == null) return;
  const parts = data && typeof data === "object" ? Object.values(data) : [];
  for (const part of [data, ...parts]) {
    if (part && typeof part === "object" && !Array.isArray(part) && "viewing" in part && part.viewing !== scope) {
      throw new ApiError(0, "scope_mismatch");
    }
  }
}

/** Promise.allSettled as an object: each value, or the Error it failed with. */
export async function settle(tasks) {
  const keys = Object.keys(tasks);
  const results = await Promise.allSettled(keys.map(k => tasks[k]()));
  const out = {};
  results.forEach((r, i) => {
    if (r.status === "fulfilled") out[keys[i]] = r.value;
    else if (r.reason?.name === "AbortError") throw r.reason;
    else out[keys[i]] = r.reason instanceof Error ? r.reason : new ApiError(0, "error");
  });
  if (keys.length && keys.every(k => out[k] instanceof Error)) throw out[keys[0]];
  return out;
}
