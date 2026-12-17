// Account: who you are, signing out, what is uploaded, and which admins viewed your data.
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $ } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);
const api = await import(`../api.js${v}`);

export default {
  title: "Account",
  filters: [],
  poll: false,
  hosted: true,
  mount(ctx) {
    const u = ctx.me.user || {};
    setHTML(ctx.view, html`<div class="page-head"><div><h1>Account</h1></div></div>
      <div class="grid-even">
        ${raw(ui.card({ id: "profile", title: "Profile", body: html`<dl class="facts">
          <dt>Email</dt><dd>${u.email || "—"}</dd><dt>Role</dt><dd>${u.role || "user"}</dd><dt>Status</dt><dd>${u.status || "—"}</dd>
          <dt>Two-step sign-in</dt><dd>${u.aal === "aal2" ? "On for this session" : "Not used for this session"}${ctx.me.needs_mfa ? raw(html` · <a href="/mfa">Set it up</a>`) : null}</dd></dl>
          <form method="post" action="/auth/logout" id="signout"><input type="hidden" name="csrf" value="${api.session.csrf}">
            <p><button class="btn" type="submit">Sign out</button> <span class="sub">Signs you out in every tab.</span></p></form>
          <p><a href="/new-password">Change password</a> <span class="sub">(accounts that sign in with email and password)</span></p>` }))}
        ${raw(ui.card({ id: "privacy", title: "Privacy", body: html`<p>Your data is visible to you and to this portal's admins. Every time an admin views it, that is recorded and listed below.</p>
          <p><strong>Uploaded:</strong> spend, tokens, task status and dependencies, machine names, project names.</p>
          <p><strong>Never uploaded:</strong> prompts, transcripts, plan text, file paths.</p>
          <p class="sub">When an admin deletes an account's data, it is removed from the portal's database; the admin's encrypted backups keep a copy for up to 14 days.</p>` }))}
      </div>
      ${raw(ui.card({ id: "views", title: "Who viewed my data", sub: "Admin views of everyone's data, or of yours specifically" }))}`);
    $("#signout").addEventListener("submit", () => api.announceSignOut());
  },
  load(ctx, signal) {
    return ctx.get("/api/account/views", {}, signal);
  },
  render(ctx, data) {
    const rows = data.views || [];
    setHTML($("#views-body"), rows.length ? ui.table({ name: "views", caption: "Admin views of your data", rows, columns: [
      { key: "at", label: "When", render: r => f.when(r.at) },
      { key: "scope", label: "What they viewed", render: r => r.scope === "all" ? "Everyone's data (including yours)" : "Your data specifically" }] })
      : ui.empty("No admin has viewed your data."));
  },
};
