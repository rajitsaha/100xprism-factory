# Factory runbook

This runbook takes one feature from intake to a verified staging release and a recovery drill, using the commands Factory ships. The [design specification](DESIGN.md) defines the behavior and the [architecture](ARCHITECTURE.md) defines the boundaries. Every command prints one JSON object on stdout and diagnostics on stderr. Exit codes are 0 ok, 2 invalid input, 3 conflict, 4 not found, and 1 unexpected.

## 1 · Install

Prerequisites: macOS or Linux, Python 3.11+, Git, the GitHub CLI (`gh auth login`), Claude Code, [100xPrism](https://github.com/rajitsaha/100xprism) (Node.js 18+, for `100xprism init`), and a running Docker Engine. Workers run inside an OS sandbox, Seatbelt on macOS or bubblewrap on Linux (`apt install bubblewrap`).

```bash
cd ~                                 # once per machine, from your home folder
npm install -g 100xprism-factory@latest   # or: pipx install 100xprism-factory
100xprism-factory install             # one stop: /factory skill, SQLite schema, the latest 100xprism and prism-ledger
export PATH="$HOME/.local/bin:$PATH"  # put this in your shell profile
cd /path/to/project && 100xprism init
100xprism-factory doctor --repo . --json
```

From 0.6.0, `install` asks once, at a terminal, whether usage history stays on this machine (`--local`) or also goes to a central portal (`--portal https://<portal>`). Scripts and agents are never asked. See [Connect machines and people to the portal](portal-connect.md); for your own Postgres instead, see [Remote data on Supabase](CONFIGURATION.md#remote-data-on-supabase-optional).

Each release is published under the same version in three places.

| Channel | Install | What you get |
|---|---|---|
| PyPI | `pipx install 100xprism-factory` or `uv tool install 100xprism-factory` | The CLI in its own environment. Add the PostgreSQL driver with `'100xprism-factory[postgres]'`. Both put the command in `~/.local/bin`; if that is not on `PATH`, run `uv tool update-shell` or `pipx ensurepath` and open a new terminal. `100xprism-factory install` reports it in `tools` when it is missing. `npx` installs nothing, so the skill cannot find the CLI after `npx 100xprism-factory install`: use `npm install -g` instead. With `pip install --user`, add the folder that `python3 -m site --user-base` prints, plus `/bin`, to `PATH`. `100xprism-factory install` reports the right fix in `tools` when the CLI is not on `PATH`. |
| npm | `npm install -g 100xprism-factory` | A launcher that runs the matching PyPI version through `uvx`, or `pipx run` when uv is absent. It needs one of them on `PATH`. `npx 100xprism-factory doctor` works for one-off commands, but the `/factory` skill calls `100xprism-factory` by name, so install it globally before `100xprism-factory install`. Set `PRISM_FACTORY_CLI` to an installed executable to bypass the runners. |
| GHCR | `docker run --rm ghcr.io/rajitsaha/100xprism-factory:<version> --version` | The CLI with Git, for scripted checks. The image has no Claude Code, GitHub CLI, or Docker Engine, and a container cannot apply the host's worker sandbox, so run epics from a host install. |

Maintainers publish all three by pushing a `vX.Y.Z` tag that matches the version in `pyproject.toml`, `package.json`, and `prism_factory.__version__`. The [release workflow](../.github/workflows/release.yml) publishes to PyPI first and stops if that fails. [RELEASING.md](../RELEASING.md) has the full steps, and [CHANGELOG.md](../CHANGELOG.md) lists what each version changed.

To run an unreleased revision, install from a checkout of this repo with `pipx install .`. If `pipx` is not installed, use one of these instead. Each puts `100xprism-factory` in an isolated environment; the rest of the steps are unchanged.

| Tool | Install from the checkout | Add the PostgreSQL extra | Upgrade after pulling |
|---|---|---|---|
| pipx | `pipx install .` | `pipx install --force '.[postgres]'` | `pipx install --force .` |
| uv | `uv tool install .` | `uv tool install --reinstall '.[postgres]'` | `uv tool install --reinstall .` |
| venv + pip | `python3.11 -m venv ~/.venvs/factory && ~/.venvs/factory/bin/pip install .` | `~/.venvs/factory/bin/pip install '.[postgres]'` | `~/.venvs/factory/bin/pip install .` |

If you installed the PostgreSQL extra, upgrade with `'.[postgres]'` in place of `.`, or the driver is dropped. uv needs `--reinstall`, not `--force`, to rebuild after a pull, because the package version does not change between commits. For the venv, use any Python 3.11+ interpreter.

`uv tool` links the executable into `~/.local/bin` by default (`uv tool dir --bin` shows where), and `uv tool update-shell` adds that directory to `PATH`. With a plain venv, link the executable yourself (`mkdir -p ~/.local/bin && ln -s ~/.venvs/factory/bin/100xprism-factory ~/.local/bin/`, with `~/.local/bin` on `PATH`) or call it by its full path. From 0.1.1, `python -m prism_factory` also runs the CLI from any environment it is installed in. To get pipx itself, run `brew install pipx` (macOS) or `apt install pipx` (Debian/Ubuntu), then `pipx ensurepath`. After an upgrade, run `100xprism-factory install` again to refresh the skill and apply new migrations.

PostgreSQL is optional. Install the extra (see the table above), then run one of these:

```bash
100xprism-factory install --database postgres                         # Factory-managed Compose service
FACTORY_DATABASE_URL=postgresql://… 100xprism-factory install --database postgres   # a configured server
```

**Supabase.** Use the Session pooler URL (Supabase > Connect > Session pooler), with `sslmode=require` and a URL-encoded password. The direct `db.<ref>.supabase.co` host only works on IPv6 networks. Export the variable in your shell profile so later commands reach the same server:

```bash
uv tool install --upgrade '100xprism-factory[postgres]'
export FACTORY_DATABASE_URL='postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require'
100xprism-factory install --database postgres
```

To keep Factory on SQLite and send only long-term history to Supabase, configure prism-ledger instead (`PRISM_LEDGER_DATABASE_URL` in `~/.config/prism-ledger/.env`, then `prism-ledger collect`). See the [prism-ledger README](../prism-ledger/README.md).

## 2 · Intake and the plan

In Claude Code, run `/factory <feature request>`. The skill interviews you and saves a draft. The equivalent CLI commands follow.

```bash
100xprism-factory intake --repo . --stdin --json <<< "Show whether card payments are available"
100xprism-factory plan draft --repo . --stdin --confirm-repo github.com/<owner>/<repo> < draft.json
100xprism-factory plan publish EPIC-1 --repo .     # opens the plan PR (.factory/plans/EPIC-1.json)
# A human reviews and merges the plan PR.
100xprism-factory plan sync EPIC-1 --repo .        # verifies the merged artifact and creates one issue per task
```

A draft can pin a `policy` with these keys: `max_parallel`, `fix_budget`, `conflict_budget`, `required_checks`, `regression_checks`, `check_app`, `merge`, and `merge_sensitive_paths`. `merge` decides who merges a green task PR: `human`, `auto`, or `decide` (the default for new drafts). See [Who merges](#who-merges).

## 3 · Build

Workers authenticate with `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) or `ANTHROPIC_API_KEY`. Each session gets a private Claude config directory inside its inbox, so your `~/.claude` is never writable to it, and a private 0700 temp directory (`TMPDIR` and `CLAUDE_CODE_TMPDIR`) that is removed when the session exits. The sandbox protects your home directory, where package managers keep their caches by default, so Factory points the npm, yarn, uv, pip, and Go caches and `XDG_CACHE_HOME` at a writable directory. A worker's caches live in its task clone (`.git/factory-cache`), are kept across that task's attempts, and are removed with the clone. A reviewer's caches live in its temp directory. A session that exits without a handoff is settled on the next tick. A worker's task is requeued, and a reviewer is relaunched. A second such exit in a row blocks the task until you run `task retry` or `task cancel`.

```bash
100xprism-factory run EPIC-1 --repo . --interval 30          # reconcile, advance gates, and schedule until verified
100xprism-factory dashboard EPIC-1 --repo .                  # loopback URL with a one-time token
100xprism-factory status EPIC-1 --repo .                     # the same snapshot as JSON
```

`run` prints one line per tick: task counts by state, then launches, state changes, accepted handoffs, and holds. Stop it with Ctrl-C (it prints `run_stopped` and the task states). Running sessions keep going in their own process groups, and the next `run` picks them up. Don't stop the controller by killing its whole process tree, because that also stops the sessions it started.

A session whose `session.log` has not grown for 20 minutes, as observed by the running controller, is idle. Factory measures this on a monotonic clock, so time a Mac spends asleep never counts, and a restarted controller starts each session's count again. Factory stops an idle session (SIGTERM, then SIGKILL to its process group) and records `session.idle_timeout`. Then it handles the session like one that exited without a handoff. A worker's task is requeued, and the task is blocked if the previous attempt also ended without a handoff or timed out. A reviewer is relaunched on the same attempt. A session whose handoff is waiting to be accepted is left alone, and a handoff written while the session is being stopped is still accepted. Change the limit with `run --idle-minutes N` (at least 2), or turn it off with `--idle-minutes 0`. Tool calls such as a full test run write nothing until they finish, so keep the limit well above your longest one. Sessions launched by a Factory older than the iTerm2 viewer change wrote their log only at exit. Let those finish, or use `--idle-minutes 0`, before you run a newer controller over them. The hard limit per session still applies. It is one hour by default; change it with `run --session-minutes N` (5 to 480) when a task's own test suites need longer. Your Claude login must stay valid for that long plus five minutes, or launches are held until you refresh it.

On a Mac with iTerm2 installed, each worker and reviewer opens in its own iTerm2 window by default (`--launcher auto`). The window is named after the task, role, and invocation, and Factory closes it when the session ends. Elsewhere sessions run headless. Pick one explicitly with `--launcher iterm` or `--launcher headless`, or set `FACTORY_LAUNCHER=headless` (or `iterm`) to change what `auto` picks. The window shows the session's messages, tool calls, results, and final cost as they happen. The session itself runs the same way as with the `headless` launcher, and the window only reads its `session.log` (Claude Code `stream-json` events). Closing a window does not stop its session. The viewer exits 60 seconds after its session ends, and iTerm2 closes the window if the profile's "After a session ends" setting is "Close" (the default). To keep the controller in a window too, start `run` from a new iTerm2 window:

```bash
osascript -e 'tell application "iTerm" to create window with default profile command "/bin/sh -c \"cd /path/to/project && 100xprism-factory run EPIC-1 --repo . --interval 30; exec $SHELL\""'
```

Token usage and cost come from the final `result` line Claude Code prints when a session ends. After Factory accepts a handoff, it gives the session up to 90 seconds to finish its last turn and exit by itself, so that line is written. The tick goes on meanwhile, and the session shows `session.awaiting_exit`. A session still running after 90 seconds is stopped. Pausing, cancelling, or an idle timeout stops a session at once. When a session is stopped before its `result` line, Factory still records the exact input and cache tokens from the per-message usage in `session.log` (`usage.partial`). The record stays partial, because output tokens and cost are only reported in that last line.

A session that cannot start blocks its task with the reason, and the run continues with other tasks. The reason is `session_failed_to_start`, or `sandbox_self_test_failed` when the OS sandbox does not enforce its policy. Fix the cause, then run `task retry`. A missing or expiring Claude login is different. Factory checks it before it reserves an attempt, schedules a fix, or launches a reviewer, so nothing changes: no attempt is used, no fix budget is spent, and no fix notes are lost. Each tick reports `launches held: claude_login_…` and keeps the leases of attempts waiting for review. The run continues by itself once you run `claude` and `/login`. If a session starts but cannot be recorded, Factory stops it. On every launch failure, Factory removes the carried login, the session's temp directory, and a reviewer's checkout. Once a session is recorded, a failure to open its window never affects it.

`session.log` is the session's full transcript, including the output of every command it ran and every file it read. The window shows that transcript, after redacting known token formats and stripping terminal control characters. Treat inboxes and the iTerm2 scrollback as sensitive.

Each task runs in its own `git clone --shared` working copy with a sandboxed worker, and an independent reviewer gets a fresh checkout of the exact head. Factory publishes only a locally checked head and keeps review evidence (bound to the head) apart from CI evidence (bound to the merge candidate). A failed check is repaired within the fix budget. A PR that conflicts with its target (usually because another task merged first) gets a worker that merges the target tip, resolves the conflicts, and reruns the full test suite. Factory publishes the result only if those checks pass, then gets a fresh review and CI. Conflict resolutions draw on `conflict_budget` (5 per task by default), not `fix_budget`, and do not count as churn in the merge decision. A task becomes `verified` only after the approved head is merged into the target, by Factory or by a human, and regression passes on the merged SHA. It also needs passing evidence for every acceptance check its approved requirements name: a worker's local check or an owner's recorded result (`task accept … --owner <you>`, needed for every `human_review` check), on the approved head or the merged SHA. Otherwise it is blocked with `acceptance_incomplete`. Approving a plan revision that changes a task's requirements or acceptance checks blocks that task with `plan_revision_changed`, even if it was verified. `plan sync` stops its running sessions (otherwise the next controller tick does), and the hold lifts only through the owner's `task retry`. Its dependents and staging stay held until it is verified again. Evidence recorded under the older revision is kept but no longer counts.

Owner controls:

```bash
100xprism-factory task pause TASK-3 --repo .
100xprism-factory task resume TASK-3 --repo .
100xprism-factory task retry TASK-3 --repo . --owner <you>        # a blocked task (fix budget exhausted, failed regression)
100xprism-factory task accept TASK-3 --check <id> --repo . --owner <you> [--fail] [--url …]   # record an acceptance result
100xprism-factory task cancel TASK-3 --repo . --reason "…" [--successor TASK-9]
100xprism-factory task merge-mode TASK-3 auto --repo .        # auto | human | decide | policy
```

You can run these from another terminal while `run` is going. The running controller holds the repo lock, so the command saves an owner request and prints `owner_action_submitted` with its `request_id`. The controller applies pending requests in order, under its lock, at the start of its next tick, and the tick line shows `owner pause TASK-3 applied` (or `refused`, with the reason saved on the request). A request that hits a GitHub timeout or a missing Claude login stays pending and is tried again on the next tick. Later requests for the same task wait behind it (`deferred`, `behind_deferred_request`), so they still apply in the order you sent them. A resume is applied once the task leaves `paused`; if a follow-up step then fails (for example, starting the reviewer), the result shows it as `held` and the controller retries that step.

`task accept --fail` records that a check failed on the current head. Your latest result for a check decides it: a worker's later claim that the same check passed does not override your fail. Only your own later `task accept` without `--fail` clears it, or a new head that you or the worker publish.

When you resume a task that was paused during review, or whose PR head changed during the pause, Factory starts a new attempt that owns the review. It moves the task clone to the PR's current head and launches a reviewer pinned to that SHA. Review evidence for the old head stays stale, and Factory never republishes the old head.

### Who merges

Once review, the local check, and CI pass on the exact head and its merge candidate, the task reaches `awaiting_human_merge` and Factory decides who merges it. With `auto`, Factory squash-merges it (`gh pr merge --squash --admin --match-head-commit <head>`). With `human`, the PR waits for you. With `decide`, Factory merges only a low-risk head. It leaves the PR for you when the diff touches sensitive paths (the sandbox, credentials, the runner, gates, plan approval, migrations, CI workflows, or dependency manifests, plus your `merge_sensitive_paths`), leaves the task's planned `paths`, is larger than 400 lines or 10 files, or needed fixes or a retry. It also leaves it when the reviewer left any finding or did not rate the merge risk `low`, or when no CI check passed. Some gates hold in every mode. GitHub must report the PR mergeable, with CI on a candidate built from the target's current tip. No human may have requested changes, and no important review finding may be open. The diff may not change `.github/workflows` or `.github/actions`. Every `human_review` acceptance check needs your `task accept` on that head. No plan revision may be pending.

When Factory leaves a PR for you, the tick prints `needs your merge: TASK-n · <reasons>`, and the dashboard and a PR comment show the same reasons. Merge it yourself, or run `task merge-mode TASK-n auto` and Factory merges it on the next tick. `task merge-mode TASK-n policy` returns the task to the plan's policy. Factory merges at most one PR per epic per tick, so the other open PRs rerun CI against the new target first. Either way, regression on the merged SHA still decides `verified`. `--admin` needs a token that can administer the repo. Without one, GitHub refuses the merge, and the PR waits for you with GitHub's reason.

If a merge lands on a head Factory approved but the target moved first, the task blocks with `unverified_merge`. Once you have checked the merged commit, `task accept-merge TASK-n --owner <you>` records your acceptance, and regression on the merged commit still decides `verified`. An owner retry of a task blocked on a merge conflict (`task retry`) gives the worker the same resolution brief as an automatic conflict fix: merge the target tip, then run the full test suite.

## 4 · Stage, drill, and clean up

Write an approved release policy, for example:

```json
{"target": "staging", "health_endpoint": "http://127.0.0.1:{port}/health", "max_error_rate": 0.2,
 "sample_floor": 5, "sample_interval": 1, "alert_destination": "file:/var/log/factory/alerts.jsonl",
 "receipt_criteria": "alert line present in the sink", "recovery": "rollback_to_baseline",
 "approved_by": "release-owner", "approved_at": "2026-11-30T12:00:00Z", "valid_for_seconds": 86400,
 "base_image": "postgres:16-alpine", "port": 18080}
```

```bash
100xprism-factory release baseline EPIC-1 --repo . --policy policy.json --sha <prior eligible commit>
100xprism-factory release drill EPIC-1 --repo . --policy policy.json    # breach → alert receipt → restore baseline
100xprism-factory release stage EPIC-1 --repo . --policy policy.json    # a verified release also runs REL-02 cleanup
100xprism-factory release status EPIC-1 --repo .
100xprism-factory cleanup EPIC-1 --repo .                               # REL-02 after a verified release
100xprism-factory cleanup --task TASK-9 --repo .                        # owner cleanup of a cancelled or abandoned task
```

The built-in `DockerProvider` deploys one image per pinned SHA to a local container. It records the deployment, the measured breach, the alert receipt (verified by re-reading the sink), the restored baseline digest, and fresh samples. Registering the deployment with protected CI belongs in the target repo's workflow, in a protected `staging` environment. Production promotion follows only after the staging drill passes.

## 5 · Keep cost history (prism-ledger)

Factory's history lives in `~/.local/state/100xprism-factory/factory.sqlite3`. To keep it after cleanup and across machines, copy it to Postgres with [prism-ledger](../prism-ledger/README.md):

```bash
mkdir -p ~/.config/prism-ledger
echo 'PRISM_LEDGER_DATABASE_URL=postgresql://…?sslmode=require' > ~/.config/prism-ledger/.env
chmod 600 ~/.config/prism-ledger/.env
prism-ledger migrate               # creates schema `ledger`
prism-ledger collect               # first copy; safe to repeat
prism-ledger service install       # then every 5 minutes, with a daily local snapshot
prism-ledger dashboard --open      # http://127.0.0.1:8766/
```

To count the sessions that drove Factory before it recorded them, preview and then record them from this machine's Claude Code and Codex transcripts. It is safe to repeat, and the next collection carries the rows to the ledger:

```bash
100xprism-factory usage orchestration --dry-run   # what would be recorded
100xprism-factory usage orchestration             # record it (--since YYYY-MM-DD to limit)
```

Check `ledger.runs` for the last collection's status. Daily SQLite snapshots are kept in `~/.local/share/prism-ledger/backups/`.

## Development mode

From a checkout, `/factory-dev` (or `python3 scripts/dev_factory.py …`) runs this source with a separate per-checkout store under `<state root>/dev/<checkout key>/`. Development mode accepts only local intake and draft actions.
