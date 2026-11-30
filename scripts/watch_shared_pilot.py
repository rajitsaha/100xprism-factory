"""Mirror protected CI steps and the signed-in run's trace into the factory dashboard."""
import argparse
from datetime import datetime
from pathlib import Path
import subprocess
import tempfile
import time

from shared_staging_pilot import REPO, SITE, REQUIREMENTS, github
from staging_pilot import read, write


def timestamp(value):
    if value:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    return time.time()


def run_events(jobs):
    events = []
    for job in jobs:
        if job["status"] != "completed":
            events.append((job["name"], job["status"], job.get("started_at")))
        for step in job["steps"]:
            if step["status"] != "queued":
                events.append((step["name"], step["conclusion"] or step["status"],
                               step.get("completed_at") or step.get("started_at")))
    return [{"sequence": i, "timestamp": timestamp(at), "phase": phase,
             "outcome": outcome, "detail": "GitHub Actions job status."}
            for i, (phase, outcome, at) in enumerate(events, 1)]


def ordered(events):
    events.sort(key=lambda entry: entry["timestamp"])
    for i, entry in enumerate(events, 1):
        entry["sequence"] = i
    return events


def watch(run_id, state):
    path = state / "run" / "snapshot.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    ci_url = f"https://github.com/{REPO}/actions/runs/{run_id}"
    while True:
        run = github(f"repos/{REPO}/actions/runs/{run_id}")
        if (run["path"] != ".github/workflows/shared-staging-pilot.yml"
                or run["head_branch"] != "codex/factory-shared-staging"):
            raise ValueError("run is not from the protected factory staging workflow")
        attempt = run["run_attempt"]
        endpoint = f"repos/{REPO}/actions/runs/{run_id}/attempts/{attempt}/jobs"
        jobs = github(endpoint)["jobs"]
        completed = run["status"] == "completed"
        events = run_events(jobs)
        events.append({"phase": "Protected CI", "outcome": run["status"],
                       "timestamp": timestamp(run["created_at"]), "detail": ci_url})
        if completed:
            with tempfile.TemporaryDirectory() as directory:
                result = subprocess.run(
                    ["gh", "run", "download", str(run_id), "--repo", REPO, "--dir", directory,
                     "--name", f"factory-pilot-trace-{attempt}"], capture_output=True, timeout=30, check=False)
                if result.returncode == 0:
                    trace = read(Path(directory) / "snapshot.json")
                    trace["events"] = ordered(events + trace["events"])
                    write(path, trace)
                    return 0 if run["conclusion"] == "success" else 1
        write(path, {"epic": "Checkout status: shared staging", "environment": "shared staging",
                     "endpoint": SITE + "checkout.json", "revision": 1, "requirements": REQUIREMENTS,
                     "status": "needs attention" if completed else run["status"], "events": ordered(events)})
        if completed:
            return 1
        time.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", type=int)
    parser.add_argument("state", type=Path)
    args = parser.parse_args()
    raise SystemExit(watch(args.run_id, args.state))
