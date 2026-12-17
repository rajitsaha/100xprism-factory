<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/logo-dark.svg">
    <img src="docs/brand/logo-light.svg" alt="100xPrism Factory" width="360">
  </picture>
</p>

# 100xPrism Factory

A design for how engineering teams can adopt AI-assisted delivery, and a CLI that implements it. Start with a feature request in Claude Code, turn it into an approved plan, and follow the work through review, CI, and release evidence.

**Current release: 0.3.0**, on [PyPI](https://pypi.org/project/100xprism-factory/), [npm](https://www.npmjs.com/package/100xprism-factory), and [GHCR](https://github.com/rajitsaha/100xprism-factory/pkgs/container/100xprism-factory). It ships the `100xprism-factory` CLI and the `/factory` Claude Code skill. [Install it](#setup-and-first-run), or see [what changed](CHANGELOG.md).

**Read the story:** [Why I Built 100xPrism Factory: From Vibe Coding to an AI Software Factory](https://medium.com/@saha.rajit/why-i-built-100xprism-factory-from-vibe-coding-to-an-ai-software-factory-36e1a238ae51) explains the problem, the design, and why each task and review runs in its own Claude session.

## Why this repository exists

When engineers start using coding agents, they can each develop a different way to write specs, run tests, and ask for review. That makes it hard for a team to tell whether AI helped ship the feature sooner or moved the work into review and rework. This repo demonstrates a shared workflow that starts with a product outcome and ends with evidence that the change is ready to ship and healthy after release.

The leadership question is how to make that workflow easy for many engineers to adopt and how to measure its effect on delivery. Start with one feature and one repository. Measure time to an approved plan, time waiting for review or CI, rework, and time to a healthy release. Compare those measures with a baseline before drawing conclusions about team velocity.

## From individual productivity to organizational engineering productivity

![Conceptual AI-assisted engineering lifecycle showing human-approved plans, orchestration, parallel API and UI workers, independent review and feedback loops, PR and CI gates, integration testing, release verification and measurable outcomes](docs/diagrams/00-engineering-productivity.svg)

*A conceptual view of how engineering teams can adopt coding agents as a shared development practice while maintaining human judgment, engineering discipline and accountability. The diagram illustrates the intended workflow, not a claim of validated enterprise productivity.*

## Who this is for

- **Engineering leaders and platform teams** designing a common way for teams to use coding agents while keeping their existing repository policies and CI.
- **Product managers and tech leads** who need to turn a feature request into scope, acceptance criteria, and a plan the team can approve.
- **Engineers, reviewers, and release owners** who want to see who owns each decision, which checks apply, and what happens when a gate fails.

## What is AI-DLC?

The **AI-driven development life cycle (AI-DLC)** is a way for people and AI to work together through planning, construction, and operations. AI helps clarify requests, drafts plans and tests, and carries the agreed context into implementation and release. People supply product and technical judgment and approve consequential decisions. Requirements, design choices, and test evidence live in shared project artifacts so the next session can pick up the work. [AI-DLC methodology](https://aws.amazon.com/blogs/devops/ai-driven-development-life-cycle/)

![AI development lifecycle from intake and plan review through build, merge, release, monitoring, and recovery](docs/diagrams/01-ai-development-lifecycle.png)

| Phase | Example |
|---|---|
| **Inception** | A product manager asks to show whether checkout supports card payments. The team agrees when the status appears, how keyboard and screen-reader users get the same information, and what is in scope. The approved plan records those criteria. |
| **Construction** | Claude workers implement the payment status and verify its behavior in separate worktrees. A reviewer checks the exact PR head, and CI runs the required checks on the merge candidate. |
| **Operations** | The release workflow checks the built artifact in staging, monitors it after rollout, and verifies that recovery restored the baseline if health fails. A breach becomes a remediation task with its own evidence. |

## What is an AI software factory?

An **AI software factory** is the tooling that makes this lifecycle repeatable in a repository. In this design, the team starts in Claude Code. A Claude supervisor proposes the plan and coordinates decisions. The Factory controller schedules tasks, applies repository policy, and records state. Claude workers and independent reviewers run in separate sessions with the team's approved 100xPrism skills, hooks, and workflows.

![Factory loops for plan review, code review, and release recovery](docs/diagrams/02-factory-loops.png)

The dashboard design follows three loops.

- **Plan review.** Turn the request into requirements and tasks. Pair-loop review sends unresolved findings back to the planner. A human approves the resulting plan PR before implementation.
- **Code review.** Each worker uses a task branch and worktree. Its handoff records the current commit, test results, PR, and remaining work. Each Claude session publishes to its own inbox, so parallel tasks and retries keep separate files. After a successful handoff, the controller saves it, exits the task's Claude session, and closes any terminal it started for that task. This frees the live session and local resources. When the worktree is removed, Factory deletes its worktree-named handoff file and retains the saved task record. A changed PR head needs fresh review.
- **Release and recovery.** Required CI checks decide whether a reviewed change can merge. Regression runs on the actual merged commit. Staging then checks the artifact that would be promoted. Health monitoring can stop a rollout, trigger approved rollback, and verify recovery.

For checkout, a requirement ID can link the status-mapping unit test, the end-to-end checkout test, and the UI and accessibility review. The repo policy also specifies coverage and security checks, plus a performance test when the change warrants one. The dashboard should show which evidence cleared each gate and why a missing, failing, or stale check stopped progress.

### One Factory task

![One task follows a Claude worktree, local tests, a PR, independent review, and human merge. Solid paths show behavior from the earlier preview. Dashed paths show additions planned for the rebuild.](docs/diagrams/05-one-factory-task.png)

- **Earlier preview.** A Claude worker implemented and tested in its own worktree, opened a PR, and handed off the commit SHA. An independent reviewer could request fixes. The controller checked that approval matched the current head and waited for a human merge by default.
- **Now built.** Factory sends a failed CI result back to the worker, reruns CI on the new merge candidate, and requires fresh review for a changed head. Once review and CI are green, Factory merges low-risk heads itself and leaves the rest for a human, with its reasons (per-task `auto`, `human`, or `decide`). After the merge, Factory passes the merged SHA and verification evidence to the epic release workflow.

### Several tasks in one epic

![The checkout API and UI tasks run in parallel. Both must merge before the end-to-end task starts. The planned epic release follows merged-commit regression.](docs/diagrams/06-parallel-epic-tasks.png)

For checkout, **A** implements the API and **B** builds the UI against the agreed API contract. They can run at the same time because their worktrees and files are separate. **C** adds the end-to-end test after both PRs merge. The scheduler starts a task only after every task it depends on is verified, and runs at most `max_parallel` workers at once. The epic release (`release stage`) refuses to start while any task that has not been cancelled is unverified. It then deploys one image built from the pinned merged revision to staging and checks its health.

## How the pieces fit together

AI-DLC describes how the team develops and delivers software. The Factory coordinates that work across sessions and GitHub. Inside each session, a coding agent uses a model, a harness, context, and tools to complete its assignment.

| Concept | What it does in the Factory |
|---|---|
| **Model** | Claude interprets the brief, proposes changes, and decides which available tools to call. Factory can configure different models for planning, implementation, and review. |
| **Harness** | Claude Code runs the session around the model. It supplies context, executes tool calls, applies permissions and hooks, and returns results to the model. |
| **Coding agent** | A running session with an assignment, a model, and access to specified tools. A worker implements a task in its worktree. A separate reviewer evaluates the resulting change against the same requirements. |
| **Tools and MCP** | Git, file search, test runners, and GitHub provide actions and evidence. The Model Context Protocol (MCP) can connect a session to an approved source such as an issue tracker or design system. |
| **Context engineering** | Decide what each role sees and when. A worker gets the approved requirement, relevant files, repo rules, and acceptance checks. A reviewer gets the requirement, diff, and test evidence. A resumed session gets the last checkpoint and next action. |
| **Retrieval-augmented generation (RAG)** | Find relevant information and include it in the model's context. A worker can look up an API contract or design decision before editing. For this demo, start with pinned files and repo search. An indexed retriever can help later if the relevant material spans many repos or systems. |
| **Loop engineering** | Define what repeats, what counts as success, and when to stop. Here that means implementing a change, checking it, reviewing the exact commit, fixing blocking findings, and repeating within a limit before handing the decision to a human. |

Context engineering prepares the information a session needs. Retrieval is one way to supply that information. The harness runs the session, and the Factory applies the rules that span sessions, such as verifying a handoff, releasing a dependent task, or waiting for CI on a new commit. [Context engineering](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents) · [Agent harnesses](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents) · [RAG paper](https://arxiv.org/abs/2005.11401)

**Checkout example.** The worker receives the approved card-payment requirement and its test IDs. Claude Code lets it find the checkout contract, edit the worktree, and run tests. An independent review sends a missing keyboard interaction back to the worker. After a fix, the Factory records the new commit and waits for a fresh review and CI results. When the task hands off, the dashboard can show the requirement, commits, review rounds, and evidence that cleared the gate. [Agent feedback loops](https://www.anthropic.com/research/building-effective-agents)

## What does it cost to ship with AI?

The Factory should show **AI spend per PR, per feature, and per product** alongside delivery time and quality. Include planning, implementation, review, and retries. A rejected attempt still consumes resources. Factory keeps a history for each worktree in local SQLite, including the task context, session and review timing, token usage, and known cost. Token counts and cost come from the final usage report Claude Code prints when a session exits; Factory lets a session that has handed off finish so that report is written. The dashboard can show that history after the worktree is cleaned up.

| Level | What to count |
|---|---|
| **PR** | Model spend attributable to that PR, including implementation, review, and rework. |
| **Feature or epic** | Its PR spend plus shared planning, failed attempts that never reached a PR, and any model-assisted release or recovery work. |
| **Product** | Feature spend plus product-wide work such as maintenance, incidents, and shared tooling, over a stated period. |

**Example.** If two checkout PRs cost $4.50 and $3.00, and shared planning and a discarded attempt cost $2.50, the feature used **$10.00 in AI model spend**. Add shared costs once. Show CI and infrastructure costs separately when available, and label projected or unmetered spend clearly. The [cost accounting design](docs/ARCHITECTURE.md#cost-accounting) defines how those totals roll up.

**Orchestration counts too.** Factory's controller is code and spends nothing, but the Claude Code or Codex session you drive it from does. Factory records that session, the day and the epic whenever it runs a command that changes Factory's state (`run`, `task retry`, `plan publish` and the like), and `100xprism-factory usage orchestration` fills in earlier days from the transcripts on your machine. The dashboard prices those session-days at API list prices as each epic's orchestration, next to its workers and reviewers.

**Keep the history beyond this laptop.** Factory's database and the AI tool logs live on one machine, and Claude Code deletes its transcripts after 30 days. [prism-ledger](prism-ledger/README.md) is the one place for all of it: it scans Claude Code, Codex, Cursor, Pi and Antigravity logs every minute, and copies Factory's data and those sessions into an external Postgres database (Supabase or Neon) every hour, with an append-only audit trail and daily local snapshots. `prism-ledger dashboard` shows spend by day, model and task, linked to each issue and PR. Unknown costs stay unknown, never $0.

## Setup and first run

### Prerequisites

- macOS or Linux
- Python 3.11 or later
- Git and the GitHub CLI, signed in with `gh auth login`
- Claude Code or Codex CLI for sessions. Pair-loop uses both.
- Node.js 18 or later. `100xprism-factory install` installs the latest [100xPrism](https://github.com/rajitsaha/100xprism), which provides `100xprism init`.
- A running Docker Engine, which `100xprism-factory install` checks
- Linux only: bubblewrap (`apt install bubblewrap`). Workers run inside an OS sandbox, which is Seatbelt on macOS and bubblewrap on Linux.

### Session providers and pair-loop

For an approved epic, choose one of these runs. Claude is the default.

```bash
100xprism-factory run EPIC-1 --provider codex
100xprism-factory run EPIC-1 --pair-loop
100xprism-factory run EPIC-1 --pair-loop --provider codex
```

Install Codex with `npm install -g @openai/codex`. Use a file-based `codex login` or set `CODEX_API_KEY` or `OPENAI_API_KEY`. Factory gives each Codex session a private home and applies its OS sandbox to the process and its children. Factory estimates Codex cost at standard short-context API rates for recognized models and labels it as estimated in both dashboards. The estimate uses the 30-minute rate for cache writes. Codex turns can span several requests, so the estimate uses one rate tier across the turn. [OpenAI API pricing](https://developers.openai.com/api/docs/pricing)

Factory uses the installed 100xprism companion to normalize Codex tokens and price them with the same catalog as its token dashboard. Standalone Factory and older companions use a snapshot of the same module. Refresh it from the sibling checkout with `python3 scripts/sync_prism_pricing.py`.

Pair-loop defaults to Claude coding and Codex reviewing. A Codex reviewer uses `gpt-6.2-sol` with `medium` reasoning by default. Factory reads `coder`, `reviewer`, `coder_model`, `reviewer_model`, `coder_reasoning_effort`, `reviewer_reasoning_effort` and `max_rounds` from the `pair_loop` object in `~/.100xprism/config.json`. An explicit provider selects the coder and assigns the other CLI to review. After local checks, the reviewer gets a read-only checkout of the exact commit. Findings go back to the worker before publication. The default limit is three rounds, subject to the plan's fix budget. Factory records handoffs and review evidence in its controller database and runs its usual PR and CI gates after approval.

Repeat the flags when resuming or stepping through `task start` and `task advance`, or export `FACTORY_PAIR_LOOP=1` and optionally `FACTORY_PROVIDER=codex` for the shell.

### Session and PR usage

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

#### Fresh macOS laptop

On a new Mac, install the tools from Homebrew, then sign in to GitHub:

```bash
brew install python git gh uv node   # node provides npm, which the next line needs
brew install --cask docker        # then open Docker Desktop once and let it finish starting
npm install -g @anthropic-ai/claude-code
gh auth login
claude setup-token                # prints a token; copy it
export CLAUDE_CODE_OAUTH_TOKEN="<token from claude setup-token>"   # or set ANTHROPIC_API_KEY instead
```

Factory reads the token from `CLAUDE_CODE_OAUTH_TOKEN` (or `ANTHROPIC_API_KEY`) in the environment that launches it. `claude setup-token` only prints the token, so add the `export` line to your shell profile (for example `~/.zshrc`) or to the environment where you run `100xprism-factory`.

`100xprism-factory install` reports the `git`, `gh`, and `claude` tools in its `tools` field, with a fix for each one that is missing. It still completes when a tool is missing, so you can fix the gaps and run it again.

### One-time setup (recommended)

Install Factory **once per machine, from your home folder**. It does not need a project or a Git repository. `100xprism-factory install` brings along the latest [100xPrism](https://github.com/rajitsaha/100xprism) and [prism-ledger](prism-ledger/README.md), so you do not install them separately. Database setup belongs to prism-ledger: `prism-ledger collect` creates the ledger schema on its first run.

```bash
cd ~                                             # run from your home folder; no project needed
npm install -g 100xprism-factory@latest          # or: uv tool install --upgrade 100xprism-factory
100xprism-factory install --database sqlite      # also installs/updates 100xprism and prism-ledger, and (re)starts
                                                 # prism-ledger's scanner and dashboard on http://127.0.0.1:8766/
export PATH="$HOME/.local/bin:$PATH"             # add to ~/.zshrc or ~/.bashrc so prism-ledger is found
prism-ledger service status                      # the scanner, the dashboard, and (with a ledger) hourly collection
prism-ledger collect                             # with a ledger URL: sets up and loads the database; safe to repeat
100xprism-factory dashboard --open               # opens the integrated dashboard
```

To update everything later, run the same first two commands again: `install` restarts only prism-ledger's dashboard on the new code and starts a scan and a collection. The background jobs keep everything current; `prism-ledger collect` runs a collection on demand.

#### Managed Postgres on macOS

Install Factory with its Postgres extra before running setup:

```bash
cd ~
uv tool install --upgrade '100xprism-factory[postgres]'
export PATH="$HOME/.local/bin:$PATH"
100xprism-factory install --database postgres
```

Keep `[postgres]` in the package spec when upgrading. If you see `postgres_driver_missing`, follow the error's `uv` command to restore the driver at your installed Factory version. For a persistent PATH update, run `uv tool update-shell` and open a new terminal.

Factory's managed Postgres and prism-ledger's optional Postgres database serve different purposes. prism-ledger reads Factory from whichever database Factory is configured to use, so after a switch to Postgres it collects the Postgres data and ignores the SQLite file left behind. The integrated dashboard shows the ledger plus this machine's live Factory and token data, merged exactly as the next collection will store them, so nothing is counted twice.

#### Dashboard and Codex setup

`100xprism-factory dashboard --open` reopens an existing integrated dashboard. To start a separate instance or work around a port occupied by another app, use `100xprism-factory dashboard --port 8767 --open`.

For Codex sessions or the default Claude–Codex pair loop, run `npm install -g @openai/codex` and `codex login`. Check `command -v codex` in the shell that launches Factory if the installer reports Codex as missing.

#### Remote data on Supabase (optional)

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
  prism-ledger service install          # adds the hourly collection to the background jobs
  ```
  If Factory itself uses an external Postgres, also add `FACTORY_DATABASE_URL=…` to that `.env` file so the hourly job can read Factory's data.

For either one, use Supabase's **Session pooler** URL (Supabase > Connect > Session pooler). The direct `db.<ref>.supabase.co` host only works on IPv6 networks. URL-encode `@`, `:` or `/` in the password; for example, write `@` as `%40`.

### Install

Each release is published under the same version to three registries. Use one.

| Channel | Command | Notes |
|---|---|---|
| PyPI | `pipx install 100xprism-factory` or `uv tool install 100xprism-factory` | The CLI in its own environment. This is the direct install. Both put the command in `~/.local/bin`; if that is not on `PATH`, run `uv tool update-shell` or `pipx ensurepath` and open a new terminal. `npx` installs nothing, so the skill cannot find the CLI after `npx 100xprism-factory install`: use `npm install -g` instead. With `pip install --user`, add the folder that `python3 -m site --user-base` prints, plus `/bin`, to `PATH`. `100xprism-factory install` reports the right fix in `tools` when the CLI is not on `PATH`. |
| npm | `npm install -g 100xprism-factory` | A launcher that runs the matching PyPI version through `uvx`, or through `pipx run` when uv is absent. It needs Node 18 or later and one of uv or pipx on `PATH`. |
| GHCR | `docker run --rm ghcr.io/rajitsaha/100xprism-factory:0.5.0 --version` | The CLI with Git, for scripted checks. The image has no Claude Code, GitHub CLI, or Docker Engine, so it cannot run workers. Run epics from a PyPI or npm install. |

The [runbook](docs/RUNBOOK.md#1--install) covers installing from a checkout and the optional PostgreSQL backend.

### First run

```bash
cd ~ && 100xprism-factory install --database sqlite   # once per machine; also installs the latest 100xprism + prism-ledger
prism-ledger collect                  # sets up the ledger database
100xprism-factory --version           # prints {"status": "ok", "code": "version", "version": "0.3.0", …}
cd /path/to/project
100xprism init                        # configures this repo for 100xPrism
100xprism-factory doctor --repo . --json
claude
```

`100xprism-factory install` checks Docker, installs the `/factory` skill into `~/.claude/skills/factory`, and creates and verifies the local SQLite schema. SQLite is the default database. It also installs or updates the companion tools: [100xPrism](https://github.com/rajitsaha/100xprism) (`npm install -g 100xprism@latest`, then `100xprism install --no-open`) and [prism-ledger](prism-ledger/README.md) (`uv tool install --upgrade prism-ledger`, or pipx). Each one is reported under `companions` with a fix if it could not be installed, and never fails the install. Pass `--no-companions` to skip them. `doctor` reports whether the repo, Docker, the database, and the skill are ready. Every command prints one JSON object on stdout and diagnostics on stderr.

After you upgrade the package, run `100xprism-factory install` again. It refreshes the skill and applies new migrations.

### Use it in Claude Code

```text
/factory Show whether card payments are available on the checkout page
/factory EPIC-42
/factory TASK-107
```

A feature description starts intake and produces a plan for approval. An epic ID loads the epic, its approval state, and its tasks. A task ID loads the task and its parent requirements. Enter an ID by itself. The skill asks for clarification if an ID is malformed, missing from the current repo, or followed by more text, such as `TASK-107 continue`.

### From plan to release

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

Workers authenticate with `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) or `ANTHROPIC_API_KEY`. The [runbook](docs/RUNBOOK.md) explains each step, the owner controls (`task pause`, `resume`, `retry`, `cancel`, `merge-mode`), who merges a green PR, and the recovery drill.

### Documentation

- [Runbook](docs/RUNBOOK.md) lists the commands for each step, from install to cleanup.
- [Architecture](docs/ARCHITECTURE.md) covers component responsibilities, state, handoffs, cost, and release gates.
- [Design specification](docs/DESIGN.md) defines install behavior, CLI results, and the three `/factory` input routes.
- [Implementation plan](docs/IMPLEMENTATION-PLAN.md) orders the build, from installing the skill to proving staging recovery.

## Contribute

Clone this repo, run `100xprism init`, open Claude Code, and use `/factory-dev` to test the checkout. The [contributor guide](CONTRIBUTING.md) specifies setup, automated tests, and the Claude smoke test.

Maintainers publish a release by pushing a `vX.Y.Z` tag that matches the version in `pyproject.toml`, `package.json`, and `prism_factory.__version__`. The [release workflow](.github/workflows/release.yml) publishes to PyPI first, then to GHCR and npm, and creates the GitHub release.
