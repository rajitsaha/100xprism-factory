# Factory troubleshooting

Every Factory command prints one JSON object on stdout. On failure it has `"status": "error"`, a stable `code`, and a `message` that says what to do. Exit codes: `0` ok, `1` unexpected, `2` invalid input, `3` conflict, `4` not found.

## Debugging checklist

```bash
100xprism-factory version                 # CLI version
100xprism-factory doctor --repo . --json  # repo, Docker, database, skill, gh login: each with a code and a fix
100xprism-factory status EPIC-1 --repo .  # every task's state, attempts, PRs, and blocking reason
prism-ledger service status               # scanner, dashboard, hourly collection
```

- **Where things live:** state in `~/.local/state/100xprism-factory/` (`factory.sqlite3`, `backend.json`, `postgres/`, `inboxes/`, `worktrees/`, `locks/`); the skill in `~/.claude/skills/factory/`.
- **A worker's own log:** each session writes into its inbox under `~/.local/state/100xprism-factory/inboxes/`. The task's `status` entry names the invocation.
- **A command that "does nothing":** read the JSON `code`. `ok` codes such as `skill_unchanged` or `nothing_to_publish` are not failures.

## Install and environment

| Code / symptom | Cause | Fix |
|---|---|---|
| `command not found: 100xprism-factory` | `~/.local/bin` is not on `PATH` | `uv tool update-shell` or `pipx ensurepath`, then open a new terminal. Never use `npx` for the install: it installs nothing. |
| `docker_engine_unreachable` | Docker Desktop or the Docker daemon is stopped | Start Docker, then rerun the command. |
| `docker_cli_missing`, `compose_missing` | Docker or its Compose plugin is not installed | Install Docker Desktop (includes Compose), or set `FACTORY_DATABASE_URL` to your own Postgres. |
| `postgres_driver_missing` | Factory uses Postgres, but `psycopg` was dropped, usually by an upgrade without the extra | `uv tool install --force '100xprism-factory[postgres]==<version>'` (the message prints the exact version). |
| `database_unreachable` | The managed Postgres container is stopped (it stops whenever Docker quits) or `FACTORY_DATABASE_URL` is wrong | Managed: `docker compose -f ~/.local/state/100xprism-factory/postgres/compose.yml up -d`, or rerun `100xprism-factory install --database postgres`. External: check the URL and that the server runs. |
| `backend_switch` | `install` defaults to SQLite, but this Factory uses Postgres | `100xprism-factory install --database postgres`. Switching backends is a deliberate migration. |
| `container_name_conflict` | A container with Factory's Postgres name exists but is not Factory's | Rename or remove that container, then rerun `install`. |
| `postgres_start_failed` | The managed Postgres did not become healthy | Read the stderr tail in the message; `docker logs factory-pg-<id>-db`. A port clash or full disk are typical. |
| `invalid_portal` | `--portal` is not a plain `https://` address | Give the address only, such as `https://example.vercel.app`, with no path. |
| `portal_needs_companions` | `--portal` with `--no-companions` or `FACTORY_COMPANIONS=off` | Drop one of them: the portal connection belongs to prism-ledger. |
| `device_code_needs_portal` | `--device-code` without `--portal` | Add `--portal https://<portal>`. |
| `Not connected to the portal yet` | The portal sign-in was skipped, declined, or is waiting for an admin | Usage keeps collecting on this machine. Run `100xprism-factory install --portal https://<portal>` again ([guide](portal-connect.md)). |
| `schema_incompatible` | The database was migrated by a newer Factory | Upgrade Factory to that version or later. |
| `migration_failed` | A migration hit an error; the database stayed at the version in the message | Fix the cause in the message, then rerun `install`. Restore from a `pg_dump`/`factory.sqlite3` copy if needed. |
| `database_read_only` | No write permission or the disk is full | Check permissions on `~/.local/state/100xprism-factory/` and free space. |
| `skill_conflict` | `~/.claude/skills/factory` or its `SKILL.md` is not a normal folder or file | Move it aside, then rerun `install`. |
| `gh_missing`, `gh_unauthenticated` | GitHub CLI missing or signed out | `brew install gh` (or your package manager), then `gh auth login`. |
| `sandbox_unavailable` | No OS sandbox on this machine | Linux: `apt install bubblewrap`. macOS has `sandbox-exec` built in. |
| `sandbox_self_test_failed` | The sandbox did not enforce its policy, often inside a container or VM | Run Factory on the host, not in Docker. On Linux, allow unprivileged user namespaces for bubblewrap. |
| `state_inside_checkout` | Development mode would write state inside the repo | Set `XDG_STATE_HOME` to a folder outside the checkout. |

## Sessions and logins

| Code / symptom | Cause | Fix |
|---|---|---|
| `claude_login_missing` | Workers carry your Claude Code login and none was found | Run `claude`, then `/login`. Or export `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) or `ANTHROPIC_API_KEY`. |
| `claude_login_expiring`, `claude_login_unreadable` | The access token would expire mid-session, or cannot be read | Run any `claude` command to refresh it. The run continues by itself; no attempt is used. |
| `codex_login_missing` | A Codex session was requested with no Codex login | `codex login`, or set `CODEX_API_KEY` / `OPENAI_API_KEY`. |
| `session_failed_to_start` | The worker or reviewer process could not launch | Read the task's reason in `status`, fix it, then `100xprism-factory task retry TASK-N --repo .`. |
| Task blocked after two exits without a handoff | The session crashed or stopped twice in a row | Check the session log in its inbox, then `task retry` or `task cancel`. |
| `controller_locked` | Another `run` already drives this repo | Stop the other controller (or wait for it). One controller per repo. |
| `no_worker_slot` | `max_parallel` workers are already running | Wait, or raise `max_parallel` in the plan policy. |
| `prerequisites_unmet` | The task depends on tasks that are not verified yet | Let the dependencies finish, or check them in `status`. |

## Repo, plan, and gates

| Code / symptom | Cause | Fix |
|---|---|---|
| `not_a_git_repo` | Command run outside a Git checkout | `cd` into the project, or pass `--repo /path`. |
| `origin_missing`, `origin_unsupported` | No `origin` remote, or it is not on GitHub | `git remote add origin https://github.com/<owner>/<repo>.git`. |
| `repo_confirmation_required` | First plan in a repo Factory has not seen | Pass `--confirm-repo github.com/<owner>/<repo>` (the skill asks you). |
| `plan_not_published`, `plan_not_merged`, `plan_not_approved` | Steps run out of order | `plan publish` → a human merges the plan PR → `plan sync` → `run`. |
| `open_questions`, `draft_invalid` | The draft still has open questions or a schema error | Answer them in the skill, or fix the fields the message names. |
| `worktree_dirty` | The task worktree has uncommitted changes Factory would overwrite | Commit or discard them in that worktree, then retry. |
| `handoff_*`, `stale_handoff`, `sha_not_current` | The worker's handoff does not match the task's current commit | Factory requeues the task. If it repeats, `task retry`. |
| `tasks_not_verified`, `nothing_to_release` | `release stage` ran before every task was verified | Finish the epic (`run`), then stage. |
| `dashboard_failed`, `ledger_missing` | The integrated dashboard is served by prism-ledger | `uv tool install prism-ledger` (or rerun `100xprism-factory install`), then `prism-ledger service restart`. |

## Recovering

- **Restart cleanly:** stop `run` with Ctrl-C. Running sessions keep going, and the next `run` picks them up. Don't kill the controller's whole process tree: that also stops its sessions.
- **Reset one task:** `task pause`, `task resume`, `task retry`, or `task cancel` (see the [runbook](RUNBOOK.md)).
- **Back up before an upgrade:** SQLite: copy `~/.local/state/100xprism-factory/factory.sqlite3`. Managed Postgres: `docker exec factory-pg-<id>-db pg_dump -U factory factory | gzip > factory.sql.gz`.

Still stuck? Open an issue with the command, its JSON output, and `doctor --json`: https://github.com/rajitsaha/100xprism-factory/issues
