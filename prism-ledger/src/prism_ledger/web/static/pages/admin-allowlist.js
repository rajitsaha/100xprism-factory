// Admin: the allowlist. Exact emails (Google or password accounts) and Google Workspace domains.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $ } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);

function draw(ctx) {
  const rows = ctx.store.data || [];
  setHTML($("#allow-body"), rows.length ? ui.table({ name: "allow", caption: "Allowlist", rows, sort: ctx.store.sorts.allow, columns: [
    { key: "value", label: "Email or domain" },
    { key: "kind", label: "Kind", render: r => r.kind === "domain" ? "Domain (Google Workspace only)" : "Email" },
    { key: "added_at", label: "Added", render: r => f.when(r.added_at) },
    { key: "actions", label: "Actions", sortable: false, render: r => html`<button class="btn small danger" type="button" data-remove="${r.value}" data-kind="${r.kind}"
      data-key="rm-${r.kind}-${r.value}">Remove<span class="sr-only"> ${r.value}</span></button>` }] })
    : ui.empty("The allowlist is empty: every new account waits for approval."));
}

export default {
  title: "Allowlist",
  filters: [],
  poll: false,
  mount(ctx) {
    ctx.store.sorts ||= { allow: { key: "value", dir: 1 } };
    setHTML(ctx.view, html`<div class="page-head"><div><h1>Allowlist</h1>
      <p class="sub">A verified account whose email is listed here is approved at sign-in. Domains apply only to Google Workspace accounts, never to password accounts.</p></div></div>
      <div id="allow-msg"></div>
      ${raw(ui.card({ id: "allow-add", title: "Add", body: html`<form id="allow-form" class="toolbar">
        <label class="inline"><span>Kind</span><select id="allow-kind"><option value="email">Email</option><option value="domain">Domain</option></select></label>
        <label class="inline"><span>Value</span><input id="allow-value" required minlength="3" maxlength="254" placeholder="name@example.com" autocomplete="off"></label>
        <button class="btn primary" type="submit">Add</button></form>` }))}
      ${raw(ui.card({ id: "allow", title: "Allowed" }))}`);
    $("#allow-kind").addEventListener("change", ev => { $("#allow-value").placeholder = ev.target.value === "domain" ? "example.com" : "name@example.com"; });
    $("#allow-form").addEventListener("submit", async ev => {
      ev.preventDefault();
      const kind = $("#allow-kind").value, value = $("#allow-value").value.trim().toLowerCase();
      const valid = kind === "email" ? /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value) : /^[a-z0-9-]+(\.[a-z0-9-]+)+$/.test(value);
      if (!valid) { setHTML($("#allow-msg"), html`<p class="banner bad" role="alert">Enter a valid ${kind}.</p>`); $("#allow-value").focus(); return; }
      try {
        const out = await ctx.post("/api/admin/allowlist", { kind, value, allow: true });
        ctx.store.data = out.allowed || [];
        $("#allow-value").value = "";
        setHTML($("#allow-msg"), html``);
        draw(ctx);
        ui.announce(`Added ${value}`);
      } catch (err) {
        setHTML($("#allow-msg"), html`<p class="banner bad" role="alert">That did not work. ${ui.errorText(err)}</p>`);
      }
    });
    ctx.view.addEventListener("click", async ev => {
      const b = ev.target.closest("button[data-remove]");
      if (!b) return;
      const value = b.dataset.remove, kind = b.dataset.kind;
      const ok = await ui.confirmDialog({ title: `Remove ${value}?`, danger: true, confirm: "Remove",
        body: html`<p>New sign-ins from ${kind === "domain" ? "this domain" : "this email"} will wait for approval. Existing members keep their access.</p>` });
      if (!ok) return;
      try {
        const out = await ctx.post("/api/admin/allowlist", { kind, value, allow: false });
        ctx.store.data = out.allowed || [];
        draw(ctx);
        ui.announce(`Removed ${value}`);
      } catch (err) {
        setHTML($("#allow-msg"), html`<p class="banner bad" role="alert">That did not work. ${ui.errorText(err)}</p>`);
      }
    });
    ui.sortable(ctx.view, ctx.store.sorts, () => draw(ctx));
  },
  load(ctx, signal) {
    return ctx.get("/api/admin/allowlist", {}, signal);
  },
  render(ctx, data) {
    ctx.store.data = data.allowed || [];
    draw(ctx);
  },
};
