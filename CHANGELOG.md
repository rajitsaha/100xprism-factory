# Changelog

All notable changes to 100xPrism Factory are recorded here. Versions follow [semantic versioning](https://semver.org/). The newest release section must match the package version; `scripts/check_version.py` enforces it.

## [Unreleased]

## [0.1.0] - 2026-12-05

First public release, on PyPI and npm as `100xprism-factory`.

### Added

- `/factory` Claude Code skill and the `100xprism-factory` CLI: intake for a feature request, `EPIC-<n>`, or `TASK-<n>`, with JSON results and stable exit codes.
- Draft plans with immutable revisions, plan PR publishing, and issue reconciliation after a human merges the plan.
- Claude workers in sandboxed Git worktrees (Seatbelt on macOS, bubblewrap on Linux) with durable handoffs, independent review of the exact PR head, CI repair, and conflict retries.
- Merge decisions per task (`human`, `auto`, or `decide`), owner controls, a dependency-aware scheduler with a parallelism limit, and restart reconciliation.
- Live loopback dashboard with token-authenticated access, event replay, and AI spend per PR, feature, and product.
- Release flow: baseline, protected staging through the Docker provider, a breach-and-recovery drill with alert receipts, and cleanup after a verified release.
- SQLite by default with no server needed; optional PostgreSQL through `FACTORY_DATABASE_URL` or a Factory-managed Compose service.
- Distribution: PyPI wheel and sdist, an npm package that runs the bundled Python source with a local Python 3.11+ (falling back to `uvx`), `python -m prism_factory`, and a tag-driven release workflow.
