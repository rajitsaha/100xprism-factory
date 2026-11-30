"""Deploy a release-backed checkout endpoint to a dedicated local staging service."""
import hashlib
import json
import os
import re
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

PLAN = {
    "epic": "Checkout status",
    "revision": 1,
    "environment": "local staging",
    "requirements": {
        "checkout-status": "Serve the candidate checkout status over HTTP.",
        "recovery": "After a staging health breach, serve the baseline digest again.",
    },
    "policy": {"healthy_http_status": 200, "breaches_before_rollback": 1,
               "recovery_samples": 3, "probe_interval_seconds": 1},
}
BASELINE = {"version": "1", "checkout_status": "Checkout ready"}
CANDIDATE = {"version": "2", "checkout_status": "Checkout ready for card payments"}


def encode(value):
    return json.dumps(value, sort_keys=True).encode("utf-8")


def write(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(encode(value))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def read(path):
    return json.loads(path.read_bytes())


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def artifact_path(state, identity):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", identity):
        raise ValueError("invalid release digest")
    return state / "artifacts" / identity.removeprefix("sha256:")


def build(state, release):
    identity = digest(encode(release))
    write(artifact_path(state, identity), release)
    return identity


class StageHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/checkout":
            self.send_error(404)
            return
        status, payload = 503, {"error": "no verified release available"}
        try:
            route = read(self.server.state / "route.json")
            identity = route["digest"]
            data = artifact_path(self.server.state, identity).read_bytes()
            if digest(data) == identity:
                payload = {"digest": identity, **json.loads(data)}
                if route["fault"]:
                    payload["error"] = "staging drill: checkout dependency unavailable"
                else:
                    status = 200
        except (OSError, ValueError, KeyError):
            pass
        body = encode(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Stage(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, state, port):
        self.state = state
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        super().__init__(("127.0.0.1", port), StageHandler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        try:
            write(state / "stage.json", {"port": self.server_port})
        except OSError:
            self.server_close()
            raise


def probe(origin):
    opener = build_opener(ProxyHandler({}))
    start = time.monotonic()
    try:
        response = opener.open(f"{origin}/checkout", timeout=3)
    except HTTPError as error:
        response = error
    with response:
        return {**json.load(response), "http_status": response.status,
                "latency_ms": round((time.monotonic() - start) * 1000, 2)}


def snapshot(state):
    try:
        return read(state / "run" / "snapshot.json")
    except FileNotFoundError:
        return None


def run(state, *, interval=None):
    if interval is None:
        interval = PLAN["policy"]["probe_interval_seconds"]
    port = int(read(state / "stage.json")["port"])
    if not 1 <= port <= 65535:
        raise ValueError("invalid staging port")
    origin = f"http://127.0.0.1:{port}"
    run_dir = state / "run"
    run_dir.mkdir(mode=0o700)
    write(run_dir / "plan-r1.json", PLAN)
    result = {**PLAN, "status": "running", "endpoint": f"{origin}/checkout", "events": []}

    def record(phase, outcome, detail, **evidence):
        events = result["events"]
        events.append({"sequence": len(events) + 1, "timestamp": time.time(),
                       "phase": phase, "outcome": outcome, "detail": detail, **evidence})
        write(run_dir / "snapshot.json", result)

    def activate(identity, fault=False):
        write(state / "route.json", {"digest": identity, "fault": fault})

    def observe(phase, identity, release, expected_status, requirement=None):
        sample = probe(origin)
        passed = (sample.get("digest") == identity and sample["http_status"] == expected_status
                  and sample.get("checkout_status") == release["checkout_status"])
        if expected_status == 503:
            passed = passed and sample.get("error") == "staging drill: checkout dependency unavailable"
        else:
            passed = passed and "error" not in sample
        result["active_digest"] = sample.get("digest")
        outcome = ("breach" if expected_status == 503 else "passed") if passed else "failed"
        evidence = {key: sample[key] for key in ("digest", "http_status", "latency_ms") if key in sample}
        if requirement and passed:
            evidence["requirement"] = requirement
        record(phase, outcome, f"GET /checkout, expected HTTP {expected_status}.", **evidence)
        if not passed:
            raise ValueError("probe did not match the expected release and HTTP response")

    record("Intake", "recorded", "Add card-payment status to the checkout endpoint.")
    record("Plan revision 1", "recorded", "Require HTTP 200 and the expected digest and checkout status. Restore the baseline after one breach and verify three fresh samples.")
    healthy = PLAN["policy"]["healthy_http_status"]
    previous = candidate = None
    candidate_active = breach = recovered = False
    try:
        (state / "artifacts").mkdir()
        previous = build(state, BASELINE)
        candidate = build(state, CANDIDATE)
        result.update(previous_digest=previous, candidate_digest=candidate)
        record("Build", "passed", "Built baseline and candidate release artifacts.", digest=candidate)
        activate(previous)
        record("Baseline deployment", "deployed", "Routed staging traffic to the baseline.", digest=previous)
        observe("Monitoring readiness", previous, BASELINE, healthy)
        time.sleep(interval)
        candidate_active = True
        activate(candidate)
        record("Staging deployment", "deployed", "Routed staging traffic to the candidate.", digest=candidate)
        observe("Checkout acceptance", candidate, CANDIDATE, healthy, "checkout-status")
        time.sleep(interval)
        activate(candidate, fault=True)
        record("Fault injection", "enabled", "Made the candidate checkout dependency unavailable for the drill.", digest=candidate)
        observe("Staging monitoring", candidate, CANDIDATE, 503)
        breach = True
    except (OSError, ValueError, KeyError) as error:
        record("Pilot", "failed", f"Could not finish the rollout ({type(error).__name__}).")
    finally:
        if candidate_active:
            try:
                activate(previous)
                record("Rollback", "deployed", "Routed staging traffic back to the baseline.", digest=previous)
                count = PLAN["policy"]["recovery_samples"]
                for index in range(count):
                    time.sleep(interval)
                    observe(f"Recovery {index + 1}/{count}", previous, BASELINE, healthy,
                            "recovery" if index + 1 == count else None)
                recovered = True
            except (OSError, ValueError, KeyError) as error:
                record("Recovery", "failed", f"Could not verify the baseline ({type(error).__name__}).")
        result["status"] = "open" if breach and recovered else "needs attention"
        detail = ("Baseline recovery verified. The epic remains open after the staging breach."
                  if breach and recovered else "The staging drill requires owner review.")
        record("Epic", result["status"], detail)
    return 0 if breach and recovered else 1
