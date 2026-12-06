# Factory implementation plan

> Execute one task at a time. Use the [design specification](DESIGN.md) for acceptance behavior and the [architecture](ARCHITECTURE.md) for boundaries and evidence.

**Goal.** Build a Claude Code demonstration that takes one feature from intake to a verified staging release and recovery drill.

**Stack.** Python 3.11+, standard-library SQLite, Git, Claude Code, GitHub CLI, and a running Docker Engine on macOS and Linux. Use one GitHub demo repo and a human-controlled target branch. Start with a local CLI and tests. Add release access only when the task and evidence contract works.

## Status at release 0.1.0

Every task below has its code and automated tests on `main`, and CI runs them on macOS and Linux. The checkboxes keep the original acceptance list; they are not ticked because several items are manual demonstrations (a disposable GitHub repo, a Claude Code session, a real staging drill) that this document does not record. Record those runs in the PR or release that performs them.

| Task | Code | Automated tests |
|---|---|---|
| T01 · Package and checkout launcher | `install.py`, `prereq.py`, `scripts/dev_factory.py` | `test_install.py` |
| T02 · Repo and input | `repo.py`, `intake.py` | `test_intake.py` |
| T03 · Draft plans | `store.py`, `plan.py`, `migrations/sqlite/` | `test_plan.py` |
| T04 · Plan approval and issues | `github.py`, `plan.py` | `test_plan_approval.py` |
| T05 · Worker and handoff | `runner.py`, `sessions.py`, `sandbox.py`, `handoff.py`, `worktrees.py` | `test_runner.py`, `test_sessionview.py` |
| T06 · Review, CI, merge | `gates.py`, `merge.py`, `owner.py` | `test_gates.py`, `test_merge.py` |
| T07 · Dependencies and restart | `scheduler.py`, `controller.py` | `test_scheduler.py` |
| T08 · Events and cost | `usage.py`, `dashboard.py`, `resources/dashboard.*` | `test_usage.py`, `test_dashboard.py`, `test_dashboard_ui.py`, `tests/js/` |
| T09 · Staging drill and cleanup | `release.py`, `cleanup.py` | `test_release.py`, `test_cleanup.py` |
| T10 · PostgreSQL | `pg.py`, `migrations/postgres/` | `test_postgres.py` |

Distribution (PyPI, GHCR, npm, and the release workflow) is described in [RELEASING.md](../RELEASING.md).

## Milestones

| Milestone | What an operator can demonstrate |
|---|---|
| **M1 · Install and intake** | Install once, run `100xprism init`, invoke `/factory`, save a draft, and resolve its epic and task IDs. |
| **M2 · One verified PR** | Approve the plan PR, run one Claude worktree task, repair a failed check, obtain fresh review, and observe a human merge followed by regression. |
| **M3 · Parallel epic and live evidence** | Run A and B in parallel, release C only after both are verified, restart safely, and see state and spend per PR, feature, and product. |
| **M4 · Staging and recovery** | Deploy the pinned artifact through protected CI, measure a fault, verify alert delivery, restore the baseline, and show the full evidence trace. |

## M1 · Install and intake

### T01 · Package the skill and run from a checkout

Create `pyproject.toml`, `src/prism_factory/cli.py`, `src/prism_factory/install.py`, `src/prism_factory/resources/SKILL.md`, and `tests/test_install.py`. Expose `100xprism-factory` via the package entry point. Declare the skill and SQLite migration files as package data in `pyproject.toml`. Keep the installed skill source in this repo and the generated copy under the user's Claude configuration. Add `.claude/skills/factory-dev/SKILL.md`, `scripts/dev_factory.py`, and an external development state path under `<Factory state root>/dev/<checkout key>/`.

- [ ] Test first install in an isolated home, a byte-identical second install, upgrade of an unchanged Factory-owned file, and a conflict for a user-authored or locally modified file. Assert the conflicting bytes remain intact.
- [ ] Test missing Docker CLI and an unreachable engine for both installation and the checkout launcher. Assert that these failures surface a specific setup error before creating any Factory database or replacing the skill. Stub Docker in offline tests.
- [ ] Verify Docker readiness before setup writes. Implement a staged write followed by atomic replacement under an installer lock. Reject conflicting or symlinked destinations. Keep unrelated settings byte-identical.
- [ ] Test that the dev launcher loads the checkout even if an installed Factory binary is on `PATH`. Assert that the state stays outside the checkout, output identifies the source root, and dev mode rejects worker launches, GitHub mutations, and deployments.
- [ ] Run `PYTHONPATH=src python3 -m unittest discover -s tests -p test_install.py -v`. In a fresh environment with Docker running, run `pipx install .`, then `100xprism-factory install`. Verify the generated skill path and version. When T03 lands, verify that the installed package can find its bundled migration and initialize an empty SQLite database from outside the checkout.

### T02 · Resolve repo and input

Create `src/prism_factory/repo.py`, `src/prism_factory/intake.py`, and `tests/test_intake.py`. Define `discover_repo(path)` and `classify_input(text)`. Add `doctor` and `intake` through `cli.py`. Use a lookup interface that T03 backs with SQLite.

- [ ] Test repo root and subdirectory resolution, a path outside any repo, a Claude-only repo absent from the registry, a missing or unsupported origin, multiline input with shell metacharacters, lowercase exact IDs, malformed prefixed tokens, a valid ID followed by extra text, prefixed feature sentences, and a valid ID missing from the current repo.
- [ ] Canonicalize repo and origin identity, then report detected repo instructions and registry entries as setup hints. Verify that Claude-only setup still resolves and requests repo confirmation. Use fixed argument vectors for Git and pass descriptions through stdin. Emit the specified JSON envelope and exit codes.
- [ ] Test the repo and intake paths using temporary Git repositories and a fake lookup. Verify a failed lookup never starts a worker or falls back to a new feature request.

### T03 · Persist and reload draft plans

Create `src/prism_factory/store.py`, `src/prism_factory/plan.py`, `src/prism_factory/migrations/sqlite/0001_initial.sql`, and `tests/test_plan.py`. Extend `install.py` to provision SQLite and report readiness. Expose `plan draft --repo . --stdin --json`. Route live epic and task lookups through the repo-scoped store.

- [ ] Test the checkout sample, stable IDs, a duplicate or cyclic dependency, unknown requirement references, missing or unknown acceptance check IDs, and an interrupted save. A failed validation leaves no partial revision.
- [ ] Test a missing SQLite file, repeat install, an older schema, a failed migration, absence of the expected migration in a built package, a read-only connection, and a fresh development checkout with its own SQLite store. Verify the runtime write probe rolls back its test data.
- [ ] Create and migrate the default database before installation reports readiness. Persist the confirmed repo, plan, and initial event in one transaction. Remap proposed task references to unique task IDs. Store later revisions immutably and show the current revision in lookups.
- [ ] Run all local tests. From Claude Code, demonstrate free text, the saved epic ID, and one saved task ID. Record stdout and the local draft evidence with credentials excluded.

**M1 exit.** A second person can clone the repo, run `100xprism init`, open Claude Code, and test all three routes with `/factory-dev`. The installed `/factory` passes the same smoke test in a separate profile. Drafts persist locally in both modes. [Contributor guide](../CONTRIBUTING.md)

## M2 · One verified PR

### T04 · Approve a plan and reconcile issues

Create `src/prism_factory/github.py` and `tests/test_plan_approval.py`. Add plan PR and issue reconciliation to `plan.py` and the repo-keyed controller lock to `store.py`.

- [ ] Test a valid approval, wrong repo or target, a changed plan revision, and a timeout where a remote issue was created. Pass only when the approved plan artifact belongs to the expected merged PR. Verify a second controller for the same canonical repo cannot write from another checkout or store path.
- [ ] Acquire the repo-keyed lock before enabling external writes. Use GitHub CLI with fixed arguments. Persist a stable operation key before creation and reconcile against remote issue markers. Create implementation issues only after approval.
- [ ] In a disposable GitHub repo, merge one plan PR manually and verify a repeated reconciliation keeps the same issue IDs.

### T05 · Run one worker and accept a durable handoff

Create `src/prism_factory/runner.py`, `src/prism_factory/worktrees.py`, and `tests/test_runner.py`. Expose worker and reviewer launch interfaces with role, approved revision, lease, base SHA, and paths. Extend the store for worktree identities, session context and timing, attempts, and evidence.

- [ ] Test that a worker can edit its worktree and cannot write protected controller state. Exercise timeouts, expired leases, dirty worktrees, and replayed handoffs.
- [ ] Test that a successful handoff is durable before notifications and shutdown. Exercise headless exit, closure of a Factory-created terminal, and termination after a graceful shutdown timeout. Verify the controller leaves unrelated sessions and terminals untouched and shows pending cleanup until exit is confirmed.
- [ ] Test two concurrent tasks publishing handoffs. Assert that each session can write only to its assigned inbox, including when it tries a sibling path directly. Retry one task on the same worktree and verify it gets a new inbox. An identical replay is accepted once and conflicting content preserves the first submission.
- [ ] Test worktree cleanup against both tasks. Removing one worktree removes only its matching handoff files and preserves its durable record. Retain the files after a dirty-worktree refusal. If cleanup stops after worktree removal, retry it on restart.
- [ ] Test a retry that reuses a worktree and a new worktree that reuses a name. Save a distinct invocation with its redacted context record, timing, and observed usage. Verify the history can be read after its files are removed.
- [ ] Save the next action, current SHA, and available session telemetry in SQLite, notify the supervisor, then exit the attempt's Claude process and close its owned terminal. Delete only the matching handoff files after confirmed worktree removal. Reconcile cleanup on restart. Separate review from implementation and give the reviewer the exact diff and requirements.
- [ ] Verify one real Claude worker can finish a small task under the selected permissions. A stale result must leave the current attempt unchanged.

### T06 · Review, repair CI, and verify merge

Create `src/prism_factory/gates.py` and `tests/test_gates.py`. Use GitHub and runner interfaces from T04–T05.

- [ ] Test a failed gate, wrong PR base, invalidated approval after a head change, a candidate-only change, denied human approval, duplicated CI failure, retry against the current PR head before merge, exhausted fix attempts that block the task, terminal cancellation with a new task ID for successor work, and failed post-merge regression that blocks dependents.
- [ ] Test pause from each eligible state and confirm owned sessions exit before the state changes. Resume after a PR head change or a human merge during the pause. Verify regression uses the observed merge SHA and an unverified merge blocks dependents.
- [ ] Publish only a locally checked head. Maintain separate review and CI evidence, schedule at most one retry per new failed check while the retry budget allows, and require fresh checks after changes. Observe the human merge and verify its true target SHA before marking the task `verified`.
- [ ] In the demo repo, fail one required CI check, fix it in the same task, get a fresh approval, and show that the task becomes `verified` after the human merge and regression. Confirm that the task leaves no owned Claude process or terminal running.

## M3 · Parallel epic and live evidence

### T07 · Add dependencies and restart reconciliation

Create `src/prism_factory/scheduler.py` and `tests/test_scheduler.py`.

- [ ] Test max parallelism, overlapping paths, dependency blocking, duplicate events, restart mid-attempt, and reuse of the repo-keyed lock from T04.
- [ ] Reserve each lease and slot in a transaction. Reconcile attempts, worktrees, and external actions before scheduling. Launch priority-ready tasks with stable ordering.
- [ ] Verify A and B can run concurrently. C waits for both tasks to become `verified`, including after a restart.

### T08 · Add event replay and cost attribution

Create `src/prism_factory/dashboard.py`, `src/prism_factory/usage.py`, and `tests/test_dashboard.py` and `tests/test_usage.py`. Use the [dashboard layout](DASHBOARD-DESIGN.md) and its graph fixture. Render the orchestrator as the root and update task states and dependency blockers from committed events using the EXEC-01 mapping in the dashboard design.

- [ ] Test event ordering, replay from a snapshot cursor, redaction, an unknown cost source, unattributed intake later assigned to a feature, fractional cost precision, duplicate metering, and a $6 shared PR split equally across two features.
- [ ] Report 100 cumulative tokens at checkpoint, 200 at handoff, and 250 at session exit for one invocation. Verify the total is 250 after duplicate and out-of-order replay. Cover omitted exit fields, a missing exit report, and a conflicting duplicate. Verify snapshot and replay agree.
- [ ] Serve authenticated loopback status and events. Add a per-worktree view with context, invocation history, input, output, and cache tokens, active and waiting times, and spend. Include removed worktrees and distinguish unavailable values. Attach evidence links to each gate. Record each invocation once. Allocate shared PR spend by approved weights. Attribute unshared spend at the most specific verified scope and keep unknown costs and unattributed ownership visible.
- [ ] In the three-task demo, confirm changes appear in the dashboard and that totals can be traced to individual invocations and rolled up without duplication.

## M4 · Staging and recovery

### T09 · Run a real protected staging drill

Create `src/prism_factory/release.py` and `tests/test_release.py`. Add the provider-specific workflow **to the disposable demo repo** after its target and alert destination are selected and approved.

- [ ] Test wrong digests, missing observations, insufficient samples, stale approvals, a failed rollback, and controller restart during deployment.
- [ ] Pin the verified merged SHA, build one artifact, and register the deployment with protected CI. Record threshold breaches and delivered alert receipts. Restore the prior eligible digest under the approved policy and gather fresh samples.
- [ ] Run the drill and independently verify the alert receipt and restored digest. The dashboard shows the full trace with the epic open for remediation.
- [ ] Test a verified release with two clean owned worktrees, a dirty worktree, and an unrelated worktree. Remove only the clean owned worktrees and their matching temporary handoff files after persisting release evidence. Verify removed worktrees still show their telemetry in the dashboard. Test replay after an interrupted cleanup and retain worktrees during the rollback drill. Test owner-requested cleanup of a cancelled task and of an abandoned attempt with no handoff. Preserve history and refuse removal of a dirty worktree, live lease, or worktree scheduled for reuse.

**Production follow-up.** Select a service owner, release thresholds, and recovery procedure before adding canary and post-promotion windows. Use the attested staging artifact and the same evidence contract.

## Optional database track

### T10 · Configure or provision PostgreSQL

After M1, add a PostgreSQL store and migrations behind the same database contract. Add a Docker Compose template and fixture for the managed local service. Validate Compose availability before starting that service. The local demo stays on SQLite by default.

- [ ] Test reuse of a configured server, fresh local provisioning, repeat install with the existing volume, Docker absent or stopped, a name conflict, an unavailable configured server, and an account without write permissions.
- [ ] On explicit PostgreSQL selection with no configured server, start only the Factory-owned Compose service. Wait for health, apply migrations, and check runtime writes through a rolled-back probe.
- [ ] Run the same schema and draft tests against both backends. Stop and restart the managed service and verify previously saved drafts remain readable.

## Verification for each implementation PR

Run focused tests during development and the complete suite with `PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_*.py' -v` before requesting review. Verify protected CI on the merge candidate and regression on the actual merged SHA where applicable. Capture links or local evidence for each milestone. Start with the expected-failure test for each state transition above and review the change independently before human merge.
