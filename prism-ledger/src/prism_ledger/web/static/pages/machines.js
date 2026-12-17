// Machines: the machines connected to your account, renamed or revoked here, and their uploads.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $ } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);

function draw(ctx) {
  const M = ctx.store.data;
  if (!M) return;
  const mine = !ctx.scoped();
  const devices = M.devices || [];
  const columns = [
    { key: "name", label: "Machine", render: d => html`${d.name || "—"}<div class="sub-line">${d.os || ""}${d.cli_version ? ` · prism-ledger ${d.cli_version}` : ""}</div>` },
    { key: "created_at", label: "Connected", render: d => f.when(d.created_at) },
    { key: "last_used_at", label: "Last upload", render: d => html`${f.ago(d.last_used_at)}${!d.revoked_at && f.hoursSince(d.last_used_at) > 24 ? raw(html` <span class="pill">stale</span>`) : null}` },
    { key: "last_ip", label: "Last IP", render: d => d.last_ip || "—" },
    { key: "revoked_at", label: "Status", render: d => d.revoked_at ? html`<span class="pill neutral">revoked ${f.ago(d.revoked_at)}</span>` : html`<span class="pill good">active</span>` }];
  if (!mine) columns.push({ key: "owner", label: "Owner", render: d => ctx.ownerLabel(d.owner) });
  if (mine) {
    columns.push({ key: "actions", label: "Actions", sortable: false, render: d => d.revoked_at ? "—" : html`<div class="actions">
      <button class="btn small" type="button" data-act="rename" data-id="${d.id}" data-key="rename-${d.id}">Rename<span class="sr-only"> ${d.name}</span></button>
      <button class="btn small danger" type="button" data-act="revoke" data-id="${d.id}" data-key="revoke-${d.id}">Revoke<span class="sr-only"> ${d.name}</span></button></div>` });
  }
  setHTML($("#devices-body"), devices.length ? ui.table({ name: "devices", caption: "Machines", rows: devices, columns, sort: ctx.store.sorts.devices })
    : html`${raw(ui.empty("No machines connected yet."))}<p>Run <code>prism-ledger login --portal ${ctx.origin}</code> on a machine, then approve it on the <a href="${ctx.href("/connect")}" data-nav>Connect</a> page.</p>`);
  const uploads = M.uploads || [];
  const ucols = [
    { key: "host", label: "Machine" }, { key: "source", label: "Data", render: u => ({ factory: "Factory", tokens: "AI sessions" }[u.source] || u.source) },
    { key: "last_seen", label: "Last upload", render: u => `${f.when(u.last_seen)} (${f.ago(u.last_seen)})` }];
  if (!mine) ucols.push({ key: "owner", label: "Owner", render: u => ctx.ownerLabel(u.owner) });
  setHTML($("#uploads-body"), uploads.length ? ui.table({ name: "uploads", caption: "Uploads", rows: uploads, columns: ucols, sort: ctx.store.sorts.uploads }) : ui.empty("Nothing uploaded yet."));
}

async function act(ctx, button) {
  const d = (ctx.store.data?.devices || []).find(x => x.id === button.dataset.id);
  if (!d) return;
  try {
    if (button.dataset.act === "rename") {
      const name = await ui.confirmDialog({ title: `Rename ${d.name || "machine"}`, body: html`<p>The new name shows here and in the audit log. Uploads keep their machine name.</p>`,
        confirm: "Rename", input: { label: "Name", value: d.name, max: 100 } });
      if (!name) return;
      await ctx.post(`/api/machines/${encodeURIComponent(d.id)}`, { name });
      ui.announce(`Renamed to ${name}`);
    } else {
      const ok = await ui.confirmDialog({ title: `Revoke ${d.name || "this machine"}?`, danger: true, confirm: "Revoke",
        body: html`<p>Data already uploaded stays; this machine stops uploading.</p><p class="sub">To connect it again, run <code>prism-ledger login</code> on it.</p>` });
      if (!ok) return;
      await ctx.post(`/api/machines/${encodeURIComponent(d.id)}`, { revoke: true });
      ui.announce(`${d.name || "The machine"} is revoked`);
    }
    ctx.refresh();
  } catch (err) {
    ui.announce(`That did not work. ${ui.errorText(err)}`);
    setHTML($("#machines-msg"), html`<p class="banner bad" role="alert">That did not work. ${ui.errorText(err)}</p>`);
  }
}

export default {
  title: "Machines",
  filters: ["scope"],
  poll: true,
  hosted: true,
  mount(ctx) {
    ctx.store.sorts ||= { devices: { key: "created_at", dir: -1 }, uploads: { key: "last_seen", dir: -1 } };
    setHTML(ctx.view, html`<div class="page-head"><div><h1>Machines</h1><p class="sub">Machines upload with an upload-only token; they can never read data.</p></div>
      <a class="btn primary" href="${ctx.href("/connect")}" data-nav>Connect a machine</a></div>
      <div id="machines-msg"></div>
      ${raw(ui.card({ id: "devices", title: "Connected machines" }))}
      ${raw(ui.card({ id: "uploads", title: "Uploads", sub: "The last upload of each kind of data from each machine" }))}`);
    ctx.view.addEventListener("click", ev => {
      const b = ev.target.closest("button[data-act]");
      if (b) act(ctx, b);
    });
    ui.sortable(ctx.view, ctx.store.sorts, () => draw(ctx));
  },
  load(ctx, signal) {
    return ctx.get("/api/machines", {}, signal);
  },
  render(ctx, M) {
    ctx.store.data = M;
    draw(ctx);
  },
};
