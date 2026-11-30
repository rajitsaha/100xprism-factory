"""Capture checkout observations and issue delivery from the protected staging run."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from uuid import uuid4

from staging_pilot import BASELINE, CANDIDATE, PLAN, digest, encode, read, write

REPO = "rajitsaha/100xprism-factory"
SITE = "https://rajitsaha.github.io/100xprism-factory/"
TRACE = Path("pilot-evidence/snapshot.json")
RELEASES = Path("pilot-artifacts")
REQUIREMENTS = {**PLAN["requirements"], "alert-delivery": "Verify the stored GitHub issue alert."}


def record(run, phase, outcome, detail, **evidence):
    run["events"].append({"sequence": len(run["events"]) + 1, "timestamp": time.time(),
                          "phase": phase, "outcome": outcome, "detail": detail, **evidence})
    write(TRACE, run)


def build():
    TRACE.parent.mkdir()
    run = {**PLAN, "epic": "Checkout status: shared staging", "environment": "shared staging",
           "endpoint": SITE + "checkout.json", "status": "running", "events": [],
           "requirements": REQUIREMENTS, "policy": {**PLAN["policy"], "drill_fault_http_status": 404},
           "previous_digest": digest(encode(BASELINE)), "candidate_digest": digest(encode(CANDIDATE))}
    write(TRACE.parent / "plan-r1.json", {key: run[key] for key in (
        "revision", "environment", "requirements", "policy")})
    record(run, "Intake", "recorded", "Roll out the checkout card-payment status to dedicated staging.")
    record(run, "Plan revision 1", "recorded", "Induce an HTTP 404, verify issue delivery, and restore the baseline.")
    record(run, "Protected deployment", "approved",
           f"https://github.com/{REPO}/actions/runs/{os.environ['GITHUB_RUN_ID']}")
    for name, release in (("baseline", BASELINE), ("candidate", CANDIDATE),
                          ("fault", CANDIDATE), ("rollback", BASELINE)):
        target = RELEASES / name
        target.mkdir(parents=True)
        (target / "index.html").write_text("<!doctype html><title>Factory staging</title><h1>Factory staging</h1>")
        (target / "release.json").write_bytes(encode(release))
        if name != "fault":
            (target / "checkout.json").write_bytes(encode(release))
    record(run, "Build", "passed", "Built baseline, candidate, and fault site artifacts.", digest=run["candidate_digest"])


def fetch(path):
    start = time.monotonic()
    try:
        response = urlopen(f"{SITE}{path}?probe={uuid4().hex}", timeout=6)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.read(65536), round((time.monotonic() - start) * 1000, 2)


def observe(run, phase, identity, expected, requirement=None):
    deadline = time.monotonic() + 120
    evidence = {}
    while time.monotonic() < deadline:
        try:
            release_status, release, _ = fetch("release.json")
            status, checkout, latency = fetch("checkout.json")
            observed = digest(release) if release_status == 200 else None
            evidence = {"http_status": status, "latency_ms": latency}
            if observed:
                evidence["digest"] = observed
            if observed == identity and status == expected and (expected != 200 or digest(checkout) == identity):
                run["active_digest"] = observed
                if requirement:
                    evidence["requirement"] = requirement
                record(run, phase, "passed" if expected == 200 else "breach",
                       f"Verified the release digest and measured checkout HTTP {status}.", **evidence)
                return
        except (URLError, TimeoutError, OSError):
            pass
        time.sleep(2)
    record(run, phase, "failed", f"Expected checkout HTTP {expected} and the approved digest.", **evidence)
    raise SystemExit(1)


def github(*args):
    response = subprocess.check_output(["gh", "api", *args], text=True, timeout=20)
    return json.loads(response)


def deliver_alert(run):
    run_id = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    message = (f"Factory staging drill run {run_id}, attempt {attempt}.\n\n"
               f"Checkout returned HTTP 404 on candidate `{run['candidate_digest']}`.\n\n"
               f"[Protected CI run](https://github.com/{REPO}/actions/runs/{run_id})")
    try:
        sent = github("--method", "POST", f"repos/{REPO}/issues", "-f",
                      "title=Factory staging drill: checkout unavailable", "-f", f"body={message}")
        stored = github(f"repos/{REPO}/issues/{int(sent['number'])}")
        if stored["state"] != "open" or stored["body"] != message:
            raise ValueError("GitHub issue receipt did not match the alert")
        record(run, "Alert delivery", "verified", stored["html_url"], requirement="alert-delivery")
    except (subprocess.SubprocessError, ValueError, KeyError):
        record(run, "Alert delivery", "failed", "Could not verify the GitHub issue receipt.")
        raise SystemExit(1)


def main(step):
    if step == "build":
        build()
        return
    run = read(TRACE)
    previous, candidate = run["previous_digest"], run["candidate_digest"]
    if step == "baseline":
        record(run, "Baseline deployment", "deployed", "GitHub Pages published the baseline.", digest=previous)
        observe(run, "Monitoring readiness", previous, 200)
    elif step == "candidate":
        record(run, "Staging deployment", "deployed", "GitHub Pages published the candidate.", digest=candidate)
        observe(run, "Checkout acceptance", candidate, 200, "checkout-status")
    elif step == "breach":
        record(run, "Fault injection", "enabled", "Withdrew checkout from the candidate staging site.")
        observe(run, "Staging monitoring", candidate, 404)
    elif step == "alert":
        deliver_alert(run)
    elif step == "recovery":
        record(run, "Rollback", "deployed", "GitHub Pages published the original baseline bytes.", digest=previous)
        for i in range(1, 4):
            observe(run, f"Recovery {i}/3", previous, 200, "recovery" if i == 3 else None)
            time.sleep(1)
    elif step == "finish":
        verified = {item.get("requirement") for item in run["events"]}
        passed = set(REQUIREMENTS) <= verified
        run["status"] = "open" if passed else "needs attention"
        record(run, "Epic", run["status"], "Alert delivered and baseline restored. Epic remains open."
               if passed else "The protected run is missing required evidence.")
        if not passed:
            raise SystemExit(1)
    else:
        raise SystemExit(f"Unknown step: {step}")


if __name__ == "__main__":
    main(sys.argv[1])
