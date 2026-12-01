"""T10 · protected staging release and recovery drill."""

from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import socket
import subprocess
import unittest
from pathlib import Path

from support import IsolatedTestCase, git, make_repo
from test_plan import ORIGIN, REPO, sample

from prism_factory import dashboard
from prism_factory.errors import Conflict, InvalidInput, NotFound
from prism_factory.plan import save_draft
from prism_factory.release import (DockerProvider, ReleaseController, ReleasePolicy, file_alert, release_summary,
                                   verify_file_receipt)
from prism_factory.store import ControllerLock, Store, provision_sqlite, utcnow


def policy_doc(tmp: Path, **changes) -> dict:
    doc = {"target": "staging", "health_endpoint": "http://127.0.0.1:{port}/health", "max_error_rate": 0.2,
           "sample_floor": 5, "sample_interval": 0, "alert_destination": f"file:{tmp / 'alerts.jsonl'}",
           "receipt_criteria": "alert line present in the sink", "recovery": "rollback_to_baseline",
           "migration_recovery": "none", "approved_by": "release-owner", "approved_at": utcnow(),
           "valid_for_seconds": 3600}
    doc.update(changes)
    return doc


class FakeProvider:
    def __init__(self):
        self.running: dict[str, str | None] = {"staging": None}
        self.builds: list[str] = []
        self.deploys: list[tuple[str, str]] = []
        self.health: list[bool | None] = []
        self.faulty = False
        self.rollback_works = True
        self.wrong_digest = False
        self.alerts: dict[str, str] = {}
        self.deliver = True
        # A linear target branch: 0 <- 1 <- 2 <- 3 (commit -> parents).
        self.parents: dict[str, list[str]] = {f"{i}" * 40: [f"{i - 1}" * 40] if i else [] for i in range(4)}

    def contains(self, sha, ancestor):
        seen, todo = set(), [sha]
        while todo:
            commit = todo.pop()
            if commit == ancestor:
                return True
            if commit not in seen:
                seen.add(commit)
                todo.extend(self.parents.get(commit, []))
        return False

    def current_digest(self, target):
        return self.running.get(target)

    def build(self, sha):
        self.builds.append(sha)
        return f"sha256:{sha[:12]}"

    def deploy(self, target, digest):
        self.deploys.append((target, digest))
        if self.wrong_digest:
            self.running[target] = "sha256:imposter"
        elif digest == self.baseline_target and not self.rollback_works:
            pass  # the rollback silently fails to take effect
        else:
            self.running[target] = digest
            self.faulty = False if digest == self.baseline_target else self.faulty
        return f"deploy-{len(self.deploys)}"

    baseline_target = None

    def sample(self, target, endpoint):
        if self.health:
            return self.health.pop(0)
        return not self.faulty

    def inject_fault(self, target):
        self.faulty = True

    def alert(self, destination, message):
        receipt = f"r{len(self.alerts) + 1}"
        if self.deliver:
            self.alerts[receipt] = message
        return receipt

    def verify_receipt(self, destination, receipt):
        return receipt in self.alerts


class ReleaseTestCase(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.db = self.tmp / "f.sqlite3"
        provision_sqlite(self.db)
        self.store = Store(self.db)
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)
        self.store.conn.execute("UPDATE epics SET status = 'approved', approved_revision = 1")
        for i, tid in enumerate(("TASK-1", "TASK-2", "TASK-3"), start=1):
            self.store.conn.execute("UPDATE tasks SET state = 'verified', merge_sha = ? WHERE task_id = ?",
                                    (f"{i}" * 40, tid))
        self.lock = ControllerLock(REPO).acquire()
        self.provider = FakeProvider()
        self.ctl = ReleaseController(self.store, self.provider, repo=REPO, lock=self.lock, sleep=lambda s: None)
        self.policy = ReleasePolicy.parse(policy_doc(self.tmp))

    def tearDown(self):
        self.lock.release()
        self.store.close()
        super().tearDown()

    def baseline(self):
        rel = self.ctl.establish_baseline("EPIC-1", self.policy, sha="0" * 40)
        self.assertEqual(rel["status"], "verified")
        self.provider.baseline_target = rel["artifact_digest"]
        return rel

    def evidence(self, rel):
        return json.loads(rel["evidence"])


class StageTests(ReleaseTestCase):
    def test_verified_release_pins_builds_once_and_checks_the_digest(self):
        self.baseline()
        rel = self.ctl.stage("EPIC-1", self.policy)
        self.assertEqual(rel["status"], "verified")
        self.assertEqual(rel["sha"], "3" * 40, "the pinned merged SHA")
        self.assertEqual(self.provider.builds, ["0" * 40, "3" * 40])
        self.assertEqual(self.provider.running["staging"], rel["artifact_digest"])
        ev = self.evidence(rel)
        self.assertEqual((ev["observed"]["samples"], ev["observed"]["failures"]), (5, 0))
        self.assertEqual((ev["kind"], ev["revision"]), ("release", 1), "cleanup checks the revision it staged")
        self.assertIn("release.verified", [e["type"] for e in self.store.events()])

    def test_drill_measures_breach_alerts_and_restores_baseline(self):
        base = self.baseline()
        rel = self.ctl.stage("EPIC-1", self.policy, drill=True)
        self.assertEqual(rel["status"], "rolled_back")
        ev = self.evidence(rel)
        self.assertEqual(ev["breach"]["error_rate"], 1.0)
        self.assertTrue(ev["receipt_verified"])
        self.assertIn(ev["alerted"]["receipt"], self.provider.alerts)
        self.assertEqual(ev["restored_digest"], base["artifact_digest"])
        self.assertEqual(self.provider.running["staging"], base["artifact_digest"])
        self.assertEqual(ev["recovered"]["failures"], 0)
        self.assertIn("epic.remediation_required", [e["type"] for e in self.store.events()])
        summary = release_summary(self.store, rel["epic_pk"])
        self.assertEqual((summary["status"], summary["deployment_id"]), ("rolled_back", rel["deployment_id"]))

    def test_wrong_digest_fails(self):
        self.baseline()
        self.provider.wrong_digest = True
        rel = self.ctl.stage("EPIC-1", self.policy)
        self.assertEqual(rel["status"], "failed")
        self.assertEqual(self.evidence(rel)["wrong_digest"]["running"], "sha256:imposter")

    def test_missing_observations_and_insufficient_samples_never_verify(self):
        self.baseline()
        self.provider.health = [True, None, None, True, None]
        rel = self.ctl.stage("EPIC-1", self.policy)
        self.assertEqual(rel["status"], "in_progress")
        self.assertEqual(self.evidence(rel)["insufficient_samples"], {"have": 2, "floor": 5})
        rel = self.ctl.run(rel["id"], self.policy)  # more observations arrive
        self.assertEqual(rel["status"], "verified")
        self.assertEqual(self.provider.builds.count("3" * 40), 1, "built once")

    def test_stale_approval(self):
        old = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=3)).isoformat()
        stale = ReleasePolicy.parse(policy_doc(self.tmp, approved_at=old))
        with self.assertRaises(Conflict) as caught:
            self.ctl.stage("EPIC-1", stale)
        self.assertEqual(caught.exception.code, "stale_release_approval")
        future = ReleasePolicy.parse(policy_doc(self.tmp, approved_at="2999-01-01T00:00:00Z"))
        with self.assertRaises(Conflict):
            self.ctl.stage("EPIC-1", future)
        self.baseline()
        self.provider.health = [None] * 5
        rel = self.ctl.stage("EPIC-1", self.policy)
        changed = ReleasePolicy.parse(policy_doc(self.tmp, max_error_rate=0.5))
        with self.assertRaises(Conflict) as caught:
            self.ctl.begin("EPIC-1", changed)
        self.assertEqual(caught.exception.code, "stale_release_approval")
        self.assertEqual(self.ctl.begin("EPIC-1", self.policy)["id"], rel["id"], "resumes the open release")

    def test_failed_rollback_needs_a_human(self):
        self.baseline()
        self.provider.rollback_works = False
        rel = self.ctl.stage("EPIC-1", self.policy, drill=True)
        self.assertEqual(rel["status"], "failed")
        self.assertIn("Human owner required", self.evidence(rel)["decision"])

    def test_unverified_alert_receipt_fails_even_after_recovery(self):
        self.baseline()
        self.provider.deliver = False
        rel = self.ctl.stage("EPIC-1", self.policy, drill=True)
        self.assertEqual(rel["status"], "failed")
        self.assertFalse(self.evidence(rel)["receipt_verified"])

    def test_unhealthy_baseline_after_rollback(self):
        self.baseline()
        self.provider.health = [False] * 5 + [False] * 5
        rel = self.ctl.stage("EPIC-1", self.policy)
        self.assertEqual(rel["status"], "failed")
        self.assertIn("unhealthy", self.evidence(rel)["decision"])

    def test_controller_restart_during_deployment_does_not_redeploy(self):
        self.baseline()
        calls = {"n": 0}
        original = self.provider.sample

        def crash_once(target, endpoint):
            calls["n"] += 1
            if calls["n"] == 1:
                raise KeyboardInterrupt("controller died after deploying")
            return original(target, endpoint)

        self.provider.sample = crash_once
        with self.assertRaises(KeyboardInterrupt):
            self.ctl.stage("EPIC-1", self.policy)
        deploys = len(self.provider.deploys)
        restarted = ReleaseController(self.store, self.provider, repo=REPO, lock=self.lock, sleep=lambda s: None)
        rel = restarted.stage("EPIC-1", self.policy)  # resumes the in-progress release
        self.assertEqual(rel["status"], "verified")
        self.assertEqual(len(self.provider.deploys), deploys, "no second deployment")
        self.assertEqual(self.provider.builds.count("3" * 40), 1)
        self.assertEqual(restarted.run(rel["id"], self.policy)["status"], "verified", "completed releases are final")

    def _crash_on(self, method: str, *, after: int = 0, before_effect: bool = True):
        """Make ``provider.<method>`` kill the controller once, on its ``after``-th call."""
        original = getattr(self.provider, method)
        calls = {"n": 0}

        def crashing(*args):
            calls["n"] += 1
            if calls["n"] == after + 1:
                if not before_effect:
                    original(*args)
                raise KeyboardInterrupt(f"controller died in {method}")
            return original(*args)

        setattr(self.provider, method, crashing)
        return lambda: setattr(self.provider, method, original)

    def _restart_and_resume(self, rel_id: int, *, healthy_after_restart: list[bool] | None = None):
        if healthy_after_restart is not None:
            self.provider.health = list(healthy_after_restart)
        restarted = ReleaseController(self.store, self.provider, repo=REPO, lock=self.lock, sleep=lambda s: None)
        return restarted.stage("EPIC-1", self.policy, drill=True), restarted

    def _breach_evidence(self, rel_id: int) -> dict:
        row = self.store.conn.execute("SELECT * FROM releases WHERE id = ?", (rel_id,)).fetchone()
        return json.loads(row["evidence"])

    def test_restart_before_rollback_acknowledgement_resumes_recovery(self):
        base = self.baseline()
        # The rollback deploy reaches the target, then the controller dies before recording the acknowledgement.
        restore = self._crash_on("deploy", after=1, before_effect=False)
        with self.assertRaises(KeyboardInterrupt):
            self.ctl.stage("EPIC-1", self.policy, drill=True)
        restore()
        rel_id = self.store.conn.execute("SELECT MAX(id) FROM releases").fetchone()[0]
        before = self._breach_evidence(rel_id)
        self.assertEqual(before["recovery_phase"], "rolling_back")
        self.assertEqual(before["rollback_requested"]["to"], base["artifact_digest"])
        self.assertNotIn("rolled_back", before)
        self.assertEqual(self.provider.running["staging"], base["artifact_digest"])
        deploys, alerts, builds = len(self.provider.deploys), dict(self.provider.alerts), list(self.provider.builds)
        rel, _ = self._restart_and_resume(rel_id, healthy_after_restart=[True] * 5)
        self.assertEqual(rel["id"], rel_id, "the in-progress release resumes")
        self.assertEqual(rel["status"], "rolled_back")
        ev = self.evidence(rel)
        self.assertEqual(len(self.provider.deploys), deploys, "the acknowledged rollback is not redeployed")
        self.assertEqual(self.provider.alerts, alerts, "no second alert")
        self.assertEqual(self.provider.builds, builds, "nothing rebuilt")
        self.assertEqual(ev["breach"], before["breach"], "the breach evidence is retained")
        self.assertEqual(ev["alerted"], before["alerted"], "the alert evidence is retained")
        self.assertTrue(ev["receipt_verified"])
        self.assertEqual(ev["rolled_back"]["to"], base["artifact_digest"])
        self.assertEqual(ev["restored_digest"], base["artifact_digest"])
        self.assertEqual(ev["recovered"]["baseline"], base["artifact_digest"])
        self.assertEqual((ev["recovered"]["samples"], ev["recovered"]["failures"]), (5, 0))
        self.assertEqual(ev["recovery_phase"], "done")
        self.assertEqual(self.provider.health, [], "fresh samples were taken after the restart")

    def test_restart_before_rollback_reaches_the_target_redeploys_the_recorded_baseline(self):
        base = self.baseline()
        restore = self._crash_on("deploy", after=1, before_effect=True)
        with self.assertRaises(KeyboardInterrupt):
            self.ctl.stage("EPIC-1", self.policy, drill=True)
        restore()
        rel_id = self.store.conn.execute("SELECT MAX(id) FROM releases").fetchone()[0]
        self.assertNotEqual(self.provider.running["staging"], base["artifact_digest"], "the candidate is still up")
        rel, _ = self._restart_and_resume(rel_id)
        self.assertEqual(rel["status"], "rolled_back")
        self.assertEqual(self.provider.deploys[-1], ("staging", base["artifact_digest"]))
        self.assertEqual(self.provider.running["staging"], base["artifact_digest"])
        self.assertEqual(self.evidence(rel)["breach"]["error_rate"], 1.0)

    def test_restart_after_rollback_acknowledgement_takes_fresh_samples(self):
        base = self.baseline()
        # Die while sampling the restored baseline: the rollback was acknowledged and the digest verified.
        restore = self._crash_on("sample", after=5 + 2)  # 5 breach samples, then 2 of the recovery samples
        with self.assertRaises(KeyboardInterrupt):
            self.ctl.stage("EPIC-1", self.policy, drill=True)
        restore()
        rel_id = self.store.conn.execute("SELECT MAX(id) FROM releases").fetchone()[0]
        before = self._breach_evidence(rel_id)
        self.assertEqual(before["recovery_phase"], "sampling")
        self.assertEqual(before["rolled_back"]["to"], base["artifact_digest"])
        self.assertNotIn("recovered", before)
        deploys, alerts = len(self.provider.deploys), dict(self.provider.alerts)
        # After the restart the baseline is unhealthy: a fresh judgement, not the pre-crash samples.
        rel, _ = self._restart_and_resume(rel_id, healthy_after_restart=[False] * 5)
        self.assertEqual(rel["status"], "failed")
        ev = self.evidence(rel)
        self.assertIn("unhealthy", ev["decision"])
        self.assertEqual((ev["recovered"]["samples"], ev["recovered"]["failures"]), (5, 5))
        self.assertEqual(len(self.provider.deploys), deploys, "no redeploy after acknowledgement")
        self.assertEqual(self.provider.alerts, alerts, "no second alert")
        self.assertEqual((ev["breach"], ev["alerted"]), (before["breach"], before["alerted"]))
        self.assertEqual(ev["recovered"]["baseline"], base["artifact_digest"])

    def test_restart_after_rollback_still_rechecks_the_restored_digest(self):
        base = self.baseline()
        restore = self._crash_on("sample", after=5)
        with self.assertRaises(KeyboardInterrupt):
            self.ctl.stage("EPIC-1", self.policy, drill=True)
        restore()
        rel_id = self.store.conn.execute("SELECT MAX(id) FROM releases").fetchone()[0]
        self.assertEqual(self._breach_evidence(rel_id)["recovery_phase"], "sampling")
        self.provider.running["staging"] = "sha256:drifted"  # something replaced the baseline while we were down
        rel, _ = self._restart_and_resume(rel_id)
        self.assertEqual(rel["status"], "failed")
        self.assertIn(base["artifact_digest"], self.evidence(rel)["decision"])
        self.assertEqual(self.evidence(rel)["breach"]["error_rate"], 1.0)

    def test_restart_after_breach_before_alert_never_reobserves_the_candidate(self):
        self.baseline()
        restore = self._crash_on("alert")
        with self.assertRaises(KeyboardInterrupt):
            self.ctl.stage("EPIC-1", self.policy, drill=True)
        restore()
        rel_id = self.store.conn.execute("SELECT MAX(id) FROM releases").fetchone()[0]
        before = self._breach_evidence(rel_id)
        self.assertEqual(before["recovery_phase"], "alerting")
        self.provider.faulty = False  # the candidate looks healthy now; the recorded breach still stands
        rel, _ = self._restart_and_resume(rel_id)
        self.assertEqual(rel["status"], "rolled_back")
        ev = self.evidence(rel)
        self.assertEqual(ev["breach"], before["breach"])
        self.assertEqual(len(self.provider.alerts), 1)

    def test_preconditions(self):
        with self.assertRaises(Conflict) as caught:
            self.ctl.stage("EPIC-1", self.policy)
        self.assertEqual(caught.exception.code, "no_eligible_baseline")
        self.store.conn.execute("UPDATE tasks SET state = 'blocked' WHERE task_id = 'TASK-2'")
        with self.assertRaises(Conflict) as caught:
            self.ctl.pin("EPIC-1")
        self.assertEqual(caught.exception.code, "tasks_not_verified")
        self.store.conn.execute("UPDATE tasks SET state = 'verified', merge_sha = NULL")
        with self.assertRaises(Conflict):
            self.ctl.pin("EPIC-1")
        with self.assertRaises(NotFound):
            self.ctl.pin("EPIC-9")
        with self.assertRaises(NotFound):
            ReleaseController(self.store, self.provider, repo="github.com/x/y", lock=self.lock)

    def test_baseline_from_another_repo_is_not_eligible(self):
        other = "github.com/example/other"
        save_draft(self.store, repo=other, origin_url="https://github.com/example/other.git", document=sample(),
                   confirm_repo=other)
        other_lock = ControllerLock(other).acquire()
        try:
            ctl = ReleaseController(self.store, self.provider, repo=other, lock=other_lock, sleep=lambda s: None)
            self.store.conn.execute("UPDATE epics SET status = 'approved', approved_revision = 1"
                                    " WHERE repo_id = (SELECT id FROM repos WHERE canonical = ?)", (other,))
            ctl.establish_baseline("EPIC-1", self.policy, sha="9" * 40)
        finally:
            other_lock.release()
        # The staging target now runs the other repo's verified artifact; it is not our baseline.
        with self.assertRaises(Conflict) as caught:
            self.ctl.stage("EPIC-1", self.policy)
        self.assertEqual(caught.exception.code, "no_eligible_baseline")

    def test_pin_must_be_on_target_and_contain_every_merge(self):
        class Gh:
            def __init__(self, ok):
                self.ok = ok

            def commit_in_branch(self, sha, branch):
                return self.ok

        self.ctl.gh = Gh(False)
        with self.assertRaises(Conflict) as caught:
            self.ctl.pin("EPIC-1")
        self.assertEqual(caught.exception.code, "pin_not_on_target")
        self.ctl.gh = Gh(True)
        self.provider.parents["2" * 40] = []  # TASK-1's merge is no longer in the history of 2 or 3
        with self.assertRaises(Conflict) as caught:
            self.ctl.pin("EPIC-1")
        self.assertEqual(caught.exception.code, "pin_missing_merge")


class ReleaseAncestryTests(ReleaseTestCase):
    """R4 · release-ancestry: the release SHA must contain every required task merge."""

    def test_release_records_every_required_merge_it_contains(self):
        self.baseline()
        rel = self.ctl.stage("EPIC-1", self.policy)
        self.assertEqual(rel["status"], "verified")
        self.assertEqual(self.evidence(rel)["contains"],
                         {"TASK-1": "1" * 40, "TASK-2": "2" * 40, "TASK-3": "3" * 40})

    def test_out_of_order_merges_pin_the_descendant_of_every_merge(self):
        # TASK-3 merged first, TASK-1 last: the newest commit belongs to TASK-1.
        self.store.conn.execute("UPDATE tasks SET merge_sha = CASE task_id WHEN 'TASK-1' THEN ? WHEN 'TASK-2'"
                                " THEN ? ELSE ? END", ("3" * 40, "2" * 40, "1" * 40))
        self.assertEqual(self.ctl.pin("EPIC-1"), "3" * 40, "the commit that contains all three merges")

    def test_out_of_order_merges_cannot_produce_an_incomplete_release(self):
        # TASK-3's merge lives on a side branch off TASK-1's merge, so neither 2 nor 4 contains every merge.
        side = "4" * 40
        self.provider.parents[side] = ["1" * 40]
        self.store.conn.execute("UPDATE tasks SET merge_sha = ? WHERE task_id = 'TASK-3'", (side,))
        with self.assertRaises(Conflict) as caught:
            self.ctl.pin("EPIC-1")
        self.assertEqual(caught.exception.code, "pin_missing_merge")
        self.baseline()
        with self.assertRaises(Conflict) as caught:
            self.ctl.stage("EPIC-1", self.policy)
        self.assertEqual(caught.exception.code, "pin_missing_merge")
        with self.assertRaises(Conflict) as caught:
            self.ctl.stage("EPIC-1", self.policy, sha="3" * 40)  # an explicit pin that misses TASK-3's merge
        self.assertEqual(caught.exception.code, "pin_missing_merge")
        self.assertIn("TASK-3", str(caught.exception))
        self.assertEqual(self.provider.builds, ["0" * 40], "nothing incomplete was built or deployed")
        # Merging the side branch forward produces a commit that contains everything.
        joined = "5" * 40
        self.provider.parents[joined] = ["3" * 40, side]
        self.assertEqual(self.ctl.pin("EPIC-1", joined), joined)

    def test_explicit_pin_older_than_a_merge_is_refused(self):
        with self.assertRaises(Conflict) as caught:
            self.ctl.pin("EPIC-1", "2" * 40)
        self.assertEqual(caught.exception.code, "pin_missing_merge")
        self.assertIn("TASK-3", str(caught.exception))

    def test_ancestry_is_mandatory_not_best_effort(self):
        self.provider = type("NoAncestry", (FakeProvider,), {"contains": None})()
        self.ctl = ReleaseController(self.store, self.provider, repo=REPO, lock=self.lock, sleep=lambda s: None)
        with self.assertRaises(Conflict) as caught:
            self.ctl.pin("EPIC-1")
        self.assertEqual(caught.exception.code, "ancestry_unverifiable")

    def test_every_required_task_needs_a_recorded_merge(self):
        self.store.conn.execute("UPDATE tasks SET merge_sha = NULL WHERE task_id = 'TASK-2'")
        with self.assertRaises(Conflict) as caught:
            self.ctl.pin("EPIC-1", "3" * 40)
        self.assertEqual(caught.exception.code, "task_merge_unknown")
        self.assertIn("TASK-2", str(caught.exception))

    def test_cancelled_tasks_are_not_required(self):
        self.store.conn.execute("UPDATE tasks SET state = 'cancelled', merge_sha = '9999' WHERE task_id = 'TASK-3'")
        self.assertEqual(self.ctl.pin("EPIC-1"), "2" * 40)


class DockerAncestryTests(IsolatedTestCase):
    def test_git_ancestry_fetches_server_merges_and_fails_closed(self):
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        local = make_repo(self.tmp / "local", origin=str(remote))
        git(local, "push", "-q", "origin", "HEAD:refs/heads/main")
        first = git(local, "rev-parse", "HEAD")
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
        (other / "merged.txt").write_text("merged on the server\n")
        git(other, "add", "merged.txt")
        git(other, "commit", "-qm", "server-side merge")
        git(other, "push", "-q", "origin", "HEAD:refs/heads/main")
        second = git(other, "rev-parse", "HEAD")
        provider = DockerProvider(repo_root=local, docker=str(self.bin / "docker"))
        self.assertTrue(provider.contains(second, first))
        self.assertFalse(provider.contains(first, second))
        with self.assertRaises(Conflict) as caught:
            provider.contains(second, "e" * 40)
        self.assertEqual(caught.exception.code, "ancestry_unverifiable")


class DashboardReleaseTests(ReleaseTestCase):
    def test_dashboard_shows_the_release_trace(self):
        self.baseline()
        self.ctl.stage("EPIC-1", self.policy, drill=True)
        snap = dashboard.snapshot(self.store, REPO, "EPIC-1")
        staging = next(p for p in snap["progress"] if p["phase"] == "Staging")
        self.assertEqual(staging["state"], "blocked")
        self.assertIn("remediation", staging["blocker"])
        self.assertEqual(snap["release"]["status"], "rolled_back")
        self.assertTrue(snap["release"]["receipt_verified"])


class PolicyTests(unittest.TestCase):
    def test_policy_validation(self):
        tmp = Path("/tmp")
        for bad in ({"recovery": "pray"}, {"max_error_rate": 2}, {"sample_floor": 0}, {"alert_destination": "smtp:x"},
                    {"approved_by": ""}, {"health_endpoint": "file:///etc/passwd"}):
            with self.subTest(bad=bad), self.assertRaises(InvalidInput):
                ReleasePolicy.parse(policy_doc(tmp, **bad))
        p = ReleasePolicy.parse(policy_doc(tmp, base_image="x:y"))
        self.assertEqual(p.extra["base_image"], "x:y")
        self.assertEqual(len(p.digest()), 64)


class FileAlertTests(IsolatedTestCase):
    def test_receipts_are_verified_independently(self):
        dest = f"file:{self.tmp / 'sink' / 'alerts.jsonl'}"
        receipt = file_alert(dest, "breach")
        self.assertTrue(verify_file_receipt(dest, receipt))
        self.assertFalse(verify_file_receipt(dest, "0" * 64))
        self.assertFalse(verify_file_receipt(f"file:{self.tmp / 'none'}", receipt))


def _docker_ready() -> bool:
    if not shutil.which("docker"):
        return False
    proc = subprocess.run(["docker", "image", "inspect", "postgres:16-alpine"], capture_output=True, timeout=30)
    return proc.returncode == 0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ReleaseCliTests(IsolatedTestCase):
    def test_release_commands(self):
        from prism_factory import paths
        from prism_factory.context import Context

        repo = make_repo(self.tmp / "checkout")
        provision_sqlite(paths.default_database_path())
        with Store(paths.default_database_path()) as store:
            save_draft(store, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)
            store.conn.execute("UPDATE epics SET status = 'approved', approved_revision = 1")
            store.conn.execute("UPDATE tasks SET state = 'verified', merge_sha = ?", ("3" * 40,))
        provider = FakeProvider()
        policy = self.tmp / "policy.json"
        policy.write_text(json.dumps(policy_doc(self.tmp)))
        ctx = Context(state_dir=paths.state_root(), provider=provider, github=type("G", (), {
            "commit_in_branch": lambda self, sha, branch: True})())
        base = ["--repo", str(repo), "--policy", str(policy)]
        code, out, _ = self.cli(["release", "stage", "EPIC-1", *base], ctx=ctx)
        self.assertEqual((code, out["code"]), (3, "no_eligible_baseline"))
        code, out, _ = self.cli(["release", "baseline", "EPIC-1", *base], ctx=ctx)
        self.assertEqual((code, out["code"]), (2, "invalid_arguments"))
        code, out, _ = self.cli(["release", "baseline", "EPIC-1", *base, "--sha", "0" * 40], ctx=ctx)
        self.assertEqual((code, out["code"]), (0, "release_verified"))
        provider.baseline_target = out["release"]["artifact_digest"]
        code, out, _ = self.cli(["release", "drill", "EPIC-1", *base], ctx=ctx)
        self.assertEqual((code, out["code"], out["release"]["receipt_verified"]), (0, "release_rolled_back", True))
        code, out, _ = self.cli(["release", "stage", "EPIC-1", *base], ctx=ctx)
        self.assertEqual((code, out["code"]), (0, "release_verified"))
        self.assertIn("cleanup", out)
        code, out, _ = self.cli(["release", "status", "EPIC-1", "--repo", str(repo)], ctx=ctx)
        self.assertEqual((code, out["release"]["status"]), (0, "verified"))
        code, out, _ = self.cli(["release", "status", "EPIC-7", "--repo", str(repo)], ctx=ctx)
        self.assertEqual(code, 4)
        code, out, _ = self.cli(["release", "stage", "EPIC-1", "--repo", str(repo), "--policy",
                                 str(self.tmp / "missing.json")], ctx=ctx)
        self.assertEqual((code, out["code"]), (2, "invalid_release_policy"))


class GitHubReleaseTests(ReleaseTestCase):
    def setUp(self):
        super().setUp()
        from fakes import FakeGitHub

        self.gh = FakeGitHub(REPO)
        self.gh.target_commits["main"] = {"0" * 40, "3" * 40}
        self.ctl = ReleaseController(self.store, self.provider, repo=REPO, lock=self.lock, gh=self.gh,
                                     sleep=lambda s: None)
        self.policy = ReleasePolicy.parse(policy_doc(self.tmp, alert_destination="github-issue"))

    def test_deployments_are_registered_with_protected_ci_and_alert_issue_is_verified(self):
        self.baseline()
        rel = self.ctl.stage("EPIC-1", self.policy, drill=True)
        self.assertEqual(rel["status"], "rolled_back")
        ev = json.loads(rel["evidence"])
        self.assertEqual(ev["github_deployment"]["statuses"], ["in_progress", "failure", "inactive"])
        self.assertEqual([d["environment"] for d in self.gh.deployments], ["staging", "staging"])
        self.assertEqual(self.gh.deployments[0]["statuses"], ["in_progress", "success"])
        number = int(ev["alerted"]["receipt"].split("#")[1])
        self.assertIn("breach", self.gh.issues[number].body)
        self.assertTrue(ev["receipt_verified"])

    def test_refused_by_protected_ci(self):
        self.gh.refuse_deployments = True
        rel = self.ctl.establish_baseline("EPIC-1", self.policy, sha="0" * 40)
        self.assertEqual((rel["status"], json.loads(rel["evidence"])["protected_ci"]), ("failed", "refused"))
        self.assertEqual(self.provider.deploys, [], "nothing deploys when protected CI refuses")

    def test_alert_issue_by_someone_else_is_not_a_receipt(self):
        from dataclasses import replace

        self.baseline()
        original = self.gh.create_issue

        def tampered(title, body, labels=None):
            issue = original(title, body, labels)
            self.gh.issues[issue.number] = replace(issue, author="attacker")
            return issue

        self.gh.create_issue = tampered
        rel = self.ctl.stage("EPIC-1", self.policy, drill=True)
        self.assertEqual(rel["status"], "failed")
        self.assertFalse(json.loads(rel["evidence"])["receipt_verified"])

    def test_status_reporting_errors_never_change_the_decision(self):
        self.baseline()
        self.gh.fail_next["set_deployment_status"] = RuntimeError("api down")
        original = self.gh.set_deployment_status

        def flaky(deployment_id, *, state, description):
            self.gh._maybe_fail("set_deployment_status")
            return original(deployment_id, state=state, description=description)

        self.gh.set_deployment_status = flaky
        rel = self.ctl.stage("EPIC-1", self.policy)
        self.assertEqual(rel["status"], "verified")
        self.assertIn("deployment_status_error", json.loads(rel["evidence"]))

    def test_github_issue_alerts_need_github(self):
        ctl = ReleaseController(self.store, self.provider, repo=REPO, lock=self.lock, sleep=lambda s: None)
        self.baseline()
        with self.assertRaises(Conflict):
            ctl.stage("EPIC-1", self.policy, drill=True)


class GhCliDeploymentTests(IsolatedTestCase):
    def test_gh_cli_deployment_and_issue_calls(self):
        from prism_factory.github import GhCli

        log = self.tmp / "calls.jsonl"
        script = (
            "#!/usr/bin/env python3\nimport json, sys\na = sys.argv[1:]\n"
            f"open({str(log)!r}, 'a').write(json.dumps(a) + '\\n')\n"
            "if a[:2] == ['api', 'user']: print('factory-bot')\n"
            "elif a[0] == 'api' and a[1].endswith('/deployments') and 'ref=bad' in a: sys.stderr.write('HTTP 409: Conflict'); sys.exit(1)\n"
            "elif a[0] == 'api' and a[1].endswith('/deployments'): print(json.dumps({'id': 77}))\n"
            "elif a[0] == 'api' and a[1].endswith('/statuses'): print('{}')\n"
            "elif a[:2] == ['issue', 'view'] and a[2] == '404': sys.stderr.write('Could not resolve to an issue'); sys.exit(1)\n"
            "elif a[:2] == ['issue', 'view']: print(json.dumps({'number': 5, 'title': 't', 'body': 'b', 'url': 'u', 'author': {'login': 'factory-bot'}}))\n"
            "else: sys.stderr.write('boom'); sys.exit(1)\n")
        from support import write_exe

        os.environ["FACTORY_GH_BIN"] = str(write_exe(self.bin / "gh", script))
        gh = GhCli("example/checkout")
        self.assertEqual(gh.create_deployment(ref="a" * 40, environment="staging", description="d",
                                              required_contexts=["test"])["id"], 77)
        with self.assertRaises(Conflict) as caught:
            gh.create_deployment(ref="bad", environment="staging", description="d")
        self.assertEqual(caught.exception.code, "protected_ci_refused")
        gh.set_deployment_status(77, state="success", description="ok")
        self.assertEqual(gh.get_issue(5).author, "factory-bot")
        self.assertIsNone(gh.get_issue(404))
        calls = [json.loads(l) for l in log.read_text().splitlines()]
        dep = next(c for c in calls if c[1].endswith("/deployments"))
        self.assertIn("environment=staging", dep)
        self.assertIn("auto_merge=false", dep)
        self.assertIn("required_contexts[]=test", dep)


class ArtifactSourceTests(IsolatedTestCase):
    def test_build_fetches_a_pinned_commit_that_only_exists_on_the_remote(self):
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        local = make_repo(self.tmp / "local", origin=str(remote))
        git(local, "push", "-q", "origin", "HEAD:refs/heads/main")
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
        (other / "merged.txt").write_text("merged on the server\n")
        git(other, "add", "merged.txt")
        git(other, "commit", "-qm", "server-side merge")
        git(other, "push", "-q", "origin", "HEAD:refs/heads/main")
        pinned = git(other, "rev-parse", "HEAD")
        calls = []
        provider = DockerProvider(repo_root=local, docker=str(self.bin / "docker"))
        provider._run = lambda *a, **k: calls.append(a) or "sha256:" + "f" * 64
        self.assertEqual(provider.build(pinned), "sha256:" + "f" * 64)
        self.assertEqual(calls[0][0], "build")
        with self.assertRaises(Conflict) as caught:
            provider.build("e" * 40)
        self.assertEqual(caught.exception.code, "artifact_source_missing")


@unittest.skipUnless(_docker_ready(), "needs Docker and the local postgres:16-alpine image")
class DockerDrillTests(ReleaseTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_repo(self.tmp / "service")
        self.base_sha = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "VERSION").write_text("2\n")
        git(self.repo, "add", "VERSION")
        git(self.repo, "commit", "-qm", "v2")
        self.release_sha = git(self.repo, "rev-parse", "HEAD")
        self.store.conn.execute("UPDATE tasks SET merge_sha = ?", (self.release_sha,))
        self.port = _free_port()
        self.docker = DockerProvider(repo_root=self.repo, name_prefix=f"factory-test-{self.port}", port=self.port,
                                     docker=shutil.which("docker"))
        self.ctl = ReleaseController(self.store, self.docker, repo=REPO, lock=self.lock)
        self.policy = ReleasePolicy.parse(policy_doc(self.tmp, sample_floor=3, sample_interval=0.3))

    def tearDown(self):
        self.docker.teardown("staging")
        for sha in (self.base_sha, self.release_sha):
            ids = subprocess.run(["docker", "images", "-q", "--filter", f"label=org.factory.sha={sha}"],
                                 capture_output=True, text=True).stdout.split()
            if ids:
                subprocess.run(["docker", "rmi", "-f", *ids], capture_output=True)
        super().tearDown()

    def test_real_drill_restores_the_baseline_container(self):
        import time

        base = self.ctl.establish_baseline("EPIC-1", self.policy, sha=self.base_sha)
        self.assertEqual(base["status"], "verified", base["evidence"])
        rel = self.ctl.stage("EPIC-1", self.policy, drill=True)
        ev = json.loads(rel["evidence"])
        self.assertEqual(rel["status"], "rolled_back", ev)
        self.assertGreater(ev["breach"]["error_rate"], 0.2)
        self.assertTrue(ev["receipt_verified"])
        self.assertEqual(self.docker.current_digest("staging"), base["artifact_digest"])
        self.assertNotEqual(rel["artifact_digest"], base["artifact_digest"])
        time.sleep(0.5)
        self.assertTrue(self.docker.sample("staging", self.policy.health_endpoint))


if __name__ == "__main__":
    unittest.main()
