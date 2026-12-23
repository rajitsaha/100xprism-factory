# prism-ledger

One place for your AI usage: it **scans** Claude Code, Codex, Cursor, Pi and Antigravity logs, **shows** spend, tokens and 100xPrism Factory work on a local dashboard, and **keeps** the history in a Postgres ledger (Supabase or Neon) or a shared hosted portal, so it outlives local transcripts.

[![PyPI](https://img.shields.io/pypi/v/prism-ledger?style=flat-square)](https://pypi.org/project/prism-ledger/) · [Design](https://github.com/rajitsaha/100xprism-factory/blob/main/prism-ledger/docs/DESIGN.md) · [Changelog](https://github.com/rajitsaha/100xprism-factory/blob/main/CHANGELOG.md)

It reads every source read-only and never uploads prompts, transcripts, plan text, or file paths.

## Prerequisites

- macOS (background jobs use LaunchAgents) or Linux (you run the printed cron lines yourself)
- Python 3.11+ with uv or pipx (`brew install uv`)
- Optional: a Postgres database (a free Supabase or Neon project) or a hosted portal URL, to keep history off this machine

## Install

If you use [100xPrism Factory](https://github.com/rajitsaha/100xprism-factory), `100xprism-factory install` already installed it and started its services; from Factory 0.6.0 it can also connect this machine to a portal (`--portal https://<portal>`). Otherwise:

```bash
uv tool install prism-ledger                 # or: pipx install prism-ledger
export PATH="$HOME/.local/bin:$PATH"         # add to ~/.zshrc or ~/.bashrc
prism-ledger service install                 # scanner every minute + dashboard, now and at every login
prism-ledger service status                  # all jobs loaded; "serving": true
open http://127.0.0.1:8766/
```

**Keep history in Postgres (optional).** Use Supabase's **Session pooler** URL (Supabase › Connect › Session pooler), not `db.<ref>.supabase.co`:

```bash
mkdir -p ~/.config/prism-ledger
echo 'PRISM_LEDGER_DATABASE_URL=postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require' > ~/.config/prism-ledger/.env
chmod 600 ~/.config/prism-ledger/.env
prism-ledger sources                         # confirm which Factory database and token file are read
prism-ledger migrate                         # creates schema `ledger`
prism-ledger collect                         # first upload; safe to repeat
prism-ledger service install                 # adds the 5-minute collection
```

**Or connect to a hosted portal** (no database password on this machine):

```bash
prism-ledger login --portal https://<portal>.vercel.app     # approve in the browser
prism-ledger service install                                # adds the 5-minute upload; run it after login
```

More machines, machine names, Linux, and inviting people: [Connect machines and people](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/portal-connect.md).

## Use

```bash
prism-ledger dashboard --open                # or http://127.0.0.1:8766/ once the service runs
prism-ledger tokens                          # tokens and sessions per AI tool; --json, --tool codex
prism-ledger value ~/code/my-app             # what a folder shipped: commits, merged PRs, releases, changed lines
prism-ledger scan --verify-history           # check all kept history now
prism-ledger scan --enable-content-search    # search your prompts on the dashboard; off by default
```

The dashboard has four pages, and every figure has an ⓘ that says how it is calculated:

| Page | Shows |
|---|---|
| **Overview** | Total spend, split into Factory and your own AI sessions; failed tasks; models without a price |
| **Work** | Each Factory epic with its progress, task graph and spend per task |
| **Spend** | Factory spend per day, model and task, with links to each issue and PR |
| **AI sessions** | Spend per day by model, token purpose, main agent and sub-agents, projects, sessions, skills, context size, recommendations, search |

Costs are estimates at list prices, not your invoice. A model without a listed price stays unpriced and is counted as such, never shown as $0.

`100xprism tokens`, `100xprism value` and the `/pair-loop` spending limit in [100xPrism](https://github.com/rajitsaha/100xprism) use these commands, and Factory uses the same price table. `tokens` and `value` need prism-ledger 0.5.0 or later.

## Update

```bash
uv tool install --upgrade prism-ledger       # or: pipx upgrade prism-ledger
prism-ledger service install                 # restarts the jobs on the new code (keeps your port)
```

Upgrade every machine that writes to the same ledger. If `collect` then says the schema is behind, run `prism-ledger migrate` with the database owner's URL. Read its notes in the [changelog](https://github.com/rajitsaha/100xprism-factory/blob/main/CHANGELOG.md) first: since 0.4.0 it also removes file paths and session ids already stored, and sets up portal ownership.

**Coming from 100xPrism 3.5 or 3.6?** Their background collector is gone in later releases. The first `prism-ledger scan` imports the history it left in `~/.100xprism/token-economics/`. Install prism-ledger soon after updating: nothing collects usage in between.

## Uninstall

```bash
prism-ledger logout                          # if connected to a portal; also revoke the machine on its Machines page
prism-ledger service remove                  # stops and deletes the scanner, dashboard, and collection jobs
uv tool uninstall prism-ledger               # or: pipx uninstall prism-ledger
rm -rf ~/.local/share/prism-ledger ~/.config/prism-ledger   # optional: scanner history, snapshots, logs, ledger URL
```

Your Postgres ledger and portal data are untouched; drop schema `ledger` there if you want them gone.

## Troubleshooting

```bash
prism-ledger service status                  # each job's state, last exit, and whether the dashboard answers
prism-ledger sources                         # which databases are read, and the host name
tail -50 ~/.local/share/prism-ledger/collect.log   # also dashboard.log, scanner-job.log, scanner/scanner.log
```

| Symptom | Cause | Fix |
|---|---|---|
| `failed to resolve host 'db.<ref>.supabase.co'` or `No route to host` | Supabase's direct host is IPv6-only | Use the Session pooler URL in `~/.config/prism-ledger/.env` |
| `PRISM_LEDGER_DATABASE_URL is not set` | No ledger configured | Add it to `~/.config/prism-ledger/.env`, or use `dashboard` without a ledger |
| `password authentication failed` / URL parse error | Special characters in the password | URL-encode `@`, `:`, `/` (for example `@` → `%40`) |
| `The ledger's schema is at version N; this prism-ledger needs M` | Upgraded package, old schema | `prism-ledger migrate` with the owner's URL (see Update) |
| `The ledger has no owner yet` | Schema migrated for the portal, first admin not signed in yet | Finish `migrate` as its message says, or sign in to the portal as the admin |
| `ON CONFLICT` error from `collect` | An older prism-ledger writing to an upgraded ledger | Upgrade prism-ledger on that machine |
| `Factory uses an external Postgres database, but FACTORY_DATABASE_URL is not set` | The collection job cannot see your shell's variables | Add `FACTORY_DATABASE_URL=…` to `~/.config/prism-ledger/.env` |
| `Dashboard port 8766 is already in use` | Another program holds the port | `prism-ledger service install --port 8767`, or stop the other program |
| Dashboard says "Postgres unavailable …; showing this machine's local data" | The ledger is unreachable, so the page uses local data | Fix the ledger connection (above); the page recovers on the next refresh |
| `The portal no longer accepts this machine's token` | Token revoked or expired | `prism-ledger login --portal URL` again |
| `100xprism tokens` or `value` fails with `invalid choice` | prism-ledger 0.4.3 or older | `uv tool install --upgrade prism-ledger` |
| `prism-ledger portal needs the portal extra` | Running the portal locally without its dependencies | `uv tool install 'prism-ledger[portal]'` |

A failed collection commits nothing and is retried on the next run, so no data is lost.

## Documentation

- [100xPrism](https://github.com/rajitsaha/100xprism) (workflows and quality gates) and [100xPrism Factory](https://github.com/rajitsaha/100xprism-factory) (plan to release), the tools it reports on
- [Design](https://github.com/rajitsaha/100xprism-factory/blob/main/prism-ledger/docs/DESIGN.md): sources, background jobs, scanner, dashboard pages, every command, data model, and why the numbers stay exact
- [Connect machines and people to a portal](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/portal-connect.md)
- [Hosted portal deploy](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/portal-deploy.md) (Supabase + Vercel) · [portal design and security model](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/hosted-portal-prd.md)
- Tests: `uv run pytest` (starts a throwaway `postgres:16` in Docker, or set `PRISM_LEDGER_TEST_URL`)
