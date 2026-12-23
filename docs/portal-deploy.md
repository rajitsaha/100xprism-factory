# Deploying the prism-ledger portal

Already have a portal? See [Connect machines and people](portal-connect.md).

The portal is the hosted dashboard from [hosted-portal-prd.md](hosted-portal-prd.md): members sign in with Google or email and
password, each member sees only their own machines' data, and admins (with two-factor sign-in) can view everyone.
It runs on Vercel (Hobby) against the existing Supabase (Free) project. Do the steps in order; each one is safe to
repeat.

## 1. Database

On a machine with the owner's ledger URL (`PRISM_LEDGER_DATABASE_URL`), upgrade prism-ledger to 0.4.0 or later, then:

```bash
prism-ledger migrate --admin-email you@example.com
```

This creates the portal's roles, tables and row-level security, and stops with exit code 3 ("waiting") before the
ownership step: data rows need an owner, and the owner is the first admin's account, which exists only after that
person signs in once (step 5). Nothing else changes until then; collection keeps working.

Set the password of the portal's own database login (`portal_login`: no table access, only its sign-in functions
and the member role). Generate it, keep it only in your password manager and in Vercel:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))" | tee /dev/stderr | prism-ledger migrate --portal-password-stdin
```

## 2. Supabase settings (dashboard → Authentication)

| Setting | Value |
|---|---|
| Sign In / Providers → Email | on; **Confirm email** on; minimum password length 12, letters and digits |
| Sign In / Providers → Google | on, with a Google OAuth client whose redirect URI is `https://<ref>.supabase.co/auth/v1/callback` |
| URL Configuration → Site URL | `https://<project>.vercel.app` |
| URL Configuration → Redirect URLs | `https://<project>.vercel.app/auth/callback`, `https://<project>.vercel.app/auth/confirm` |
| Attack Protection → Bot protection | Cloudflare Turnstile with its **secret** key (the site key goes to Vercel) |
| Multi-Factor → TOTP | enabled |
| Emails → Confirm signup | link: `{{ .SiteURL }}/auth/confirm?token_hash={{ .TokenHash }}&type=email` |
| Emails → Reset password | link: `{{ .SiteURL }}/auth/confirm?token_hash={{ .TokenHash }}&type=recovery` |
| Emails → SMTP | Free plan's built-in sender only mails the project's team. Before anyone else signs up with a password, set custom SMTP. Google sign-in needs none. |

## 3. Vercel project

Create a project from this repository with **Root Directory** `prism-ledger/deploy/vercel` (it installs
`prism-ledger[portal]` at the pinned released version, so a deployment is always a published release). Environment
variables (Production):

| Name | Value |
|---|---|
| `PORTAL_DATABASE_URL` | Supabase **transaction pooler** URI (port 6543) with user `portal_login.<ref>` and the password from step 1. Never the owner's URL. |
| `SUPABASE_URL` | `https://<ref>.supabase.co` |
| `SUPABASE_PUBLISHABLE_KEY` | the project's publishable (anon) key |
| `PORTAL_BASE_URL` | `https://<project>.vercel.app` |
| `PORTAL_TOKEN_PEPPER` | 32+ random characters (machine tokens are stored as an HMAC with it; changing it signs every machine out) |
| `PORTAL_TRUST_PROXY` | `1` |
| `TURNSTILE_SITE_KEY` | the Turnstile site key |
| `CRON_SECRET` | 32+ random characters (Vercel sends it to the daily history purge) |
| `PORTAL_HISTORY_DAYS` | optional; days of row history to keep (default 365) |

`vercel.json` runs the portal in Sydney (`syd1`), next to this project's Supabase database. If yours is elsewhere, change
`regions` to the [Vercel region](https://vercel.com/docs/regions) nearest to it: every page makes several database round
trips, so a distant region makes each page take seconds.

Deploy, then check `https://<project>.vercel.app/healthz`.

## 4. First admin

Sign in at `https://<project>.vercel.app` with the email given to `--admin-email` (Google or a confirmed password).
The portal asks you to set up an authenticator app: admins always need the second factor.

## 5. Finish the migration and connect machines

Run `prism-ledger migrate` again with the owner's URL. It now assigns every existing row to the admin account,
turns on per-member ownership, and removes what the portal never stores (file paths, plan text, transcripts).

On each machine:

```bash
prism-ledger login --portal https://<project>.vercel.app   # approve in the browser
prism-ledger service install                               # uploads every 5 minutes from now on
```

More machines, machines without a browser, and inviting people: [portal-connect.md](portal-connect.md).
Once every machine uploads through the portal, remove `PRISM_LEDGER_DATABASE_URL` from them and rotate the
database's owner password in Supabase.

## 6. Backups

Supabase Free has no backups. Keep a nightly `pg_dump --schema=ledger` of the ledger somewhere you control,
using a read-only role.

## Local run

`pip install 'prism-ledger[portal]'`, set the same variables with `PORTAL_BASE_URL=http://localhost:8800`, then
`prism-ledger portal`. Add `http://localhost:8800/auth/callback` and `/auth/confirm` to Supabase's redirect URLs
first.
