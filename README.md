# 100xPrism Factory

An experimental, self-hosted runtime for software epics. The preview runs a task DAG across headless coding agents in Git worktrees, records independent reviews, and shows the work in a live local console.

The [epic plan](docs/EPIC-PLAN.md) defines production deployment, monitoring, and rollback as required parts of the same epic. The runtime covers planning through PR delivery and includes a local staging pilot. The rollout demos exercise the proposed completion behavior with simulated deployments and health samples.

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

## Live staging pilot

Create a fresh state directory and run the three commands in separate terminals, using
the same absolute path for `PILOT_DIR` in each terminal. Start the staging service
and the dashboard before running the controller.

```bash
PILOT_DIR=$(mktemp -d)
printf '%s\n' "$PILOT_DIR"
./bin/100xprism-factory stage-pilot "$PILOT_DIR"
./bin/100xprism-factory dashboard --pilot "$PILOT_DIR"
./bin/100xprism-factory run-pilot "$PILOT_DIR"
```

The local staging service serves a digest-verified checkout release over loopback
HTTP. The controller records intake and the plan revision, deploys the baseline
and candidate, verifies the candidate response, then injects a checkout dependency
failure. A measured HTTP 503 triggers rollback. Three fresh HTTP 200 responses
from the baseline verify recovery, and the epic stays open. The dashboard shows
each event as it is recorded and reloads the evidence when reopened.

The command above uses a local staging service. The shared staging drill is
defined in `.github/workflows/shared-staging-pilot.yml`. It uses the factory's
dedicated GitHub Pages site and the `github-pages` review gate. The authorized
pilot branch is `codex/factory-shared-staging`.

The workflow publishes the candidate checkout, then withdraws its checkout
endpoint to produce HTTP 404 while the candidate release marker remains live.
After reading back the drill's GitHub issue, the workflow restores the baseline
checkout bytes and verifies their digest in three fresh HTTP 200 responses.
The `factory-pilot-trace-<attempt>` workflow artifact contains the recorded
plan and observations. To follow a GitHub Actions run in the local dashboard, use
a fresh `PILOT_DIR` and start these commands in separate terminals.

```bash
./bin/100xprism-factory dashboard --pilot "$PILOT_DIR"
python3 scripts/watch_shared_pilot.py "$RUN_ID" "$PILOT_DIR"
```

Controller restart recovery remains a future milestone.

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
