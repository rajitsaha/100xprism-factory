// Admin: members. Pending requests first; approve, decline, suspend, promote, delete data.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $ } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);

const GROUPS = [
  ["pending", "Waiting for approval"], ["active", "Active"], ["suspended", "Suspended"], ["declined", "Declined"]];

const ACTIONS = {
  approve: m => ({ role: m.role, status: "active", title: `Approve ${m.email}?`, text: "They can sign in and see their own data, and connect machines.", confirm: "Approve" }),
  decline: m => ({ role: m.role, status: "declined", title: `Decline ${m.email}?`, text: "They can't sign in to see data. You can approve them later.", confirm: "Decline", danger: true }),
  suspend: m => ({ role: m.role, status: "suspended", title: `Suspend ${m.email}?`, text: "They lose access and their machines stop uploading. Their data stays.", confirm: "Suspend", danger: true }),
  reactivate: m => ({ role: m.role, status: "active", title: `Reactivate ${m.email}?`, text: "They can sign in and upload again.", confirm: "Reactivate" }),
  promote: m => ({ role: "admin", status: m.status, title: `Make ${m.email} an admin?`, text: "Admins see everyone's data (every view is recorded) and manage members. They must set up two-step sign-in.", confirm: "Make admin" }),
  demote: m => ({ role: "user", status: m.status, title: `Remove admin from ${m.email}?`, text: "They keep their account and see only their own data.", confirm: "Remove admin", danger: true }),
};

function buttons(ctx, m) {
  const self = m.id === ctx.me.user?.id;
  const acts = m.status === "pending" ? ["approve", "decline"] : m.status === "active" ? [m.role === "admin" ? "demote" : "promote", "suspend"]
    : ["reactivate"];
  const label = { approve: "Approve", decline: "Decline", suspend: "Suspend", reactivate: "Reactivate", promote: "Make admin", demote: "Remove admin" };
  return html`<div class="actions">${raw(acts.filter(a => !(self && (a === "suspend" || a === "demote"))).map(a => html`<button class="btn small${["decline", "suspend", "demote"].includes(a) ? " danger" : ""}"
      type="button" data-act="${a}" data-id="${m.id}" data-key="${a}-${m.id}">${label[a]}<span class="sr-only"> ${m.email}</span></button>`))}
    ${self ? null : raw(html`<button class="btn small danger" type="button" data-act="delete" data-id="${m.id}" data-key="delete-${m.id}">Delete data<span class="sr-only"> of ${m.email}</span></button>`)}</div>`;
}

function draw(ctx) {
  const members = ctx.store.data || [];
  const q = ctx.store.q || "";
  const shown = members.filter(m => f.matches(q, m.email, m.status, m.role, m.provider));
  const parts = GROUPS.map(([status, title]) => {
    const rows = shown.filter(m => m.status === status);
    if (!rows.length && status !== "pending") return null;
    return html`<h3 class="group-h" id="g-${status}">${title} (${rows.length})</h3>${raw(rows.length ? ui.table({
      name: `members-${status}`, caption: title, rows, sort: ctx.store.sorts[`members-${status}`] ||= { key: status === "pending" ? "requested_at" : "email", dir: status === "pending" ? 1 : 1 },
      columns: [
        { key: "email", label: "Email", render: m => html`${m.email || "—"}${m.id === ctx.me.user?.id ? raw(html` <span class="pill neutral">you</span>`) : null}<div class="sub-line">${m.provider || ""}</div>` },
        { key: "role", label: "Role", render: m => m.role === "admin" ? html`<span class="pill neutral">admin</span>` : "user" },
        { key: "requested_at", label: "Requested", render: m => f.when(m.requested_at) },
        { key: "decided_at", label: "Decided", render: m => f.when(m.decided_at) },
        { key: "machines", label: "Machines", num: true, render: m => f.num(m.machines) },
        { key: "last_upload", label: "Last upload", render: m => f.ago(m.last_upload) },
        { key: "actions", label: "Actions", sortable: false, render: m => buttons(ctx, m) }],
    }) : ui.empty("No one is waiting."))}`;
  }).filter(Boolean);
  setHTML($("#members-body"), members.length ? html`${raw(parts)}` : ui.empty("No members yet."));
}

async function act(ctx, b) {
  const m = (ctx.store.data || []).find(x => x.id === b.dataset.id);
  if (!m) return;
  const msg = $("#members-msg");
  try {
    if (b.dataset.act === "delete") {
      const ok = await ui.confirmDialog({ title: `Delete all data of ${m.email}?`, danger: true, confirm: "Delete everything", typed: m.email,
        body: html`<p>This removes their uploaded rows, history, machines and their sign-in account. It can't be undone here; backups keep a copy for up to 14 days.</p>` });
      if (!ok) return;
      await ctx.post(`/api/admin/members/${encodeURIComponent(m.id)}/delete`, {});
      ui.announce(`Deleted the data of ${m.email}`);
    } else {
      const a = ACTIONS[b.dataset.act]?.(m);
      if (!a) return;
      const ok = await ui.confirmDialog({ title: a.title, body: html`<p>${a.text}</p>`, confirm: a.confirm, danger: !!a.danger });
      if (!ok) return;
      await ctx.post(`/api/admin/members/${encodeURIComponent(m.id)}`, { role: a.role, status: a.status });
      ui.announce(`${a.confirm}: done for ${m.email}`);
    }
    setHTML(msg, html``);
    ctx.refresh();
  } catch (err) {
    const text = err?.code === "last_admin" ? "This is the last active admin. Make someone else an admin first."
      : err?.code === "cannot_delete_self" ? "You can't delete your own data here." : `That did not work. ${ui.errorText(err)}`;
    setHTML(msg, html`<p class="banner bad" role="alert">${text}</p>`);
  }
}

export default {
  title: "Members",
  filters: [],
  poll: true,
  mount(ctx) {
    ctx.store.sorts ||= {};
    setHTML(ctx.view, html`<div class="page-head"><div><h1>Members</h1><p class="sub">Approve people who asked to join, and manage roles. Every change is recorded in the audit log.</p></div></div>
      <div id="members-msg"></div>
      ${raw(ui.card({ id: "members", title: "Everyone with an account", tools: html`<label class="inline"><span class="sr-only">Filter members</span>
        <input type="search" id="members-q" placeholder="Filter by email, role or status" data-key="members-q" value="${ctx.store.q || ""}"></label>` }))}`);
    $("#members-q").addEventListener("input", ev => { ctx.store.q = ev.target.value; draw(ctx); });
    ctx.view.addEventListener("click", ev => {
      const b = ev.target.closest("button[data-act]");
      if (b) act(ctx, b);
    });
    ui.sortable(ctx.view, ctx.store.sorts, () => draw(ctx));
  },
  load(ctx, signal) {
    return ctx.get("/api/admin/members", {}, signal);
  },
  render(ctx, data) {
    ctx.store.data = data.members || [];
    ctx.setPending(ctx.store.data);
    draw(ctx);
  },
};
