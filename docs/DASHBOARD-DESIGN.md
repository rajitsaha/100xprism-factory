# Factory dashboard layout

The dashboard answers three questions when an epic is open. Where is the work? What is blocking it? What have we spent? The mockup uses a checkout epic with a required accessibility check failing on one PR. All displayed data is illustrative.

![Dashboard mockup showing an epic blocked by CI, the task table, selected worktree evidence, recent activity, and estimated spend](diagrams/08-dashboard-layout.png)

## Epic overview

| Area | What appears |
|---|---|
| **Repo and epic** | Repository, target branch, epic ID and title, plan revision, owner, and the latest committed event time. |
| **Progress** | Intake, plan review, task delivery, staging, and release. Show the decision state and its current blocker in words. |
| **Current blocker** | The failed gate, affected task or PR, and what needs to happen next. Link to the exact check or approval. |
| **Summary metrics** | Verified tasks, epic elapsed time, and known or estimated model spend for this epic. |
| **Tasks and worktrees** | Task, state, dependency or worktree name, PR, and spend. Selecting a row opens its evidence. |
| **Activity and spend** | Recent committed changes and the breakdown of PR spend plus shared epic work. |

The right-side evidence panel starts with the selected task's current gate. Show the PR head and candidate SHAs, linked requirement, session state, observed tokens, and active and waiting time. Keep the fix or next action next to the failing evidence.

## Other views

- **Worktrees** opens the context summary, attempts, reviewer and worker outcomes, token breakdown, timing, and cleanup history for a stable worktree ID. Include removed worktrees so evidence remains available after release.
- **Evidence** maps requirement IDs to check results, review and CI links, merged commits, artifact digests, deployment, and health observations. Show which revision each piece of evidence covers.
- **Spend** switches between PR, feature, and product views. Label the reporting period and cost source. Show unattributed, estimated, and unknown amounts where applicable. Keep CI and infrastructure charges distinct from model spend.

## Live updates

The authenticated API supplies a snapshot and event cursor. New committed events update the relevant rows and totals. Keep the selected task and keyboard focus during refresh. On reconnect, show the last successful refresh and replay events from the saved cursor. Missing token or cost data appears as unavailable. A task with no session yet shows **Not started**.

## Layout and accessibility

Use a light canvas, a compact repo navigation rail, a full-width blocker banner, and a two-column workspace for tasks and their evidence. At narrower widths, stack the evidence below the task table. Keep horizontal scrolling inside the table if its columns need room.

Use explicit status text alongside color. Give controls visible focus, announce a changed blocker once, and expose chart amounts as text. Keep ordered activity links navigable by keyboard.

## Implementation acceptance

- [ ] The blocked-state fixture shows a failed CI gate, its exact candidate SHA, the waiting dependent, and a release waiting on tasks.
- [ ] New events update the selected task and spend breakdown while keeping the user's selection and focus.
- [ ] Worktree history can be reopened after cleanup. Unknown amounts and replayed usage remain visible and correctly counted.
- [ ] Keyboard and narrow-screen layouts keep the blocker, task table, and evidence usable.
