// Connect: approve a machine's sign-in. A loopback request arrives as ?request=<id>; a device
// code is TYPED by the person from their terminal (never taken from a link).
const v = new URL(import.meta.url).search;
const { html, raw, setHTML, $ } = await import(`../dom.js${v}`);
const f = await import(`../format.js${v}`);
const ui = await import(`../ui.js${v}`);
const { ApiError } = await import(`../api.js${v}`);

const CODE = /^[A-HJ-NP-Z2-9]{4}-?[A-HJ-NP-Z2-9]{4}$/;
const REQUEST = /^[A-Za-z0-9_-]{8,64}$/;
const LOOPBACK = /^http:\/\/127\.0\.0\.1:\d{4,5}\/callback\?/;

function form(ctx, message = "") {
  setHTML($("#connect-body"), html`<form id="code-form" novalidate>
      <div class="field"><label for="code">Code shown in your terminal</label>
        <input id="code" name="code" autocomplete="off" autocapitalize="characters" spellcheck="false" maxlength="9"
          placeholder="XXXX-XXXX" aria-describedby="code-hint${message ? " code-error" : ""}" ${raw(message ? html`aria-invalid="true"` : null)}>
        <span class="hint" id="code-hint">8 letters and numbers, for example ABCD-2345.</span>
        ${message ? raw(html`<span class="banner bad" id="code-error" role="alert">${message}</span>`) : null}</div>
      <button class="btn primary" type="submit">Continue</button></form>`);
  $("#code-form").addEventListener("submit", ev => {
    ev.preventDefault();
    const code = $("#code").value.trim().toUpperCase().replace(/\s+/g, "");
    if (!CODE.test(code)) { form(ctx, "That doesn't look like a code. Check your terminal."); $("#code").focus(); return; }
    ctx.store.code = code.includes("-") ? code : `${code.slice(0, 4)}-${code.slice(4)}`;
    show(ctx);
  });
}

async function show(ctx) {
  const st = ctx.store;
  const params = st.request ? { request: st.request } : { code: st.code };
  setHTML($("#connect-body"), ui.skeleton());
  let r;
  try {
    r = await ctx.get("/api/devices/show", params);
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) {
      if (st.request) setHTML($("#connect-body"), html`<p class="banner bad" role="alert">This sign-in request was not found. Start again with <code>prism-ledger login</code>.</p>`);
      else { st.code = null; form(ctx, "No machine is waiting with that code. Check it, or start again in your terminal."); $("#code")?.focus(); }
      return;
    }
    setHTML($("#connect-body"), ui.failed(err, "the request"));
    return;
  }
  st.shown = r;
  const done = r.decision && r.decision !== "pending";
  setHTML($("#connect-body"), html`
    <p><strong>A machine wants to upload to your account.</strong> Approve it only if you just started <code>prism-ledger login</code> on it.</p>
    ${r.same_network === false ? raw(html`<p class="banner bad" role="alert" id="connect-network"><strong>This request came from a different network than this browser</strong> (${r.ip || "unknown IP"}). If someone sent you this code or link, deny it: approving lets their machine upload into your account. Approve only a machine you are setting up yourself, such as a server you are logged in to.</p>`) : null}
    <p class="banner notice" id="connect-account">You are signed in as <strong>${ctx.me?.user?.email || "this account"}</strong>. If that is not your account, <a href="/account">sign out</a> instead of approving.</p>
    <dl class="facts">
      <dt>Machine</dt><dd>${r.machine || "—"}</dd><dt>System</dt><dd>${r.os || "—"}</dd>
      <dt>prism-ledger</dt><dd>${r.cli_version || "—"}</dd><dt>IP address</dt><dd>${r.ip || "—"}</dd>
      <dt>Requested</dt><dd>${f.when(r.requested_at)} (${f.ago(r.requested_at)})</dd>
      <dt>Code</dt><dd><code class="big-code">${r.user_code || "—"}</code> <span class="muted">Check this matches your terminal</span></dd>
    </dl>
    ${r.expired ? raw(html`<p class="banner bad" role="alert">This request has expired. Start again with <code>prism-ledger login</code>.</p>`)
      : done ? raw(html`<p class="banner" role="status">This request was already ${r.decision}.</p>`)
      : raw(html`<div class="actions"><button class="btn primary" type="button" id="approve">Approve</button>
        <button class="btn danger" type="button" id="deny">Deny</button></div>`)}
    <div id="decision" role="status"></div>`);
  $("#approve")?.addEventListener("click", () => decide(ctx, true));
  $("#deny")?.addEventListener("click", () => decide(ctx, false));
  $("#approve")?.focus();
}

async function decide(ctx, approve) {
  const st = ctx.store, r = st.shown;
  ["#approve", "#deny"].forEach(s => { const b = $(s); if (b) b.disabled = true; });
  try {
    const body = { id: r.id, approve };
    if (!st.request) body.code = st.code;
    const out = await ctx.post("/api/devices/decide", body);
    const text = { approved: "Approved. The machine can upload now; you can close this page.", denied: "Denied. The machine was not connected.",
      expired: "This request expired. Start again with prism-ledger login.", missing: "This request is gone. Start again with prism-ledger login." }[out.decision] || "Done.";
    setHTML($("#decision"), html`<p class="banner ${out.decision === "approved" ? "good" : out.decision === "denied" ? "" : "bad"}">${text}</p>`);
    ui.announce(text);
    if (typeof out.redirect === "string" && LOOPBACK.test(out.redirect)) {
      setHTML($("#decision"), html`<p class="banner good">Approved. Returning to your terminal…</p>`);
      location.href = out.redirect;
    }
  } catch (err) {
    ["#approve", "#deny"].forEach(s => { const b = $(s); if (b) b.disabled = false; });
    setHTML($("#decision"), html`<p class="banner bad" role="alert">That did not work. ${ui.errorText(err)}</p>`);
  }
}

export default {
  title: "Connect a machine",
  filters: [],
  poll: false,
  hosted: true,
  mount(ctx) {
    const request = ctx.query.get("request");
    ctx.store.request = request && REQUEST.test(request) ? request : null;
    ctx.store.code = null;
    setHTML(ctx.view, html`<p class="crumbs"><a href="${ctx.href("/machines")}" data-nav>Machines</a> / <span>Connect</span></p>
      <div class="page-head"><div><h1>Connect a machine</h1><p class="sub">Machines get an upload-only token. They never hold a database password and can't read anyone's data.</p></div></div>
      <div class="grid2">
        ${raw(ui.card({ id: "connect", title: ctx.store.request ? "Approve this sign-in" : "Enter the code from your terminal", body: html`` }))}
        ${raw(ui.card({ id: "connect-how", title: "How to connect", body: html`<ol>
          <li>On the machine, install prism-ledger (needs Python 3.11+ and uv):<pre class="cmd"><code>uv tool install --upgrade prism-ledger</code></pre></li>
          <li>Connect it. A browser opens this page: check the machine name and code, then approve.<pre class="cmd"><code>prism-ledger login --portal ${ctx.origin}</code></pre>
            No browser on that machine? Add <code>--device-code</code> and type the code it prints here.</li>
          <li>Turn on scanning and regular uploads:<pre class="cmd"><code>prism-ledger service install</code></pre></li></ol>
          <p>Each of your machines needs its own name. <a href="https://github.com/rajitsaha/100xprism-factory/blob/main/docs/portal-connect.md" target="_blank" rel="noopener noreferrer">Full guide</a>: names, Linux, inviting people, disconnecting.</p>` }))}
      </div>`);
  },
  load() { return Promise.resolve({}); },
  render(ctx) {
    if (ctx.store.request) show(ctx);
    else form(ctx);
  },
};
