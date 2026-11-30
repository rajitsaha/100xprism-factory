# Factory architecture

This is the design for a single-repo demonstration of a governed AI development lifecycle. It starts with a product request and ends when the intended release is healthy or a failed release has been restored and assigned for remediation. The demo uses Claude for agent sessions and a deterministic controller for decisions that require durable state or verified evidence.

## 1. The AI development lifecycle

![Request, plan, implementation, verification, rollout, and feedback](diagrams/01-ai-development-lifecycle.png)

1. **Intake.** Capture the problem, outcome, scope, owner, risks, and unanswered questions. Give every approved requirement a stable ID and a measurable acceptance check. For UI changes, capture the intended screens, interactions, and relevant accessibility expectations.
2. **Plan.** Draft the requirements, design, architecture decisions, and proposed task dependencies in a plan PR. Run an independent Claude pair-loop over that revision. A human approves and merges the plan before Factory creates or reconciles the epic and child issues.
3. **Execute.** The Claude supervisor proposes priorities, risk, model choices, and changes to the task graph. The controller validates proposals, schedules under a concurrency cap, and opens isolated task worktrees. Dependent tasks wait for their predecessors' verified merges and post-merge regression.
4. **Verify and deliver.** Bind review and tests to the revision that will be merged. Build from the verified merged commit and record the artifact digest. Promote the verified artifact through the environments required by policy.
5. **Observe.** Record alert delivery and fresh health measurements. Pause or roll back on breach. Feed production incidents and lessons into the epic, then require approval for material changes to requirements or release policy.

## 2. Factory loops and ownership

![Planning, implementation, and production feedback loops inside the Factory](diagrams/02-factory-loops.png)

| Loop | Who drives it | When it ends |
|---|---|---|
| **Plan and review** | Claude supervisor drafts. An independent Claude reviewer returns findings. The product or engineering owner approves the final plan PR. | A specific plan commit is approved and merged. |
| **Implement and review** | A Claude worker implements and records checks in its worktree. A separate Claude reviewer examines the exact head. Blocking findings return to the worker within the round and budget limits. | All mandatory checks and independent review pass, or the owner receives a blocked handoff. |
| **Release and observe** | Protected CI builds and deploys. Monitoring reports observed health and alerts. The controller tracks results and triggers the approved recovery path when policy permits. | The release passes its observation window, or recovery is verified and the epic stays open. |

The supervisor proposes actions. The controller owns scheduling, leases, budgets, and state transitions. GitHub branch rules and CI own shared merge and deployment authority. Human approval is the first-demo default. A future policy can permit a scoped CI identity to merge explicitly low-risk changes after all required evidence is current.

## 3. Session state and handoffs

![Controller-owned state, attempt leases, and handoff acknowledgement](diagrams/03-state-and-handoff.png)

Use a single controller and a local transactional store for the demo. Keep state outside worker-writable directories. Each worktree is a local Git checkout of a task branch. The worker receives its owned paths, approved brief, installed 100xPrism version, model, and allowed tools. Each worker and reviewer runs in a distinct session. A restart can resume a recorded session if the attempt still owns its lease.

| Record | What it contains |
|---|---|
| **Epic revision** | Epic and issue IDs, approved requirement IDs, plan commit, policy version, dependencies, owners, and release target. |
| **Task attempt** | Stable task ID, attempt ID, lease, base SHA, branch and worktree, session IDs and owned process handles, last checkpoint, and current status. |
| **Evidence** | Check name and result, requirement IDs, reviewer, reviewed SHA, CI run, actual merge candidate, artifact digest, environment, and timestamps as applicable. |
| **Handoff** | Attempt ID, completed work, current commit and PR, evidence links, missing checks, next action, and an explicit outcome such as ready for review, blocked, or complete. |

A worker submits a checkpoint or handoff to the controller. The controller verifies the attempt lease and current Git state, then saves the handoff and the state transition together. The supervisor receives the saved event. The controller closes only the session and terminal it launched after acknowledgement. It keeps disputed evidence and worktrees with uncommitted work available for review.

On restart, reconcile active attempts, worktree heads, PRs, and external run IDs before taking new actions. Replayed results must be idempotent. Results from expired leases remain historical evidence. Drive the dashboard from ordered, redacted events with stable references to issues, PRs, CI runs, and release checks.

## 4. Evidence required before PR publication, merge, and release

![Verification evidence bound to the PR head, merge candidate, and release digest](diagrams/04-verification-gates.png)

Keep these decisions separate in the dashboard.

| Decision | Evidence required |
|---|---|
| **Publish the implementation PR for review** | Link the approved plan revision and requirement IDs. Run mandatory local tests and security checks against the proposed head. Include the verification matrix in the PR, with applicable evidence links and failed checks resolved before requesting review. |
| **Merge the PR** | Check that the target branch, reviewed head, and current merge candidate are correct. Require independent review of the exact head and protected CI on the exact merge candidate. Require human sign-off when repository policy calls for it. |
| **Release the merged change** | Run full regression against the actual merged commit. Record immutable artifact provenance and digest. Verify the same artifact in staging against required acceptance, UI, integration, and performance checks. Pass the required approval and monitoring readiness gates before production promotion. |

### Verification matrix

The plan sets which checks apply and who approves an exception. Each requirement has at least one check. Required results block the action if they are missing, skipped, failed, or stale. A new PR head requires fresh review. A changed merge candidate requires fresh CI. Changing an artifact requires fresh release verification.

| Check | What to record |
|---|---|
| **Spec and acceptance** | Requirement IDs, expected behavior, passing evidence, and reviewer confirmation that the tested scope matches the approved spec. |
| **UI and accessibility** | For applicable changes, record the agreed screens or interactions, browser or visual evidence, and applicable keyboard and accessibility checks. Record the design reviewer when required. |
| **Unit tests** | Results for the relevant changed behavior, plus the repo's required coverage threshold and measured coverage. |
| **Functional and regression tests** | Integration, end-to-end, or contract checks for applicable user journeys, plus full regression on the merge candidate and merged commit. |
| **Performance tests** | When required, define the workload, environment, baseline, and threshold in the plan. Record the observed result and comparison. |
| **Security checks** | Run applicable checks for secrets, source, dependencies, and deployment artifacts. Record the findings and their disposition under the repository's security policy. |

For example, `REQ-01` might require the checkout page to show whether card payments are available. The plan maps it to a unit test for the status mapping, a functional checkout test, and keyboard and visual review of the status element. The PR records those results together. If checkout latency is in scope, the plan also names the performance test and its threshold.

Required checks belong on protected GitHub CI so an agent cannot record its own permission to merge. Skills and hooks provide guidance and fast local feedback. Branch rules and environment permissions enforce the shared decisions. Scope MCP servers, plugins, and credentials by role. Keep deployment credentials in protected CI. Every exception records its approver, reason, scope, expiry, and exact commit or digest.

## 5. Release health and recovery

Define alert recipient, synthetic probes, telemetry thresholds, minimum samples, observation windows, and the eligible prior artifact before rollout. Verify the alert route can deliver. If a required signal is missing, keep promotion blocked. If health fails during canary or after promotion, stop rollout and use the policy-approved recovery procedure. Restore the prior artifact or use the approved recovery plan for an incompatible data migration. Record the restored digest and fresh recovery checks. Keep the epic open until remediation is ready for re-verification.

## 6. The thin demo implementation

| Today | Next for the demonstration |
|---|---|
| CLI scaffolding, DAG scheduler, worktrees, resumable sessions, review and holdout checks, and a loopback dashboard. | Add the intake and plan templates. Use a single Claude profile for the demo with role-specific models. |
| The existing `init <dir> --repo <path>` creates an epic. | Add repo setup through bare `init` and an optional standalone `install` command. Repo setup installs the Claude Code entry skill and pins the 100xPrism policy bundle. |
| File-based per-task state and available cost, token, PR, and check data. | Implement the controller-owned event and handoff contract first. Show waiting versus active time, requirement coverage, and cost per verified epic when metered. |
| A local rollback drill and a protected Pages workflow for shared staging. | Use the local drill in the interview. Collect independent evidence from the protected shared run before presenting it as a verified rollout. |

For the first demonstration, use one repo, one feature, three small tasks, and a manually approved merge. Track request-to-approved-plan time, approved-plan-to-healthy-release time, review wait, rework, and observed model cost. Compare those measurements with a baseline before drawing conclusions about team velocity.

### Run or show the existing release drill

To run the local service drill, create a fresh directory and pass the same absolute path as `PILOT_DIR` to all three commands. Start the service and dashboard in separate terminals before running the controller.

```bash
./bin/100xprism-factory stage-pilot "$PILOT_DIR"
./bin/100xprism-factory dashboard --pilot "$PILOT_DIR"
./bin/100xprism-factory run-pilot "$PILOT_DIR"
```

To follow an existing shared-staging GitHub Actions run, start the dashboard against a fresh `PILOT_DIR` and run `python3 scripts/watch_shared_pilot.py "$RUN_ID" "$PILOT_DIR"` in another terminal.

Implementation references include the [Factory controller](../scripts/factory.py), [live dashboard projection](../scripts/_factory_live.py), [shared staging workflow](../.github/workflows/shared-staging-pilot.yml), and [epic implementation plan](EPIC-PLAN.md).
