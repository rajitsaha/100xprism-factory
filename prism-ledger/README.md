# prism-ledger

The one place where AI usage on this machine is scanned, shown and kept: a log scanner for Claude Code, Codex, Cursor, Pi and Antigravity, a dashboard, and a durable cost and audit ledger for **100xprism-factory** work and those sessions.

- **Scan:** `prism-ledger scan` reads only the bytes each tool's logs gained since the last run and keeps per-session summaries in a private SQLite file, `~/.local/share/prism-ledger/scanner/tokens.sqlite3`.
- **Show:** `prism-ledger dashboard` serves Factory work, spend and session tokens on `127.0.0.1:8766`.
- **Keep:** `prism-ledger collect` copies Factory's database and the scanner's summaries into an external Postgres database (Supabase or Neon), so spend stays auditable after local files are gone. Claude Code deletes transcripts after 30 days by default.
- **Run in the background:** `prism-ledger service install` keeps all of it running and restarts it on new code.

| Source | Where it is read from | Override |
|---|---|---|
| Factory | The database Factory is configured to use: `~/.local/state/100xprism-factory/factory.sqlite3`, or its Postgres when `backend.json` there says so (managed Docker Postgres, or `FACTORY_DATABASE_URL`) | `FACTORY_SQLITE_PATH`, `PRISM_LEDGER_FACTORY_DATABASE_URL` |
| Session tokens | prism-ledger's scanner database, `~/.local/share/prism-ledger/scanner/tokens.sqlite3`. Before the scanner's first run: 100xprism's `~/.100xprism/token-economics/current/token-economics.sqlite3` | `TOKENS_SQLITE_PATH` |

The sources are opened **read-only** and are never modified. When Factory uses Postgres, a SQLite file left behind by the switch is never collected. If Factory uses an external Postgres, add `FACTORY_DATABASE_URL=…` to `~/.config/prism-ledger/.env` so the hourly job can reach it; `collect` stops with that hint rather than read the wrong database.

## Install

You normally don't install prism-ledger yourself. Run `100xprism-factory install --database sqlite` once from your home folder; it installs or updates the latest prism-ledger and 100xprism, and runs `prism-ledger service install`, so scanning and the dashboard start right away and again at every login (set `FACTORY_LEDGER_SERVICE=off` to skip that). Then set up the database with prism-ledger:

```sh
export PATH="$HOME/.local/bin:$PATH"   # where uv puts prism-ledger; add it to your shell profile
prism-ledger collect                   # creates schema `ledger` on first run; safe to repeat
prism-ledger service install           # after adding the ledger URL: adds the hourly collection
```

To install it on its own:

```sh
uv tool install prism-ledger      # or: pipx install prism-ledger
prism-ledger service install      # scanner every minute + dashboard on http://127.0.0.1:8766/ (macOS)
prism-ledger dashboard --open     # or run the dashboard in the foreground; no database needed
```

## Setup (optional: keep history in Postgres)

1. Create a free Supabase or Neon project and copy its Postgres connection string (`sslmode=require`).
2. Save the connection string:
   ```sh
   mkdir -p ~/.config/prism-ledger
   echo 'PRISM_LEDGER_DATABASE_URL=postgresql://…' > ~/.config/prism-ledger/.env
   chmod 600 ~/.config/prism-ledger/.env
   ```
3. Run it once, then turn on the background jobs:
   ```sh
   prism-ledger sources            # confirm which Factory database and token file are read
   prism-ledger migrate            # creates or upgrades schema `ledger` (collect never changes the schema)
   prism-ledger collect
   prism-ledger service install    # scanner, dashboard and hourly collection (see Background services)
   ```
   From a source checkout, `./launchd/install.sh` installs the hourly collection using `uv run` instead; `prism-ledger service remove` stops every job.

   A password containing `@`, `:` or `/` must be URL-encoded (for example `@` as `%40`).
   Use Supabase's **Session pooler** URL (Supabase > Connect > Session pooler,
   `postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres`).
   The direct `db.<ref>.supabase.co` host is IPv6-only, so it fails on IPv4-only networks with
   "No route to host".

### If a sync fails

`collect` retries connection failures three times (after 5 s, 30 s and 2 min) with a 15 s connect
timeout, and prints the pooler hint when the host is unreachable. Each run is one transaction of
idempotent upserts, so nothing is lost: the next hourly run re-sends whatever a failed run did not
commit. Failed runs are recorded in `ledger.runs` with `status = 'failed'`, and the job logs to
`~/.local/share/prism-ledger/collect.log`.

## Background services

`prism-ledger service install` writes and starts three per-user LaunchAgents on macOS. They are the only background jobs for scanning and the dashboard on this machine:

| Job | Runs | What it does |
|---|---|---|
| `com.100xprism.prism-ledger.scanner` | at login, then every minute | `prism-ledger scan`: parses only new log bytes |
| `com.100xprism.prism-ledger.dashboard` | at login, kept alive | `prism-ledger dashboard --port 8766 --wait-for-port` |
| `com.100xprism.prism-ledger` | at login, then hourly | `snapshot`, then `sync`: uploads to the portal when this machine is connected (`login`), else `collect` to Postgres when `PRISM_LEDGER_DATABASE_URL` is set; installed only when one of them is |

- `prism-ledger service restart` stops **only** prism-ledger dashboards on the dashboard port (the service and any `prism-ledger dashboard` started by hand or by `100xprism-factory dashboard`), starts the dashboard on the installed code, and runs a scan and a collection now. A scan or collection already in progress finishes first. Other programs, including other servers, are never touched.
- `install` does the same after rewriting the jobs, so run it (or `100xprism-factory install`, which runs it) after upgrading. It keeps the port you installed with; `--port` changes it.
- `status` shows each job's state and whether the dashboard answers; `remove` stops and deletes all three.
- If another program holds the dashboard port, the service waits for the port instead of exiting.
- Logs: `~/.local/share/prism-ledger/` (`dashboard.log`, `scanner-job.log`, `collect.log`) and `~/.local/share/prism-ledger/scanner/scanner.log`.
- Elsewhere, `install` prints the cron lines and the dashboard command to run under your own service manager.

### Moving from 100xprism's scanner

The scanner used to run inside 100xprism (`com.100xprism.token-economics`). On its first run, `prism-ledger scan` copies 100xprism's database once, so history whose transcripts are already deleted is kept. Sessions whose logs still exist are then re-parsed with the current parsers. History whose logs are gone keeps the numbers 100xprism stored. After that, 100xprism's database is never read again.

## Scanner

`prism-ledger scan [--verify-history] [--enable-content-search | --disable-content-search]`

- Reads `~/.claude/projects`, `~/.codex/sessions`, `~/.cursor/projects`, `~/.gemini/antigravity` and `~/.pi/agent/sessions` read-only, and never follows links out of them.
- Each run parses only bytes appended since the last committed checkpoint, and verifies retained history in bounded integrity passes (32 MiB per run); `--verify-history` checks all of it now.
- Claude Code usage is counted once per API response, and Codex sub-agent threads count toward their session.
- Content search is off unless you turn it on; `--disable-content-search` drops the index and scrubs the file.
- One scan at a time: a second one exits without work. Errors are logged by class only, never with log text.

## Pricing

`prism-ledger price` reads JSON from stdin and prints list-price estimates, from the same table the dashboard uses. Factory calls it to price usage.

- `{"sessions": [{"tokens": {"input": …, "output": …, "cache_read": …, "cache_write": …}, "model": "…"}]}` returns one decimal string per session, or `null` for a model with no listed price.
- `{"usage": {Codex turn counters}, "model": "…"}` returns the turn's token buckets and its estimate.

## Dashboard

`prism-ledger dashboard [--port 8766] [--open] [--source auto|postgres|local]` serves one read-only page on `127.0.0.1` for Factory work, spend and session tokens. `100xprism-factory dashboard` with no epic opens the same page. It refreshes every minute.

- **Where the data comes from:** with `auto` (the default) it reads the Postgres ledger when `PRISM_LEDGER_DATABASE_URL` is set, and adds this machine's live Factory and token data exactly as the next `collect` will store them, so the page is current between hourly runs without counting anything twice. Without a ledger URL it reads this machine's data only. If Postgres cannot be reached it falls back to the local data and says so on the page. `--source postgres` shows the ledger alone. Every source goes through the same code, so they show the same numbers.
- **Factory work:** every epic with its tasks by state (done, failed, open, stopped) and a progress bar. **Task graph** opens the epic's plan as a dependency graph: each task shows the same status as Factory's live epic page (Running, Waiting, Passed, Failed, Stopped, Retired, Draft), its PR, its attempts and whether Claude Code or Codex ran it; dashed edges are prerequisites not yet met. **Show as table** lists the same tasks. Only task ids and dependencies leave the machine; plan text, requirements and checks do not.
- **All AI sessions:** what used to be 100xprism's dashboard on port 8787: spend and tokens per day by model, cache hit rate, unpriced tokens, purpose, main vs sub-agents, models, projects, sessions, skills, context size, recommendations, and transcript search when it is enabled. Models without a listed price stay unpriced instead of being guessed.

Four pages, each with an ⓘ beside every figure and colour that says how it is calculated:

- **Overview:** Total spend, then its two parts, which never overlap: **Factory spend** (agent runs plus orchestration) and **AI sessions** (your own Claude Code, Codex, Cursor, Pi and Antigravity sessions). Then what needs attention (failed tasks, runs with unknown cost, unpriced models), data freshness, Factory spend per day and spend by epic.
- **Work:** each epic with a progress bar and a key: done, failed, open and stopped tasks, whose columns add up to the epic's tasks. Epic pages show the full description, the task graph and spend per task.
- **Spend:** Factory spend, provider-reported and estimated, orchestration, unknown-cost runs, agent runs, tokens, agent time and cost per task. **Factory spend per day** is stacked by worker, reviewer, orchestrator and other, with a hover breakdown and a table view. **Spend by model**, **spend by task** (sortable and searchable, with links to each GitHub issue and PR) and **session usage** by invocation, PR and activity.
- **AI sessions:** the views listed under All AI sessions above.

**Orchestration** is the Claude Code or Codex session that drove Factory. Factory records the session, day and epic whenever a session runs a command that changes Factory's state; `100xprism-factory usage orchestration` fills in earlier days from the transcripts. On those days the session's usage is priced at API list prices, split between epics by their share of its commands, and shown as each epic's Orchestration. It is taken out of AI sessions, so nothing is counted twice.

Every page filters by 7, 30 or 90 days or all time, and by repository, in light and dark themes.

## Commands

| Command | What it does |
|---|---|
| `sources` | Shows which Factory database and token file are read, and the host name |
| `scan` | Scans AI tool logs into the scanner database (see Scanner) |
| `collect` | Copies new and changed rows to Postgres (batched; about 5 s for 900 rows over the network) |
| `migrate [--admin-email E] [--portal-password-stdin]` | Creates or upgrades schema `ledger`, including the portal's roles and row-level security (see Hosted portal) |
| `login --portal URL [--device-code]` | Connects this machine to the hosted portal with an upload-only token, approved in the browser |
| `push` | Uploads this machine's new and changed rows to the portal |
| `sync` | `push` when connected to a portal, else `collect` (what the hourly job runs) |
| `logout` | Forgets this machine's portal token (revoke it on the portal's Machines page too) |
| `portal [--port 8800]` | Runs the hosted portal locally (needs `prism-ledger[portal]`) |
| `service install\|restart\|status\|remove` | Manages the background jobs (see Background services) |
| `price` | Prices token usage read as JSON from stdin (see Pricing) |
| `snapshot [--keep 60] [--force]` | Saves a daily copy of both SQLite files |
| `report [--limit 20]` | Prints spend per task |
| `dashboard [--port 8766] [--wait-for-port]` | Serves the interactive dashboard |

## Hosted portal

The portal is the same dashboard as a shared site: members sign in with Google or email and password, each
member's machines upload with `prism-ledger login` and `push`, and Postgres row-level security shows each member
only their own data. Admins approve members and, after two-factor sign-in, can view everyone; each such view is
recorded and shown to the member on their Account page. Machines never hold a database password: their token can
only upload. Only spend, tokens, task status and dependencies are uploaded; prompts, transcripts, plan text and
file paths stay on the machine.

Deploying it (Supabase Free + Vercel Hobby): [docs/portal-deploy.md](../docs/portal-deploy.md). Design and
security model: [docs/hosted-portal-prd.md](../docs/hosted-portal-prd.md).

## Data model (schema `ledger`)

- `raw_rows`: the latest copy of every source row as JSONB, keyed by `(source, host, lineage, tbl, pk)`. Changes to the source tools' schemas never break collection.
- `raw_history`: an append-only audit trail. It gets a row whenever a source row first appears or changes.
- `session_usage`: Session tokens by day and model, taken from the scanner's session summaries.
- `runs`: one row per collection, with its status and row counts.
- Views:
  - `factory_usage`: each invocation with repo, epic, task, issue, tokens and cost.
  - `spend_by_task`, `spend_by_day`, `factory_infra_costs`, `session_tokens_by_day`.

When `cost_source = 'unknown'`, `cost_usd` is **NULL, never 0**, and is counted in `unknown_cost_invocations`.

### Why the numbers stay exact

- **Idempotent and incremental.** Each run is one transaction. Unchanged rows only update `last_seen`; new and changed rows are upserted and appended to `raw_history`. A failed run commits nothing, and the next run re-sends it. One collection per host runs at a time (Postgres advisory lock), and runs that died are marked `interrupted`.
- **One history per Factory database (`lineage`).** Factory's integer ids restart in a rebuilt database. A snapshot continues the stored lineage whose rows agree with it on every shared row's birth fields (`created_at`, `started_at`, `first_at`, and a task's epic and id). A backend move that keeps ids, such as SQLite to Postgres, continues the same lineage. A rebuilt database starts a new one, so old invocations keep their own repos and tasks. Views and the dashboard join only within a lineage.
- **Each invocation counted once.** Invocation ids are random and unique, so a copy in another lineage or on another host is the same invocation. `factory_usage` and the dashboard count its newest copy.
- **Never rolled back.** A stale copy (an old file or a restored backup) cannot replace a newer row: `usage.updated_at`, the usage field rank, `epics.updated_at` and `tasks.state_changed_at` only move forward. Skipped rows are reported as `rows_stale`.
- **Token sessions stay current.** A session still present in token economics replaces its day × model rows, so re-attributed tokens are not counted twice. Sessions that disappear from the source are kept.
- **Stable host name.** The first `collect` saves this machine's name to `~/.config/prism-ledger/host`, so renaming the machine does not file its history twice. `PRISM_LEDGER_HOST` overrides it.

Rows are kept per host, so several machines can write to the same database. A ledger created by an earlier release is migrated in place on the next `collect`: existing rows become the first lineage. Upgrade prism-ledger on every machine that writes to the ledger; an older `collect` stops with an `ON CONFLICT` error against the migrated schema instead of writing duplicates.

## Local snapshots

`prism-ledger snapshot` writes consistent copies of both SQLite files to `~/.local/share/prism-ledger/backups/`, at most once per UTC day (`--force` overrides). It keeps the latest 60 for each source (`--keep`), which is about two months.

## Tests

```sh
uv run pytest    # starts a throwaway postgres:16 in Docker, or set PRISM_LEDGER_TEST_URL
```
