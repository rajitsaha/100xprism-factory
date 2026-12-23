<p align="center">
  <img src="https://raw.githubusercontent.com/rajitsaha/100xprism-factory/main/docs/brand/logo-light.svg" alt="100xPrism Factory" width="320">
</p>

# 100xPrism Factory

Turn a feature request in Claude Code into an approved plan, then let sandboxed AI workers build it task by task through independent review, CI, and a verified release, with the cost of every step recorded.

[![PyPI](https://img.shields.io/pypi/v/100xprism-factory?style=flat-square)](https://pypi.org/project/100xprism-factory/) [![npm](https://img.shields.io/npm/v/100xprism-factory?style=flat-square)](https://www.npmjs.com/package/100xprism-factory) · [Changelog](https://github.com/rajitsaha/100xprism-factory/blob/main/CHANGELOG.md) · [Why and how it works](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/OVERVIEW.md)

It ships the `100xprism-factory` CLI and the `/factory` Claude Code skill, and installs its two companions: [100xPrism](https://github.com/rajitsaha/100xprism) (workflows and quality gates) and [prism-ledger](https://github.com/rajitsaha/100xprism-factory/tree/main/prism-ledger) (usage scanner, dashboard, and cost ledger).

## Prerequisites

| Need | Check | Get it |
|---|---|---|
| macOS or Linux | | Linux also needs `apt install bubblewrap` (worker sandbox) |
| Python 3.11+ and uv (or pipx) | `python3 --version`, `uv --version` | `brew install python uv` |
| Node.js 18+ | `node --version` | `brew install node` |
| Git and GitHub CLI, signed in | `gh auth status` | `brew install git gh && gh auth login` |
| Docker, running | `docker info` | Docker Desktop |
| Claude Code, signed in | `claude --version` | `npm install -g @anthropic-ai/claude-code`, then `claude` → `/login` |
| Codex CLI (optional) | `codex --version` | `npm install -g @openai/codex && codex login` (Codex workers and pair-loop) |

## Install

Once per machine, from your home folder. No project needed.

```bash
cd ~
uv tool install 100xprism-factory          # or: npm install -g 100xprism-factory  /  pipx install 100xprism-factory
export PATH="$HOME/.local/bin:$PATH"       # add to ~/.zshrc or ~/.bashrc
100xprism-factory install                  # one stop: Factory, 100xPrism and prism-ledger
100xprism-factory doctor --json            # every check should say ready
```

`install` puts the `/factory` skill in `~/.claude/skills/factory`, creates the database, installs or updates 100xPrism and prism-ledger, and starts prism-ledger's background scanner and dashboard (http://127.0.0.1:8766/). prism-ledger is where all three tools get token counts and prices. Pass `--no-companions` to skip the companions.

**Where usage history lives** (0.6.0 and later). Usage is always collected on this machine first; with a portal, you then sign in and it is uploaded, now and every 5 minutes.

| Command | Where history goes |
|---|---|
| `100xprism-factory install` | Asks once |
| `100xprism-factory install --local` | This machine only |
| `100xprism-factory install --portal https://<portal>` | This machine and a central portal shared by your machines or team |

More machines, inviting people, and fixes: [Connect machines and people](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/portal-connect.md).

**Postgres instead of SQLite** (Factory runs it in Docker, or uses yours):

```bash
uv tool install '100xprism-factory[postgres]'
100xprism-factory install --database postgres     # set FACTORY_DATABASE_URL first to use your own server
```

## Use

```bash
cd /path/to/project
100xprism init                       # once per repo: sets the repo up for 100xPrism
claude                               # then, inside Claude Code:
#   /factory Show whether card payments are available on checkout
```

The skill interviews you and drafts a plan. Then, from the terminal (`EPIC-1` is your epic's ID):

| Step | Command |
|---|---|
| Open the plan PR; a human reviews and merges it | `100xprism-factory plan publish EPIC-1 --repo .` |
| Turn the merged plan into one issue per task | `100xprism-factory plan sync EPIC-1 --repo .` |
| Run workers, reviews, and CI until every task is verified | `100xprism-factory run EPIC-1 --repo .` |
| Watch progress | `100xprism-factory dashboard --open`, or `status EPIC-1 --repo .` for JSON |
| Release to staging, then clean up | `release stage EPIC-1 --repo . --policy policy.json`, then `cleanup EPIC-1 --repo .` |

Workers authenticate with your Claude Code login, `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`), or `ANTHROPIC_API_KEY`. Add `--provider codex` or `--pair-loop` to `run` for Codex workers or a Claude–Codex coder/reviewer loop.

## Update

```bash
uv tool install --upgrade 100xprism-factory       # with Postgres: uv tool install --force '100xprism-factory[postgres]==<version>'
100xprism-factory install                         # add --database postgres if you use it; applies migrations, refreshes the skill and companions
```

Keep `[postgres]` when upgrading, or the driver is dropped. Back up first if an epic is mid-run (see [troubleshooting](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/TROUBLESHOOTING.md#recovering)). npm users: `npm install -g 100xprism-factory@latest`, then `install`.

## Uninstall

```bash
docker compose -f ~/.local/state/100xprism-factory/postgres/compose.yml down -v   # only if you used managed Postgres
rm -rf ~/.claude/skills/factory                   # the /factory skill
rm -rf ~/.local/state/100xprism-factory           # database, worktrees, logs: this deletes Factory's history
uv tool uninstall 100xprism-factory               # or: npm uninstall -g 100xprism-factory  /  pipx uninstall 100xprism-factory
```

The companions are separate packages: see the [prism-ledger](https://github.com/rajitsaha/100xprism-factory/tree/main/prism-ledger#uninstall) and [100xPrism](https://github.com/rajitsaha/100xprism#uninstall) uninstall steps. Keep a copy of `factory.sqlite3` (or a `pg_dump`) if you want the cost history.

## Troubleshooting

Every command prints one JSON object; on failure it has a `code` and a `message` saying what to do. Start here:

```bash
100xprism-factory doctor --repo . --json      # repo, Docker, database, skill and gh, each with a fix
100xprism-factory status EPIC-1 --repo .      # each task's state and why it is blocked
```

| Error | Fix |
|---|---|
| `command not found: 100xprism-factory` | `uv tool update-shell` (or `pipx ensurepath`), open a new terminal |
| `docker_engine_unreachable` | Start Docker Desktop |
| `database_unreachable` (managed Postgres) | Docker quit and took the container down: `docker compose -f ~/.local/state/100xprism-factory/postgres/compose.yml up -d`. Since 0.6.1 it restarts by itself, once you rerun `install` |
| `postgres_driver_missing` | An upgrade dropped the extra: run the `uv tool install --force '100xprism-factory[postgres]==…'` the message prints |
| `backend_switch` | You use Postgres: `100xprism-factory install --database postgres` |
| `claude_login_missing` / `claude_login_expiring` | Run `claude` and `/login`; the run resumes by itself |
| `gh_unauthenticated` | `gh auth login` |
| `controller_locked` | Another `run` already drives this repo; stop it first |
| `sandbox_unavailable` (Linux) | `apt install bubblewrap` |
| Task blocked after a failed session | Read its reason in `status`, fix it, `100xprism-factory task retry TASK-N --repo .` |

All codes, causes, and recovery steps: [docs/TROUBLESHOOTING.md](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/TROUBLESHOOTING.md).

## Documentation

| Doc | What it covers |
|---|---|
| [Overview](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/OVERVIEW.md) | Why Factory exists, the AI delivery lifecycle, its loops, and cost accounting |
| [Runbook](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/RUNBOOK.md) | Every command from intake to cleanup, owner controls, who merges, recovery drill |
| [Configuration](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/CONFIGURATION.md) | Providers and pair-loop, usage recording, Postgres and Supabase, dashboards |
| [Troubleshooting](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/TROUBLESHOOTING.md) | Every error code with cause and fix |
| [Architecture](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/ARCHITECTURE.md) · [Design spec](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/DESIGN.md) | Components, state, handoffs, gates; CLI contract and behavior |
| [Hosted portal: connect](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/portal-connect.md) | Connect machines, invite people, fix or disconnect a machine |
| [Hosted portal: deploy](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/portal-deploy.md) · [design](https://github.com/rajitsaha/100xprism-factory/blob/main/docs/hosted-portal-prd.md) | The shared prism-ledger dashboard on Vercel + Supabase |

## Contribute

Workers use the skills, hooks and instructions committed to the repository, not the ones in your `~/.claude`, so commit what `100xprism init` generates.

Clone, run `100xprism init`, open Claude Code, and use `/factory-dev` against the checkout. See [CONTRIBUTING.md](https://github.com/rajitsaha/100xprism-factory/blob/main/CONTRIBUTING.md). Releases: push a `vX.Y.Z` tag matching `pyproject.toml`, `package.json`, and `prism_factory.__version__` ([RELEASING.md](https://github.com/rajitsaha/100xprism-factory/blob/main/RELEASING.md)).
