# 100xPrism Factory

An experimental, self-hosted runtime for software epics. The preview runs a task DAG across headless coding agents in Git worktrees, records independent reviews, and shows the work in a live local console.

The [epic plan](docs/EPIC-PLAN.md) defines production deployment, monitoring, and rollback as required parts of the same epic. The current runtime covers planning through PR delivery. The rollout demos exercise the proposed completion behavior with simulated deployments and health samples.

## Get started

Requirements are Python 3.10+ and Git on macOS or Linux. A real coding run also needs the configured agent CLI and its credentials. GitHub PR workflows use `gh`.

```bash
git clone https://github.com/rajitsaha/100xprism-factory.git
cd 100xprism-factory
./bin/100xprism-factory --version
./bin/100xprism-factory init /tmp/my-epic --repo /absolute/path/to/project
./bin/100xprism-factory check /tmp/my-epic
./bin/100xprism-factory dashboard
```

Replace the example task in `factory.json` with your approved plan. Run `review-plan <dir>` before `run <dir>`. Use a disposable repository for the preview and keep the default manual PR merge policy for shared branches. The console binds to loopback and displays status, dependencies, agent activity, reviews, CI, and PRs.

Add this checkout's `bin` directory to your PATH to invoke `100xprism-factory` from other directories. 100xPrism users may use `/factory` or `/100x factory` to invoke the same CLI when the optional integration is installed.

## Offline rollout demos

```bash
./bin/100xprism-factory demo healthy
./bin/100xprism-factory demo rollback
./bin/100xprism-factory dashboard --demo
```

The healthy run stages one artifact, deploys it to a simulated canary, checks production health, promotes the same artifact, and closes the epic after the observation window. The rollback run breaches the error threshold, restores the previous artifact, verifies recovery, and leaves the epic open. Both demos run without agent, GitHub, or cloud credentials.

The synthetic task fixture also demonstrates the live board and its task states.

```bash
factory_demo_dir=$(mktemp -d)
export FACTORY_REGISTRY="$factory_demo_dir/registry.json"
export FACTORY_LIVE_PR_FIXTURE="$factory_demo_dir/epic/prs.json"
python3 scripts/fixtures/factory_demo.py "$factory_demo_dir/epic" --once --register
./bin/100xprism-factory dashboard
```

## Development

```bash
python3 -m unittest discover -s scripts -p 'test_*.py'
```

The runtime originated in [100xPrism PR #120](https://github.com/rajitsaha/100xprism/pull/120). The factory console lives here alongside the runtime. The 100xPrism analytics dashboard serves its existing token history workflow.

[MIT license](LICENSE)
