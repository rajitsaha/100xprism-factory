# 100xPrism Factory

A demo of how an engineering team can use Claude Code to take a feature from request to verified release. Factory gives workers the same 100xPrism workflow, tracks each task in a Git worktree, and shows which checks cleared or blocked delivery.

![AI development lifecycle](docs/diagrams/01-ai-development-lifecycle.png)

## Demo

Use one feature and three tasks. Run tasks A and B in parallel. Task C waits for both merges and their regression checks. Fail a required check, fix it, and show the dashboard record both decisions. Measure time to an approved plan, review wait, rework, and time to a healthy release.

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
