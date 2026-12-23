# Factory configuration

Session providers, pair-loop, usage recording, and where Factory keeps its data. Install and update steps are in the [README](../README.md); every command is in the [runbook](RUNBOOK.md).

## Session providers and pair-loop

For an approved epic, choose one of these runs. Claude is the default.

```bash
100xprism-factory run EPIC-1 --provider codex
100xprism-factory run EPIC-1 --pair-loop
100xprism-factory run EPIC-1 --pair-loop --provider codex
```

Install Codex with `npm install -g @openai/codex`. Use a file-based `codex login` or set `CODEX_API_KEY` or `OPENAI_API_KEY`. Factory gives each Codex session a private home and applies its OS sandbox to the process and its children. Factory estimates Codex cost at standard short-context API rates for recognized models and labels it as estimated in both dashboards. The estimate uses the 30-minute rate for cache writes. Codex turns can span several requests, so the estimate uses one rate tier across the turn. [OpenAI API pricing](https://developers.openai.com/api/docs/pricing)

Factory asks the installed prism-ledger to normalize Codex tokens and price them, so both dashboards use one price table. Without prism-ledger it uses the same table as it was when Factory was released: `src/prism_factory/_prism_pricing.py` is a link to `prism-ledger/src/prism_ledger/scanner/pricing.py`, the only place to edit prices.

Pair-loop defaults to Claude coding and Codex reviewing. A Codex reviewer uses `gpt-6.2-sol` with `medium` reasoning by default. Factory reads `coder`, `reviewer`, `coder_model`, `reviewer_model`, `coder_reasoning_effort`, `reviewer_reasoning_effort` and `max_rounds` from the `pair_loop` object in `~/.100xprism/config.json`. An explicit provider selects the coder and assigns the other CLI to review. After local checks, the reviewer gets a read-only checkout of the exact commit. Findings go back to the worker before publication. The default limit is three rounds, subject to the plan's fix budget. Factory records handoffs and review evidence in its controller database and runs its usual PR and CI gates after approval.

Repeat the flags when resuming or stepping through `task start` and `task advance`, or export `FACTORY_PAIR_LOOP=1` and optionally `FACTORY_PROVIDER=codex` for the shell.

## Session and PR usage

Prism Ledger shows each Factory session, PR totals, activity totals, and sessions collected by 100xprism. Each view shows input, output, cache reads and cache writes. The Factory and 100xprism source totals are shown independently.

Both dashboards list local checks reported in Factory handoffs and GitHub CI jobs observed by the controller in separate run lists. These runs carry check status and commit information. Model sessions, including sessions tagged `testing` or `test_fix`, keep their own token and cost totals.

Factory tags worker sessions with the approved task's `activity` and tags reviewer, review-fix and test-fix sessions from the workflow. Use `activity` values such as `coding`, `testing`, `design`, `docs`, `document_reading`, and `image_generation` in the plan's task objects.

Import a measured session run outside Factory with a stable provider session ID. Omit `--pr` for work that belongs to the project or epic.

```bash
100xprism-factory usage record --session-id design-001 --provider codex \
  --activity design --model gpt-6.2-sol --pr 42 --stdin <<'JSON'
{"usage":{"input_tokens":1200,"output_tokens":300,"cache_read_tokens":500},
 "activities":{"document_reading":{"input_tokens":250}}}
JSON
```

Supply `usage.cost_usd` for provider-reported cost or use `--cost-source estimated` for a supplied estimate. An image or tool run with a measured dollar amount can be recorded with a cost-only receipt. For an existing completed Factory invocation, `100xprism-factory usage breakdown INV-ID --stdin` accepts a JSON map of measured activities to token or cost fields. Measured portions and the unallocated remainder add up to the session total.

## Managed Postgres on macOS

Install Factory with its Postgres extra before running setup:

```bash
cd ~
uv tool install --upgrade '100xprism-factory[postgres]'
export PATH="$HOME/.local/bin:$PATH"
100xprism-factory install --database postgres
```

Keep `[postgres]` in the package spec when upgrading. If you see `postgres_driver_missing`, follow the error's `uv` command to restore the driver at your installed Factory version. For a persistent PATH update, run `uv tool update-shell` and open a new terminal.

Factory's managed Postgres and prism-ledger's optional Postgres database serve different purposes. prism-ledger reads Factory from whichever database Factory is configured to use, so after a switch to Postgres it collects the Postgres data and ignores the SQLite file left behind. The integrated dashboard shows the ledger plus this machine's live Factory and token data, merged exactly as the next collection will store them, so nothing is counted twice.

## Dashboard and Codex setup

`100xprism-factory dashboard --open` reopens an existing integrated dashboard. To start a separate instance or work around a port occupied by another app, use `100xprism-factory dashboard --port 8767 --open`.

For Codex sessions or the default Claude–Codex pair loop, run `npm install -g @openai/codex` and `codex login`. Check `command -v codex` in the shell that launches Factory if the installer reports Codex as missing.

## Where usage history lives

| Choice | Set it up | Use it for |
|---|---|---|
| This machine only | `100xprism-factory install --local` | One laptop |
| A central portal | `100xprism-factory install --portal https://<portal>` | Several machines or a team. Machines hold no database password. [Guide](portal-connect.md) |
| Your own Postgres | `PRISM_LEDGER_DATABASE_URL`, below | One person who wants direct database access |

`--local` and `--portal` need Factory 0.6.0 or later. Usage is collected on the machine first in every case. The answer is saved in `~/.local/state/100xprism-factory/usage-history.json`; pass the other option to change it. A connected machine keeps uploading until you run `prism-ledger logout`.

## Remote data on Supabase (optional)

There are two separate settings, and you can use either one or both:

- **Factory's own database on Supabase**, in place of local SQLite. Install with the PostgreSQL driver, then point `install` at the server:
  ```bash
  cd ~
  uv tool install --upgrade '100xprism-factory[postgres]'   # or: pipx install '100xprism-factory[postgres]'
  export FACTORY_DATABASE_URL='postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require'
  100xprism-factory install --database postgres
  ```
  Put the `export FACTORY_DATABASE_URL=…` line in your shell profile so later commands use it too. Without `FACTORY_DATABASE_URL`, `--database postgres` starts a local Postgres in Docker.
- **Long-term history on Supabase**, through prism-ledger. Factory keeps SQLite, and prism-ledger copies Factory and token usage into Supabase:
  ```bash
  mkdir -p ~/.config/prism-ledger
  echo 'PRISM_LEDGER_DATABASE_URL=postgresql://…' > ~/.config/prism-ledger/.env
  chmod 600 ~/.config/prism-ledger/.env
  prism-ledger collect                  # creates schema `ledger` on first run
  prism-ledger service install          # adds collection every 5 minutes to the background jobs
  ```
  If Factory itself uses an external Postgres, also add `FACTORY_DATABASE_URL=…` to that `.env` file so the collection job can read Factory's data.

For either one, use Supabase's **Session pooler** URL (Supabase > Connect > Session pooler). The direct `db.<ref>.supabase.co` host only works on IPv6 networks. URL-encode `@`, `:` or `/` in the password; for example, write `@` as `%40`.

## Use it in Claude Code

```text
/factory Show whether card payments are available on the checkout page
/factory EPIC-42
/factory TASK-107
```

A feature description starts intake and produces a plan for approval. An epic ID loads the epic, its approval state, and its tasks. A task ID loads the task and its parent requirements. Enter an ID by itself. The skill asks for clarification if an ID is malformed, missing from the current repo, or followed by more text, such as `TASK-107 continue`.

## From plan to release

The skill covers intake and the draft plan. The rest of the lifecycle runs from the CLI. `EPIC-1` stands for your epic's ID.

| Step | Command |
|---|---|
| Open the plan PR for a human to review and merge | `100xprism-factory plan publish EPIC-1 --repo .` |
| Verify the merged plan and create one issue per task | `100xprism-factory plan sync EPIC-1 --repo .` |
| Run workers, reviews, and gates until every task is verified | `100xprism-factory run EPIC-1 --repo .` |
| See all work, spend and session tokens in one page | `100xprism-factory dashboard --open` (served by prism-ledger, from Supabase when configured, else this machine's data) |
| Watch one epic live in the browser, or as JSON | `100xprism-factory dashboard EPIC-1 --repo .` or `100xprism-factory status EPIC-1 --repo .` |
| Deploy the verified epic to staging and check it | `100xprism-factory release stage EPIC-1 --repo . --policy policy.json` |
| Remove worktrees after a verified release | `100xprism-factory cleanup EPIC-1 --repo .` |

On a Mac with iTerm2, `run` opens an iTerm2 window for each worker and reviewer session and closes it when the session ends (`--launcher auto`). Elsewhere, or with `--launcher headless` or `FACTORY_LAUNCHER=headless`, sessions run without a window. Each session's token usage and cost are recorded when it exits.

Workers authenticate with `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) or `ANTHROPIC_API_KEY`. The [runbook](RUNBOOK.md) explains each step, the owner controls (`task pause`, `resume`, `retry`, `cancel`, `merge-mode`), who merges a green PR, and the recovery drill.
