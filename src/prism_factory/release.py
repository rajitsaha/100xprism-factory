"""REL-01: stage an epic's pinned artifact and run a recovery drill.

The controller never improvises a release. It requires:

* every required task ``verified`` and one **pinned merged SHA** on the
  target branch that contains every task's merge commit;
* an **approved release policy** (health threshold, sample floor, alert
  destination and receipt criteria, recovery procedure) whose approval is
  still fresh;
* the **prior eligible baseline digest** recorded before anything deploys.

It builds the artifact once, deploys it, and verifies that the target is
running exactly that digest. It then collects samples until the floor is
met. On a breach it raises an alert and verifies the receipt independently.
Under the approved policy it restores the baseline, re-checks the restored
digest, and gathers fresh samples. A recovered rollback leaves the epic open
for remediation; a failed recovery needs a human owner. Every step is
persisted before the next one runs, so a controller restart resumes the
release instead of deploying twice.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .errors import Conflict, InvalidInput, NotFound
from .redact import redact
from .store import Store, utcnow

STEPS = ("pinned", "baseline", "built", "deployed", "digest_verified", "observed", "alerted", "receipt_verified",
         "rollback_requested", "rolled_back", "restored_verified", "recovered")
# Persisted recovery phases, in order; a restarted controller resumes from the recorded one.
RECOVERY_PHASES = ("alerting", "rolling_back", "verifying_restore", "sampling", "done")


# ---------------------------------------------------------------- policy


@dataclass
class ReleasePolicy:
    target: str
    health_endpoint: str
    max_error_rate: float
    sample_floor: int
    sample_interval: float
    alert_destination: str           # file:<path> | github-issue
    receipt_criteria: str            # what proves the alert was delivered
    recovery: str                    # rollback_to_baseline
    migration_recovery: str          # none | forward_fix (documented; staging uses none)
    approved_by: str
    approved_at: str
    valid_for_seconds: int
    extra: dict = field(default_factory=dict)

    REQUIRED = ("target", "health_endpoint", "max_error_rate", "sample_floor", "alert_destination",
                "receipt_criteria", "recovery", "approved_by", "approved_at")

    @classmethod
    def parse(cls, doc: dict) -> "ReleasePolicy":
        missing = [k for k in cls.REQUIRED if doc.get(k) in (None, "")]
        if missing:
            raise InvalidInput("invalid_release_policy", f"Release policy is missing: {', '.join(missing)}.",
                               missing=missing)
        if doc["recovery"] != "rollback_to_baseline":
            raise InvalidInput("invalid_release_policy", "Only recovery 'rollback_to_baseline' is supported.")
        rate = float(doc["max_error_rate"])
        floor = int(doc["sample_floor"])
        if not 0 <= rate < 1 or floor < 1:
            raise InvalidInput("invalid_release_policy", "max_error_rate must be in [0, 1) and sample_floor >= 1.")
        endpoint = str(doc["health_endpoint"])
        if not endpoint.startswith(("http://", "https://")):
            raise InvalidInput("invalid_release_policy", "health_endpoint must be an http(s) URL.")
        dest = str(doc["alert_destination"])
        if not (dest.startswith("file:") or dest == "github-issue"):
            raise InvalidInput("invalid_release_policy", "alert_destination must be file:<path> or github-issue.")
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(target=str(doc["target"]), health_endpoint=str(doc["health_endpoint"]), max_error_rate=rate,
                   sample_floor=floor, sample_interval=float(doc.get("sample_interval", 1.0)),
                   alert_destination=dest, receipt_criteria=str(doc["receipt_criteria"]),
                   recovery=doc["recovery"], migration_recovery=str(doc.get("migration_recovery", "none")),
                   approved_by=str(doc["approved_by"]), approved_at=str(doc["approved_at"]),
                   valid_for_seconds=int(doc.get("valid_for_seconds", 86400)),
                   extra={k: v for k, v in doc.items() if k not in known})

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}  # type: ignore[attr-defined]

    def digest(self) -> str:
        body = {k: v for k, v in self.as_dict().items()}
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()

    def check_fresh(self, now: _dt.datetime) -> None:
        approved = _parse(self.approved_at)
        if approved is None or now - approved > _dt.timedelta(seconds=self.valid_for_seconds) or approved > now:
            raise Conflict("stale_release_approval", f"The release policy approval by {self.approved_by} at "
                           f"{self.approved_at} is no longer valid; get a fresh approval.")


def _parse(value: str | None):
    if not value:
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_dt.timezone.utc)


# ---------------------------------------------------------------- providers


class Provider(Protocol):
    def current_digest(self, target: str) -> str | None: ...

    def contains(self, sha: str, ancestor: str) -> bool: ...  # is ``ancestor`` in the history of ``sha``?

    def build(self, sha: str) -> str: ...

    def deploy(self, target: str, digest: str) -> str: ...

    def sample(self, target: str, endpoint: str) -> bool | None: ...  # None = no observation

    def inject_fault(self, target: str) -> None: ...

    def alert(self, destination: str, message: str) -> str: ...

    def verify_receipt(self, destination: str, receipt: str) -> bool: ...


class DockerProvider:
    """A real local staging target: one container per target, one image per SHA.

    The image is built once from the pinned SHA (its ID is the artifact
    digest) on top of a base image that is already present locally. The
    service answers ``/health`` with 200 unless a fault has been injected.
    """

    SERVICE = (
        "#!/bin/sh\n"
        "echo ok > /tmp/status\n"
        "while true; do\n"
        "  if [ \"$(cat /tmp/status)\" = ok ]; then code='200 OK'; else code='500 Internal Server Error'; fi\n"
        "  printf 'HTTP/1.1 %s\\r\\nContent-Length: 0\\r\\nConnection: close\\r\\n\\r\\n' \"$code\" | nc -l -p 8080 >/dev/null 2>&1\n"
        "done\n"
    )

    def __init__(self, *, repo_root: Path, base_image: str = "postgres:16-alpine", name_prefix: str = "factory",
                 port: int = 18080, docker: str | None = None):
        self.repo_root = Path(repo_root)
        self.base_image = base_image
        self.prefix = name_prefix
        self.port = port
        self.docker = docker or os.environ.get("FACTORY_DOCKER_BIN", "docker")

    def _run(self, *args: str, input_text: str | None = None, check: bool = True) -> str:
        proc = subprocess.run([self.docker, *args], capture_output=True, text=True, input=input_text, timeout=300,
                              check=False)
        if check and proc.returncode != 0:
            raise Conflict("deploy_provider_error", f"docker {args[0]} failed: {proc.stderr.strip()[:300]}")
        return proc.stdout.strip()

    def container(self, target: str) -> str:
        return f"{self.prefix}-{target}"

    def current_digest(self, target: str) -> str | None:
        out = subprocess.run([self.docker, "inspect", "--format", "{{.Image}}", self.container(target)],
                             capture_output=True, text=True, timeout=60, check=False)
        if out.returncode != 0:
            return None
        return out.stdout.strip() or None

    def _have_commit(self, sha: str) -> bool:
        from . import worktrees

        if worktrees.git(self.repo_root, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0:
            return True
        # Merge commits are created on GitHub; fetch exactly that commit.
        worktrees.git(self.repo_root, "fetch", "--quiet", "origin", sha, check=False)
        return worktrees.git(self.repo_root, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0

    def contains(self, sha: str, ancestor: str) -> bool:
        """Prove ancestry with Git; anything short of a clear answer is a refusal, never a pass."""
        from . import worktrees

        for commit in (sha, ancestor):
            if not self._have_commit(commit):
                raise Conflict("ancestry_unverifiable", f"Cannot read commit {commit[:12]} to check release ancestry.")
        proc = worktrees.git(self.repo_root, "merge-base", "--is-ancestor", ancestor, sha, check=False)
        if proc.returncode in (0, 1):
            return proc.returncode == 0
        raise Conflict("ancestry_unverifiable", f"git merge-base failed: {proc.stderr.strip()[:200]}")

    def build(self, sha: str) -> str:
        work = Path(tempfile.mkdtemp(prefix="factory-artifact-"))
        try:
            from . import worktrees

            if worktrees.git(self.repo_root, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
                # The pinned merge commit was created on GitHub; fetch exactly that commit.
                worktrees.git(self.repo_root, "fetch", "--quiet", "origin", sha, check=False)
            archive = subprocess.run(["git", "-C", str(self.repo_root), "archive", "--format=tar", sha],
                                     capture_output=True, timeout=300, check=False)
            if archive.returncode != 0:
                raise Conflict("artifact_source_missing", f"Cannot read pinned commit {sha[:12]} to build the "
                               f"artifact: {archive.stderr.decode(errors='replace').strip()[:200]}")
            (work / "src.tar").write_bytes(archive.stdout)
            (work / "service.sh").write_text(self.SERVICE)
            (work / "Dockerfile").write_text(
                f"FROM {self.base_image}\n"
                "COPY src.tar /srv/src.tar\nCOPY service.sh /srv/service.sh\n"
                f"LABEL org.factory.sha={sha}\n"
                "ENTRYPOINT [\"/bin/sh\", \"/srv/service.sh\"]\n")
            built = self._run("build", "--quiet", "--pull=false", "--label", f"org.factory.sha={sha}", str(work))
            ref = built.strip().splitlines()[-1]
            return self._run("image", "inspect", "--format", "{{.Id}}", ref)  # canonical sha256:<id>
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def deploy(self, target: str, digest: str, *, ready_timeout: float = 30.0) -> str:
        self._run("rm", "-f", self.container(target), check=False)
        container = self._run("run", "-d", "--name", self.container(target), "-p", f"127.0.0.1:{self.port}:8080",
                              "--label", f"org.factory.target={target}", digest)
        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline and not self._ready():
            time.sleep(0.2)
        return container

    def _ready(self) -> bool:
        """The service answers HTTP at all (a 500 still means it is up)."""
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2):  # nosec B310 - fixed loopback http URL
                return True
        except urllib.error.HTTPError:
            return True
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def sample(self, target: str, endpoint: str) -> bool:
        try:
            url = endpoint.format(port=self.port)
            if not url.startswith(("http://", "https://")):
                return None
            with urllib.request.urlopen(url, timeout=5) as resp:  # nosec B310 - scheme checked above
                return resp.status == 200
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def inject_fault(self, target: str) -> None:
        self._run("exec", self.container(target), "sh", "-c", "echo error > /tmp/status")

    def alert(self, destination: str, message: str) -> str:
        return file_alert(destination, message)

    def verify_receipt(self, destination: str, receipt: str) -> bool:
        return verify_file_receipt(destination, receipt)

    def teardown(self, target: str) -> None:
        self._run("rm", "-f", self.container(target), check=False)


def file_alert(destination: str, message: str) -> str:
    """Deliver an alert to an append-only file sink; the receipt is the line's hash."""
    path = Path(destination[len("file:"):])
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"at": utcnow(), "message": message, "nonce": os.urandom(8).hex()}
    line = json.dumps(record, sort_keys=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    return hashlib.sha256(line.encode()).hexdigest()


def verify_file_receipt(destination: str, receipt: str) -> bool:
    """Independently re-read the sink and find the delivered alert by its receipt."""
    path = Path(destination[len("file:"):])
    if not path.is_file():
        return False
    return any(hashlib.sha256(line.rstrip("\n").encode()).hexdigest() == receipt
               for line in path.read_text(encoding="utf-8").splitlines())


# ---------------------------------------------------------------- controller


class ReleaseController:
    def __init__(self, store: Store, provider: Provider, *, repo: str, lock, gh=None, clock=None,
                 sleep=time.sleep):
        self.store = store
        self.provider = provider
        self.repo = repo
        self.lock = lock
        self.gh = gh
        self.clock = clock or utcnow
        self.sleep = sleep
        row = store.conn.execute("SELECT id FROM repos WHERE canonical = ?", (repo,)).fetchone()
        if row is None:
            raise NotFound("not_found", f"{repo} has no Factory records.")
        self.repo_id = int(row["id"])

    def _epic(self, epic_id: str):
        row = self.store.conn.execute("SELECT * FROM epics WHERE repo_id = ? AND epic_id = ?",
                                      (self.repo_id, epic_id)).fetchone()
        if row is None:
            raise NotFound("not_found", f"{epic_id} does not exist in {self.repo}.")
        return row

    def _save(self, release_id: int, *, status: str | None = None, **evidence) -> dict:
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM releases WHERE id = ?", (release_id,)).fetchone()
            ev = json.loads(row["evidence"])
            ev.update(evidence)
            sets, args = ["evidence = ?"], [json.dumps(redact(ev), sort_keys=True)]
            for col in ("artifact_digest", "baseline_digest", "deployment_id"):
                if col in evidence and evidence[col] is not None:
                    sets.append(f"{col} = ?")
                    args.append(evidence[col])
            if status:
                sets.append("status = ?")
                args.append(status)
                if status in ("verified", "rolled_back", "failed"):
                    sets.append("completed_at = ?")
                    args.append(self.clock())
            conn.execute(f"UPDATE releases SET {', '.join(sets)} WHERE id = ?", (*args, release_id))  # nosec B608
            epic_id = conn.execute("SELECT epic_id FROM epics WHERE id = ?", (row["epic_pk"],)).fetchone()[0]
            Store.append_event(conn, "release.step", repo_id=self.repo_id, entity_type="epic", entity_id=epic_id,
                               payload={"release_id": release_id, "status": status or row["status"],
                                        "steps": sorted(k for k in evidence if k in STEPS)})
        return dict(self.store.conn.execute("SELECT * FROM releases WHERE id = ?", (release_id,)).fetchone())

    # -- pinning -------------------------------------------------------------

    def pin(self, epic_id: str, sha: str | None = None) -> str:
        """Pick the single merged SHA that contains every required task's merge."""
        return self._pin(epic_id, sha)[0]

    def _contains(self, candidate: str, merge: str) -> bool:
        """Is ``merge`` an ancestor of (or equal to) ``candidate``? Fails closed when it cannot be proven."""
        if candidate == merge:
            return True
        contains = getattr(self.provider, "contains", None)
        if contains is None:
            raise Conflict("ancestry_unverifiable", "The release provider cannot check commit ancestry, so the "
                           "release cannot prove it contains every required task merge.")
        return bool(contains(candidate, merge))

    def _pin(self, epic_id: str, sha: str | None = None) -> tuple[str, dict[str, str]]:
        """Return the pinned SHA and the required task merges (task_id -> merge SHA) it was proven to contain.

        Ancestry is mandatory: every required task must have a recorded merge
        commit and the pinned SHA must descend from all of them. When no SHA is
        given, the pin is the task merge that already contains every other one;
        the order tasks merged in (or rows happen to be stored in) never matters.
        """
        epic = self._epic(epic_id)
        rows = self._require_verified(epic["id"], epic_id)
        if not rows:
            raise Conflict("nothing_to_release", f"{epic_id} has no required tasks to release.")
        unmerged = [r["task_id"] for r in rows if not r["merge_sha"]]
        if unmerged:
            raise Conflict("task_merge_unknown", f"{epic_id} has required tasks with no recorded merge commit: "
                           f"{', '.join(unmerged)}; the release cannot prove it contains them.", tasks=unmerged)
        required = {r["task_id"]: r["merge_sha"] for r in rows}
        merges = list(dict.fromkeys(required.values()))

        def missing(candidate: str) -> list[str]:
            return [tid for tid, merge in required.items() if not self._contains(candidate, merge)]

        if sha:
            candidate = sha
            absent = missing(candidate)
        else:
            candidate, absent = None, list(required)
            for merge in merges:  # the descendant of every other merge, whatever order they landed in
                absent = missing(merge)
                if not absent:
                    candidate = merge
                    break
            if candidate is None:
                raise Conflict("pin_missing_merge", f"No single task merge of {epic_id} contains every other "
                               "required task merge; pin a later commit on the target branch with --sha.",
                               tasks=sorted(required))
        if absent:
            raise Conflict("pin_missing_merge", f"{candidate[:12]} does not contain the merge of "
                           f"{', '.join(absent)} ({', '.join(required[t][:12] for t in absent)}).", tasks=absent)
        if self.gh is not None:
            target = json.loads(self.store.conn.execute(
                "SELECT document FROM plan_revisions WHERE epic_pk = ? AND revision = ?",
                (epic["id"], epic["approved_revision"])).fetchone()[0])["target_branch"]
            if not self.gh.commit_in_branch(candidate, target):
                raise Conflict("pin_not_on_target", f"{candidate[:12]} is not on {target}.")
        return candidate, required

    def _require_verified(self, epic_pk: int, epic_id: str) -> list:
        """Every live task must be verified; a plan revision that unverifies one holds staging."""
        rows = self.store.conn.execute("SELECT task_id, state, merge_sha FROM tasks WHERE epic_pk = ?"
                                       " AND removed_rev IS NULL AND state != 'cancelled' ORDER BY task_id",
                                       (epic_pk,)).fetchall()
        unverified = [r["task_id"] for r in rows if r["state"] != "verified"]
        if unverified:
            raise Conflict("tasks_not_verified", f"{epic_id} has unverified tasks: {', '.join(unverified)}.",
                           tasks=unverified)
        return rows

    # -- release -------------------------------------------------------------

    def begin(self, epic_id: str, policy: ReleasePolicy, *, sha: str | None = None, baseline: bool = False) -> dict:
        """Persist the release (and the prior eligible baseline) before anything deploys."""
        self.lock.require()
        policy.check_fresh(_parse(self.clock()))
        epic = self._epic(epic_id)
        open_row = self.store.conn.execute("SELECT * FROM releases WHERE epic_pk = ? AND target = ? AND"
                                           " status = 'in_progress' ORDER BY id DESC LIMIT 1",
                                           (epic["id"], policy.target)).fetchone()
        if open_row is not None:
            if json.loads(open_row["policy"]).get("digest") != policy.digest():
                raise Conflict("stale_release_approval", "An in-progress release was approved under a different "
                               "policy; resume it with that policy or close it first.")
            return dict(open_row)
        pinned, contains = (sha, {}) if baseline else self._pin(epic_id, sha)
        prior = self.provider.current_digest(policy.target)
        eligible = self.store.conn.execute(
            "SELECT r.artifact_digest FROM releases r JOIN epics e ON e.id = r.epic_pk WHERE e.repo_id = ?"
            " AND r.target = ? AND r.status = 'verified' AND r.artifact_digest = ? ORDER BY r.id DESC LIMIT 1",
            (self.repo_id, policy.target, prior)).fetchone() if prior else None  # only this repo's releases
        if not baseline and eligible is None:
            raise Conflict("no_eligible_baseline", f"{policy.target} is not running a verified artifact; establish an"
                           " eligible baseline (`release baseline`) before staging so recovery has a target.",
                           running=prior)
        with self.store.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO releases (epic_pk, target, sha, baseline_digest, status, policy, evidence, started_at)"
                " VALUES (?, ?, ?, ?, 'in_progress', ?, ?, ?)",
                (epic["id"], policy.target, pinned, prior, json.dumps({**policy.as_dict(), "digest": policy.digest()}),
                 json.dumps({"pinned": pinned, "baseline": prior, "kind": "baseline" if baseline else "release",
                             "revision": epic["approved_revision"],
                             **({"contains": contains} if contains else {})}),
                 self.clock()))
            release_id = int(cur.lastrowid)
            Store.append_event(conn, "release.started", repo_id=self.repo_id, entity_type="epic", entity_id=epic_id,
                               payload={"release_id": release_id, "sha": pinned, "baseline": prior,
                                        "target": policy.target})
        return dict(self.store.conn.execute("SELECT * FROM releases WHERE id = ?", (release_id,)).fetchone())

    def run(self, release_id: int, policy: ReleasePolicy, *, drill: bool = False) -> dict:
        """Advance a release from its last persisted step (restart-safe)."""
        self.lock.require()
        rel = dict(self.store.conn.execute("SELECT * FROM releases WHERE id = ?", (release_id,)).fetchone())
        if rel["status"] != "in_progress":
            return rel
        ev = json.loads(rel["evidence"])
        if ev.get("kind") != "baseline" and "deployed" not in ev:
            # A resumed release re-checks verification before it deploys: a plan revision
            # approved after pin() that unverifies a task holds the release here (it stays
            # in_progress and resumes once the task is verified again). Once deployed, the
            # release runs to its verdict so observation and rollback are never interrupted.
            epic_id = self.store.conn.execute("SELECT epic_id FROM epics WHERE id = ?",
                                              (rel["epic_pk"],)).fetchone()[0]
            self._require_verified(rel["epic_pk"], epic_id)
        if "built" not in ev:
            digest = self.provider.build(rel["sha"])
            rel = self._save(release_id, built=True, artifact_digest=digest)
            ev = json.loads(rel["evidence"])
        if self.gh is not None and hasattr(self.gh, "create_deployment") and "github_deployment" not in ev:
            try:
                dep = self.gh.create_deployment(ref=rel["sha"], environment=policy.target,
                                                description=f"Factory {ev.get('kind', 'release')} {rel['artifact_digest']}",
                                                required_contexts=policy.extra.get("required_contexts"))
            except Conflict as exc:
                return self._save(release_id, status="failed", decision=exc.message, protected_ci="refused")
            rel = self._save(release_id, github_deployment={"id": dep.get("id"), "environment": policy.target})
            ev = json.loads(rel["evidence"])
            self._deployment_status(rel, "in_progress", "deploying the pinned artifact")
        if "breach" in ev:  # a recorded breach is final: resume recovery, never re-observe the candidate
            return self._recover(release_id, policy, rel)
        digest = rel["artifact_digest"]
        if "deployed" not in ev:
            if self.provider.current_digest(policy.target) != digest:  # a restart may find it already deployed
                deployment = self.provider.deploy(policy.target, digest)
            else:
                deployment = ev.get("deployment_id") or "already-running"
            rel = self._save(release_id, deployed=True, deployment_id=deployment)
            ev = json.loads(rel["evidence"])
        running = self.provider.current_digest(policy.target)
        if running != digest:
            return self._save(release_id, status="failed", wrong_digest={"expected": digest, "running": running},
                              decision="the target is not running the pinned artifact; a human owner decides")
        if "digest_verified" not in ev:
            rel = self._save(release_id, digest_verified=True)
            ev = json.loads(rel["evidence"])
        if drill and "fault_injected" not in ev:
            self.provider.inject_fault(policy.target)
            rel = self._save(release_id, fault_injected=self.clock())
            ev = json.loads(rel["evidence"])
        samples = self._samples(policy)
        if len(samples) < policy.sample_floor:
            return self._save(release_id, insufficient_samples={"have": len(samples), "floor": policy.sample_floor})
        failures = sum(1 for ok in samples if not ok)
        rate = failures / len(samples)
        observation = {"samples": len(samples), "failures": failures, "error_rate": rate,
                       "threshold": policy.max_error_rate, "at": self.clock()}
        if rate <= policy.max_error_rate:
            rel = self._save(release_id, status="verified", observed=observation)
            self._deployment_status(rel, "success", f"verified: error rate {rate:.2f} over {len(samples)} samples")
            self._after_verified(rel)
            return rel
        rel = self._save(release_id, observed=observation, breach=observation, recovery_phase="alerting")
        return self._recover(release_id, policy, rel)

    def _deployment_status(self, rel: dict, state: str, description: str) -> None:
        dep = json.loads(rel["evidence"]).get("github_deployment")
        if not dep or self.gh is None:
            return
        try:
            self.gh.set_deployment_status(int(dep["id"]), state=state, description=description)
            statuses = list(dep.get("statuses", [])) + [state]
            self._save(int(rel["id"]), github_deployment={**dep, "statuses": statuses})
        except Exception as exc:  # noqa: BLE001 - status reporting never changes the release decision
            self._save(int(rel["id"]), deployment_status_error=str(exc)[:200])

    def _alert(self, destination: str, message: str) -> str:
        if destination == "github-issue":
            if self.gh is None:
                raise Conflict("alert_destination_unavailable", "github-issue alerts need GitHub access.")
            issue = self.gh.create_issue(message.split(":")[0][:200], message + "\n\nRaised by the Factory release controller.")
            return f"github-issue#{issue.number}"
        return self.provider.alert(destination, message)

    def _verify_receipt(self, destination: str, receipt: str, message: str) -> bool:
        if destination == "github-issue":
            number = int(receipt.split("#", 1)[1])
            issue = self.gh.get_issue(number)  # fetched again, independently of the create call
            return bool(issue and message in issue.body and issue.author == self.gh.viewer())
        return self.provider.verify_receipt(destination, receipt)

    def _samples(self, policy: ReleasePolicy) -> list[bool]:
        """Collect up to sample_floor observations; missing observations do not count."""
        samples = []
        for i in range(policy.sample_floor):
            observed = self.provider.sample(policy.target, policy.health_endpoint)
            if observed is not None:
                samples.append(bool(observed))
            if i + 1 < policy.sample_floor:
                self.sleep(policy.sample_interval)
        return samples

    @staticmethod
    def _recovery_phase(ev: dict) -> str:
        """The persisted recovery phase (derived from the step evidence for rows written before it was recorded)."""
        if ev.get("recovery_phase") in RECOVERY_PHASES:
            return ev["recovery_phase"]
        if "restored_verified" in ev:
            return "sampling"
        if "rolled_back" in ev:
            return "verifying_restore"
        if "receipt_verified" in ev:
            return "rolling_back"
        return "alerting"

    def _recover(self, release_id: int, policy: ReleasePolicy, rel: dict) -> dict:
        """Alert, roll back to the recorded baseline, and re-check it, resuming from the persisted phase.

        Each phase is persisted before the next one starts, so a controller
        restart never raises a second alert, never redeploys a rollback the
        target already acknowledged, and always restores the baseline recorded
        when the release began (never whatever happens to be running). The
        post-rollback health check always takes fresh samples.
        """
        ev = json.loads(rel["evidence"])
        epic_id = self.store.conn.execute("SELECT epic_id FROM epics WHERE id = ?", (rel["epic_pk"],)).fetchone()[0]
        phase = self._recovery_phase(ev)
        if "failure" not in (ev.get("github_deployment") or {}).get("statuses", []):
            self._deployment_status(rel, "failure", f"breach: error rate {ev['breach']['error_rate']:.2f} > "
                                                    f"{policy.max_error_rate}")
            rel = dict(self.store.conn.execute("SELECT * FROM releases WHERE id = ?", (release_id,)).fetchone())
            ev = json.loads(rel["evidence"])
        if phase == "alerting":
            if "alerted" not in ev:
                message = (f"[Factory] {epic_id} {policy.target} breach: error rate {ev['breach']['error_rate']:.2f}"
                           f" > {policy.max_error_rate} on {rel['artifact_digest']}")
                receipt = self._alert(policy.alert_destination, message)
                rel = self._save(release_id, alerted={"receipt": receipt, "destination": policy.alert_destination,
                                                      "message": message})
                ev = json.loads(rel["evidence"])
            if "receipt_verified" not in ev:
                delivered = self._verify_receipt(policy.alert_destination, ev["alerted"]["receipt"],
                                                 ev["alerted"].get("message", ""))
                rel = self._save(release_id, receipt_verified=delivered)
                ev = json.loads(rel["evidence"])
            phase = "rolling_back"
            rel = self._save(release_id, recovery_phase=phase)
            ev = json.loads(rel["evidence"])
        baseline = rel["baseline_digest"]  # recorded before anything deployed; never re-read from the target
        if not baseline:
            return self._save(release_id, status="failed", decision="no eligible baseline to restore")
        if phase == "rolling_back":
            if "rolled_back" not in ev:
                if "rollback_requested" in ev and self.provider.current_digest(policy.target) == baseline:
                    # The rollback took effect before the controller could record its acknowledgement.
                    deployment = ev["rollback_requested"].get("deployment_id") or "already-restored"
                else:
                    if "rollback_requested" not in ev:
                        rel = self._save(release_id, rollback_requested={"to": baseline, "at": self.clock()})
                        ev = json.loads(rel["evidence"])
                    deployment = self.provider.deploy(policy.target, baseline)
                rel = self._save(release_id, rolled_back={"deployment_id": deployment, "to": baseline})
            phase = "verifying_restore"
            rel = self._save(release_id, recovery_phase=phase)
            ev = json.loads(rel["evidence"])
        restored = self.provider.current_digest(policy.target)  # re-checked on every resume
        if restored != baseline:
            return self._save(release_id, status="failed", restored_verified=False,
                              decision=f"rollback did not restore {baseline}; running {restored}. Human owner required.")
        if phase == "verifying_restore":
            phase = "sampling"
            rel = self._save(release_id, restored_verified=True, restored_digest=restored, recovery_phase=phase)
            ev = json.loads(rel["evidence"])
        fresh = self._samples(policy)  # always fresh: samples from before a restart are never reused
        healthy = fresh and len(fresh) >= policy.sample_floor and \
            (sum(1 for ok in fresh if not ok) / len(fresh)) <= policy.max_error_rate
        recovery = {"samples": len(fresh), "failures": sum(1 for ok in fresh if not ok), "at": self.clock(),
                    "baseline": baseline}
        if not healthy:
            return self._save(release_id, status="failed", recovered=recovery, recovery_phase="done",
                              decision="baseline restored but unhealthy; human owner required")
        if not ev.get("receipt_verified"):
            return self._save(release_id, status="failed", recovered=recovery, recovery_phase="done",
                              decision="recovered, but the alert receipt could not be verified")
        self._deployment_status(rel, "inactive", f"rolled back to baseline {baseline}")
        rel = self._save(release_id, status="rolled_back", recovered=recovery, recovery_phase="done",
                         decision="recovered to baseline; epic stays open for remediation")
        with self.store.transaction() as conn:
            conn.execute("UPDATE epics SET status = 'approved', updated_at = ? WHERE id = ?", (self.clock(), rel["epic_pk"]))
            Store.append_event(conn, "epic.remediation_required", repo_id=self.repo_id, entity_type="epic",
                               entity_id=epic_id, payload={"release_id": release_id})
        return rel

    def _after_verified(self, rel: dict) -> None:
        ev = json.loads(rel["evidence"])
        if ev.get("kind") == "baseline":
            return
        with self.store.transaction() as conn:
            epic_id = conn.execute("SELECT epic_id FROM epics WHERE id = ?", (rel["epic_pk"],)).fetchone()[0]
            Store.append_event(conn, "release.verified", repo_id=self.repo_id, entity_type="epic", entity_id=epic_id,
                               payload={"release_id": rel["id"], "digest": rel["artifact_digest"]})

    def stage(self, epic_id: str, policy: ReleasePolicy, *, sha: str | None = None, drill: bool = False) -> dict:
        rel = self.begin(epic_id, policy, sha=sha)
        return self.run(int(rel["id"]), policy, drill=drill)

    def establish_baseline(self, epic_id: str, policy: ReleasePolicy, *, sha: str) -> dict:
        rel = self.begin(epic_id, policy, sha=sha, baseline=True)
        return self.run(int(rel["id"]), policy)


def release_summary(store: Store, epic_pk: int) -> dict | None:
    """Latest release (for the dashboard's Staging/Release phases)."""
    row = next((r for r in store.conn.execute("SELECT * FROM releases WHERE epic_pk = ? ORDER BY id DESC",
                                              (epic_pk,)).fetchall()
                if json.loads(r["evidence"]).get("kind") != "baseline"), None)
    if row is None:
        return None
    ev = json.loads(row["evidence"])
    return {"release_id": row["id"], "target": row["target"], "status": row["status"], "sha": row["sha"],
            "artifact_digest": row["artifact_digest"], "baseline_digest": row["baseline_digest"],
            "deployment_id": row["deployment_id"], "breach": ev.get("breach"), "alert": ev.get("alerted"),
            "receipt_verified": ev.get("receipt_verified"), "restored_digest": ev.get("restored_digest"),
            "recovered": ev.get("recovered"), "recovery_phase": ev.get("recovery_phase"),
            "decision": ev.get("decision"),
            "started_at": row["started_at"], "completed_at": row["completed_at"]}
