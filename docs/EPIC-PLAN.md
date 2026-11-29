# Epic delivery implementation plan

Every epic starts from a versioned set of requirements and ends with evidence that its intended release is running and healthy. Deployment, monitoring, and recovery are typed tasks inside the epic. A merged PR is evidence for construction. Epic completion requires the production gates below.

## Epic workflow

```mermaid
flowchart LR
  Intake["Epic intake"] --> Plan["Approve plan revision"]
  Plan --> Build["Implement and independently review"]
  Plan --> Monitor["Instrument and verify alert route"]
  Build --> Merge["Verify exact merge candidate"]
  Merge --> Artifact["Build and attest artifact"]
  Artifact --> Staging["Deploy and verify staging"]
  Staging --> Canary["Deploy production canary"]
  Monitor --> Canary
  Canary --> Observe["Evaluate production health"]
  Observe -->|Healthy| Promote["Promote same artifact"]
  Promote --> Verify["Verify production observation window"]
  Verify -->|Healthy| Done["Close epic"]
  Observe -->|Breach| Rollback["Restore and verify previous artifact"]
  Verify -->|Breach| Rollback
  Rollback --> Remediate["Keep epic open for remediation"]
  Remediate --> Plan
```

The plan records approved requirements and test IDs, task dependencies, target service and environments, a release artifact definition, rollout limits, health thresholds and observation windows, and a rollback or recovery procedure. It also records the alert owner and policy for actions that require approval. Updating scope or release policy creates a new approved plan revision.

## Completion contract

| Gate | Required evidence |
|---|---|
| Feature coverage | Every approved requirement has passing acceptance evidence. Missing, skipped, and stale checks block closure. |
| Regression control | Required baseline tests and contract checks pass on the exact merge candidate. Staging verifies the built artifact. Coverage and accepted scope are recorded. |
| Release security | Independent CI completes the applicable source, dependency, secret, artifact, and infrastructure checks. Resolve confirmed release-scope findings before promotion. |
| Deployment | Confirm the same attested digest in staging and production. Record deployment identity, target environment, version and observed traffic state. |
| Monitoring | Verify instrumentation and alert routing before production. Require fresh canary and post-promotion health samples against the recorded thresholds and observation windows. |
| Recovery | A breached threshold pauses promotion and triggers the approved rollback or recovery policy. Record the restored digest and recovery checks. The epic remains open. |

## Implementation order

### 1. Controller and execution boundaries

- [ ] Persist immutable plan revisions, task attempts, leases and gate evidence. Bind evidence to the epic, revision, commit, artifact and environment where applicable.
- [ ] Protect state and holdouts outside worker workspaces. Give implementers, reviewers and delivery workflows separate identities. Move production merging out of agent sessions.
- [ ] Pin the merge candidate and check the configured target before releasing dependents. Persist external action IDs and reconcile after restarts. Test changed heads, wrong targets, duplicate events and late lease holders.

### 2. Release and operations in the same epic

- [ ] Introduce deployment and monitoring adapter contracts for one GitHub repository and one deployment target. Implement staging and production tasks using a protected pipeline with short-lived environment credentials.
- [ ] Build and attest the release once. Verify the digest in staging and use it for the production canary and promotion.
- [ ] Record monitoring readiness before rollout. Evaluate fresh synthetic probes and version-scoped latency and error telemetry during each window. Insufficient samples hold promotion.
- [ ] On a breach, restore the prior eligible version when the recovery policy permits it, then verify health. A failed recovery remains visible for the owner to act on. Keep the alerts active after epic closure.
- [ ] Test lost acknowledgments, deployment timeouts, unavailable telemetry, post-promotion regressions, migration compatibility and failed recovery.

### 3. Evidence and the live console

- [ ] Project ordered run events into snapshots, with replay on reconnect. Keep control state authoritative across CLI and console.
- [ ] Show requirements verified, exact artifact and environment, rollout progress, last observation, blocked reason, and recovery outcome. Preserve focus on updates and expose text states in the task list.
- [ ] Scope console access by project before shared hosting. Display structured activity and redact sensitive diagnostics.
- [ ] Prove a successful rollout and a rollback from the same console against a noncritical pilot service. Repeat while restarting the controller mid-deploy and mid-observation.

## Executable preview demos

Run `100xprism-factory demo healthy` and `100xprism-factory demo rollback`. The commands emit ordered evidence for the same simulated checkout epic. The healthy run ends `verified` with the candidate digest active. The rollback run records the breached health threshold, ends `open`, and restores the prior digest.

Run `100xprism-factory dashboard --demo` to inspect both traces in the console. The simulation uses a 1% error threshold and fixed health samples. The milestones above add real CI, environment and telemetry adapters.
