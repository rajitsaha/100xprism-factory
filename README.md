# 100xPrism Factory

A reference implementation for engineering teams adopting AI-assisted delivery. Start with a feature request in Claude Code, turn it into an approved plan, and follow the work through review, CI, and release evidence.

## Why this repository exists

When engineers start using coding agents, they can each develop a different way to write specs, run tests, and ask for review. That makes it hard for a team to tell whether AI helped ship the feature sooner or moved the work into review and rework. This repo demonstrates a shared workflow that starts with a product outcome and ends with evidence that the change is ready to ship and healthy after release.

The leadership question is how to make that workflow easy for many engineers to adopt and how to measure its effect on delivery. Start with one feature and one repository. Measure time to an approved plan, time waiting for review or CI, rework, and time to a healthy release. Compare those measures with a baseline before drawing conclusions about team velocity.

## Who this is for

- **Engineering leaders and platform teams** designing a common way for teams to use coding agents while keeping their existing repository policies and CI.
- **Product managers and tech leads** who need to turn a feature request into scope, acceptance criteria, and a plan the team can approve.
- **Engineers, reviewers, and release owners** who want to see who owns each decision, which checks apply, and what happens when a gate fails.

## What is AI-DLC?

The **AI-driven development life cycle (AI-DLC)** is a way for people and AI to work together through planning, construction, and operations. AI helps clarify requests, drafts plans and tests, and carries the agreed context into implementation and release. People supply product and technical judgment and approve consequential decisions. Requirements, design choices, and test evidence live in shared project artifacts so the next session can pick up the work. [AI-DLC methodology](https://aws.amazon.com/blogs/devops/ai-driven-development-life-cycle/)

![AI development lifecycle from intake and plan review through build, merge, release, monitoring, and recovery](docs/diagrams/01-ai-development-lifecycle.png)

| Phase | Example |
|---|---|
| **Inception** | A product manager asks to show whether checkout supports card payments. The team agrees when the status appears, how keyboard and screen-reader users get the same information, and what is in scope. The approved plan records those criteria. |
| **Construction** | Claude workers implement the payment status and verify its behavior in separate worktrees. A reviewer checks the exact PR head, and CI runs the required checks on the merge candidate. |
| **Operations** | The release workflow checks the built artifact in staging, monitors it after rollout, and verifies that recovery restored the baseline if health fails. A breach becomes a remediation task with its own evidence. |

## What is an AI software factory?

An **AI software factory** is the tooling that makes this lifecycle repeatable in a repository. In this design, the team starts in Claude Code. A Claude supervisor proposes the plan and coordinates decisions. The Factory controller schedules tasks, applies repository policy, and records state. Claude workers and independent reviewers run in separate sessions with the team's approved 100xPrism skills, hooks, and workflows.

![Factory loops for plan review, code review, and release recovery](docs/diagrams/02-factory-loops.png)

The proposed dashboard trace follows three loops.

- **Plan review.** Turn the request into requirements and tasks. Pair-loop review sends unresolved findings back to the planner. A human approves the resulting plan PR before implementation.
- **Code review.** Each worker uses a task branch and worktree. Its handoff records the current commit, test results, PR, and remaining work. The controller saves that handoff before closing the session. A changed PR head needs fresh review.
- **Release and recovery.** Required CI checks decide whether a reviewed change can merge. Regression runs on the actual merged commit. Staging then checks the artifact that would be promoted. Health monitoring can stop a rollout, trigger approved rollback, and verify recovery.

For checkout, a requirement ID can link the status-mapping unit test, the end-to-end checkout test, and the UI and accessibility review. The repo policy also specifies coverage and security checks, plus a performance test when the change warrants one. The dashboard should show which evidence cleared each gate and why a missing, failing, or stale check stopped progress.

## What you can try today

The preview has task scheduling, Git worktrees, separate worker and reviewer sessions, and a local dashboard. The [architecture](docs/ARCHITECTURE.md) describes the proposed intake skill, durable handoffs, and release gates.

For a demo, use one feature and three tasks. Run A and B in parallel, with C waiting for both to merge. Fail one required check, fix it, and use the dashboard to walk through the result.

## Run the preview

Requires Python 3.10+, Git, and Claude Code on macOS or Linux. PR workflows also use an authenticated GitHub CLI.

```bash
./bin/100xprism-factory init /tmp/my-epic --repo /absolute/path/to/demo-repo
```

Replace the example task in `/tmp/my-epic/factory.json`, then validate and review the plan.

```bash
./bin/100xprism-factory check /tmp/my-epic
./bin/100xprism-factory review-plan /tmp/my-epic
```

Approve the plan, then run these in separate terminals. The default merge policy requires a human to merge PRs.

```bash
./bin/100xprism-factory dashboard
./bin/100xprism-factory run /tmp/my-epic
```

Use `dashboard --demo` for the offline rollout traces. See the [architecture](docs/ARCHITECTURE.md) for state, handoffs, and release gates and the [epic plan](docs/EPIC-PLAN.md) for implementation milestones.
