# 100xPrism Factory

**A governed AI development lifecycle you can demonstrate from Claude Code.**

100xPrism Factory explores a leadership question. How can an engineering organization give teams a consistent way to use coding agents and tell whether that improves product delivery? The Factory turns a feature request into a reviewed plan, gives each task a traceable Claude session, and uses GitHub and CI evidence to decide when code is ready to merge and release. The dashboard shows where the work moved and where it waited.

![AI development lifecycle from feature request to monitored release](docs/diagrams/01-ai-development-lifecycle.png)

## The demonstration

Take one small feature through a disposable GitHub repo. Start in Claude Code, agree on the acceptance criteria, and approve the plan. Run two independent tasks in parallel and queue a third behind their verified merges. Fail a required check, show the blocked decision, then repair it and review again. End with a dashboard trace that ties requirements to tests, reviewers, the merged commit, and the deployed artifact.

Claude Code is the first worker runtime. Claude Code and Codex can both serve as entry points. The Factory can reuse 100xPrism's skills, hooks, workflows, and pair-loop, with a project policy that specifies which steps are required.

## Try the current preview

Use Python 3.10+ and Git on macOS or Linux. Real Claude worker sessions need a configured Claude Code CLI. PR workflows also need GitHub CLI authentication.

Create an epic and replace the example task in its `factory.json`.

```bash
./bin/100xprism-factory init /tmp/my-epic --repo /absolute/path/to/demo-repo
```

Validate the task graph and run an independent plan review.

```bash
./bin/100xprism-factory check /tmp/my-epic
./bin/100xprism-factory review-plan /tmp/my-epic
```

Review the result before calling `run`. The default policy waits for a human to merge each PR. Open the dashboard in a second terminal.

```bash
./bin/100xprism-factory dashboard
./bin/100xprism-factory run /tmp/my-epic
```

Use `./bin/100xprism-factory dashboard --demo` for the offline release examples. Use the [architecture] to see the proposed repo setup, state manager, and release policy. The [epic plan] describes the milestones that extend the current preview.

[architecture]: docs/ARCHITECTURE.md
[epic plan]: docs/EPIC-PLAN.md
