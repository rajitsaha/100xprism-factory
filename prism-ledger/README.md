# prism-ledger

A durable cost and audit ledger for **100xprism-factory** and the **100xprism token-economics** dashboard.

Both tools keep their data in local SQLite files that a reinstall, `cleanup`, or a replaced token-economics generation folder can remove. prism-ledger copies them into an external Postgres database (Supabase or Neon), so spend stays auditable over the long term. The local dashboards keep working unchanged.

| Source | Where it is read from | Override |
|---|---|---|
| Factory | The database Factory is configured to use: `~/.local/state/100xprism-factory/factory.sqlite3`, or its Postgres when `backend.json` there says so (managed Docker Postgres, or `FACTORY_DATABASE_URL`) | `FACTORY_SQLITE_PATH`, `PRISM_LEDGER_FACTORY_DATABASE_URL` |
| Token economics | `~/.100xprism/token-economics/current/token-economics.sqlite3` | `TOKENS_SQLITE_PATH` |

The sources are opened **read-only** and are never modified. When Factory uses Postgres, a SQLite file left behind by the switch is never collected. If Factory uses an external Postgres, add `FACTORY_DATABASE_URL=…` to `~/.config/prism-ledger/.env` so the hourly job can reach it; `collect` stops with that hint rather than read the wrong database.

## Install

You normally don't install prism-ledger yourself. Run `100xprism-factory install --database sqlite` once from your home folder; it installs or updates the latest prism-ledger and 100xprism. Then set up the database with prism-ledger:

```sh
export PATH="$HOME/.local/bin:$PATH"   # where uv puts prism-ledger; add it to your shell profile
prism-ledger collect                   # creates schema `ledger` on first run; safe to repeat
prism-ledger schedule                  # collect every hour in the background (macOS; prints a cron line elsewhere)
```

To install it on its own:

```sh
uv tool install prism-ledger      # or: pipx install prism-ledger
prism-ledger dashboard --open     # works right away from this machine's data, no database needed
```

## Setup (optional: keep history in Postgres)

1. Create a free Supabase or Neon project and copy its Postgres connection string (`sslmode=require`).
2. Save the connection string:
   ```sh
   mkdir -p ~/.config/prism-ledger
   echo 'PRISM_LEDGER_DATABASE_URL=postgresql://…' > ~/.config/prism-ledger/.env
   chmod 600 ~/.config/prism-ledger/.env
   ```
3. Run it once, then turn on the hourly job:
   ```sh
   prism-ledger sources     # confirm which Factory database and token file are read
   prism-ledger collect     # creates schema `ledger` on first run
   prism-ledger schedule    # hourly snapshot + collect (LaunchAgent com.100xprism.prism-ledger)
   prism-ledger dashboard   # http://127.0.0.1:8766/
   ```
   From a source checkout, `./launchd/install.sh` installs the same job using `uv run`; `prism-ledger schedule --remove` stops it.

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

## Dashboard

`prism-ledger dashboard [--port 8766] [--open] [--source auto|postgres|local]` serves one read-only page on `127.0.0.1` for Factory work, spend and session tokens. `100xprism-factory dashboard` with no epic opens the same page. It refreshes every minute.

- **Where the data comes from:** with `auto` (the default) it reads the Postgres ledger when `PRISM_LEDGER_DATABASE_URL` is set, and adds this machine's live Factory and token data exactly as the next `collect` will store them, so the page is current between hourly runs without counting anything twice. Without a ledger URL it reads this machine's data only. If Postgres cannot be reached it falls back to the local data and says so on the page. `--source postgres` shows the ledger alone. Every source goes through the same code, so they show the same numbers.
- **Factory work:** every epic with its tasks by state (done, open, stopped) and a progress bar.

- **Totals:** known spend, sessions with unknown cost, sessions and tasks, tokens, agent time, and cost per task.
- **Factory spend per day:** stacked by worker and reviewer, with a hover breakdown and a table view.
- **Session usage** by invocation, PR, activity, and 100xprism session. The table shows input, output, cache reads, cache writes, and reported or estimated cost.
- **Spend by model**, and **Session tokens per day**. Switch between Factory sessions (including Claude and Codex workers and reviewers) and 100xprism token economics. The chart keeps these sources separate to avoid counting the same session twice.
- **Spend by task:** sortable and searchable, with links to each GitHub issue and PR.
- Filters for 7, 30 or 90 days or all time, and by repository. Light and dark themes.

## Commands

| Command | What it does |
|---|---|
| `sources` | Shows which Factory database and token file are read, and the host name |
| `collect` | Copies new and changed rows to Postgres (batched; about 5 s for 900 rows over the network) |
| `schedule [--remove]` | Runs `snapshot` and `collect` every hour (macOS LaunchAgent; prints a cron line elsewhere) |
| `snapshot [--keep 60] [--force]` | Saves a daily copy of both SQLite files |
| `report [--limit 20]` | Prints spend per task |
| `dashboard [--port 8766]` | Serves the interactive dashboard |

## Data model (schema `ledger`)

- `raw_rows`: the latest copy of every source row as JSONB, keyed by `(source, host, lineage, tbl, pk)`. Changes to the source tools' schemas never break collection.
- `raw_history`: an append-only audit trail. It gets a row whenever a source row first appears or changes.
- `session_usage`: Session tokens by day and model, taken from the token-economics summaries.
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
