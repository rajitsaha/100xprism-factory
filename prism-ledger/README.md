# prism-ledger

A durable cost and audit ledger for **100xprism-factory** and the **100xprism token-economics** dashboard.

Both tools keep their data in local SQLite files that a reinstall, `cleanup`, or a replaced token-economics generation folder can remove. prism-ledger copies them into an external Postgres database (Supabase or Neon), so spend stays auditable over the long term. The local dashboards keep working unchanged.

| Source | Default path | Override |
|---|---|---|
| Factory | `~/.local/state/100xprism-factory/factory.sqlite3` | `FACTORY_SQLITE_PATH` |
| Token economics | `~/.100xprism/token-economics/current/token-economics.sqlite3` | `TOKENS_SQLITE_PATH` |

The sources are opened **read-only** and are never modified.

## Setup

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
   ```

## Data model (schema `ledger`)

- `raw_rows`: the latest copy of every source row as JSONB, keyed by `(source, host, tbl, pk)`. Changes to the source tools' schemas never break collection.
- `raw_history`: an append-only audit trail. It gets a row whenever a source row first appears or changes.
- `session_usage`: Claude session tokens by day and model, taken from the token-economics summaries.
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
