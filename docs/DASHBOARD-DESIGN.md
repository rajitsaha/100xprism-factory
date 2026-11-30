# Factory dashboard layout

The task graph is the primary epic view. It starts at the orchestrator, shows which task branches can run in parallel, and names the dependency, check, or approval holding up each waiting task. The checkout epic below uses illustrative data.

![Factory dashboard mockup with the orchestrator at the graph root, six color-coded task states, a waiting dependency, and selected CI evidence](diagrams/08-dashboard-layout.png)

## Epic overview

| Area | What appears |
|---|---|
| **Repo and epic** | Repository, target branch, epic ID and title, plan revision, owner, and the latest committed event time. |
| **Progress** | Intake, plan review, task delivery, staging, and release. Show each phase's state and blocker in words. |
| **Graph root** | Orchestrator, approved plan, active worker count, and concurrency limit. Show its last scheduling decision and the next action when blocked. |
| **Task nodes** | Task name and ID, status, current attempt, and one reason or next action. Draw edges from prerequisites to the tasks they unlock. A waiting node names the unmet prerequisite. |
| **Selected evidence** | Exact gate, PR head and candidate SHAs, requirement, session state, reported tokens, active and waiting time, and next action. |
| **Activity and spend** | Latest committed changes, PR spend, shared epic costs, and model usage still pending. |

In the example, Checkout API passed and Checkout UI failed required CI on its second attempt. End-to-end checkout waits on Checkout UI. A separate task runs in the remaining graph branch. Stopped and retired tasks remain visible alongside the graph with their reasons.

### Task states

| Label | Color | What it means |
|---|---|---|
| **Running** | Blue | A current attempt has an active, owned session. Show its role and active time. |
| **Stopped** | Slate | A resumable attempt stopped and its process exit is confirmed. Show the stop reason and whether a retry is authorized. |
| **Passed** | Green | The task is verified, including required regression on the merged commit. It can satisfy dependencies. |
| **Failed** | Red | Required CI, review, regression, or the attempt failed and blocks progress. Show the failing evidence. |
| **Retired** | Purple | The task was cancelled or superseded by an approved plan revision. Keep its evidence and successor link when present. |
| **Waiting** | Amber | A dependency, worker slot, required check, or human approval is pending. Show the blocker. |

A retry gets a new attempt label. Its node shows the current state while earlier attempts stay in history. Only verified dependencies unlock waiting tasks.

## Other views

- **Worktrees** opens the context summary, attempts, reviewer and worker outcomes, token breakdown, timing, and cleanup history for a stable worktree ID. Include removed worktrees so evidence remains available after release.
- **Evidence** maps requirements to check results, review and CI links, merged commits, artifact digests, deployment, and health observations. Show which revision each item covers.
- **Spend** switches between PR, feature, and product views. Label the reporting period and cost source. Show unattributed, estimated, and unknown amounts where applicable. Report CI and infrastructure charges separately.

## Live updates

The authenticated API supplies a snapshot and event cursor. Committed events update the orchestrator, affected nodes and dependency edges, evidence, and spend. Keep the root and unaffected nodes stable during refresh. Preserve the selected task and keyboard focus. On reconnect, show the last successful refresh and replay from the cursor. If current state cannot be confirmed, show that the data is stale and retain the last reported status.

## Layout and accessibility

Use a light canvas with the graph taking most of the width and the evidence panel alongside it. At narrower widths, stack the evidence below the graph. Provide a keyboard-readable task list with the same states and dependencies. Pair each state color with visible text. Announce changed blockers without repeating ordinary refreshes.

## Implementation acceptance

- [ ] The fixture shows the orchestrator root, all six task states, the failed candidate SHA, and the downstream dependency waiting on the failed task.
- [ ] A retry, successful gate, or stopped session updates the affected node and dependency edges while preserving selection and focus.
- [ ] Worktree history remains available after cleanup. Unknown amounts and replayed usage remain correctly counted.
- [ ] Keyboard and narrow-screen layouts keep the graph, blocker, and evidence usable.
