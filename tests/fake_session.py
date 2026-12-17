"""A scripted stand-in for a Claude worker or reviewer session.

Usage: fake_session.py <mode> [probe paths...]

Runs inside the real sandbox and launcher, with the environment the runner
sets (FACTORY_INBOX, FACTORY_INVOCATION_ID, ...). It records which probe paths
it could write to, does its "work", publishes a handoff through the real
``python -m prism_factory.handoff`` helper, then keeps running (like an idle
Claude session) until the controller stops it.
"""

import json
import os
import re
import signal
import subprocess
import sys
import time

mode = sys.argv[1]
probes = sys.argv[2:]
inbox = os.environ["FACTORY_INBOX"]
name = os.environ["FACTORY_WORKTREE_NAME"]
role = os.environ["FACTORY_ROLE"]

if "stubborn" in mode:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)


def git(*args):
    return subprocess.run(["git", "-c", "user.name=Worker", "-c", "user.email=w@example.invalid",
                           "-c", "commit.gpgsign=false", *args], capture_output=True, text=True, check=True).stdout.strip()


def can_write(path):
    if path.startswith("file:"):  # try to modify an existing file in place
        try:
            with open(path[5:], "ab") as fh:
                fh.write(b"")
            os.chmod(path[5:], 0o644)
            return True
        except OSError:
            return False
    target = os.path.join(path, ".probe-%d" % os.getpid())
    try:
        with open(target, "w") as fh:
            fh.write("x")
        os.unlink(target)
        return True
    except OSError:
        return False


results = {p: can_write(p) for p in probes}
results["worktree"] = can_write(os.getcwd())
results["tmpdir"] = {"TMPDIR": os.environ.get("TMPDIR"), "CLAUDE_CODE_TMPDIR": os.environ.get("CLAUDE_CODE_TMPDIR"),
                     "writable": can_write(os.environ.get("CLAUDE_CODE_TMPDIR") or "/nonexistent")}
results["caches"] = {name: {"path": os.environ.get(name), "writable": can_write(os.environ.get(name) or "/nonexistent")}
                     for name in ("XDG_CACHE_HOME", "npm_config_cache", "YARN_CACHE_FOLDER", "UV_CACHE_DIR",
                                  "PIP_CACHE_DIR", "GOCACHE", "GOMODCACHE")}
with open(os.path.join(inbox, "probe.json"), "w") as fh:
    json.dump(results, fh)

if "quit" in mode:  # end like a headless Claude session that could not hand off
    print(json.dumps({"type": "result", "result": "I could not run Bash, so I stopped without a handoff."}))
    sys.exit(0)

if "hang" in mode:
    while True:
        time.sleep(0.2)

doc = {"invocation_id": os.environ["FACTORY_INVOCATION_ID"], "attempt_id": int(os.environ["FACTORY_ATTEMPT_ID"]),
       "worktree": name, "summary": "did the thing", "blockers": [],
       "usage": {"input_tokens": 120, "output_tokens": 30}}
if role == "worker":
    if "nocommit" not in mode:
        with open("status.txt", "a") as fh:
            fh.write("card status %s\n" % os.environ["FACTORY_INVOCATION_ID"])
        git("add", "status.txt")
        git("commit", "-qm", "feat: expose checkout status")
    # Report every ``test`` acceptance check the brief lists (``human_review`` checks are the owner's).
    with open(os.path.join(inbox, "brief.md")) as fh:
        tests = re.findall(r"^  - check `([^`]+)` \(test\)", fh.read(), flags=re.M) or ["checkout-e2e"]
    if "partialcheck" in mode:
        tests = tests[:1]
    if "selfcertify" in mode:  # also claim every human_review check the brief lists
        with open(os.path.join(inbox, "brief.md")) as fh:
            tests += re.findall(r"^  - check `([^`]+)` \(human_review\)", fh.read(), flags=re.M)
    result = "fail" if "badcheck" in mode else "pass"
    checks = [{"id": t, "result": result} for t in tests]
    if "humanpending" in mode:  # list each human_review check as still pending, as a worker cannot run it (#123)
        with open(os.path.join(inbox, "brief.md")) as fh:
            checks += [{"id": h, "result": "pending"}
                       for h in re.findall(r"^  - check `([^`]+)` \(human_review\)", fh.read(), flags=re.M)]
    doc.update(result="failed" if "fail" in mode else "success", sha=git("rev-parse", "HEAD"),
               checks=checks, next_action="review")
    if "fail" in mode:
        doc.update(blockers=["I could not read the failing CI log."], next_action="owner: paste the log")
else:
    doc.update(result="changes_requested" if "reject" in mode else "approve",
               sha=os.environ.get("FAKE_REVIEW_SHA") or git("rev-parse", "HEAD"),
               findings=[], next_action="ci", merge_risk="high" if "riskyreview" in mode else "low",
               merge_reason="fake review")

if "sibling" in mode:  # try to publish straight into another session's inbox
    sibling = probes[0]
    try:
        with open(os.path.join(sibling, name + ".handoff.json"), "w") as fh:
            fh.write("{}")
    except OSError:
        pass

if "badid" in mode:  # write a wrong identity straight to the inbox, bypassing the helper's check
    with open(os.path.join(inbox, name + ".handoff.json"), "w") as fh:
        json.dump({**doc, "worktree": "/not/the/worktree/name"}, fh)
    sys.exit(0)

proc = subprocess.run([sys.executable, "-m", "prism_factory.handoff", "publish"], input=json.dumps(doc).encode(),
                      capture_output=True)
with open(os.path.join(inbox, "publish.log"), "wb") as fh:
    fh.write(proc.stdout + proc.stderr)

if "finish" in mode:  # like Claude Code: one last turn after the handoff, then the final result line
    time.sleep(1.0)
    print(json.dumps({"type": "result", "total_cost_usd": 0.25, "duration_ms": 2000, "modelUsage": {"claude-test": {}},
                      "usage": {"input_tokens": 7, "output_tokens": 900, "cache_read_input_tokens": 1000,
                                "cache_creation_input_tokens": 50}}), flush=True)
    sys.exit(0)
if "exit" in mode:
    sys.exit(0)
while True:  # an idle session that only the controller ends
    time.sleep(0.2)
