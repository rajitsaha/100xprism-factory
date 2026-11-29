"""Deterministic, offline demonstration of an epic's release and health gates."""
import hashlib


def run_demo(scenario):
    if scenario not in ("healthy", "rollback"):
        raise ValueError(f"unknown rollout demo: {scenario}")

    previous = "sha256:" + hashlib.sha256(b"checkout-v1").hexdigest()
    artifact = "sha256:" + hashlib.sha256(b"checkout-v2").hexdigest()
    events = []

    def record(phase, outcome, detail, **evidence):
        events.append({
            "sequence": len(events) + 1, "phase": phase, "outcome": outcome, "detail": detail, **evidence,
        })

    record("Plan", "passed", "Approved checkout epic and its required behavior.")
    record("Acceptance", "passed", "All three requirements verified. Baseline and security checks passed.")
    record("Staging", "passed", "Deployed and verified the candidate artifact.", digest=artifact)
    record("Monitoring readiness", "passed", "Checkout probe and alert route are ready.")
    record("Production canary", "deployed", "Sent 5% of simulated traffic to the candidate.", digest=artifact)
    samples = (0.2, 0.3, 0.2) if scenario == "healthy" else (0.2, 2.4)
    for sample in samples:
        healthy = sample < 1.0
        record("Production monitoring", "passed" if healthy else "failed",
               f"Checkout error rate {sample:g}% with a 1% limit.", digest=artifact, error_rate_pct=sample)
        if not healthy:
            record("Rollback", "restored", "Restored the previous artifact and verified recovery.", digest=previous)
            record("Epic", "open", "The failed rollout requires remediation and re-verification.")
            return {"scenario": scenario, "simulated": True, "epic_status": "open",
                    "active_digest": previous, "candidate_digest": artifact, "events": events}

    record("Production promotion", "deployed", "Promoted the verified artifact to all simulated traffic.", digest=artifact)
    record("Post-rollout monitoring", "passed", "Checkout probes and service health passed the observation window.",
           digest=artifact)
    record("Epic", "verified", "Required behavior, deployment and production health verified.")
    return {"scenario": scenario, "simulated": True, "epic_status": "verified",
            "active_digest": artifact, "candidate_digest": artifact, "events": events}
