# prism-ledger

A durable cost and audit ledger for **100xprism-factory** and the **100xprism token-economics** dashboard.

Both tools keep their data in local SQLite files that a reinstall, `cleanup`, or a replaced token-economics generation folder can remove. prism-ledger copies them into an external Postgres database (Supabase or Neon), so spend stays auditable over the long term. The local dashboards keep working unchanged.

| Source | Default path | Override |
|---|---|---|
| Factory | `~/.local/state/100xprism-factory/factory.sqlite3` | `FACTORY_SQLITE_PATH` |
| Token economics | `~/.100xprism/token-economics/current/token-economics.sqlite3` | `TOKENS_SQLITE_PATH` |

The sources are opened **read-only** and are never modified.

## Install

You normally don't install prism-ledger yourself. Run `100xprism-factory install --database sqlite` once from your home folder; it installs or updates the latest prism-ledger and 100xprism. Then set up the database with prism-ledger:

```sh
export PATH="$HOME/.local/bin:$PATH"   # where uv puts prism-ledger; add it to your shell profile
prism-ledger collect                   # creates schema `ledger` on first run; safe to repeat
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
3. Run it once, then install the hourly job:
   ```sh
   cd prism-ledger
   uv run prism-ledger sources     # confirm both databases are found
   uv run prism-ledger collect     # creates schema `ledger` on first run
   uv run prism-ledger report
   ./launchd/install.sh            # hourly snapshot + collect
   uv run prism-ledger dashboard   # http://127.0.0.1:8766/
   ```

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

- **Where the data comes from:** with `auto` (the default) it reads the Postgres ledger when `PRISM_LEDGER_DATABASE_URL` is set, and this machine's SQLite files otherwise. If Postgres cannot be reached it falls back to the local files and says so on the page. Both sources go through the same code, so they show the same numbers.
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
| `sources` | Shows which source databases were found and the host name |
| `collect` | Copies new and changed rows to Postgres (batched; about 5 s for 900 rows over the network) |
| `snapshot [--keep 60] [--force]` | Saves a daily copy of both SQLite files |
| `report [--limit 20]` | Prints spend per task |
| `dashboard [--port 8766]` | Serves the interactive dashboard |

## Data model (schema `ledger`)

- `raw_rows`: the latest copy of every source row as JSONB, keyed by `(source, host, tbl, pk)`. Changes to the source tools' schemas never break collection.
- `raw_history`: an append-only audit trail. It gets a row whenever a source row first appears or changes.
- `session_usage`: Session tokens by day and model, taken from the token-economics summaries.
- `runs`: one row per collection, with its status and row counts.
- Views:
  - `factory_usage`: each invocation with repo, epic, task, issue, tokens and cost.
  - `spend_by_task`, `spend_by_day`, `factory_infra_costs`, `session_tokens_by_day`.

When `cost_source = 'unknown'`, `cost_usd` is **NULL, never 0**, and is counted in `unknown_cost_invocations`.

Collection is idempotent. Rerunning it only updates `last_seen`. Rows are kept per host, so several machines can write to the same database.

## Local snapshots

`prism-ledger snapshot` writes consistent copies of both SQLite files to `~/.local/share/prism-ledger/backups/`, at most once per UTC day (`--force` overrides). It keeps the latest 60 for each source (`--keep`), which is about two months.

## Tests

```sh
uv run pytest    # starts a throwaway postgres:16 in Docker, or set PRISM_LEDGER_TEST_URL
```
