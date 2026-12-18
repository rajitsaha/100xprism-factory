# PRD: hosted 100xPrism portal with Google sign-in and per-user isolation

This is the design. To use the portal, see [Connect machines and people](portal-connect.md); to run one, see [Deploying the portal](portal-deploy.md).

Status: **v3**: v2 was revised after architecture, frontend, UI/UX + accessibility, and security review; v3 applies the owner's cost and sign-in decisions. Awaiting owner approval. Branch `feat/ledger-dashboard-fold`.

Owner decisions so far: hosted shared site; Google sign-in **and email + password**; roles `user` and `admin`; ship graphs, AI sessions, auth and isolation together; **stay on the Supabase Free plan**; **no custom domain** (use the default URLs the services give); **host the portal on Vercel**.

## 1. Summary

Today each person runs `prism-ledger dashboard` on `127.0.0.1:8766`. When it reads Supabase it sees every row, and every collecting machine holds the Supabase master connection string, which reads and writes everything. Collection also uploads more than any page uses, including credential-like and path data.

This PRD delivers one **hosted portal**: people sign in with **Google or email and password**; a **user** sees only data their machines uploaded; an **admin** sees everyone's, with every admin view audited. Isolation is enforced by **Postgres row-level security**: the portal runs the existing Python (`model.summarize`, `model.epic_graphs`, `insights.report`) inside a transaction that has switched to a no-privilege role carrying the user's verified identity, so a bug in page or server code cannot widen what a user sees. Machines stop holding database credentials: they sign in once with `prism-ledger login` and get an **ingest-only** device token. Only the columns the pages need are uploaded.

## 2. Goals, non-goals, success metrics

Goals
- G1. One hosted URL; Google or email + password sign-in; nothing visible before sign-in.
- G7. Runs at $0: Supabase Free plan and a free hosting tier.
- G2. Roles `user` (own data) and `admin` (everyone's, filterable, audited; member management).
- G3. Isolation enforced by Postgres for every read and write, including pending and suspended accounts.
- G4. No database credential on any machine; machines are named, revocable, ingest-only.
- G5. One code path: the hosted numbers equal the local numbers for the same rows.
- G6. Existing ledger history is kept, assigned to the first admin, and scrubbed of data this PRD no longer uploads.

Non-goals: teams beyond user/admin; sharing data between non-admin users; transcript content or prompt search in the portal (it stays local); billing; sign-in methods other than Google and email + password; a custom domain; paid Supabase features; editing Factory data from the portal.

Success metrics
- Zero cross-user reads (RLS test suite and audit review).
- First sign-in to first visible data: median under 10 minutes.
- Pending approval: p50 under 1 business day; 80% of approved users connect a machine within 24 hours.
- Scan or collection to visible in the portal: p95 under 5 minutes for Factory changes and under 65 minutes for hourly collection.
- `/api/overview` p95 under 1.5 s at 100k rows for an admin viewing everyone.
- Hosted and local totals agree on every release (parity test).

## 3. Roles and account states

| State | Sees | Can do |
|---|---|---|
| Anonymous | `/sign-in`, `/sign-up`, `/reset-password` | Continue with Google; sign in or sign up with email and password; reset a password |
| Pending | `/pending` (signed-in email, request time, contact) | Use a different account; sign out |
| Declined / Suspended | `/suspended` with its own copy | Sign out |
| User | Own rows | View; connect, rename and revoke own machines; see who viewed their data |
| Admin | Own rows by default; everyone or one user when chosen | Approve, decline, suspend, promote; allowlist; audit log |

- Sign-up is approval-based. An account becomes `active` only when its email is **verified** and matches the allowlist:
  - **Google:** the Google identity email exactly matches an entry (case-insensitive equality), or, for a domain entry, the Google `hd` claim equals the domain and `email_verified` is true.
  - **Email + password:** the email has been confirmed through the emailed link (`email_confirmed_at` is set) and exactly matches an **email** entry. Domain entries never apply to password accounts.
  - Otherwise the account is `pending`. Admins get an email and a count badge for pending requests; users get an email when approved.
- First admin: bound once to the uid of the first verified Google identity matching `PORTAL_BOOTSTRAP_ADMIN_EMAIL`; the variable is ignored afterwards. The last active admin cannot be demoted. Any admin can suspend another admin (break-glass, audited).
- Identity is the Supabase user id. Enabled providers: Google, and email + password with **"Confirm email" on**. Magic link, phone, anonymous sign-in and manual identity linking are disabled. Supabase links a Google identity and a password identity into one user only when both emails are verified. `user_metadata` and `app_metadata` claims are never trusted.
- Password rules (the Free plan has no leaked-password check):
  - at least 12 characters, with letters and digits required in Supabase's password settings;
  - Cloudflare Turnstile CAPTCHA on sign-up, sign-in and password reset;
  - Supabase's auth rate limits stay at their defaults or tighter.
- Admins must enrol an authenticator app (Supabase TOTP MFA; confirm it is on in the Free project at setup). The admin routes and `ledger.is_admin()` require the session's `aal2` level, so a stolen admin password alone does not give admin access.
- Email delivery: on the Free plan, Supabase's built-in sender only delivers to the project's own team members and allows about 2 emails an hour. That is enough for the owner. Before anyone else signs up with a password, **set up custom SMTP** with a free sending tier, such as Brevo or Resend. Google sign-in needs no email. Until then, the password sign-up form says "Use Continue with Google" to anyone outside the team.

## 4. Architecture

```
machine: prism-ledger scan (1 min) / collect (1 h)        portal (Starlette on Vercel Python functions, *.vercel.app) Supabase (Free)
  login: loopback PKCE (default) or device code ───▶   /auth/*  Google or password via Supabase Auth, BFF  ──────▶ Auth
  collect: POST /api/ingest/{begin,rows,commit}  ───▶   verify device token ─┐
browser: GET pages + /api/* (cookie + CSRF)     ───▶   verify session ───────┴─▶ BEGIN; SET LOCAL ROLE ledger_user;   ─▶ Postgres
                                                        set_config('request.jwt.claims', <verified>, true);               RLS
                                                        existing Python (collect / model / insights); COMMIT
```

### 4.1 Database roles
- `ledger_user`: `NOLOGIN`. Holds every grant on schema `ledger` that a member needs. Not `authenticated`, so Supabase's Data API (PostgREST) can never reach `ledger`; schema `ledger` is also not in the API's exposed schemas, and `anon`/`authenticated` have no privileges on it.
- `portal_login`: `LOGIN NOINHERIT NOBYPASSRLS NOCREATEROLE`, not superuser, owns nothing, **no direct grants**; member of `ledger_user` only, plus `EXECUTE` on the definer functions in 4.3. A query that skips the role switch, or a `RESET ROLE`, has no privileges. Connects through the **transaction pooler** with `sslmode=verify-full` and psycopg `prepare_threshold=None`; uses only `SET LOCAL`, `set_config(..., true)` and `pg_advisory_xact_lock` (two-int key on owner and host), never session-level `SET` or session locks. A pool check-out hook asserts `current_user = session_user` and empty `request.jwt.claims`.
- `ledger_migrator`: owns the schema; runs versioned migrations from the deploy pipeline only. `collect` and ingest never run DDL again.
- The portal never holds the `service_role` key or the JWT signing secret; it verifies Supabase JWTs against JWKS. Its database password lives in the host's secret manager; Supabase network restrictions allow only the portal's egress.
- Stated residual risk: anyone who controls the portal container can set any claims and read everything. This is protected like `service_role`.

### 4.2 Data model (schema `ledger`)
- New tables:
  - `members(user_id PK → auth.users, email, name, role, status 'pending'|'active'|'declined'|'suspended', requested_at, decided_by, decided_at)`;
  - `allowed_emails(kind 'email'|'domain', value, added_by, added_at)`;
  - `devices(id, user_id, name, os, cli_version, token_hmac, created_at, last_used_at, last_ip, revoked_at)`;
  - `device_codes(code_hmac, user_code, requested_at, expires_at, ip, machine, approved_by, consumed_at)`;
  - `ingest_sessions(id, owner_id, host, device_id, lease_until, manifest, state)`, `ingest_staging(ingest_id, tbl, pk, data)`;
  - `sources_seen(owner_id, host, source, lineage, last_seen)`;
  - `owner_versions(owner_id, version)`;
  - `audit(id, at, actor, action, target, detail)`.
- `owner_id uuid NOT NULL` becomes the **first** column of the keys of `raw_rows`, `raw_history`, `session_usage` and `runs`. It is added to every view join and every `DISTINCT ON`, and to the dashboard's scope key (`owner/host#lineage`), so two people's `MacBook-Pro` never merge. There is an index on `(owner_id, source, tbl)`.
- `last_seen` moves from `raw_rows` to `sources_seen`, so an hourly collection no longer rewrites every row.
- Every view is `WITH (security_invoker = true)`. No materialized views.
- `raw_history` retention: 365 days per owner (configurable) via a nightly job. `raw_rows` always keeps the current copy.

### 4.3 Row-level security (enabled and forced on every table)
- Helpers (`SECURITY DEFINER`, `STABLE`, `SET search_path = ''`, fully qualified, `EXECUTE` revoked from `PUBLIC`):
  - `ledger.uid()`: reads the verified claims;
  - `ledger.is_active()`;
  - `ledger.is_admin()`: requires `active` too.
- Policies call these through `(select …)`, so each is evaluated once per query.
- Data tables (`raw_rows`, `raw_history`, `session_usage`, `runs`, `sources_seen`, `owner_versions`):

  | Command | Who | Policy |
  |---|---|---|
  | SELECT | user | `is_active() AND owner_id = uid()` |
  | SELECT | admin | any `owner_id`, through an `admin_scope` setting that the server sets only after it writes an audit row |
  | INSERT / UPDATE | ingest | `WITH CHECK (is_active() AND owner_id = uid())` |
  | DELETE | ingest | `session_usage` and staging only, `owner_id = uid()` |
  | any write | — | `raw_history` is insert-only |

- `members`:
  - SELECT: yourself, or an admin;
  - no direct INSERT, UPDATE or DELETE;
  - changes only through `ledger.ensure_member()` (sign-in; applies the allowlist) and `ledger.admin_set_member()` (refuses to remove the last admin; writes audit).
- `allowed_emails`: admin only.
- `devices`: owner or admin.
- `audit`:
  - insert only through a definer function;
  - SELECT for admins;
  - users read the rows where they are the target ("who viewed my data").

### 4.4 Collection and ingest
- Login:
  - **Default:** `prism-ledger login --portal URL` uses a loopback redirect with PKCE. This cannot be phished.
  - **Headless machines:** a device code. The user types the code shown in the terminal at `/connect` (no pre-filled link). The page shows the machine name, OS, CLI version, IP and request time, with Approve and Deny. Codes are single-use, expire after 10 minutes and are rate-limited. The CLI reports waiting, approved, denied, expired and "account pending approval".
  - The user is notified of every new machine.
- Device token: `plt_<id>_<secret>`. A recognizable prefix lets secret scanners catch leaks. Lookup is by id, comparison is a constant-time HMAC-SHA256 with a server pepper, and it expires after 90 days idle. It is checked on every request together with member status, with no cache. The token is **ingest-only** and never accepted for reads. It is saved at `~/.config/prism-ledger/device.json` (0600, refuses symlinks). The token is bound to its registered host name, and the server overrides any `host` in the payload.
- Protocol, keeping collection's single-transaction meaning:
  1. `POST /api/ingest/begin` sends a manifest of `(tbl, pk, row_hash, birth, version)`. The server takes a lease on `(owner, host)` and chooses the lineage with the existing `choose_lineage`. It returns the keys it needs, leaving out unchanged and stale rows.
  2. `POST /api/ingest/rows` sends batches into staging. Re-sending a batch is a no-op. Each batch is at most 5 MB gzip and 50 MB decompressed, with a JSON depth limit.
  3. `POST /api/ingest/commit` runs one transaction: an advisory lock, a re-check of hashes, apply, prune `session_usage`, bump `sources_seen` and `owner_versions`, record the run, then clear staging.

  A lease that expires is discarded. Collection retries with the existing back-off. Limits: rate per device, user and IP; lineages per host. The server takes `owner_id` from the token and ignores it in the payload.
- **Minimization**, enforced by the client **and again by the server**:
  - **Tables not uploaded at all** (no page reads them): `events`, `usage_reports`, `usage_conflicts`, `releases`, `closeouts`, `ci_failures`, `external_actions`, `session_contributions`. `infra_costs` is kept only if its view stays on a page.
  - **Every other table is uploaded through a per-column allowlist.** Never uploaded:
    - `attempts.lease_token`;
    - `invocations.inbox`, `context` (only `provider` and `activity` are taken from it), `pid`, `pgid`, `terminal_id`;
    - `repos.origin_url` (`canonical` only).
  - **Plan revisions:** task ids and `depends_on`, target branch and `max_parallel` only (built on this branch).
  - **Session summaries:**
    - drop `cwd`, `projdir`, `session_id` and `agent_id`;
    - `session_key` becomes a hash when it falls back to a file path;
    - a project label outside the home folder becomes its basename.
  - **Runs:** `runs.detail` holds no paths and no exception text.
  - **Transcript content:** never uploaded.

### 4.5 Portal server and pages
- **Stack:** a Starlette (ASGI) app deployed as Vercel Python functions, with timeouts and body limits; uvicorn for local runs and tests. It reuses `model` and `insights` unchanged, plus a new loader for session summaries from `raw_rows`. `http.server` stays for the local dashboard only.
- **Caching:** loaded rows and computed results are cached per `(scope, owner_versions, filters)`.
- **Hosting: Vercel**, at `<project>.vercel.app` (no custom domain). The portal page cannot be served from Supabase's own URL: Supabase Edge Functions on the default domain rewrite HTML responses to plain text.
  - The static files in `web/` are served from Vercel's CDN. Security headers and CSP come from the app and from `vercel.json`.
  - Functions run in the region closest to the Supabase project. They connect through the transaction pooler, which suits serverless.
  - Functions scale to zero, so the first request after idle takes a few seconds. The in-memory cache is best-effort per instance. The ledger is small, so a cold load is fine.
  - **Vercel's request-body limit is 4.5 MB**, so ingest batches are at most 4 MB gzip (decompressed cap unchanged). Each request stays well under the function time limit: `commit` applies only rows already staged.
  - Ingest retries with its existing back-off when a cold start or limit times out.
  - Preview deployments use the staging Supabase project and Vercel Deployment Protection. Production secrets are scoped to the Production environment only.
  - Vercel's free plans have no fixed outbound IP, so Supabase network restrictions cannot pin the portal. The mitigation is a long random `portal_login` password, `sslmode=verify-full`, and the stated residual risk.
  - A daily Vercel Cron, guarded by `CRON_SECRET`, runs the `raw_history` retention purge.
  - **Plan:** Vercel Hobby is free but limited to personal, non-commercial use. If the portal serves a business, it needs Vercel Pro ($20 a month per member).
- **Supabase Free plan:**
  - **Database 500 MB:** the ledger uses 19 MB today. An alert fires at 70%.
  - **Egress 5 GB a month:** keep it low with the per-`owner_versions` cache and paginated APIs.
  - **No backups or point-in-time recovery:** a nightly `prism-ledger backup` on the admin's machine runs `pg_dump` of schema `ledger` into an encrypted file (0600) kept 14 days. It uses a dedicated read-only `ledger_backup` role kept in the macOS Keychain, the one database credential left on any machine. Restore is tested once at rollout. Much of the ledger can also be rebuilt from each machine's local data, but `raw_history` cannot.
  - **Pause after 7 days of inactivity:** hourly collection keeps the project active. If it pauses anyway, the portal shows "Database paused: restore it in the Supabase dashboard".
  - **Explicit Data API grants:** new Supabase rules require explicit grants for the Data API. That matches this design, which grants nothing on `ledger` to the API roles.
  - Staging is a second Free project, since Free allows two active projects.
- **Sign-in through the portal:** the portal calls Supabase Auth on the server side.
  - The password form is a POST to `/auth/password` with CSRF and Turnstile tokens. Errors are generic ("Email or password is incorrect"), so they don't reveal which emails have accounts.
  - Sign-up, email confirmation and password reset use Supabase's PKCE email links, which return to exact URLs on the portal.
  - Passwords are never logged or stored by the portal.
- **Browser session:** backend-for-frontend.
  - The session cookie is encrypted with a key ring, `__Host-` prefixed, and `HttpOnly; Secure; SameSite=Lax`, with idle and absolute lifetimes.
  - The PKCE verifier sits in its own single-use, 10-minute cookie.
  - After login the user lands on a fixed path, with no `next=` parameter.
  - Logout is a POST that revokes the Supabase session and sends `Clear-Site-Data`.
  - GET requests never change state.
  - Every POST checks a CSRF token and `Origin`.
- **Headers:**
  - CSP: `default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; require-trusted-types-for 'script'; trusted-types prism`;
  - also HSTS, `Referrer-Policy: same-origin` (`no-referrer` makes browsers send `Origin: null` on form posts, which the same-origin check refuses) and `nosniff`.
- **Front end:** no build step, shipped as package data under `prism_ledger/web/`.
  - Server-rendered `signin.html` and `pending.html` with no JavaScript.
  - An `app.html` shell plus ES modules: `api.js` (state machine), `dom.js` (an `html` tagged template that escapes by default; `safeGithubUrl`), `format.js`, `charts.js`, `graph-layout.js` (pure functions), `graph.js` and `pages/*`.
  - Inline scripts, inline styles and `style=` attributes are removed; dynamic sizes are set through CSSOM.
  - Links go only to `https://github.com/<owner>/<repo>/(pull|issues)/<n>`.
- **Browser state:** `loading → ready ⇄ refreshing → signed_out | forbidden | error`.
  - On 401 or 403 the page stops polling, clears every section and shows the sign-in or status page.
  - A `BroadcastChannel` makes every open tab sign out together.
  - On a back/forward-cache restore (`pageshow`), `/api/me` is checked again before anything is shown.
  - Stale responses are dropped (sequence number and `AbortController`).
  - The page refuses a response whose `viewing` scope does not match the selector.
  - Polling covers the overview only, uses ETags, pauses when the tab is hidden, can be paused by the user, and updates in place without moving focus.
- **API:**
  - `/api/me`: user, role, mode, CSRF token;
  - `/api/overview`;
  - `/api/epics`, and `/api/epics/{repo}/{epic}/graph`, loaded when opened;
  - `/api/tasks` and `/api/usage`: paginated and sorted on the server;
  - `/api/ai/overview` and `/api/ai/sessions`: paginated;
  - `/api/machines`;
  - `/api/admin/*`;
  - `/healthz`: identifies the service, and replaces title sniffing.
- **Validation:** every `day` must match `^\d{4}-\d{2}-\d{2}$` inside a sane window, checked at ingest and again before charting.

### 4.6 Page map and UX
| Route | Shows |
|---|---|
| `/sign-in`, `/sign-up`, `/reset-password` | "Continue with Google" (a GET link) and an email + password form with Turnstile. Privacy copy: "Your data is visible to you and to this portal's admins. Uploaded: spend, tokens, task status and dependencies. Never uploaded: prompts, transcripts, plan text, file paths." |
| `/pending`, `/suspended` | Signed-in email, request time, contact, "Use a different Google account" |
| `/` Overview | KPIs; **Needs attention** (failed tasks, epics awaiting approval, unpriced tokens, stale machines); spend trend; machine freshness. Admins viewing everyone also get a Members comparison table; a row opens that member |
| `/work` | Epic list (status, progress), searchable |
| `/work/:repo/:epic` | Full-width task graph with a remembered Graph/List toggle, a details panel, and the epic's test runs and spend |
| `/spend` | Factory spend per day, by model, by task, session usage (PRs, activities), test runs |
| `/ai` | AI sessions, filterable by machine and project |
| `/machines`, `/connect` | Your machines (name, connected, last upload, rename, revoke with confirmation); device approval |
| `/admin/members`, `/admin/allowlist`, `/admin/audit` | Pending (with badge), active, roles, suspend; allowlist; audit log |
| `/account` | Profile, sign out, privacy notes, "Who viewed my data" |

- **Scope (admins):**
  - Admins open on **Me**.
  - The scope lives in the URL (`?scope=me|all|u:<id>`) and in `<title>`.
  - When the scope is not Me, a full-width band reads "Showing data for: everyone (12 members) · Back to mine", tables get an **Owner** column, and "Admin views are recorded" is shown.
  - A non-admin who opens a link with `scope=all` sees their own data with a notice.
- **Empty states:** a checklist that ticks itself (`prism-ledger login`, the scanner running, first upload, "Importing history 3/12"). Each section has its own empty state.
- **Errors:**
  - Each card retries on its own.
  - A stale-data banner shows when a machine's last upload is too old.
  - An expired session returns the user to the same URL after sign-in.
- **Task graph:**
  - A summary line ("5/14 passed · 1 failed — TASK-61 blocked by TASK-59"), and the critical path highlighted.
  - Removed tasks fold into "Removed from plan (7)"; tasks with no dependencies go to an "Independent" strip.
  - A layered layout with edges routed around nodes, and same-column edges routed beside the column.
  - Draft, Stopped and Retired each get their own icon.
  - Titles wrap to two lines; PR numbers are written "PR #603".
  - Clicking a node, or pressing Enter or Space, opens a details panel (PR link inside, Esc closes).
  - Zoom controls: +, −, Fit and Full width.
  - The graph is one tab stop; arrow keys move between prerequisites, dependents and the column, and every node has an accessible name.
  - A filter by tool (Claude Code or Codex).
- **Accessibility, WCAG 2.2 AA:**
  - Links and the selected toggle meet contrast; removed nodes don't use opacity.
  - Focus rings are 3:1; there is a skip link and the `header`/`main` landmarks; the heading outline is correct.
  - Sortable headers use a `<button>` inside each `<th>`, with `scope` set; the first column uses `th scope=row`.
  - Tooltips open on focus or tap, dismiss with Esc, and are not live regions.
  - Every chart has a table view and a specific name.
  - The theme and range toggles use `aria-pressed`.
  - Targets are at least 24 px; `prefers-reduced-motion` is respected.
  - Load errors are announced.

### 4.7 Local dashboard
`prism-ledger dashboard` keeps serving this machine's own data on `127.0.0.1` without sign-in, from the same `web/` files with `mode: local`; content search works only there. It no longer reads Supabase. A machine that is logged in links to its portal.

## 5. Acceptance criteria
- [ ] RLS catalog test:
  - every `ledger` table has `relrowsecurity` and `relforcerowsecurity`;
  - every view has `security_invoker=true`;
  - there are no materialized views;
  - `portal_login` has the stated role flags and no table privileges.
- [ ] Isolation test against `supabase start`, with two users and every app-level filter disabled:
  - every table and view returns only the caller's rows;
  - `RESET ROLE` followed by a SELECT fails;
  - a forged `owner_id` is rejected;
  - a pending, declined or suspended user reads 0 rows;
  - a self-update of `members` fails;
  - the device token is refused on read routes.
- [ ] An admin's view of everyone and of one user each writes an audit row; the user sees it under "Who viewed my data".
- [ ] Ingest: a repeated batch is a no-op; a commit gives the same tables as today's `collect` (the existing exactness and lineage tests run through ingest); concurrent ingests on one host serialize; an expired lease is discarded; size limits answer 413.
- [ ] Minimization: an upload containing denied tables or columns, `cwd`/`projdir`, full plan documents or path-like session keys is rejected or stripped by the server. Tests use real Factory and scanner fixtures.
- [ ] Migration:
  - existing rows belong to the bootstrap admin;
  - totals are unchanged;
  - denied columns and tables are scrubbed from `raw_rows` and `raw_history`;
  - there is a down script for each step;
  - a database dump is taken first.
- [ ] Sign-in:
  - Password sign-in, sign-up, confirmation and reset work end to end against `supabase start`.
  - An unconfirmed password account stays pending even when its email is on the allowlist.
  - A domain allowlist entry never activates a password account.
  - Admin routes refuse a session below `aal2`.
  - Wrong-password and unknown-email errors are identical.
- [ ] `prism-ledger backup` writes a restorable dump; a restore into a scratch database gives the same totals.
- [ ] Security headers and CSP on every response. No inline script or style and no `style=` in any served file (test). The CSRF token is required on every POST.
- [ ] Malicious-data browser test:
  - every string field set to `"><img src=x onerror=…>` and every URL to `javascript:` or `https://evil`;
  - result: no `on*` attributes, no dialogs, zero CSP violations, and links only to github.com.
- [ ] Sign-out in one tab clears every tab; a back/forward-cache restore re-checks the session; a stale response is never rendered under a different scope.
- [ ] axe-core reports no WCAG 2.2 AA violations on sign-in, pending, overview, work, epic, ai, machines and members.
- [ ] Parity: for the same rows, the hosted and local totals and the epic graphs are equal. The graph equals Factory's own epic page, as the zero-difference check on this branch shows.
- [ ] The Python gate holds: at least 95% of lines and 90% of branches. The pure JS modules are tested with `node --test`.

## 6. Edge cases
- **Same host name across users:** kept separate, because the owner is in every key and join.
- **A machine switches user:** new rows belong to the new user; the old rows stay with the old owner.
- **Google email changes:** the Supabase user id is what counts. The allowlist is re-evaluated only when an admin decides.
- **Last admin:** cannot be demoted. A compromised admin can be suspended by another admin.
- **Portal cold start or Supabase pause:** the page says so; ingest retries with back-off.
- **Portal down during collection:** existing back-off. The lease expires and the next run starts over, so nothing is lost.
- **Huge first upload (history import):** batched through staging, with progress shown in the empty-state checklist.
- **Forged days or lineages:** rejected at ingest. The client caps chart ranges and skips rows it can't parse.
- **Deleting a user:** `ledger.delete_member_data(uid)` (audited) removes their rows, history, devices and `auth.users` row. Backups keep copies for the point-in-time-recovery window, which is stated in the privacy notes.

## 7. Rollout
1. **Before a second user signs in:**
   - rotate the Supabase database password;
   - stop machines using the master URL (one user today: switch this machine to the device token in the same step);
   - take a dump;
   - set up custom SMTP if that user will sign up with a password.
2. **Migrations,** expand step:
   - add the new tables and roles;
   - add `owner_id` with a default of the bootstrap uid, plus the new unique indexes;
   - add `security_invoker` views and RLS policies;
   - scrub the denied columns and tables.
3. Deploy the portal to staging, then production. The admin signs in.
4. Release prism-ledger with `login` and ingest, which runs no DDL. Reconnect machines.
5. **Contract step:** switch the primary keys and drop the `owner_id` default. A deployment flag refuses direct database URLs.
6. Approve users. Watch the ingest metrics, the 24-hour stale-device alert and the uptime check on `/healthz`.

## 8. Decisions
- **D1, hosting (decided):** Vercel, in the region closest to the Supabase project. Hobby (free) if the use is personal and non-commercial, otherwise Pro. The fallbacks are Google Cloud Run and Render's free web service; Fly.io no longer has a free tier.
- **D2, domain (decided):** no custom domain; the portal uses `<project>.vercel.app`. Cookies stay host-only (`__Host-`), and the Supabase redirect allowlist names that exact URL.
- **D3, sign-up (recommended):** exact emails only. Domain entries apply to Google Workspace accounts only (`hd` claim).
- **D4, retention (recommended):** `raw_history` keeps 365 days per owner. Deletion on request through the audited function. The nightly dumps are kept 14 days.
- **D5, plan (decided):** Supabase Free. Revisit Pro (backups, leaked-password check) if a second team relies on the portal or the database passes 350 MB.
- **D6, sign-in (decided):** Google and email + password. Custom SMTP is needed before anyone outside the Supabase team signs up with a password.
