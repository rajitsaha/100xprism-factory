// Number, date and table helpers shared by every page. Pure: no DOM.

export const usd = v => v == null || !Number.isFinite(Number(v)) ? "—" : "$" + Number(v).toLocaleString("en-US", {
  minimumFractionDigits: 2, maximumFractionDigits: Number(v) > 0 && Number(v) < 0.01 ? 4 : 2,
});
export const num = v => v == null || !Number.isFinite(Number(v)) ? "—" : Number(v).toLocaleString("en-US");
export const compact = v => v == null || !Number.isFinite(Number(v)) ? "—"
  : Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format(Number(v));
export const dur = s => {
  s = Number(s || 0);
  if (!Number.isFinite(s) || s < 0) return "—";
  const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
  return h ? `${h}h ${m}m` : `${m}m`;
};
export const pct = v => !Number.isFinite(Number(v)) ? "—" : (100 * v).toFixed(v > 0 && v < 0.001 ? 2 : 1) + "%";
export const plural = (n, one, many = one + "s") => `${num(n)} ${n === 1 ? one : many}`;
// A short headline for a long description: its first sentence when that is short enough, else whole words
// up to max characters and an ellipsis. Never cuts inside a word.
export const headline = (text, max = 140) => {
  const t = String(text ?? "").replace(/\s+/g, " ").trim();
  if (t.length <= max) return t;
  const end = t.slice(0, max + 1).search(/[.!?](\s|$)/);
  if (end >= 20) return t.slice(0, end + 1);
  const cut = t.slice(0, max);
  const space = cut.lastIndexOf(" ");
  return (space > max / 2 ? cut.slice(0, space) : cut).replace(/[\s,;:–—-]+$/, "") + "…";
};

export const DAY_RE = /^\d{4}-\d{2}-\d{2}$/;
export const MAX_DAYS = 3660;
export const DAY_MS = 864e5;

/** A YYYY-MM-DD string that is a real calendar day. */
export function isDay(value) {
  if (typeof value !== "string" || !DAY_RE.test(value)) return false;
  const d = new Date(value + "T00:00:00Z");
  return !Number.isNaN(d.getTime()) && d.toISOString().slice(0, 10) === value;
}

export const fmtDay = d => isDay(d)
  ? new Date(d + "T00:00:00Z").toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" }) : "—";

function toDate(v) {
  if (v == null || v === "") return null;
  const d = new Date(v);
  return Number.isNaN(d.getTime()) ? null : d;
}

export const when = v => {
  const d = toDate(v);
  return d ? d.toLocaleString("en-US", { dateStyle: "medium", timeStyle: "short" }) : "—";
};

/** "5 min ago", "3 h ago", "2 days ago". */
export function ago(v, now = Date.now()) {
  const d = toDate(v);
  if (!d) return "never";
  const s = Math.max(0, (now - d.getTime()) / 1000);
  if (s < 90) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 2 * 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
}

/** How long something has lasted: "<1 min", "12 min", "1 h 5 min", "3 days". "" when the start is unknown. */
export function elapsed(v, now = Date.now()) {
  if (now == null) now = Date.now();
  const d = toDate(v);
  if (!d) return "";
  const min = Math.max(0, Math.floor((now - d.getTime()) / 6e4));
  if (min < 1) return "<1 min";
  if (min < 60) return `${min} min`;
  if (min < 48 * 60) return `${Math.floor(min / 60)} h${min % 60 ? ` ${min % 60} min` : ""}`;
  return `${Math.floor(min / 1440)} days`;
}

export const hoursSince = (v, now = Date.now()) => { const d = toDate(v); return d ? (now - d.getTime()) / 36e5 : Infinity; };

const TOOLS = { "claude-code": "Claude Code", codex: "Codex", cursor: "Cursor", pi: "Pi", antigravity: "Antigravity" };
export const toolName = t => TOOLS[t] || String(t ?? "unknown");
export const activityName = v => String(v || "other").replaceAll("_", " ");
export const repoShort = r => String(r || "").replace(/^github\.com\//, "");

/**
 * The days a chart covers, oldest first: the last `days` days up to `today`, or for "all"
 * the data's real span (its earliest valid day to today). Rows with a day that is not
 * YYYY-MM-DD are skipped, and the range never exceeds MAX_DAYS, whatever the data says.
 */
export function dayRange(days, rows, today = new Date().toISOString().slice(0, 10)) {
  if (!isDay(today)) return [];
  const end = new Date(today + "T00:00:00Z").getTime();
  let count;
  if (days === "all" || days == null) {
    const first = (rows || []).reduce((min, r) => {
      const d = r && r.day;
      return isDay(d) && d <= today && (min == null || d < min) ? d : min;
    }, null);
    count = first ? Math.round((end - new Date(first + "T00:00:00Z").getTime()) / DAY_MS) + 1 : 1;
  } else {
    count = Math.floor(Number(days));
    if (!Number.isFinite(count) || count < 1) count = 1;
  }
  count = Math.min(count, MAX_DAYS);
  const out = [];
  for (let i = count - 1; i >= 0; i--) out.push(new Date(end - i * DAY_MS).toISOString().slice(0, 10));
  return out;
}

/** The largest value without spreading a big array into Math.max. */
export const maxOf = (rows, value = x => x) => (rows || []).reduce((m, r) => {
  const v = Number(value(r));
  return Number.isFinite(v) && v > m ? v : m;
}, 0);

export function niceMax(v) {
  if (!(v > 0) || !Number.isFinite(v)) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  const n = v / p;
  return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * p;
}

/** Sort a copy; unknown values (null) always last. */
export function sortRows(rows, key, dir = -1) {
  return (rows || []).slice().sort((a, b) => {
    const x = typeof key === "function" ? key(a) : a[key], y = typeof key === "function" ? key(b) : b[key];
    if (x == null && y == null) return 0;
    if (x == null) return 1;
    if (y == null) return -1;
    if (typeof x === "string" || typeof y === "string") return String(x).localeCompare(String(y), "en", { numeric: true }) * dir;
    return (x > y ? 1 : x < y ? -1 : 0) * dir;
  });
}

/** Case-insensitive match of a query against any of the values. */
export const matches = (q, ...values) => !q || values.flat().some(v => String(v ?? "").toLowerCase().includes(q.toLowerCase().trim()));

/** Short label for an owner id, with an email when one is known. */
export const ownerLabel = (id, emails = {}) => emails[id] || (id ? String(id).slice(0, 8) : "—");
