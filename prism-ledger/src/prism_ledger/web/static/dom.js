// Safe HTML for the portal. Every string from the API is untrusted (another member's
// machine may have uploaded it), so markup is only ever built by the `html` tagged
// template, which escapes every interpolated value unless it is wrapped in `raw()`,
// and `raw()` only accepts output of `html` itself. All innerHTML writes go through
// one Trusted Types policy, "prism", that only `setHTML` can reach.

const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;" };

export function escapeHTML(value) {
  return String(value ?? "").replace(/[&<>"'`]/g, c => ESCAPES[c]);
}

const KEY = Symbol("prism-html");

class SafeHTML {
  constructor(text, key) {
    if (key !== KEY) throw new TypeError("SafeHTML comes only from html``");
    Object.defineProperty(this, "text", { value: text });
    Object.freeze(this);
  }
  toString() { return this.text; }
}

class Raw {
  constructor(text, key) {
    if (key !== KEY) throw new TypeError("Raw comes only from raw()");
    Object.defineProperty(this, "text", { value: text });
    Object.freeze(this);
  }
}

export const isSafeHTML = value => value instanceof SafeHTML;

/** Mark `html` output (or an array of it) for insertion without escaping. */
export function raw(value) {
  if (value instanceof SafeHTML) return new Raw(value.text, KEY);
  if (Array.isArray(value)) {
    return new Raw(value.map(v => {
      if (!(v instanceof SafeHTML)) throw new TypeError("raw() takes html`` output only");
      return v.text;
    }).join(""), KEY);
  }
  if (value == null || value === false) return new Raw("", KEY);
  throw new TypeError("raw() takes html`` output only");
}

// Internal links ("/work", "#main") and https://github.com links; nothing else may reach href.
const HREF_OK = /^(\/(?!\/)[^\s]*|#[\w-]*|https:\/\/github\.com\/[\w.-]+\/[\w.-]+(\/[\w.\/-]*)?)$/;
const URL_ATTR = /\s(href|src|action|formaction|xlink:href|poster|srcset|data)\s*=\s*["']$/i;
const BANNED_ATTR = /\s(on[a-z]+|style)\s*=\s*["']?$/i;

export function html(strings, ...values) {
  let out = strings[0];
  values.forEach((value, i) => {
    const before = strings[i];
    if (BANNED_ATTR.test(before)) throw new TypeError("no event handler or style attributes in html``");
    let text;
    if (value instanceof Raw) text = value.text;
    else if (value == null || value === false) text = "";
    else text = escapeHTML(value);
    if (URL_ATTR.test(before) && !(value instanceof Raw)) {
      text = HREF_OK.test(String(value ?? "")) && !/^\/\/|^\/\\/.test(String(value)) ? escapeHTML(value) : "#";
    }
    out += text + strings[i + 1];
  });
  if (/<script|\sstyle\s*=|<style/i.test(strings.join(""))) throw new TypeError("no script or style in html``");
  return new SafeHTML(out, KEY);
}

let policy = null;
try {
  policy = globalThis.trustedTypes?.createPolicy ? globalThis.trustedTypes.createPolicy("prism", {
    createHTML: s => s,  // only ever fed SafeHTML text by setHTML below
  }) : null;
} catch {
  policy = null;  // a second copy of this module (should not happen) falls back to replaceChildren only
}

/** Replace an element's children with html`` output. */
export function setHTML(el, safe) {
  if (!el) return;
  if (!(safe instanceof SafeHTML)) throw new TypeError("setHTML takes html`` output only");
  if (!safe.text) { el.replaceChildren(); return; }
  el.innerHTML = policy ? policy.createHTML(safe.text) : safe.text;
  applySizes(el);
}

/** Sizes cannot be inline styles (CSP), so markup carries data-w / data-h and CSSOM applies them. */
export function applySizes(root) {
  root.querySelectorAll?.("[data-w],[data-h]").forEach(node => {
    for (const [attr, prop] of [["w", "width"], ["h", "height"]]) {
      const v = node.dataset[attr];
      if (v == null) continue;
      const m = /^(\d+(?:\.\d+)?)(%|px)$/.exec(v);
      if (m) node.style[prop] = `${Math.min(Number(m[1]), m[2] === "%" ? 100 : 100000)}${m[2]}`;
    }
  });
}

// Links only ever go to github.com/<owner>/<repo>; anything else is shown as text.
const REPO_RE = /^github\.com\/[\w.-]+\/[\w.-]+$/;
const PR_URL_RE = /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/(pull|issues)\/\d+$/;
const CHECK_URL_RE = /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/(actions\/runs\/\d+(\/job\/\d+)?|runs\/\d+)$/;

/** https://github.com/<owner>/<repo>/<pull|issues>/<n>, or null. */
export function safeGithubUrl(repo, kind, n) {
  if (typeof repo !== "string" || !REPO_RE.test(repo)) return null;
  if (kind !== "pull" && kind !== "issues") return null;
  const num = typeof n === "string" && /^\d+$/.test(n) ? Number(n) : n;
  if (!Number.isSafeInteger(num) || num <= 0) return null;
  const [, owner, name] = repo.split("/");
  if (owner === "." || owner === ".." || name === "." || name === "..") return null;
  return `https://github.com/${owner}/${name}/${kind}/${num}`;
}

/** A PR or issue URL exactly as GitHub writes it, or null. */
export function safePrUrl(url) {
  return typeof url === "string" && PR_URL_RE.test(url) && !/\/\.\.?\//.test(url) ? url : null;
}

/** A GitHub Actions check-run URL, or null. */
export function safeCheckUrl(url) {
  return typeof url === "string" && CHECK_URL_RE.test(url) && !/\/\.\.?\//.test(url) ? url : null;
}

/** An external GitHub link (new tab, no referrer, no opener), or the text when the URL is not safe. */
export function ghLink(url, text) {
  return url ? html`<a href="${url}" target="_blank" rel="noopener noreferrer">${text}<span class="sr-only"> (opens GitHub in a new tab)</span></a>`
    : html`${text}`;
}

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const SVGNS = "http://www.w3.org/2000/svg";
/** An SVG element; attributes go through setAttribute (never markup), text through textContent. */
export function svg(tag, attrs = {}, parent = null) {
  const node = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || /^on/i.test(k) || k === "style" || k === "href") continue;
    node.setAttribute(k, String(v));
  }
  if (parent) parent.appendChild(node);
  return node;
}

let uid = 0;
export const uniqueId = prefix => `${prefix}-${++uid}`;
