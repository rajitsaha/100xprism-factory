// The signed-in shell: who is signed in, navigation, filters, scope, and the active view.
// Modules are loaded with this file's ?v= so a new release never mixes old and new files.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $, $$ } = await import(`./dom.js${v}`);
const api = await import(`./api.js${v}`);
const router = await import(`./router.js${v}`);
const ui = await import(`./ui.js${v}`);

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const DAYS = ["7", "30", "90", "all"];

const shell = {
  me: null, local: false, admin: false, members: [], emails: {}, hostOwners: {}, ownersFor: null,
  filters: { days: "30", repo: "", scope: "me" }, runner: null, page: null, pageName: null, stores: {},
  repos: [], paused: sessionStorage.getItem("prism-paused") === "1", notice: "",
};

// ---------------------------------------------------------------- theme
function applyTheme() {
  const chosen = localStorage.getItem("prism-theme");
  if (chosen === "dark" || chosen === "light") document.documentElement.dataset.theme = chosen;
  const dark = chosen ? chosen === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  $("#theme").setAttribute("aria-pressed", String(dark));
}
$("#theme").addEventListener("click", () => {
  const dark = $("#theme").getAttribute("aria-pressed") !== "true";
  localStorage.setItem("prism-theme", dark ? "dark" : "light");
  applyTheme();
});
applyTheme();

// ---------------------------------------------------------------- filters from the URL
function readFilters() {
  const q = new URLSearchParams(location.search);
  const days = q.get("days");
  shell.filters.days = DAYS.includes(days) ? days : "30";
  shell.filters.repo = (q.get("repo") || "").slice(0, 300);
  const scope = q.get("scope") || "me";
  shell.notice = "";
  if (shell.local) shell.filters.scope = "me";
  else if (scope !== "me" && !shell.admin) {
    shell.filters.scope = "me";
    shell.notice = shell.me?.needs_mfa
      ? "Viewing other members' data needs two-step sign-in. Showing your own data."
      : "Only admins can view other members' data. Showing your own data.";
    q.delete("scope");
    history.replaceState(history.state, "", location.pathname + (q.toString() ? "?" + q : ""));
  } else shell.filters.scope = scope === "all" || UUID.test(scope) ? scope : "me";
}

function writeFilters() {
  const q = new URLSearchParams(location.search);
  for (const [k, def] of [["days", "30"], ["repo", ""], ["scope", "me"]]) {
    const val = shell.filters[k];
    if (val && val !== def) q.set(k, val); else q.delete(k);
  }
  history.replaceState(history.state, "", location.pathname + (q.toString() ? "?" + q : ""));
}

const href = (path, extra) => router.href(path, shell.filters, extra);

// ---------------------------------------------------------------- navigation
const NAV = [
  { path: "/", label: "Overview", name: "overview" },
  { path: "/work", label: "Work", name: "work", also: ["epic"] },
  { path: "/spend", label: "Spend", name: "spend" },
  { path: "/ai", label: "AI sessions", name: "ai" },
  { path: "/machines", label: "Machines", name: "machines", hosted: true, also: ["connect"] },
  { path: "/account", label: "Account", name: "account", hosted: true },
  { path: "/admin/members", label: "Members", name: "admin-members", admin: true },
  { path: "/admin/allowlist", label: "Allowlist", name: "admin-allowlist", admin: true },
  { path: "/admin/audit", label: "Audit log", name: "admin-audit", admin: true },
];

function drawNav() {
  const pending = shell.members.filter(m => m.status === "pending").length;
  const items = NAV.filter(i => (!i.hosted || !shell.local) && (!i.admin || shell.admin));
  const link = i => {
    const current = shell.pageName === i.name || (i.also || []).includes(shell.pageName);
    const badge = i.name === "admin-members" && pending
      ? html`<span class="badge" aria-hidden="true">${pending}</span><span class="sr-only">, ${pending} pending</span>` : null;
    const a = current
      ? html`<a href="${href(i.path)}" data-nav aria-current="page">${i.label}${raw(badge)}</a>`
      : html`<a href="${href(i.path)}" data-nav>${i.label}${raw(badge)}</a>`;
    return html`<li>${raw(a)}</li>`;
  };
  const main = items.filter(i => !i.admin), admin = items.filter(i => i.admin);
  setHTML($("#nav"), html`<ul>${raw(main.map(link))}${admin.length ? raw(html`<li class="sep" aria-hidden="true"></li>`) : null}${raw(admin.map(link))}</ul>`);
  $("#mode").textContent = shell.local ? "local" : "";
  $("#foot-mode").textContent = shell.local
    ? "Local dashboard: this machine's data on 127.0.0.1, read-only" : "Hosted portal";
  const who = $("#who");
  if (shell.local) setHTML(who, html``);
  else setHTML(who, html`<span>${shell.me.user?.email || ""}</span>${shell.admin ? raw(html` <span class="pill neutral">admin</span>`) : null}
    <form method="post" action="/auth/logout" class="inline" id="signout-top"><input type="hidden" name="csrf" value="${api.session.csrf}">
    <button class="linkish" type="submit">Sign out</button></form>`);
  $("#signout-top")?.addEventListener("submit", () => api.announceSignOut());
}

function drawFilters() {
  const uses = new Set(shell.page?.filters || []);
  $("#range").hidden = !uses.has("days");
  $$("#range button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.days === shell.filters.days)));
  $("#repo-wrap").hidden = !uses.has("repo");
  const sel = $("#repo");
  const repos = [...new Set([...shell.repos, ...(shell.filters.repo ? [shell.filters.repo] : [])])];
  setHTML(sel, html`<option value="">All repositories</option>${raw(repos.map(r => html`<option value="${r}">${r.replace(/^github\.com\//, "")}</option>`))}`);
  sel.value = shell.filters.repo;
  const scoped = uses.has("scope") && shell.admin;
  $("#scope-wrap").hidden = !scoped;
  if (scoped) {
    const others = shell.members.filter(m => m.id !== shell.me.user?.id && m.status === "active");
    setHTML($("#scope"), html`<option value="me">Me</option><option value="all">Everyone</option>${raw(others.map(m => html`<option value="${m.id}">${m.email || m.id}</option>`))}`);
    if (UUID.test(shell.filters.scope) && !others.some(m => m.id === shell.filters.scope)) {
      $("#scope").append(new Option(shell.filters.scope.slice(0, 8), shell.filters.scope));
    }
    $("#scope").value = shell.filters.scope;
  }
  $("#filterbar").hidden = !uses.size && !shell.page?.poll;
  $("#pause").hidden = !shell.page?.poll;
  $("#pause").setAttribute("aria-pressed", String(shell.paused));
  $("#pause").textContent = shell.paused ? "Resume auto-refresh" : "Pause auto-refresh";
}

function scopeText() {
  const s = shell.filters.scope;
  if (s === "me" || shell.local) return "";
  if (s === "all") return "everyone";
  return shell.emails[s] || s.slice(0, 8);
}

function drawBand() {
  const band = $("#band");
  const uses = new Set(shell.page?.filters || []);
  if (!shell.admin || shell.filters.scope === "me" || !uses.has("scope")) { band.hidden = true; band.replaceChildren(); return; }
  const active = shell.members.filter(m => m.status === "active").length;
  const who = shell.filters.scope === "all" ? `everyone (${active} member${active === 1 ? "" : "s"})` : scopeText();
  setHTML(band, html`<div class="band-inner"><span>Showing data for: <strong>${who}</strong></span>
    <a href="${router.href(location.pathname, { ...shell.filters, scope: "me" })}" data-nav data-scope="me">Back to mine</a>
    <span>Admin views are recorded</span></div>`);
  band.hidden = false;
}

function setTitle(text) {
  const scope = scopeText();
  document.title = [text, scope ? `data for ${scope}` : "", shell.local ? "local" : "", "100xPrism"].filter(Boolean).join(" · ");
}

function banners() {
  const out = [];
  if (shell.notice) out.push(html`<p class="banner" role="status">${shell.notice}</p>`);
  if (shell.me?.needs_mfa) out.push(html`<p class="banner">Admin features need two-step sign-in. <a href="/mfa">Set it up now</a>.</p>`);
  if (shell.dbDown) out.push(html`<p class="banner bad">Database unavailable (it may be paused); retrying.</p>`);
  setHTML($("#banners"), html`${raw(out)}`);
}

// ---------------------------------------------------------------- views
const SCOPED = new Set(["/api/summary", "/api/sessions", "/api/machines"]);

function makeCtx(name, params) {
  const store = shell.stores[name] ||= {};
  // A fresh element per mount, so listeners a page adds never outlive it.
  const view = document.createElement("div");
  view.className = "page";
  $("#view").replaceChildren(view);
  const ctx = {
    name, params, store, local: shell.local, admin: shell.admin, me: shell.me,
    filters: shell.filters, emails: shell.emails, members: shell.members, query: new URLSearchParams(location.search),
    view, href, epicPath: router.epicPath, sameRepo: router.sameRepo, announce: ui.announce,
    get: (path, params2 = {}, signal) => {
      const p = { ...params2 };
      if (SCOPED.has(path) && !shell.local && shell.filters.scope !== "me") p.scope = shell.filters.scope;
      return api.get(path, p, signal);
    },
    post: api.post,
    refresh: () => shell.runner?.refresh(false),
    navigate: (path, replace = false) => go(path, replace),
    setRepos: list => {
      const next = (list || []).filter(r => typeof r === "string").slice(0, 500);
      if (JSON.stringify(next) !== JSON.stringify(shell.repos)) { shell.repos = next; drawFilters(); }
    },
    setPending: members => { shell.members = members; refreshEmails(); drawNav(); },
    setTitle,
    scoped: () => !shell.local && shell.filters.scope !== "me",
    ownerOfHost: host => {
      const id = shell.hostOwners[host];
      return id ? shell.emails[id] || id.slice(0, 8) : "—";
    },
    ownerLabel: id => shell.emails[id] || (id ? String(id).slice(0, 8) : "—"),
    origin: location.origin,
  };
  return ctx;
}

function refreshEmails() {
  for (const k of Object.keys(shell.emails)) delete shell.emails[k];
  for (const m of shell.members) if (m.id) shell.emails[m.id] = m.email || m.id.slice(0, 8);
  if (shell.me?.user?.id) shell.emails[shell.me.user.id] = `${shell.me.user.email || "me"} (you)`;
}

async function loadOwners() {
  // Owner column: which member each machine name belongs to (admins viewing others only).
  if (shell.local || !shell.admin || shell.filters.scope === "me" || shell.ownersFor === shell.filters.scope) return;
  try {
    const m = await api.get("/api/machines", { scope: shell.filters.scope });
    const owners = {};
    for (const u of m.uploads || []) if (u.host) (owners[u.host] ||= new Set()).add(u.owner);
    for (const d of m.devices || []) if (d.name) (owners[d.name] ||= new Set()).add(d.owner);
    shell.hostOwners = Object.fromEntries(Object.entries(owners).filter(([, s]) => s.size === 1).map(([h, s]) => [h, [...s][0]]));
    shell.ownersFor = shell.filters.scope;
  } catch { shell.hostOwners = {}; }
}

let mountSeq = 0;
async function mount() {
  const seq = ++mountSeq;
  shell.runner?.stop();
  shell.runner = null;
  ui.hideTip();
  const { name, params } = router.match(location.pathname);
  readFilters();
  let mod;
  try {
    mod = (await import(`./pages/${name}.js${v}`)).default;
  } catch (err) {
    if (seq !== mountSeq) return;
    setHTML($("#view"), html`<p class="banner bad">This page could not be loaded. Reload to try again.</p>`);
    return;
  }
  if (seq !== mountSeq || api.session.signedOut) return;
  if (name !== shell.pageName) shell.stores[name] = shell.stores[name] || {};
  shell.pageName = name;
  shell.page = mod;
  document.body.classList.toggle("full-width", name === "epic" && !!shell.stores.epic?.fullWidth);
  drawNav();
  drawFilters();
  drawBand();
  banners();
  if (name.startsWith("admin-") && !shell.admin && !shell.local) {
    setTitle(mod.title);
    setHTML($("#view"), html`<div class="page-head"><h1>${mod.title}</h1></div>
      <p class="banner">${shell.me?.needs_mfa ? "Admin pages need two-step sign-in first." : "Only admins can open this page."}</p>`);
    return;
  }
  if (name.startsWith("admin-") || mod.hosted) {
    if (shell.local) {
      setTitle(mod.title);
      setHTML($("#view"), html`<div class="page-head"><h1>${mod.title}</h1></div>
        <p class="banner">This page is part of the hosted portal. The local dashboard shows this machine's own data only.</p>`);
      return;
    }
  }
  await loadOwners();
  if (seq !== mountSeq) return;
  const ctx = makeCtx(name, params);
  const titleText = typeof mod.title === "function" ? mod.title(ctx) : mod.title;
  setTitle(titleText);
  mod.mount(ctx);
  const runner = new api.Runner({
    poll: !!mod.poll,
    scope: () => (shell.local ? null : shell.filters.scope),
    load: signal => mod.load(ctx, signal),
    render: (data, opts) => ui.keepFocus(() => mod.render(ctx, data, opts)),
    fail: (err, { background }) => {
      if (mod.fail) mod.fail(ctx, err, { background });
      else if (!background || !$("#view .card-body > :not(.error-box)")) {
        $$("#view .card-body").forEach(b => setHTML(b, ui.failed(err, "this")));
      }
      if (!background) ui.announce(`Could not load ${titleText}. ${ui.errorText(err)}`);
    },
    onState: state => {
      const s = $("#refreshed");
      if (state === "refreshing") s.textContent = "Refreshing…";
      else if (state === "ready") s.textContent = `Updated ${new Date().toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" })}${shell.paused ? " · auto-refresh paused" : ""}`;
      else if (state === "error") s.textContent = "Could not refresh; retrying";
      else if (state === "loading") s.textContent = "Loading…";
      $("#view").setAttribute("aria-busy", String(state === "loading"));
    },
  });
  runner.setPaused(shell.paused);
  shell.runner = runner;
  runner.refresh(false);
}

function go(path, replace = false) {
  if (replace) history.replaceState(null, "", path);
  else history.pushState(null, "", path);
  const changedPage = router.match(new URL(path, location.href).pathname).name !== shell.pageName;
  mount().then(() => {
    if (changedPage && !replace) { scrollTo(0, 0); $("#main").focus({ preventScroll: true }); }
  });
}

// ---------------------------------------------------------------- events
document.addEventListener("click", ev => {
  const a = ev.target.closest("a[href]");
  if (!a || !router.isAppLink(a, ev)) return;
  ev.preventDefault();
  const url = new URL(a.href, location.href);
  if (a.dataset.scope) shell.ownersFor = null;
  go(url.pathname + url.search);
});
addEventListener("popstate", () => mount());

$("#range").addEventListener("click", ev => {
  const b = ev.target.closest("button[data-days]");
  if (!b || b.dataset.days === shell.filters.days) return;
  shell.filters.days = b.dataset.days;
  writeFilters();
  drawFilters();
  shell.runner?.refresh(false);
});
$("#repo").addEventListener("change", ev => {
  shell.filters.repo = ev.target.value;
  writeFilters();
  shell.runner?.refresh(false);
});
$("#scope").addEventListener("change", ev => {
  shell.filters.scope = ev.target.value;
  writeFilters();
  mount();
});
$("#pause").addEventListener("click", () => {
  shell.paused = !shell.paused;
  sessionStorage.setItem("prism-paused", shell.paused ? "1" : "0");
  shell.runner?.setPaused(shell.paused);
  drawFilters();
  ui.announce(shell.paused ? "Auto-refresh paused" : "Auto-refresh resumed");
});
document.addEventListener("click", ev => {
  if (ev.target.closest("[data-action=retry]")) shell.runner?.refresh(false);
});

function showSignedOut() {
  shell.runner?.stop();
  shell.runner = null;
  ui.hideTip();
  $("#dialog").open && $("#dialog").close();
  for (const id of ["#nav", "#who", "#band", "#banners", "#mode"]) $(id).replaceChildren();
  $("#band").hidden = true;
  $("#filterbar").hidden = true;
  shell.repos = [];
  shell.stores = {};
  $("#repo").replaceChildren();
  $(".notice") && ($(".notice").textContent = "");
  document.title = "Signed out · 100xPrism";
  setHTML($("#view"), html`<div class="card"><h1>Session ended — sign in again</h1>
    <p>Your session has ended, so nothing is shown. <a href="/sign-in">Sign in again</a> to continue.</p></div>`);
  ui.announce("Session ended. Sign in again.");
}

api.on((type, detail) => {
  if (type === "signed_out") showSignedOut();
  else if (type === "forbidden") location.assign(detail.to);
  else if (type === "database_unavailable" && !shell.dbDown) { shell.dbDown = true; banners(); }
  else if (type === "ok" && shell.dbDown) { shell.dbDown = false; banners(); }
});

addEventListener("pageshow", ev => {
  if (!ev.persisted) return;
  // Restored from the back/forward cache: check the session again before showing anything.
  shell.runner?.stop();
  $("#view").replaceChildren();
  boot();
});

async function boot() {
  try {
    shell.me = await api.loadMe();
  } catch (err) {
    if (err instanceof api.ApiError && err.status === 401) { showSignedOut(); return; }
    if (err instanceof api.ApiError && err.status === 403) return;  // navigating to the status page
    setHTML($("#view"), html`<div class="card"><h1>100xPrism</h1>${raw(ui.failed(err, "your account"))}</div>`);
    $("#view [data-action=retry]")?.addEventListener("click", () => location.reload());
    return;
  }
  shell.local = api.session.mode === "local";
  shell.admin = !shell.local && shell.me.admin === true;
  if (shell.admin) {
    try { shell.members = (await api.get("/api/admin/members")).members || []; } catch { shell.members = []; }
  }
  refreshEmails();
  await mount();
}

boot();
