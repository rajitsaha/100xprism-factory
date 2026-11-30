# Factory architecture

One repo, one Claude supervisor, Claude worker and reviewer sessions, and a controller that owns state. Claude Code or Codex can invoke the CLI. The demo uses human-approved merges and protected CI.

## AI development lifecycle

![Feature request through production health and recovery](diagrams/01-ai-development-lifecycle.png)

1. **Intake.** Record the outcome, owner, scope, and acceptance criteria. Assign a requirement ID to each expected behavior.
2. **Plan.** Put the spec, design, and task dependencies in a plan PR. Run a Claude pair-loop. After human approval and merge, create or reconcile the epic and task issues using stable IDs.
3. **Build.** Give each task a Claude session, branch, and local Git worktree. The controller schedules within the configured limit. A dependent task waits for its predecessors' merges and post-merge regression.
4. **Release.** Check the exact merge candidate, then rerun full regression on the merged commit. Build once, verify the digest in staging, and promote the same artifact.
5. **Observe.** Verify alert delivery and health during and after rollout. On breach, run the approved recovery procedure. A restored release leaves the epic open for remediation.

## Factory loops

![Plan review, code review, and rollout feedback loops](diagrams/02-factory-loops.png)

| Role | Authority |
|---|---|
| Claude supervisor | Proposes priorities, dependencies, models, and scope changes. |
| Factory controller | Validates proposals, owns leases and state, and enforces concurrency and budgets. |
| Claude worker and independent reviewer | Implement and review in separate sessions using the repo's pinned 100xPrism skills, hooks, and workflows. |
| Human reviewer and protected CI | Approve plans and shared merges. CI enforces required checks and controls deployment and rollback credentials. |

Project policy sets the model by role, allowed tools and MCP servers, parallelism, review rounds, and test thresholds. A change to scope or release policy requires a new approved plan revision.

## Session state and handoff

![Lease, checkpoint, accepted handoff, session shutdown, and restart recovery](diagrams/03-state-and-handoff.png)

Use a transactional local store outside worker-writable paths. The dashboard reads its ordered, redacted events.

| Record | Minimum fields |
|---|---|
| Plan | Epic ID, plan commit, requirement IDs, task dependencies, and policy version. |
| Attempt | Task ID, attempt ID, lease, base SHA, branch, worktree, and session ID. |
| Checkpoint | Attempt ID, current SHA, step, evidence links, and next action. |
| Handoff | Attempt ID, current SHA and PR, result, missing checks, and next action. |

Validate the lease and Git state before accepting a handoff. Persist the result and state transition together, notify the supervisor, then close the owned session and terminal. Preserve a worktree with uncommitted edits. On restart, reconcile leases, worktrees, PRs, and deployment IDs before retrying. Ignore duplicate submissions and keep expired attempts in the history.

## PR and release gates

![Required evidence at PR publication, merge, and release](diagrams/04-verification-gates.png)

| Decision | Required evidence |
|---|---|
| **Publish PR** | Approved plan, requirement IDs, and mandatory local checks on the proposed head. |
| **Merge PR** | Correct target, independent review of the exact head, required human approval, and protected CI on the exact merge candidate. |
| **Release** | Full regression on the merged SHA, an immutable artifact digest, staging acceptance on that digest, and approved monitoring and recovery policy. |

| Check | Evidence |
|---|---|
| Spec and acceptance | Map every requirement ID to a passing acceptance check. |
| UI and accessibility | For UI changes, verify named screens, interactions, and applicable keyboard and accessibility checks. |
| Unit and coverage | Record test results and measured coverage against the repo threshold. |
| Functional and regression | Record integration, end-to-end, or contract results and the full regression outcome. |
| Performance when required | Pin the workload, environment, baseline, and threshold before execution. |
| Security | Record required secret, source, dependency, and artifact scans and how findings were resolved. |

For example, map `REQ-01` for card-payment status to the status-mapping unit test, checkout end-to-end test, and keyboard and visual review of the status element.

Missing, skipped, failed, or stale required evidence blocks the decision. A changed head invalidates review. A changed merge candidate invalidates CI evidence. An exception records its approver, reason, expiry, and exact SHA or digest.

Before promotion, verify the alert route, health thresholds, minimum samples, and prior eligible digest. On breach, halt rollout and restore that digest through protected CI. Verify recovery with fresh probes. For an incompatible migration, use the recovery procedure approved in the plan.

## Cost accounting

Record one usage entry per metered model invocation. Include an invocation or provider event ID, timestamp, model, role, token counts, and cost source. Link it to the product, epic, task attempt, and PR when known. Keep enough precision for small invocations and round only for display.

- **PR spend** is the sum of model usage attributed to the repository and PR number. Include every billed review round and retry.
- **Feature spend** is the sum of its PR allocations and feature-level work such as planning, abandoned attempts, and release or recovery work without a PR.
- **Product spend** is the sum of feature allocations and product-level work for the reporting period. Keep unattributed spend visible while ownership is unresolved.

Count each usage event once, even after a session resume or event replay. When a PR serves multiple features, record allocation weights totaling 100%. Keep shared work at the level that owns it. If the dashboard shows an average, label its denominator and period, such as spend per merged PR or per verified feature this month.

Distinguish provider-reported amounts, estimates from token rates, and unmetered subscription usage. Missing prices remain unknown. Show CI and infrastructure charges as separate line items. Compare spend with review wait, rework, and time to a healthy release.

The preview can report tokens and available cost from task logs. PR, feature, and product attribution and billing reconciliation are additions to the design. [Current metrics code](../scripts/factory.py#L1456)

## Current preview and next step

The preview has task scheduling, worktrees, resumable sessions, separate reviewers, and a local dashboard. The first build increment is a Claude intake skill and a controller-owned handoff record. The proposed standalone `install` and bare repo `init` would expose that skill.

To show recovery locally, use the same fresh `PILOT_DIR` across the staging service, dashboard, and controller.

```bash
./bin/100xprism-factory stage-pilot "$PILOT_DIR"
./bin/100xprism-factory dashboard --pilot "$PILOT_DIR"
./bin/100xprism-factory run-pilot "$PILOT_DIR"
```

To view a shared-staging run, start the dashboard on a fresh directory and run `python3 scripts/watch_shared_pilot.py "$RUN_ID" "$PILOT_DIR"` in another terminal. Use recorded deployment, alert, and recovery evidence when presenting the shared run.

[Controller](../scripts/factory.py) · [Dashboard](../scripts/_factory_live.py) · [Shared staging workflow](../.github/workflows/shared-staging-pilot.yml) · [Epic plan](EPIC-PLAN.md)
