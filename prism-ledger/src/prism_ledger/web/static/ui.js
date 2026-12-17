// Shared pieces of every page: cards and their states, sortable tables, the tooltip and dialogs.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, isSafeHTML, $ } = await import(`./dom.js${v}`);
const { sortRows } = await import(`./format.js${v}`);

// ---------------------------------------------------------------- cards
/** A card with a heading; the body is filled in by the page (or with a state below). */
export function card({ id, title, sub = "", tools = null, body = null, cls = "" }) {
  return html`<section class="card ${cls}" id="${id}" aria-labelledby="${id}-h">
    <div class="chart-head"><div><h2 id="${id}-h">${title}</h2>${sub ? raw(html`<p class="sub" id="${id}-sub">${sub}</p>`) : null}</div>
      ${tools ? raw(html`<div class="tools">${raw(tools)}</div>`) : null}</div>
    <div class="card-body" id="${id}-body">${raw(body || skeleton())}</div></section>`;
}

export const skeleton = () => html`<div class="skeleton" aria-hidden="true"></div><span class="sr-only">Loading…</span>`;
export const empty = text => html`<p class="empty">${text}</p>`;

const ERROR_TEXT = {
  network: "The dashboard server could not be reached; the page retries on its own.", database_unavailable: "The database is unavailable (it may be paused).",
  scope_mismatch: "The data did not match the selected scope.", admin_only: "Only admins can see this.",
  not_found: "Not found.", bad_days: "That date range is not allowed.", bad_scope: "That scope is not valid.",
};
export const errorText = err => ERROR_TEXT[err?.code] || (err?.status >= 500 ? "The server had a problem." : "This could not be loaded.");

/** A card's error state with its own Retry button. */
export function failed(err, what = "this") {
  return html`<div class="error-box" role="group" aria-label="Error"><span>Could not load ${what}. ${errorText(err)}</span>
    <button class="btn small" type="button" data-action="retry">Retry</button></div>`;
}

/** Fill a card body: data, its empty state, or its error. */
export function fill(id, value, draw, { what = "this", emptyText = null, isEmpty = null } = {}) {
  const body = document.getElementById(`${id}-body`);
  if (!body) return;
  if (value instanceof Error) { setHTML(body, failed(value, what)); return; }
  if (value == null) { setHTML(body, skeleton()); return; }
  if (emptyText && isEmpty && isEmpty(value)) { setHTML(body, empty(emptyText)); return; }
  draw(body, value);
}

/** "How it's calculated": an ⓘ that shows `text` on hover and on keyboard focus, and reads it to screen readers. */
export const how = text => text ? html`<button type="button" class="how" data-tip="${text}"
  aria-label="How it's calculated: ${text}">ⓘ</button>` : html``;

export const kpi = ([label, value, note, warn, explain]) => html`<div class="card kpi${warn ? " warn" : ""}">
  <div class="label">${label}${raw(how(explain))}</div><div class="value">${value}</div><div class="note">${note}</div></div>`;

// ---------------------------------------------------------------- tables
/**
 * A table whose headers are sort buttons inside <th scope="col"> with aria-sort. The first
 * column is a row header. `sort` is `{key, dir}` (kept by the page); clicking a header calls
 * `onSort` through the delegated listener installed by `sortable()`.
 */
export function table({ name, columns, rows, sort = null, caption = "", footer = null, rowKey = null, limit = 0 }) {
  const sorted = sort ? sortRows(rows, (columns.find(c => c.key === sort.key)?.sortValue) || sort.key, sort.dir) : rows;
  const shown = limit ? sorted.slice(0, limit) : sorted;
  const head = columns.map(c => {
    const active = sort && sort.key === c.key;
    const ariaSort = active ? (sort.dir > 0 ? "ascending" : "descending") : null;
    const label = c.sortable === false || !sort ? html`${c.label}` : html`<button class="sort" type="button" data-sort="${c.key}"
        data-key="sort-${name}-${c.key}">${c.label}<span aria-hidden="true">${active ? (sort.dir > 0 ? " ↑" : " ↓") : ""}</span></button>`;
    return ariaSort
      ? html`<th scope="col" class="${c.num ? "num" : ""}" aria-sort="${ariaSort}">${raw(label)}</th>`
      : html`<th scope="col" class="${c.num ? "num" : ""}">${raw(label)}</th>`;
  });
  const body = shown.map(r => html`<tr${raw(rowKey ? html` data-row="${rowKey(r)}"` : null)}>${raw(columns.map((c, i) => {
    const cell = c.render ? c.render(r) : r[c.key];
    const content = isSafeHTML(cell) ? raw(cell) : cell ?? "—";
    const cls = [c.num ? "num" : "", c.wrap ? "wrap" : ""].join(" ").trim();
    return i === 0 ? html`<th scope="row" class="${cls}">${content}</th>` : html`<td class="${cls}">${content}</td>`;
  }))}</tr>`);
  return html`<div class="table-wrap" data-table="${name}"><table>${caption ? raw(html`<caption class="sr-only">${caption}</caption>`) : null}
    <thead><tr>${raw(head)}</tr></thead><tbody>${raw(body)}</tbody>${footer ? raw(html`<tfoot>${raw(footer)}</tfoot>`) : null}</table></div>`;
}

/** Install (once) a delegated click handler for sort buttons in `root`. */
export function sortable(root, sorts, redraw) {
  if (!root || root.dataset.sortable) return;
  root.dataset.sortable = "1";
  root.addEventListener("click", ev => {
    const b = ev.target.closest("button.sort[data-sort]");
    if (!b) return;
    const name = b.closest("[data-table]")?.dataset.table;
    const s = sorts[name];
    if (!s) return;
    const key = b.dataset.sort;
    sorts[name] = { key, dir: s.key === key ? -s.dir : -1 };
    keepFocus(() => redraw(name));
  });
}

/** Run a re-render without losing keyboard focus: refocus the element with the same id or data-key. */
export function keepFocus(fn) {
  const active = document.activeElement;
  const id = active && active !== document.body ? active.id : "";
  const key = active?.dataset?.key || "";
  const scrollers = [...document.querySelectorAll("[data-keep-scroll]")].map(e => [e.dataset.keepScroll, e.scrollLeft, e.scrollTop]);
  fn();
  for (const [k, left, top] of scrollers) {
    const e = document.querySelector(`[data-keep-scroll="${CSS.escape(k)}"]`);
    if (e) { e.scrollLeft = left; e.scrollTop = top; }
  }
  if (document.activeElement && document.activeElement !== document.body && document.activeElement !== active) return;
  if (document.activeElement === active && active?.isConnected) return;
  const target = (id && document.getElementById(id)) || (key && document.querySelector(`[data-key="${CSS.escape(key)}"]`));
  target?.focus({ preventScroll: true });
}

// ---------------------------------------------------------------- tooltip
const tipEl = () => document.getElementById("tip");
export function showTip(at, content) {
  const tip = tipEl();
  if (!tip) return;
  setHTML(tip, content);
  tip.hidden = false;
  const r = tip.getBoundingClientRect();
  let x = at.x + 14, y = at.y + 14;
  if (x + r.width > innerWidth - 8) x = Math.max(8, at.x - r.width - 14);
  if (y + r.height > innerHeight - 8) y = Math.max(8, at.y - r.height - 14);
  tip.style.left = `${Math.round(x)}px`;
  tip.style.top = `${Math.round(y)}px`;
}
export function hideTip() { const tip = tipEl(); if (tip) tip.hidden = true; }
document.addEventListener("keydown", ev => { if (ev.key === "Escape") hideTip(); });
export const tipRow = (label, value, sw = null) =>
  html`<div class="row"><span>${sw ? raw(html`<i class="sw ${sw}"></i>`) : null}${label}</span><span>${value}</span></div>`;

// ---------------------------------------------------------------- dialogs
/**
 * A modal confirmation in the page's one <dialog>. With `typed`, the confirm button stays
 * disabled until that exact text is typed. Resolves true when confirmed.
 */
export function confirmDialog({ title, body, confirm = "Confirm", danger = false, typed = null, input = null }) {
  const dlg = document.getElementById("dialog");
  return new Promise(resolve => {
    setHTML(dlg, html`<form method="dialog" id="dialog-form">
      <h2 id="dialog-title">${title}</h2>
      <div id="dialog-body">${raw(body)}</div>
      ${typed ? raw(html`<div class="field"><label for="dialog-typed">Type <strong>${typed}</strong> to confirm</label>
        <input id="dialog-typed" autocomplete="off" spellcheck="false"></div>`) : null}
      ${input ? raw(html`<div class="field"><label for="dialog-input">${input.label}</label>
        <input id="dialog-input" value="${input.value || ""}" maxlength="${input.max || 100}" autocomplete="off"></div>`) : null}
      <div class="actions"><button class="btn" type="button" id="dialog-cancel">Cancel</button>
        <button class="btn ${danger ? "danger solid" : "primary"}" type="submit" id="dialog-ok"${raw(typed ? html` disabled` : null)}>${confirm}</button></div>
    </form>`);
    const ok = $("#dialog-ok", dlg), typedEl = $("#dialog-typed", dlg), inputEl = $("#dialog-input", dlg);
    const opener = document.activeElement;
    typedEl?.addEventListener("input", () => { ok.disabled = typedEl.value.trim() !== typed; });
    let result = false;
    $("#dialog-cancel", dlg).addEventListener("click", () => dlg.close());
    $("#dialog-form", dlg).addEventListener("submit", ev => {
      ev.preventDefault();
      if (typed && typedEl.value.trim() !== typed) return;
      if (input && !inputEl.value.trim()) { inputEl.focus(); return; }
      result = input ? inputEl.value.trim() : true;
      dlg.close();
    });
    dlg.addEventListener("close", () => {
      resolve(result);
      if (opener?.isConnected) opener.focus({ preventScroll: true });
    }, { once: true });
    dlg.showModal();
    (typedEl || inputEl || $("#dialog-cancel", dlg)).focus();
  });
}

/** Announce a message in the one polite live region (load errors, actions done). */
export function announce(text) {
  const live = document.getElementById("live");
  if (!live) return;
  live.textContent = "";
  setTimeout(() => { live.textContent = text; }, 50);
}
