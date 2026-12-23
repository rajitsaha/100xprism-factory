# Changelog

All notable changes to 100xPrism Factory are recorded here. Versions follow [semantic versioning](https://semver.org/). The newest release section must match the package version.

## [Unreleased]

## [0.6.1] - 2026-12-23

### Changed

- Factory prices usage with prism-ledger's table only. `_prism_pricing.py` is now a link to it instead of a copy of 100xprism's, so there is one place to edit prices, and `scripts/sync_prism_pricing.py` is gone. Factory no longer asks an older `100xprism usage-economics`; without prism-ledger it uses the table it was built with.

### Fixed

- The managed Postgres container starts again after a reboot (`restart: unless-stopped`). It stayed stopped, so Factory and prism-ledger's collection failed until someone started it. Run `100xprism-factory install` once to apply this; the data volume is kept.
- The README and guides say that usage is uploaded every 5 minutes, not every hour, and the runbook installs collection with `prism-ledger service install`.
- The overview says which skills and hooks a worker uses: those committed to the repository, not the ones in your `~/.claude`.

### Released separately (prism-ledger 0.5.0)

- `prism-ledger run-cost`, `tokens` and `value` report the cost of a 100xprism pair-loop run, tokens per AI tool, and what a directory shipped. 100xprism asks for these instead of keeping its own copy of the scanner, the price table and the dashboard.
- The README shows how to use the dashboard and the report commands, and how history moves over from 100xPrism 3.5 and 3.6.
- `prism-ledger scan --wait` scans after a scan already in progress instead of leaving the work to it.

### Released separately (prism-ledger 0.4.3)

- The epic page shows how long each task has been running, waiting, failed, or stopped, in the graph, the list, and the details panel. Sessions and CI that last more than 30 minutes are marked slow.
- The epic page and the Work list show when something last happened in an epic. They showed when its plan last changed, so a busy epic looked stale.
- Machines upload to the portal (or collect into Postgres) every 5 minutes instead of every hour, so it keeps up with running work. Run `prism-ledger service install` after updating to switch. The daily backup is now daily on machines whose Factory uses Postgres too; there it was written on every run.
- Opening a task on the epic page lists what happened step by step, with how long each step took: sessions, local checks, reviews, CI runs, waits, and the merge. For this, collection now also uploads the result (not the detail or link) of reviews, required CI, merges, and checks after merge; update prism-ledger on each machine to see them in the portal.

### Released separately (prism-ledger 0.4.2)

- The portal's forms work in browsers: two-step sign-in, password sign-in, sign-up, password reset, and sign-out. The pages' `no-referrer` policy made browsers send `Origin: null`, which the portal refuses, so a correct code led back to the sign-in page. Signing out now also ends the session on the server.
- The portal answers faster: it runs in the region next to its database (`regions` in `vercel.json`), reuses database connections between requests, and lets Vercel's edge cache its scripts and styles.

## [0.6.0] - 2026-12-18

### Added

- `100xprism-factory install` asks once, at a terminal, whether to keep AI usage history on this machine only or in a central prism-ledger portal too. With a portal, usage is collected locally first; after you sign in, what was collected is uploaded and hourly uploads start. A skipped or declined sign-in does not fail the install: usage stays on the machine, and running `install` again resumes. `--local` and `--portal URL` answer without asking, and `--device-code` signs in from a machine without a browser. Agents and scripts are never asked.

### Documentation

- `docs/portal-connect.md`: connect machines, invite people, and fix or disconnect a machine. The READMEs, runbook, configuration, design, overview, and troubleshooting docs link to it, and the configuration guide compares the places usage history can live. The prism-ledger README no longer says hourly uploads start after `login`; they need `prism-ledger service install` too.
- The Factory and prism-ledger READMEs are now short guides to prerequisites, install, update, uninstall, and troubleshooting. The longer material moved to `docs/OVERVIEW.md` (why and how Factory works), `docs/CONFIGURATION.md` (providers, pair-loop, usage recording, Postgres and Supabase), `docs/TROUBLESHOOTING.md` (every error code with its fix), and `prism-ledger/docs/DESIGN.md`. README links are absolute, so they work on PyPI and npm.

### Released separately (prism-ledger 0.4.1)

- The portal's Vercel project deploys as a working app. The entrypoint moved to `api/index.py` with a rewrite of every path to it; a root `app.py` is not detected for a Starlette app, so the project built as an empty static site, and `vercel.json`'s function setting for `app.py` was rejected.
- The portal's two-step sign-in page shows the authenticator QR code; Supabase returns bare SVG, which the page used as an image address. Reloading the page or mistyping a code during setup now starts a new setup instead of saying the session ended.
- The portal's Connect page lists every step: install prism-ledger, connect, and turn on hourly uploads.

## [0.5.0] - 2026-12-17

### Added

- Factory records the Claude Code or Codex session that drives it. When a session runs a command that changes Factory's state (`run`, `task start`/`advance`/`retry`/`accept` and the like, `plan`, `release`), Factory notes the session, the day and the epic, using the `CLAUDE_CODE_SESSION_ID` or `CODEX_THREAD_ID` the agent sets. Read-only commands and Factory's own workers are never recorded, and recording never fails a command. Database migration: SQLite 0011, Postgres 0006.
- `100xprism-factory usage orchestration` fills in orchestration from before Factory recorded it, using this machine's Claude Code and Codex transcripts. Only commands Factory answered with success count, for repos it knows; `--dry-run` previews and `--since` limits the days. Repeating it changes nothing, and it never lowers a recorded count.

### Fixed

- A retry that starts from a commit its predecessor handed off but Factory never published now publishes that commit, instead of leaving the task in `reviewing` forever. Factory compares a head with the task's original base, not the retry's starting point. In pair-loop mode, such an inherited commit is reviewed first; a round that answers review findings with no change is still blocked. (#108)
- A worker handoff that lists a `human_review` check (for example as `pending`) no longer blocks publishing. Only the owner can record those checks with `task accept`, so Factory ignores a worker's entry for one, and also ignores such entries already stored as failed local checks: a task blocked this way publishes after `task retry`, even when the worker hands off the same commit. A task whose acceptance checks are all `human_review` can publish after a successful handoff. (#123)
- `100xprism-factory dashboard` passes Factory's Postgres URL to prism-ledger when Factory uses Postgres, so the integrated dashboard shows current Factory data.

### Changed

- `100xprism-factory install` runs `prism-ledger service install` after updating prism-ledger, so the scanner and dashboard run in the background, restart on the new code, and start again at login. Set `FACTORY_LEDGER_SERVICE=off` to skip it.
- Factory prices usage with `prism-ledger price`, and falls back to `100xprism usage-economics` and then its own price table.

### Released separately (prism-ledger 0.4.0)

- The dashboard shows orchestration: the session that drove Factory, priced at API list prices on the days it ran Factory commands, appears as each epic's Orchestration and as an Orchestrator series in Factory spend per day. It moves out of AI sessions, so nothing is counted twice.
- The dashboard explains itself. Every figure and colour has an ⓘ that says how it is calculated. The Overview leads with Total spend, then Factory and AI sessions. The Work page has a key for its progress colours and a red segment for failed tasks, and its columns add up to each epic's tasks. Epic descriptions and task cards show their full text, and the header uses the 100xPrism logo.
- prism-ledger collects from the database Factory is configured to use (SQLite or Postgres), never a file left behind by a backend switch.
- prism-ledger keeps the Supabase ledger exact: rows from a rebuilt Factory database get their own lineage instead of overwriting history, each invocation is counted once, a stale copy cannot roll a row back, and token sessions replace their stale day rows. Existing ledgers migrate in place on the next `collect`; upgrade every machine that writes to the ledger.
- The dashboard adds this machine's live data exactly as the next collection would store it.
- The prism-ledger dashboard on port 8766 now includes everything from 100xprism's dashboard on port 8787 (spend by model and day, sessions, skills, context, recommendations, search), and shows each epic's task graph with the same statuses as Factory's epic page. Collection uploads only each plan's task ids and dependencies.
- prism-ledger 0.4.0 adds the hosted portal: a shared dashboard on Vercel with Google or email sign-in, member approval, admins who need two-factor sign-in to view everyone (each view recorded), and per-member isolation enforced by Postgres row-level security. Machines connect with `prism-ledger login --portal URL` and upload with an upload-only token (`push`; the hourly job runs `sync`). `prism-ledger migrate` now creates and upgrades the schema (`collect` no longer does), and assigns existing rows to the first admin once they sign in; it also removes file paths and session ids already stored. See `docs/portal-deploy.md`.
- prism-ledger is the one place for scanning and the dashboard. `prism-ledger scan` parses Claude Code, Codex, Cursor, Pi and Antigravity logs incrementally (moved from 100xprism, with its counting fixes), and imports 100xprism's database once so history from deleted transcripts is kept. `prism-ledger service install|restart|status|remove` manages the background scanner, the dashboard daemon on port 8766, and hourly collection; restart touches only prism-ledger dashboards. `prism-ledger price` prices usage from the same table.

## [0.4.1] - 2026-12-16

### Fixed

- Factory's missing PostgreSQL driver error includes a version-pinned uv repair command. The macOS setup guide covers the PostgreSQL extra, dashboard port conflicts, and Codex sign-in.

### Released separately

- prism-ledger 0.3.1 reopens an existing integrated dashboard on the same port and suggests a different port when another app is listening.

## [0.4.0] - 2026-12-16

### Added

- Run Factory workers and reviewers with Codex or Claude. Pair-loop mode uses the other provider for an independent review before publishing.
- Track tokens and cost by model session, pull request, and activity. Codex estimates use the shared 100xprism pricing catalog.
- Show local test runs and GitHub CI jobs separately from model usage in the Factory dashboard.

### Released separately

- prism-ledger 0.3.0: show model usage by session, pull request, and activity, including separate GitHub CI and local test run lists. Published from `prism-ledger-v0.3.0`.

## [0.3.0] - 2026-12-16

### Added

- `100xprism-factory install` installs or updates the companion tools: 100xprism (`npm install -g 100xprism@latest`, then `100xprism install --no-open`) and prism-ledger (`uv tool install --upgrade prism-ledger`, or pipx). Each is reported under `companions` with a fix when it fails; none can fail the install. `--no-companions` skips them.
- `100xprism-factory dashboard` with no epic opens the integrated dashboard: Factory work by epic and task state, spend by day, model and task, and Claude session tokens, in one page.
- prism-ledger 0.2.0: the dashboard reads this machine's SQLite files when no Postgres URL is set, and falls back to them when Postgres is unreachable. A new Factory work panel shows every epic's tasks by state. `prism-ledger --version`, `dashboard --open` and `--source`. prism-ledger is published to PyPI from `prism-ledger-v*` tags, and CI runs its tests.

### Released separately

- prism-ledger 0.1.1 (`prism-ledger-v0.1.1`): `collect` retries connection failures and points to the Supabase Session pooler when the IPv6-only direct host is unreachable.

## [0.2.0] - 2026-12-16

### Fixed

- prism-ledger: `collect` retries connection failures with backoff and a connect timeout, and says to use the Supabase Session pooler when the IPv6-only direct host is unreachable.

### Added

- `100xprism-factory install` reports whether `git`, `gh`, and `claude` are installed on a fresh laptop, with a fix for each one that is missing (#83).
- `100xprism-factory install` now reports whether `100xprism-factory` itself is on `PATH`, with the fix for how it was installed: `uv tool update-shell`, `pipx ensurepath`, the exact `export PATH=…` line for a pip or venv script folder, or `npm install -g` after `npx`. The `/factory` skill calls the CLI by name.
- `prism-ledger/` (released separately as `prism-ledger-v0.1.0`): copies Factory and 100xprism token-economics usage into an external Postgres database (Supabase or Neon), with an append-only audit trail, daily SQLite snapshots, an hourly launchd job, and an interactive dashboard (`prism-ledger dashboard`) showing spend by day, model and task. Unknown costs stay NULL, never zero.

### Documentation

- The README and design describe the default iTerm2 window per session and how session usage is recorded.

## [0.1.3] - 2026-12-07

### Changed

- `run` and `task start|run` default to `--launcher auto`: on a Mac with iTerm2, each worker and reviewer session opens in its own iTerm2 window, which Factory closes when the session ends; elsewhere sessions run headless. `FACTORY_LAUNCHER=headless|iterm` changes what `auto` picks.

### Fixed

- Token usage and cost are recorded for sessions that hand off. Factory used to stop a session seconds after accepting its handoff, before Claude Code printed the final `result` line with its usage, so about one session in four recorded no tokens. A handed-off session now gets up to 90 seconds to exit by itself (`session.awaiting_exit`) without holding up the run. A session stopped before that line still records its exact input and cache tokens from `session.log` (`usage.partial`).

## [0.1.2] - 2026-12-06

### Security

- A CI log excerpt in a worker's fix brief can no longer close its fence and inject text into the brief. Every run of three or more tildes or backticks in the log is cut to two (the old filter turned `~~~~~` back into a closing `~~~~`).
- An owner's `task accept --fail` now stands until the owner records a pass. A worker's later `local_check` pass for the same check and head no longer overrides it.

### Fixed

- The release workflow's npm job asks PyPI again on every retry (`UV_NO_CACHE=1`). It used to cache PyPI's first "no such version" answer, which failed the 0.1.1 npm publish until the job was re-run.

## [0.1.1] - 2026-12-06

### Added

- `python -m prism_factory` runs the CLI.
- PyPI project metadata: SPDX license with the license file, author, keywords, classifiers, and links to the runbook, changelog, and issues.
- `CHANGELOG.md` and `RELEASING.md`, which covers registry setup, cutting a release, and recovering from a failed publish.
- `run --session-minutes N` (5 to 480, default 60) sets the limit for each worker or reviewer session.

### Fixed

- Workers can run `npm ci`, `uv sync`, and other package installs: sessions get npm, yarn, uv, pip, Go, and `XDG_CACHE_HOME` caches in a writable directory.
- A CI fix brief carries the end of each failed Actions job log (redacted), and an owner retry carries the open review findings and the PR head's CI state.
- A task blocked by a worker's `blocked` or `failed` handoff records `worker_blocked` or `worker_failed` with the worker's blockers.
- Ctrl-C during `run` prints `run_stopped` and the task states instead of a traceback.
- Plans enforce the acceptance catalog, and revising a plan invalidates earlier verification.

## [0.1.0] - 2026-12-05

First public release: `100xprism-factory` on PyPI and npm, and an image at `ghcr.io/rajitsaha/100xprism-factory`.

### Added

- `/factory` Claude Code skill and the `100xprism-factory` CLI: intake for a feature request, `EPIC-<n>`, or `TASK-<n>`, with JSON results and stable exit codes.
- Draft plans with immutable revisions, plan PR publishing, and issue reconciliation after a human merges the plan.
- Claude workers in sandboxed Git worktrees (Seatbelt on macOS, bubblewrap on Linux) with durable handoffs, independent review of the exact PR head, CI repair, and conflict retries.
- Merge decisions per task (`human`, `auto`, or `decide`), owner controls, a dependency-aware scheduler with a parallelism limit, and restart reconciliation.
- Live loopback dashboard with token-authenticated access, event replay, and AI spend per PR, feature, and product.
- Release flow: baseline, protected staging through the Docker provider, a breach-and-recovery drill with alert receipts, and cleanup after a verified release.
- SQLite by default with no server needed; optional PostgreSQL through `FACTORY_DATABASE_URL` or a Factory-managed Compose service.
- Distribution: PyPI wheel and sdist, an npm launcher that runs the matching PyPI version through `uvx` or `pipx run`, a CLI image on GHCR, and a tag-driven release workflow.
