// Client-side routes (History API). The server answers every one of these paths with app.html.

const ROUTES = [
  [/^\/$/, "overview"],
  [/^\/work\/?$/, "work"],
  [/^\/work\/(.+)\/([^/]+)\/?$/, "epic"],
  [/^\/spend\/?$/, "spend"],
  [/^\/ai\/?$/, "ai"],
  [/^\/machines\/?$/, "machines"],
  [/^\/connect\/?$/, "connect"],
  [/^\/account\/?$/, "account"],
  [/^\/admin\/members\/?$/, "admin-members"],
  [/^\/admin\/allowlist\/?$/, "admin-allowlist"],
  [/^\/admin\/audit\/?$/, "admin-audit"],
];

const decode = s => { try { return decodeURIComponent(s); } catch { return s; } };

/** {name, params} for a path; unknown paths are "not-found". */
export function match(pathname) {
  for (const [re, name] of ROUTES) {
    const m = re.exec(pathname);
    if (!m) continue;
    if (name === "epic") {
      const repo = m[1].split("/").map(decode).join("/");
      return { name, params: { repo: repo === "-" ? null : repo, epic: decode(m[2]) } };
    }
    return { name, params: {} };
  }
  return { name: "not-found", params: {} };
}

/** "/work/<owner>/<repo>/<epic>" for a GitHub repo, "-" when the repo is unknown. */
export function epicPath(repo, epic) {
  const r = repo ? String(repo).replace(/^github\.com\//, "").split("/").map(encodeURIComponent).join("/") : "-";
  return `/work/${r}/${encodeURIComponent(String(epic ?? ""))}`;
}

/** Whether a work row is the one a route names. */
export const sameRepo = (rowRepo, routeRepo) =>
  routeRepo == null ? !rowRepo : rowRepo === routeRepo || rowRepo === `github.com/${routeRepo}`;

const STICKY = ["scope", "days", "repo"];

/** A path with the current filters (scope, days, repo) carried over. */
export function href(path, filters = {}, extra = {}) {
  const [base, search = ""] = String(path).split("?");
  const q = new URLSearchParams(search);
  for (const k of STICKY) {
    const val = filters[k];
    if (val && !(k === "scope" && val === "me") && !(k === "days" && val === "30") && !q.has(k)) q.set(k, val);
  }
  for (const [k, val] of Object.entries(extra)) if (val != null && val !== "") q.set(k, val);
  const s = q.toString();
  return s ? `${base}?${s}` : base;
}

/** Same-origin app paths are handled in the page; anything else is a normal navigation. */
export function isAppLink(a, ev) {
  if (!a || ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return false;
  if (a.target && a.target !== "_self") return false;
  if (a.hasAttribute("download")) return false;
  const url = new URL(a.href, location.href);
  if (url.origin !== location.origin) return false;
  return match(url.pathname).name !== "not-found";
}
