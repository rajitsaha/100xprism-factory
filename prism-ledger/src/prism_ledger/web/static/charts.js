// Bar charts drawn as SVG through the DOM (never markup). Colors come from CSS classes, so
// they follow the theme; each series keeps its class whatever the filter. Every chart is
// one tab stop: arrow keys move between bars and show the tooltip, Esc hides it. Every
// chart also has a table view, built by the page.
const v = new URL(import.meta.url).search;
const { html, raw, svg, setHTML } = await import(`./dom.js${v}`);
const { niceMax, maxOf, fmtDay, isDay } = await import(`./format.js${v}`);
const { showTip, hideTip, empty, how } = await import(`./ui.js${v}`);

// Bar with 4px rounded data-end and a square baseline.
function barPath(x, y, w, h, r = 4) {
  r = Math.min(r, w / 2, h);
  if (h <= 0) return "";
  return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
}

function keyboard(root, count, show, initial) {
  let index = initial;
  root.setAttribute("tabindex", "0");
  root.addEventListener("focus", () => show(index));
  root.addEventListener("blur", () => { hideTip(); root.classList.remove("hovering"); });
  root.addEventListener("keydown", ev => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[ev.key];
    if (step) { index = Math.max(0, Math.min(count - 1, index + step)); show(index); ev.preventDefault(); }
    else if (ev.key === "Home") { index = 0; show(index); ev.preventDefault(); }
    else if (ev.key === "End") { index = count - 1; show(index); ev.preventDefault(); }
    else if (ev.key === "Escape") { hideTip(); root.classList.remove("hovering"); }
  });
}

/**
 * Vertical (optionally stacked) bars, one per day.
 * series: [{name, cls ("f-s1".."f-s4" | "f-other"), values: {day: number}}]
 */
export function dayBars(target, { days, series, fmt, tip, label }) {
  const list = (days || []).filter(isDay);
  // Draw at the container's real width so text stays at its CSS size.
  const W = Math.max(420, Math.min(2400, Math.round(target.clientWidth || 760))), H = 240, m = { t: 12, r: 8, b: 26, l: 56 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const totals = list.map(d => series.reduce((s, sr) => s + (Number(sr.values[d]) > 0 ? Number(sr.values[d]) : 0), 0));
  target.replaceChildren();
  if (!totals.some(t => t > 0)) { setHTML(target, empty("No data in this range.")); return; }
  const max = niceMax(maxOf(totals));
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `${label}, ${fmtDay(list[0])} to ${fmtDay(list[list.length - 1])}. Use the arrow keys for each day, or the table view.` }, target);
  for (let i = 0; i <= 4; i++) {
    const y = m.t + ih - ih * i / 4;
    svg("line", { x1: m.l, x2: W - m.r, y1: y, y2: y, class: i ? "gridline" : "axis" }, root);
    svg("text", { x: m.l - 8, y: y + 4, "text-anchor": "end" }, root).textContent = fmt(max * i / 4);
  }
  const step = iw / list.length, bw = Math.max(2, Math.min(28, step * 0.7));
  const every = Math.ceil(list.length / Math.max(4, Math.floor(iw / 90)));
  const groups = [];
  list.forEach((d, i) => {
    const x = m.l + i * step + (step - bw) / 2;
    let y0 = m.t + ih;
    const g = svg("g", { class: "bar" }, root);
    groups.push(g);
    const parts = series.filter(sr => Number(sr.values[d]) > 0);
    parts.forEach((sr, j) => {
      const h = ih * Number(sr.values[d]) / max;
      const gap = j > 0 ? 2 : 0;  // 2px surface gap between stacked segments
      if (j === parts.length - 1) svg("path", { d: barPath(x, y0 - h, bw, Math.max(0, h - gap)), class: sr.cls }, g);
      else svg("rect", { x, y: y0 - h, width: bw, height: Math.max(0, h - gap), class: sr.cls }, g);
      y0 -= h;
    });
    if (i % every === 0) svg("text", { x: m.l + i * step + step / 2, y: H - 8, "text-anchor": "middle" }, root).textContent = fmtDay(d);
    const hit = svg("rect", { x: m.l + i * step, y: m.t, width: step, height: ih, class: "hit" }, root);
    const open = ev => show(i, { x: ev.clientX, y: ev.clientY });
    hit.addEventListener("pointerenter", open);
    hit.addEventListener("pointermove", open);
    hit.addEventListener("pointerdown", open);  // tap
    hit.addEventListener("pointerleave", () => { root.classList.remove("hovering"); g.classList.remove("on"); hideTip(); });
  });
  function show(i, at = null) {
    root.classList.add("hovering");
    groups.forEach((g, j) => g.classList.toggle("on", j === i));
    const box = groups[i].getBoundingClientRect(), r = root.getBoundingClientRect();
    showTip(at || { x: box.right || r.left + r.width * (i + 0.5) / list.length, y: r.top + 20 },
      html`<b>${fmtDay(list[i])}</b>${raw(tip(list[i]))}`);
  }
  const last = totals.reduce((best, t, i) => (t > 0 ? i : best), list.length - 1);
  keyboard(root, list.length, i => show(i), last);
}

/** Horizontal bars, one per row, labelled. */
export function hbars(target, { rows, label, value, fmt, tip, ariaLabel, cls = () => "f-s1" }) {
  target.replaceChildren();
  if (!rows.length) { setHTML(target, empty("No data in this range.")); return; }
  const W = Math.max(280, Math.min(1600, Math.round(target.clientWidth || 360))), rh = 34, H = rows.length * rh + 4;
  const max = maxOf(rows, value) || 1;
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `${ariaLabel}. Use the arrow keys for each row, or the table view.` }, target);
  const groups = [];
  rows.forEach((r, i) => {
    const y = i * rh, val = Number(value(r)) || 0, w = Math.max(2, (W - 90) * Math.max(0, val) / max);
    svg("text", { x: 0, y: y + 11, class: "label" }, root).textContent = String(label(r));
    const g = svg("g", { class: "bar" }, root);
    groups.push(g);
    if (val > 0) svg("path", { d: `M0,${y + 16}H${w - 4}Q${w},${y + 16} ${w},${y + 20}V${y + 24}Q${w},${y + 28} ${w - 4},${y + 28}H0Z`, class: cls(r) }, g);
    svg("text", { x: w + 6, y: y + 26 }, root).textContent = fmt(value(r));
    const hit = svg("rect", { x: 0, y, width: W, height: rh, class: "hit" }, root);
    const open = ev => show(i, { x: ev.clientX, y: ev.clientY });
    hit.addEventListener("pointerenter", open);
    hit.addEventListener("pointermove", open);
    hit.addEventListener("pointerdown", open);
    hit.addEventListener("pointerleave", () => { root.classList.remove("hovering"); g.classList.remove("on"); hideTip(); });
  });
  function show(i, at = null) {
    root.classList.add("hovering");
    groups.forEach((g, j) => g.classList.toggle("on", j === i));
    const r = root.getBoundingClientRect();
    showTip(at || { x: r.left + r.width * 0.6, y: r.top + (i + 0.5) * r.height / rows.length },
      html`<b>${label(rows[i])}</b>${raw(tip(rows[i]))}`);
  }
  keyboard(root, rows.length, i => show(i), 0);
}

/** A legend: [{name, sw, how}] where sw is a swatch class (s1..s4, other, good) and how says what the colour counts. */
export const legend = items => html`<div class="legend">${raw(items.map(i =>
  html`<span><i class="sw ${i.sw}"></i>${i.name}${raw(how(i.how))}</span>`))}</div>`;
