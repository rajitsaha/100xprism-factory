# Contributing to 100xPrism Factory

This guide covers the contributor workflow: the checkout skill, the launcher, and the automated tests.

## Claude Code smoke test

Use macOS or Linux with Git, Python 3.11+ with SQLite support, Claude Code, 100xPrism, and a running Docker Engine.

```bash
git clone https://github.com/rajitsaha/100xprism-factory.git
cd 100xprism-factory
100xprism init
claude
```

Choose **Claude Code** in `100xprism init`. In Claude Code, run the skill shipped in the checkout.

```text
/factory-dev Show whether card payments are available on the checkout page
```

`/factory-dev` runs the source in this checkout and shows its path. It uses the same intake and draft handlers as the installed `/factory`. Claude Code can prioritize a personal skill over a project skill of the same name, so the development name lets contributors test their edits even with a released Factory installed. [Claude Code skill precedence](https://code.claude.com/docs/en/skills#resolve-skills-that-share-a-name)

Save a draft, then use its actual IDs with `/factory-dev <epic ID>` and `/factory-dev <task ID>`. The development skill stores drafts in a per-checkout directory under the user's Factory state root, outside the checkout. Development mode is local-only. Tests that write to GitHub or deploy use a separate disposable repo with explicitly approved credentials.

## Automated tests

Run from the repo root:

```bash
python3 scripts/run_tests.py              # everything, test modules in parallel: about a minute
python3 scripts/run_tests.py test_plan    # one module
```

The automated suite runs with a temporary home, disposable Git fixtures, a scripted stand-in for Claude sessions, and a fake GitHub. The offline suite uses a stub Docker readiness check. The sandbox enforcement tests run under the real OS sandbox (Seatbelt on macOS, bubblewrap on Linux CI). The dashboard UI logic runs under `node --test` when Node is installed. The PostgreSQL tests and the real Docker staging drill run when psycopg, Docker, and the local `postgres:16-alpine` image are present. The manual Claude smoke test requires a running engine. The separate Claude Code smoke test verifies that the project skill can load, invoke the checkout, and reopen its saved draft.

## Submit a change

1. Choose a task from the [implementation plan](docs/IMPLEMENTATION-PLAN.md) and create a focused branch.
2. Exercise the behavior with a focused test and run the full suite. For changes to install, intake, or the skill, repeat the checkout-to-Claude smoke test.
3. In the PR, link the plan task and include the commands and results. If the behavior changes, explain what a contributor will see. Keep generated skill copies, local state, and transcripts out of the PR.

## Release

Maintainers publish to PyPI, GHCR, and npm by pushing a `vX.Y.Z` tag. [RELEASING.md](RELEASING.md) covers the one-time registry setup, the version bump, and recovery from a failed publish.
