# Factory design specification

The first milestone is a local, installable `/factory` skill that resolves the current repo, guides intake, and saves a draft for human review. This specification describes planned behavior. The [architecture](ARCHITECTURE.md) explains where state and authority live.

## SETUP-01 · Install the skill

Install a release with `pipx install 100xprism-factory` (the [runbook](RUNBOOK.md#1--install) lists the npm and container channels). Bootstrap the CLI from a checked-out revision with `pipx install .`, or with `uv tool install .` or a virtualenv `pip install .` where pipx is unavailable ([runbook](RUNBOOK.md#1--install)). The package exposes `100xprism-factory`. This is a proposed bootstrap for the demo.

```bash
100xprism-factory install
cd /path/to/project
100xprism init
claude
```

- `install` writes a versioned Factory-owned `~/.claude/skills/factory/SKILL.md` and prints its location. A second run against the same version produces the same file. An update may replace an unchanged Factory-owned version. A user-authored file or modified generated file produces a conflict with its path.
- The Factory skill is available by name when Claude Code loads personal skills. The skill is explicitly invoked. Setup preserves existing 100xPrism skills and Claude settings. [Claude Code skill locations](https://code.claude.com/docs/en/skills#skills-locations)
- `100xprism init` remains the existing project setup command. Factory blocks intake and draft saves when it cannot find a Git root or resolve a supported GitHub `origin`. `doctor` reports repo instructions and tracked-projects entries as hints. Claude-only setup can leave the registry empty or preserve existing instructions. With a valid repo identity, the operator's first-use confirmation allows local drafting. Publishing a plan PR requires explicit operator authorization, a validated repo target, and permission to publish. Creating implementation issues or PRs, launching workers, and deploying require the policy pinned in an approved plan and the capabilities for that action.
- `100xprism-factory doctor --repo . --json` reports the repo, CLI and skill versions, GitHub identity, and any detectable 100xPrism project setup. Missing prerequisites produce an actionable status. Authentication for GitHub writes is checked when that capability is introduced.

- `install` also installs or updates 100xPrism and prism-ledger (`--no-companions` skips them). At a terminal it asks once whether usage history stays on the machine (`--local`) or also goes to a hosted portal (`--portal URL`). Collection always starts locally, so a skipped, declined, or unapproved portal sign-in never fails `install` and loses no data; a later run resumes it. Without a terminal, `install` never asks. See [Connect machines and people](portal-connect.md).

### Database setup

Require the Docker CLI, a reachable Docker Engine, and a usable database backend before Factory accepts work. Both install and `doctor` check Docker readiness. A missing CLI or unreachable engine blocks setup and states how to install or start Docker. Docker is a Factory walkthrough prerequisite for all setups. SQLite runs in Python and configured PostgreSQL uses its server directly. Only the managed PostgreSQL path starts a container. Checking Docker during initial setup surfaces engine issues before contributors reach that track.

| Selection | Install behavior |
|---|---|
| **SQLite (default)** | Verify that the Python build has `sqlite3`, create the local Factory database if missing, apply migrations, and verify read and write access. This is the M1 path. |
| **PostgreSQL (optional)** | Use `100xprism-factory install --database postgres`. If `FACTORY_DATABASE_URL` is set, verify that server and prepare the Factory schema with the authorized setup identity. Otherwise, reuse or start the Factory-owned local PostgreSQL service using Docker Compose. |

For a managed local service, use an identified Compose project, pinned PostgreSQL image, persistent named volume, and loopback port. Store generated credentials in a restricted file outside the repo. Wait for readiness before applying migrations. If the Docker engine or Compose is unavailable, report the missing prerequisite and how to install or start it. An unreachable configured server or a conflicting container name blocks setup with a specific error.

Apply pending migrations and check required tables and schema version. Run a representative insert and read through the runtime connection, then roll back. Report database creation, current schema version, and write-check status. A failed migration, read-only connection, or incompatible schema blocks intake writes. Setup is repeatable and preserves existing data. Reuse the configured backend on subsequent runs. Treat switching backends as an explicit migration.

`100xprism init` prepares the target repo. Factory install owns database provisioning. `doctor` and the first `/factory` invocation check Docker readiness, database readiness, and schema before local drafts can be saved.

### SETUP-02 · Run from a checkout

A contributor clones this repo, runs `100xprism init` with Claude Code selected, and starts Claude Code at the repo root. The checked-in `.claude/skills/factory-dev/SKILL.md` invokes `python3 scripts/dev_factory.py`. That launcher loads `src/` from the same checkout and stores drafts under `<Factory state root>/dev/<checkout key>/`, outside worker-writable paths. The key comes from the canonical checkout path. On first use, the launcher checks Docker readiness and creates and migrates a separate SQLite database in that directory. The checkout remains the code source when a Factory binary is on `PATH`. The skill shows development mode and its source root. Development mode accepts local intake and draft actions and rejects worker launches, GitHub mutations, and deployments.

Use `/factory-dev` because an installed personal `/factory` can take precedence over a same-named project skill. Both skills share the same CLI and input contracts. Test the released installer separately in a temporary home. [Claude Code skill precedence](https://code.claude.com/docs/en/skills#resolve-skills-that-share-a-name)

## INTAKE-01 · Resolve the request

```text
/factory Show whether card payments are available on the checkout page
/factory EPIC-42
/factory TASK-107
```

| Input | First milestone behavior | Later execution behavior |
|---|---|---|
| Feature description | Ask about outcome, owner, boundaries, and ambiguous acceptance criteria. Save a draft when the user supplies the required fields. | A draft can be published for review with operator authorization. Execution follows approval. |
| `EPIC-<positive integer>` | Load the repo-scoped epic, current revision, approval state, and next decision. | Resume its controller after reconciling existing attempts. |
| `TASK-<positive integer>` | Load the task, parent epic, prerequisites, and next decision. | Run only when its plan is approved and prerequisites are verified. |

Trim outer whitespace only for classification. An ID occupies the entire input and matches ASCII case-insensitive `^(EPIC|TASK)-[1-9][0-9]*$`. Normalize a matched ID to uppercase. A single token beginning with either reserved prefix that fails this pattern returns `invalid_input` with exit 2. A valid ID absent from the current repo returns `not_found` with exit 4. If the first token is a valid ID followed by more text, as in `TASK-107 continue`, return `ambiguous_input` with exit 2. The skill asks the user to enter the ID alone or restate the feature request. Other multiword descriptions, such as `Task-based retry for checkout`, are feature text. Preserve the original multiline description and pass it on stdin. Malformed or missing IDs prompt for a corrected ID or repo. None of these errors creates a draft or launches a worker.

### CLI contract for the first milestone

| Command | Input | Result |
|---|---|---|
| `install` | Current user configuration directory | Skill path and install outcome. |
| `doctor --repo . --json` | Local path or subdirectory | Repo identity, Docker readiness, database backend, schema version, write-check status, and suggested action. |
| `intake --repo . --stdin --json` | UTF-8 description or ID on stdin | Classified intent, resolved item when available, and next action. |
| `plan draft --repo . --stdin --json` | One JSON draft document on stdin | Assigned epic ID, revision, status, and validation results. |

Successful machine-readable commands emit one JSON object on stdout. Errors use the same envelope with a stable code and a useful message. Human diagnostics go to stderr. Exit codes are 0 for success, 2 for invalid input, 3 for project or install conflicts, 4 for a missing item, and 1 for an unexpected failure.

```json
{
  "schema_version": 1,
  "status": "ok",
  "code": "intake_required",
  "repo": "github.com/example/checkout",
  "intent": "feature",
  "epic_id": null,
  "task_id": null,
  "next_action": "draft_plan"
}
```

## PLAN-01 · Save a reviewable draft

A draft specifies the goal, owner, scope, non-goals, requirements, a check catalog, task dependencies, and a target branch. A check defines a unique ID, a kind of `test` or `human_review`, and a description. A requirement lists one or more catalog IDs. Record open questions separately so a draft can exist without approval.

```json
{
  "goal": "Show when card payments are available at checkout",
  "owner": "checkout-team",
  "target_branch": "main",
  "open_questions": [],
  "scope": ["Payment status on the checkout page"],
  "non_goals": ["Changing payment authorization"],
  "checks": [
    {"id": "checkout-e2e", "kind": "test", "description": "Checkout shows card availability"},
    {"id": "checkout-accessibility", "kind": "test", "description": "Check that the rendered checkout status is announced"},
    {"id": "checkout-a11y", "kind": "human_review", "description": "Verify screen-reader status"}
  ],
  "requirements": [
    {
      "id": "REQ-01",
      "text": "Show card availability and expose the same status to a screen reader",
      "acceptance_check_ids": ["checkout-e2e", "checkout-accessibility", "checkout-a11y"]
    }
  ],
  "tasks": [
    {"id": "TASK-1", "title": "Expose checkout status", "depends_on": [], "requirement_ids": ["REQ-01"]},
    {"id": "TASK-2", "title": "Render checkout status", "depends_on": [], "requirement_ids": ["REQ-01"]},
    {"id": "TASK-3", "title": "Verify checkout end to end", "depends_on": ["TASK-1", "TASK-2"], "requirement_ids": ["REQ-01"]}
  ]
}
```

Task IDs are scoped by repo. The controller can assign final repository-unique IDs when saving a new epic and remap dependency references in the same transaction. Reject duplicate IDs, cyclic dependencies, unknown task or requirement references, and missing or unknown acceptance check IDs. Use stable epic IDs and immutable revisions. The first milestone can create and read drafts. A draft is `draft` until a later controller verifies the human-approved plan PR and matching revision. The controller records the confirmed repo identity when saving the first local draft. GitHub delivery actions remain pending at this stage.

## EXEC-01 · One task through a merge

Use independent Claude sessions for implementation and review. Pin the approved plan, policy digest, worktree base, and attempt ID when launching. Start with one worker. Enable parallelism only after overlap and lease tests pass.

| State | Next condition |
|---|---|
| `queued` | The approved task waits until its dependencies are verified and a worker slot is available. Then the controller can launch one active attempt. |
| `running` | A valid checkpoint or handoff identifies the current attempt and SHA. |
| `reviewing` / `waiting_ci` | Track independent review and CI separately. Blocking findings or failed required CI schedule a fix while the retry budget allows it. When the budget is exhausted, move to `blocked` and require owner authorization for a retry. A conflict with the target schedules a resolution: merge the target tip, resolve, rerun the full test suite, and publish only a locally checked head for fresh review and CI. Each new (head, target tip) pair gets one resolution, bounded by its own `conflict_budget` rather than the fix budget. |
| `awaiting_human_merge` | Current review and candidate checks pass for the intended target. Factory then makes the merge decision (EXEC-03): it merges the approved head itself, or it leaves the PR for a human with the reasons. A changed PR head returns to `reviewing` with CI pending for the new candidate. A candidate-only change returns to `waiting_ci` and keeps review of the unchanged head. |
| `merged_waiting_regression` | Observe the exact approved PR merged to the target, then run or observe regression on its resulting SHA. Failed regression moves the task to `blocked` and holds dependents and release. |
| `verified` | Required regression passes. Dependents and epic release can evaluate readiness. |
| `blocked` | Record the failed decision, reason, expected action, and owner. An authorized retry before merge starts from the current PR head and uses its current merge candidate for CI. A post-merge regression retry uses the observed merged SHA. |
| `paused` | The owner can pause a task in `queued`, `running`, `reviewing`, `waiting_ci`, `awaiting_human_merge`, `merged_waiting_regression`, or `blocked`. Persist the request and stop scheduling. Save the latest available checkpoint, revoke the attempt lease, and confirm exit of any owned session before committing `paused`. On owner resume, reconcile GitHub state, current evidence, and SHAs before scheduling anything. If GitHub shows a merge during the pause, record the resulting SHA. Verify the intended target, approval, and candidate evidence before entering `merged_waiting_regression` on that SHA. If verification fails, enter `blocked` and hold dependents and release. If the PR is still open, return to the applicable gate or queue a fresh attempt using the current head and candidate. If the task has no PR yet, return it to the queue. A paused task never unlocks dependents. |
| `cancelled` | An owner can cancel an unfinished task. Persist a terminal outcome, release the owned lease and process, and retain work and evidence. The task stays cancelled. Continuing the work requires a successor task with a new ID in an approved plan revision. A task is superseded when that revision replaces it with a successor. Record the successor ID in the cancellation and update dependency edges in the same revision. |

### EXEC-02 · Close completed sessions

After accepting a successful worker or reviewer handoff, save its result and notify the supervisor before exiting the Claude session. Give the session a short exit grace (90 seconds) to end its last turn and print its usage report, without blocking the controller. Then reap it, or stop it if it is still running, and close any terminal opened for the attempt. Owner actions such as pause and cancel stop it at once. Before marking a task complete, reconcile any remaining Factory-owned sessions for that task. Resume future fixes from the saved evidence in a session for the authorized attempt.

The temporary handoff file is `<worktree-name>.handoff.json` in an inbox reserved for one Claude invocation. The controller assigns the path from the repo, task, attempt, role, and invocation ID. Parallel tasks and later retries each get a distinct directory, even when a retry reuses a worktree. The runner limits inbox writes to the current invocation's directory.

Publish the complete file atomically with create-only semantics. A repeated delivery of the same content for the same invocation is idempotent. Different content for an existing handoff is a conflict. The controller checks the expected path, worktree name, invocation ID, attempt ID, and lease before acceptance. Once the controller confirms that the worktree was removed, unlink that worktree's owned handoff files. Preserve the files when worktree removal is blocked or fails. A retry after interruption repeats the cleanup safely. Dashboard and audit history use the durable handoff record.

Verify ownership before signalling a process or closing a terminal. If graceful shutdown times out, terminate the verified owned process group and confirm exit. Show cleanup as pending until that confirmation. The supervisor session and user terminal have separate lifecycles.

### EXEC-03 · Decide who merges

Each task resolves a merge mode. The owner's per-task setting (`task merge-mode TASK-n auto|human|decide`) wins. Otherwise the plan policy's `merge` key applies: `human`, `auto`, or `decide`. New drafts default to `decide`. A plan approved earlier keeps the `human` it recorded. Changing the policy needs a plan revision. A per-task setting does not, and Factory records it as an owner event.

**Hard gates.** No mode can skip these. Factory merges only when all of them hold for the exact approved head and its current merge candidate:

- The independent review passed on that head under the current contract revision, with no unresolved `important` or `critical` finding.
- The local check passed on the head, and every required check passed on the candidate. The candidate is still GitHub's test merge and was built on the target's current tip. Otherwise Factory waits for CI on the new candidate.
- GitHub reports the PR as mergeable against the plan's target branch, with no human `CHANGES_REQUESTED` review.
- Every `human_review` acceptance check of the task's requirements has a passing owner acceptance (`task accept`) on this head under the current revision.
- The diff leaves CI definitions (`.github/workflows`, `.github/actions`) unchanged, since they decide what a green check means.
- The plan is approved with no revision pending, the task has no pause request, and the PR is open on the approved head against the plan's repo and target branch. GitHub refuses the merge if the Factory identity cannot merge.

**Mode results.** While GitHub is still computing mergeability, Factory waits. `human` always leaves the PR for a human. `auto` merges once the hard gates hold. `decide` also scores the risk signals below, merges only when every signal is clear, and otherwise leaves the PR for a human. Whenever Factory is in doubt, it leaves the merge to the human.

| Signal | Leaves the merge to a human when |
|---|---|
| Sensitive paths | The diff touches the sandbox, credentials, the session runner, merge and gate logic, plan approval, schema migrations, CI workflows, or dependency manifests. The policy key `merge_sensitive_paths` adds glob patterns. |
| Scope drift | The plan lists no `paths` for the task, or the diff changes files outside them. |
| Size | More than 400 changed lines or more than 10 files. |
| Review | The reviewer left any finding, even a minor one, or rated the merge risk anything but `low` (or gave no rating). |
| Churn | The task needed a fix attempt, or more than one attempt (an owner retry). Merge-conflict resolutions do not count. |
| Evidence | No CI check passed on the merge candidate. |

The reviewer's handoff carries `merge_risk` (`low`, `medium`, or `high`) and a one-line `merge_reason`. The rating can only make Factory more cautious. It can never override a hard gate or another signal.

**Recording.** Factory saves the decision as `merge_decision` evidence on the head: the mode, the signals and their values, and the outcome. A decision to leave the merge to a human shows its reasons on the dashboard and in the tick line (`needs your merge: TASK-n · <reasons>`). Factory also comments the reasons on the PR, once per head. If the comment fails, the decision still stands. The owner answers by merging, or by running `task merge-mode TASK-n auto`.

**Merging.** Factory squash-merges with `gh pr merge --squash --admin --match-head-commit <approved head>`. This is an idempotent GitHub action, so a restart never merges twice. `--admin` bypasses only branch protection's own review requirement, and Factory records the bypass in the event. A timeout, a network error, or "base branch was modified" leaves the action pending, and the next tick tries again. Any other refusal leaves the PR for a human with GitHub's reason (lost permission, protection rules). Factory does not retry that head until the owner sets a merge mode again. Factory labels a merge `factory_merge` when it set out to merge that head and GitHub names Factory's identity as the merger, even if a timeout or crash interrupted the call. Comments and tick lines quote file names and reviewer text with mentions, backticks, and control characters neutralized. Factory merges at most one PR per epic per tick, so other open PRs see the moved base, get a new candidate, and rerun CI before their own decision. The merge then follows the same path as a human merge. Factory verifies the merged head and the target, records `factory_merge` evidence with the merging identity, and requires regression on the merged SHA before `verified`. A failed regression blocks the task and holds its dependents and the release.

## OBS-01 and REL-01 · Show evidence and release

The dashboard shows epic and task states, the latest check, the blocking reason, review and CI links, elapsed time, and cost coverage. The event stream carries the same identities used by the controller. Verify ordered replay after reconnect and keep unknown spend visible.

The worktree view shows its name, task, branch and commit, current or removed status, and all attempts. For each attempt, show the redacted context summary and source revisions, tools or skills selected for the session, model, token breakdown, metered or estimated cost, outcome, and start, end, active, and waiting times where observed. Persist this history in local SQLite outside the worktree. After cleanup, the same dashboard view still resolves by worktree ID and displays the retained context and telemetry.

An epic handoff names the pinned merged SHA, the verified requirements and tasks, and the approved release policy. A staging drill must record the deployment ID, measured breach, delivered alert receipt, restored baseline digest, and fresh recovery samples. Production rollout follows only after the staging drill meets its acceptance criteria.

### REL-02 · Clean up after a verified release

When the release to the approved target is verified, save its SHA, artifact digest, observation evidence, and outcome before starting cleanup. For a staging-only epic, passing that target's release policy is sufficient. A recovered rollback leaves the epic open for remediation.

Find the epic's eligible Factory-owned worktrees from controller state. (Each task works in its own `git clone --shared` working copy rather than a linked `git worktree`. Sessions then never write anything the main repository reads. Removal is a verified-clean delete of that clone, and its stable ID, history, and refusal rules are unchanged.) Require each worktree to be clean, free of an active attempt lease, and backed by its durable handoff. Remove it with Git's normal worktree removal, verify removal, and unlink its matching temporary handoff files. Keep durable handoffs, per-worktree history, and release evidence in SQLite. Report dirty, disputed, or failed removals with their paths and reasons. Retry pending cleanup on restart without changing the verified release outcome.

An owner can explicitly request cleanup of a cancelled task or an abandoned attempt before or without a verified release. Verify Factory ownership, a clean worktree, confirmed process exit, and no active lease or task scheduled to reuse it. If the attempt died without a handoff, save a durable closeout with its outcome, last known SHA, available evidence, and handoff status before removing the worktree. Keep the same cleanup and history guarantees.

## Demo acceptance

- [ ] On a clean machine profile, install the skill twice. Both runs resolve to one intact skill.
- [ ] Open Claude Code in a repo initialized by 100xPrism. All three input forms reach the correct route. From a subdirectory, Factory resolves the same repo.
- [ ] Save and reload a valid draft. A malformed ID, cycle, or missing check has a specific error and causes no external action. Install reports an unavailable Docker Engine before provisioning state. On a clean profile with Docker running, install creates the SQLite schema and the write probe leaves no test data.
- [ ] In the next milestone, show a failed required check block a task, a new commit require fresh review, and a verified merge release its dependent. Verify completed task sessions and Factory-created terminals exit after the handoff is saved.
- [ ] In later milestones, restart after a saved handoff, observe the final dashboard trace, and verify a real staging rollback.
