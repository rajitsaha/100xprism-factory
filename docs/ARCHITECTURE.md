# Factory architecture

Factory runs from Claude Code against one GitHub repository at a time. Factory turns a request into an approved plan, runs Claude workers in isolated Git worktrees, and ties a human's merge decision to review and CI evidence. A protected delivery workflow handles release and recovery. See the [design specification](DESIGN.md) for user-facing behavior and the [implementation plan](IMPLEMENTATION-PLAN.md) for build order and tests.

## System boundaries

| Component | Owns | Interfaces |
|---|---|---|
| Factory CLI and Claude skill | Install, repo discovery, entry routing, and status | Local filesystem, Git, Claude Code |
| Claude supervisor | Draft requirements, dependencies, and proposed actions | Approved project context and controller-supplied state |
| Factory controller | State transitions, attempt leases, task scheduling, and reconciliation | SQLite, launcher, read and write capabilities scoped to GitHub actions |
| Claude worker | Change files in a task worktree and submit a result | Bounded task brief, approved 100xPrism modules and tools, per-invocation inbox |
| Claude reviewer | Review the pinned diff and return findings or approval | Read-only worktree access, requirement and test evidence, per-invocation inbox |
| GitHub and protected CI | Plan approvals, PR merge enforcement, tests, artifacts, and deployment permissions | PRs, required status checks, protected environments |
| Dashboard | Read sanitized evidence and show decisions, blockers, and cost | Controller snapshot and ordered events |

**Decisions for the first build.** Use Python 3.11+, standard-library SQLite, Git, Claude Code, GitHub CLI, and a running Docker Engine on macOS and Linux. Resolve the canonical GitHub repo before enabling an execution controller. Acquire a per-user lock under `~/.local/state/100xprism-factory/locks/` keyed by canonical GitHub identity. The lock directory is fixed so changing `$XDG_STATE_HOME` cannot create a second lock for the same repo. A second controller for that repo under the same user stops before performing writes. Development mode only uses local intake and drafts. Its separate store grants no worker, GitHub write, or release capability. Use GitHub polling during the pilot so the controller needs only outbound access. Use human merges and protected CI. The first milestone needs neither a worker runner nor a GitHub write credential.

A Git worktree isolates checkout files. Enforced access needs a sandbox that keeps workers away from controller state, the main checkout, and deploy credentials. Before enabling real task execution, prove the selected runner policy allows edits in its worktree and rejects writes outside its allowed paths. Use an explicit environment and tool allowlist, retaining only the credentials needed to start Claude. Route branch/PR publication through the controller and put deployment authority in CI. Treat loaded specs, tool output, and issue comments as data. Only approved repo policy and authenticated evidence authorize actions.

## AI development lifecycle

![Request through release and recovery](diagrams/01-ai-development-lifecycle.png)

1. **Intake.** Claude and a human turn a feature request into an outcome, scope, owner, and acceptance criteria with stable IDs.
2. **Plan.** Review the spec, design, and task graph in a plan PR. Pin the approved revision and policy. After the human merges that plan, reconcile issues using the Factory epic and task IDs.
3. **Build.** Start ready tasks within the configured cap. Each task has its own Claude session, branch, and worktree. Independent review can send changes to the same attempt. Dependents wait for confirmed target merges and passing regression on the merged commit.
4. **Release.** Pin the merged commit after required tasks are verified. Build an immutable artifact and attach provenance. Verify the digest in staging before an approved promotion.
5. **Observe.** Verify alert delivery, evaluate release-scoped health, and carry incidents back into the plan. A recovered rollout leaves the epic open for remediation.

![Plan review, code review, and release feedback loops](diagrams/02-factory-loops.png)

## Database provisioning

Factory requires a reachable Docker Engine and one usable database backend. The local demo uses SQLite through Python. The project requires a running Docker Engine as a shared setup prerequisite for the Factory walkthrough, including M1. SQLite itself runs in Python. M1 starts no containers. Checking Docker from M1 lets contributors fix engine setup before they try the managed PostgreSQL track. Docker Compose is required for a Factory-managed PostgreSQL service. Factory install creates the database outside the checkout and applies bundled, versioned migrations. The first Factory invocation checks schema compatibility and write access before saving work. Core `100xprism init` continues to configure the project.

The optional PostgreSQL backend uses the same logical records and its own migrations. When the operator selects PostgreSQL without an existing connection, Factory provisions a local, owned Docker Compose service with a persistent volume and a loopback endpoint. A configured server or container must pass readiness, schema, and application-write checks before the controller uses it. Backend choice persists and an unavailable store blocks writes. [SQLite](https://docs.python.org/3/library/sqlite3.html) · [PostgreSQL in Docker Compose](https://docs.docker.com/compose/how-tos/startup-order/)

Run migrations under a database-specific lock and record successful versions. Create required tables, constraints, and indexes before testing a representative write with the runtime identity in a rolled-back transaction. Keep migrations separate from normal worker activity. The local controller lock continues to govern a single host. A shared PostgreSQL deployment requires a database-backed repo lease before enabling writes from multiple hosts.

## Scheduling, state, and recovery

![Lease, checkpoints, durable handoff, and restart recovery](diagrams/03-state-and-handoff.png)

Use a controller-owned SQLite database outside the Git checkout. The Factory state root is `$XDG_STATE_HOME/100xprism-factory` or `~/.local/state/100xprism-factory`. Installed controller state is keyed by canonical repo. Local-only development drafts live under `dev/<checkout key>/` in the same state root, outside the checkout. Store plan revisions, task attempts, evidence, external action intents, usage, and ordered events. Keep worker submissions and sanitized attachments in separately scoped paths.

| Record | Key fields |
|---|---|
| Plan revision | Repo ID, epic ID, revision, plan PR and approved commit, policy digest, requirements, task graph |
| Worktree | Stable worktree ID, repo and task IDs, assigned name and path, branch, base SHA, creation and cleanup timestamps |
| Task attempt | Task ID, attempt number, lease token and deadline, worktree ID, worker and reviewer session IDs, process handle |
| Worktree session | Worktree, attempt, and invocation IDs, role and model, context record, start and end timestamps, active duration, result, and usage event references |
| Checkpoint or handoff | Attempt and lease IDs, current SHA, step, evidence references, result, blockers, next action |
| Evidence | Source identity, check ID, result, timestamp, plan revision, and exact PR head, merge candidate, merged SHA, or artifact digest |
| External action | Stable operation key, kind, intended target, status, and GitHub issue, PR, CI, or deployment ID when available |
| Event | Monotonic sequence, type, UTC time, repo and entity IDs, and redacted payload |

Select ready tasks by priority and stable ID. Reserve the worker slot and lease in one transaction. Overlapping owned resources serialize even if the tasks have no dependency edge. Each update must match the current lease and attempt. Reject late writes and keep the earlier attempt in history.

Each Claude invocation gets its own inbox scoped by task, attempt, role, and invocation ID. The runner grants write access to that inbox and protects sibling inboxes with the same sandbox boundary as controller state. The session publishes `<worktree-name>.handoff.json` atomically with create-only semantics. The controller validates the assigned worktree, invocation ID, and active lease. Persist the accepted handoff, its state transition, and its event together before acknowledging it. Notify the supervisor through the saved event. On every successful task completion, exit any remaining Claude sessions owned by that task and close their Factory-created terminals. Apply the same cleanup when a worker or reviewer successfully hands off its stage, including while the task waits on CI or human review. This releases the live Claude context and process memory and avoids extra model calls while waiting. Retain the saved handoff, evidence, and metered spend.

Request a graceful exit, then terminate a verified owned process group if it exceeds the shutdown timeout. Verify that it exited before releasing the worker slot. Record pending cleanup and reconcile it after restart. Preserve dirty or disputed worktrees and their handoff files. After verified worktree removal, delete its matching handoff files from the owned inboxes. Retain accepted handoffs in the controller store. After restart, reconcile pending file cleanup alongside leases, actual Git state, owned processes, and outstanding GitHub actions before scheduling. For ambiguous external outcomes, look up the action by its key or persisted ID before retrying. Keep unknown outcomes visible until resolved.

## PR and release gates

![Evidence for PR publication, merge, and release](diagrams/04-verification-gates.png)

| Decision | Evidence and authority |
|---|---|
| Publish task PR | Approved plan, requirement IDs, local checks and exact head. Factory can publish the task branch and PR with a scoped identity. |
| Merge task PR | Independent review of the exact head, the correct target, passing current candidate CI, and human approval. Protected GitHub rules enforce merge. |
| Verify task | Observe the merge in the expected target, then pass regression on the resulting merged commit before releasing dependents. |
| Stage epic | All required tasks qualify. Pin a single reachable merged SHA, pass release checks, build once, and verify the artifact digest and acceptance evidence in staging. |
| Promote and close | Deliver a test alert, pass release-scoped samples over the approved windows, verify the same digest, and observe after promotion. |

Check every approved requirement against acceptance evidence. Configure unit coverage, UI and accessibility, functional regression, performance when applicable, and security checks. Before running a required performance check, pin its workload, environment, baseline, and threshold. Record each security finding and its disposition under repo policy. Fail closed on missing, skipped, stale, or failed mandatory results. A new PR head invalidates review. A new candidate invalidates merge CI. Record any permitted exception with the approver, scope, reason, expiry, and exact SHA or digest.

Use the candidate supplied by GitHub for protected checks. If a project enables a merge queue, run its required checks on the merge-group SHA. Test the actual merged SHA separately before releasing dependents or building an artifact. [GitHub merge queue checks](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)

Before rollout, record the eligible prior digest, alert destination, receipt criteria, health thresholds, sample floor, observation windows, and migration recovery policy. A breach blocks promotion. Protected CI restores the eligible baseline when policy permits and checks the restored digest plus fresh health samples. A failed recovery requires a human owner. A successful recovery leaves the epic open.

After the approved target release passes its observation window, persist the verified release outcome, then schedule worktree cleanup for that epic. Remove each clean Factory-owned worktree with no active lease and a saved handoff. Delete its temporary handoff files after confirming worktree removal. Preserve dirty or disputed worktrees and show skipped or pending cleanup in the dashboard. A breach, rollback, or blocked release keeps the epic's remaining worktrees available for remediation. An owner can explicitly close out an abandoned attempt and request cleanup under [REL-02](DESIGN.md#rel-02--clean-up-after-a-verified-release).

### Worktree history

Keep each worktree's history in local SQLite, keyed by its stable ID. A new worktree receives a new ID even if its name or path is reused. Reusing a worktree for a retry adds a new attempt or invocation to its existing history. The controller records the approved brief, policy and source revisions, skill versions, redacted checkpoint summaries, session outcome, timing, token usage, and cost source. Capture provider-reported input, output, and cache counts when available.

Separate active session time from elapsed wall time and time spent waiting for review, CI, or approval. Capture observed start and end times and preserve unknown usage or durations as unknown. Record available telemetry before acknowledging a handoff. Apply the same cumulative usage contract to checkpoint, handoff, and session-exit reports. On restart, reconcile incomplete invocations with available session results. Worktree removal records a cleanup event and timestamp. The history remains queryable for monitoring and later work.

## Dashboard

![Claude and GitHub send task and check updates to the Factory controller. The controller commits state, usage, and ordered events to SQLite. The dashboard API reads snapshots and later events to update task status, worktree telemetry, and spend.](diagrams/07-dashboard-metrics-flow.png)

1. Claude sessions report checkpoints, timing, and available token usage. The controller polls GitHub for PR, CI, and deployment evidence.
2. The controller validates and redacts each update. It commits the state change, any updated invocation usage, and an ordered event in one SQLite transaction. Dashboard events carry usage revisions for upsert by invocation ID.
3. The authenticated dashboard API reads the snapshot and its event cursor from the same database view. It groups usage by worktree, PR, feature, and product and derives wait times from state changes. The browser polls for committed events after that cursor. On reconnect, it resumes from the last sequence it applied.
4. The dashboard shows current tasks, blockers, review and CI evidence, and elapsed time. It reads per-worktree context and usage from SQLite and shows spend per PR, feature, and product. Removed worktrees stay queryable.

The CLI and dashboard use the same committed state. Enforce repo-scoped access before hosting for multiple users. The [dashboard layout](DASHBOARD-DESIGN.md) starts at the orchestrator and shows live task states, dependency blockers, worktree evidence, and spend.

## Cost accounting

Keep one metered usage record per invocation ID with a timestamp, model, role, token counts, and cost source. The runner normalizes provider reports to cumulative totals and assigns a durable report sequence per invocation. Each report replaces the previous value for each field it supplies. Keep the last known value for omitted fields, keyed by the latest accepted sequence for that field. Replayed or older values leave totals unchanged. If the same sequence supplies a conflicting value, retain the first value and record the conflict. An exit report supersedes earlier values for the fields it supplies. If it never arrives, retain the latest checkpoint figures and mark the record partial. Rollups sum invocation records. Link the task attempt, PR, feature, and product when known. Keep provider-reported amounts, estimated costs, and unknown costs distinct. Store and sum at source precision, then round for display. Keep known spend with unresolved ownership visible as unattributed, including intake before a feature exists. Move its attribution to the feature when resolved without ingesting the event again. Record CI and infrastructure separately. Orchestration (the interactive Claude Code or Codex session that drives Factory) has no invocation record: Factory notes the session, UTC day and epic in `orchestrator_sessions` with a command count, from `CLAUDE_CODE_SESSION_ID` or `CODEX_THREAD_ID`, or later from the agent's transcripts. The ledger prices that session's usage on those days at list prices, splits it between epics by command share, and removes it from general AI-session spend so it is counted once.

- **PR spend** includes implementation, review, and rework attributed to that PR.
- **Feature spend** includes the feature's PR allocations and shared planning, abandoned work, and rollout activity. The epic is its delivery record.
- **Product spend** includes feature allocations and product-wide work in a stated period.

A session's exit report is Claude Code's final `result` line, which carries the exact token counts and provider cost. A handed-off session gets a short exit grace (90 seconds) so it can print that line before the controller stops it. If it is stopped first, the input and cache tokens are summed per message from its stream-json log, and the record stays partial.

A shared PR uses allocation weights totaling 100%. Replaying a usage revision leaves spend unchanged. Compare delivery time, review wait, rework, quality, and measured cost to a pre-Factory baseline.

**Durable history.** The controller database is one SQLite file per machine. The optional [prism-ledger](../prism-ledger/README.md) collector copies it read-only into an external Postgres database, together with the token history from its own scanner. It keeps each row's latest value, an append-only history of every change, and the host it came from, so a reinstall, `cleanup` or a new laptop doesn't erase spend records. Its views apply the same rules as above: unknown costs stay NULL, and spend rolls up by invocation, task, epic and repository.

## Build sequence

1. Install the Claude skill, resolve the repo and input, and persist a draft plan.
2. Run one approved worktree task with independent review, CI feedback, and a human merge.
3. Add restart-safe scheduling, parallel work, ordered dashboard events, and spend attribution.
4. Connect an epic handoff to protected shared staging. Verify the issue or alert receipt and restored baseline in a real drill. Add production promotion after staging and recovery are proven.

The README's single-task and parallel diagrams distinguish behavior explored in the earlier preview from what this rebuild added. Release 0.1.0 implements the components above; production promotion beyond staging remains future work.
