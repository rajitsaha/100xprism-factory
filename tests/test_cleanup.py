"""T11 · clean up worktrees after a verified release (REL-02)."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

from support import git
from test_plan import REPO
from test_runner import PassThroughSandbox, RunnerTestCase

from prism_factory import cleanup, dashboard, worktrees
from prism_factory.errors import Conflict
from prism_factory.store import utcnow


class CleanupTestCase(RunnerTestCase):
    sandbox = PassThroughSandbox()

    def finish(self, task_id, *, state="verified"):
        attempt, inv = self.run_worker(task_id)
        self.runner.accept_handoff(inv["id"])
        self.runner.end_attempt(attempt["id"], status="succeeded", outcome="ok")
        self.store.conn.execute("UPDATE tasks SET state = ? WHERE task_id = ?", (state, task_id))
        return attempt, inv

    def release(self, status="verified", *, kind="release", revision=None, target="staging", **evidence):
        epic, approved = self.store.conn.execute(
            "SELECT id, approved_revision FROM epics WHERE epic_id = 'EPIC-1'").fetchone()
        ev = {"kind": kind, "revision": approved if revision is None else revision}
        if status == "verified":
            ev.update(digest_verified=True, observed={"samples": 3, "failures": 0, "error_rate": 0.0})
        ev.update(evidence)
        ev = {k: v for k, v in ev.items() if v is not None}
        cur = self.store.conn.execute(
            "INSERT INTO releases (epic_pk, target, sha, artifact_digest, status, evidence, started_at, completed_at)"
            " VALUES (?, ?, ?, 'sha256:abc', ?, ?, ?, ?)",
            (epic, target, "a" * 40, status, json.dumps(ev), utcnow(), None if status == "in_progress" else utcnow()))
        return cur.lastrowid

    def wt(self, attempt):
        return self.store.conn.execute("SELECT * FROM worktrees WHERE id = ?", (attempt["worktree_id"],)).fetchone()


class ReleaseCleanupTests(CleanupTestCase):
    def setUp(self):
        super().setUp()
        self.a1, self.i1 = self.finish("TASK-1")
        self.a2, self.i2 = self.finish("TASK-2")
        self.a3, self.i3 = self.finish("TASK-3")
        Path(self.wt(self.a3)["path"], "notes.txt").write_text("uncommitted\n")  # dirty
        # Worktrees Factory does not own: a linked worktree and a stray directory.
        self.unrelated = self.tmp / "unrelated-wt"
        git(self.main, "worktree", "add", "-q", "-b", "someone-else", str(self.unrelated))
        self.stray = worktrees.worktrees_root(REPO) / "stray"
        self.stray.mkdir(parents=True)

    def test_verified_release_removes_only_clean_owned_worktrees(self):
        self.release("verified")
        out = cleanup.cleanup_after_release(self.store, repo=REPO, epic_id="EPIC-1", main_root=self.main)
        removed = {r["worktree_id"] for r in out["removed"]}
        self.assertEqual(removed, {self.a1["worktree_id"], self.a2["worktree_id"]})
        skipped = {s["worktree_id"]: s["reasons"] for s in out["skipped"]}
        self.assertEqual(skipped[self.a3["worktree_id"]], ["dirty"])
        self.assertTrue(Path(self.wt(self.a3)["path"]).exists())
        self.assertTrue(self.runner.handoff_path(self.i3["id"]).exists(), "dirty worktree keeps its files")
        for inv in (self.i1, self.i2):
            self.assertFalse(self.runner.handoff_path(inv["id"]).exists())
        self.assertTrue(self.unrelated.exists())
        self.assertTrue(self.stray.exists())
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0], 3)
        # Removed worktrees still show their telemetry in the dashboard.
        view = dashboard.worktree_view(self.store, self.a1["worktree_id"])
        self.assertEqual(view["status"], "removed")
        self.assertEqual(view["attempts"][0]["invocations"][0]["tokens"]["input_tokens"], "120")
        self.assertIn("cleanup.after_release", [e["type"] for e in self.store.events()])

    def test_replay_after_interrupted_cleanup(self):
        self.release("verified")
        original = worktrees.remove_worktree
        calls = {"n": 0}

        def crash_once(store, wid, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                kw["_crash_after_remove"] = True
            return original(store, wid, **kw)

        worktrees.remove_worktree = crash_once
        try:
            with self.assertRaises(KeyboardInterrupt):
                cleanup.cleanup_after_release(self.store, repo=REPO, epic_id="EPIC-1", main_root=self.main)
        finally:
            worktrees.remove_worktree = original
        self.assertTrue(self.runner.handoff_path(self.i1["id"]).exists())
        report = self.make_runner().reconcile()  # restart
        self.assertTrue(report["cleanup"][0]["removed"])
        self.assertFalse(self.runner.handoff_path(self.i1["id"]).exists())
        out = cleanup.cleanup_after_release(self.store, repo=REPO, epic_id="EPIC-1", main_root=self.main)
        self.assertEqual({r["worktree_id"] for r in out["removed"]}, {self.a2["worktree_id"]})

    def test_rollback_or_missing_release_retains_worktrees(self):
        for status in (None, "rolled_back", "in_progress", "failed"):
            with self.subTest(status=status):
                self.store.conn.execute("DELETE FROM releases")
                if status:
                    self.release(status)
                with self.assertRaises(Conflict) as caught:
                    cleanup.cleanup_after_release(self.store, repo=REPO, epic_id="EPIC-1", main_root=self.main)
                self.assertEqual(caught.exception.code,
                                 "staging_incomplete" if status == "in_progress" else "release_not_verified")
        for attempt in (self.a1, self.a2, self.a3):
            self.assertTrue(Path(self.wt(attempt)["path"]).exists())

    def assert_refused(self, code):
        with self.assertRaises(Conflict) as caught:
            cleanup.cleanup_after_release(self.store, repo=REPO, epic_id="EPIC-1", main_root=self.main)
        self.assertEqual(caught.exception.code, code)
        for attempt in (self.a1, self.a2, self.a3):
            self.assertTrue(Path(self.wt(attempt)["path"]).exists())
        self.assertNotIn("cleanup.after_release", [e["type"] for e in self.store.events()])
        return caught.exception

    def test_baseline_only_release_cannot_authorize_cleanup(self):
        self.release("verified", kind="baseline")
        err = self.assert_refused("release_not_verified")
        self.assertEqual(err.details["release_status"], "baseline_only")
        # A later candidate (not the baseline) is what authorizes cleanup.
        self.release("verified")
        out = cleanup.cleanup_after_release(self.store, repo=REPO, epic_id="EPIC-1", main_root=self.main)
        self.assertEqual({r["worktree_id"] for r in out["removed"]}, {self.a1["worktree_id"], self.a2["worktree_id"]})

    def test_untyped_release_row_fails_closed(self):
        self.release("verified", kind=None)
        self.assert_refused("release_not_verified")

    def test_worktrees_retained_while_staging_is_incomplete(self):
        self.release("verified")  # an earlier verified candidate does not cover a newer, open release
        self.release("in_progress", deployed=True)
        self.assert_refused("staging_incomplete")

    def test_worktrees_retained_while_recovery_is_incomplete(self):
        for phase in ("alerting", "rolling_back", "verifying_restore", "sampling"):
            with self.subTest(phase=phase):
                self.store.conn.execute("DELETE FROM releases")
                self.release("verified")
                self.release("in_progress", breach={"error_rate": 1.0}, recovery_phase=phase)
                self.assert_refused("recovery_incomplete")
        # Once recovery finishes as a rollback, cleanup is still refused: the epic needs remediation.
        self.store.conn.execute("DELETE FROM releases")
        self.release("rolled_back", breach={"error_rate": 1.0}, recovery_phase="done")
        self.assert_refused("release_not_verified")

    def test_release_must_match_approved_revision(self):
        approved = self.store.conn.execute("SELECT approved_revision FROM epics WHERE epic_id = 'EPIC-1'").fetchone()[0]
        self.release("verified", revision=approved + 1)
        self.assert_refused("release_revision_mismatch")
        self.store.conn.execute("DELETE FROM releases")
        self.release("verified")  # a release row written before revisions were recorded
        self.store.conn.execute("UPDATE releases SET evidence = json_remove(evidence, '$.revision')")
        self.assert_refused("release_revision_mismatch")

    def test_release_must_match_target(self):
        self.release("verified", target="production")
        self.assert_refused("release_not_verified")
        out = cleanup.cleanup_after_release(self.store, repo=REPO, epic_id="EPIC-1", main_root=self.main,
                                            target="production")
        self.assertEqual(len(out["removed"]), 2)

    def test_verified_status_without_verification_evidence_fails_closed(self):
        self.release("verified", digest_verified=False)
        self.assert_refused("release_not_verified")

    def test_unknown_epic(self):
        from prism_factory.errors import NotFound

        with self.assertRaises(NotFound):
            cleanup.cleanup_after_release(self.store, repo=REPO, epic_id="EPIC-9", main_root=self.main)


class GuardedReleaseTests(CleanupTestCase):
    def test_live_lease_reuse_and_missing_handoff_are_refused(self):
        self.mode = "hang"
        live = self.runner.start_attempt("TASK-1")
        self.runner.launch(live["id"], "worker")
        self.mode = "success"
        queued, _ = self.finish("TASK-2", state="queued")  # will continue in its clone
        self.release("verified")
        out = cleanup.cleanup_after_release(self.store, repo=REPO, epic_id="EPIC-1", main_root=self.main)
        reasons = {s["worktree_id"]: s["reasons"] for s in out["skipped"]}
        self.assertIn("no_durable_handoff", reasons[live["worktree_id"]])
        self.assertIn("scheduled_for_reuse", reasons[live["worktree_id"]])
        self.assertEqual(reasons[queued["worktree_id"]], ["scheduled_for_reuse"])
        self.assertEqual(out["removed"], [])


class OwnerCleanupTests(CleanupTestCase):
    def test_cancelled_task_with_abandoned_attempt_gets_closeout_then_removal(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        inv = self.runner.launch(attempt["id"], "worker")
        self.wait_for(Path(inv["inbox"]) / "probe.json")  # let the session finish its probes before it is stopped
        self.runner.end_attempt(attempt["id"], status="cancelled", outcome="owner_cancel", task_state="cancelled")
        out = cleanup.owner_cleanup(self.store, repo=REPO, task_id="TASK-1", main_root=self.main, owner="checkout-team")
        self.assertEqual([r["worktree_id"] for r in out["removed"]], [attempt["worktree_id"]])
        closeout = self.store.conn.execute("SELECT * FROM closeouts WHERE attempt_id = ?", (attempt["id"],)).fetchone()
        self.assertEqual((closeout["outcome"], closeout["handoff_status"], closeout["requested_by"]),
                         ("owner_cancel", "none", "checkout-team"))
        self.assertEqual(closeout["last_sha"], attempt["base_sha"])
        view = dashboard.worktree_view(self.store, attempt["worktree_id"])
        self.assertEqual((view["status"], view["attempts"][0]["status"]), ("removed", "cancelled"))
        again = cleanup.closeout_attempt(self.store, attempt["id"], outcome="x", requested_by="y")
        self.assertEqual(again["outcome"], "owner_cancel", "closeout is idempotent")

    def test_abandoned_attempt_on_blocked_task(self):
        self.mode = "fail"
        attempt, inv = self.run_worker("TASK-1")
        self.runner.accept_handoff(inv["id"])
        self.runner.end_attempt(attempt["id"], status="abandoned", outcome="worker_failed")
        self.assertEqual(self.store.conn.execute("SELECT state FROM tasks WHERE task_id = 'TASK-1'").fetchone()[0],
                         "blocked")
        out = cleanup.owner_cleanup(self.store, repo=REPO, task_id="TASK-1", main_root=self.main, owner="o")
        self.assertEqual(len(out["removed"]), 1)
        self.assertIsNone(self.store.conn.execute("SELECT 1 FROM closeouts").fetchone(),
                          "an attempt with a handoff needs no closeout")

    def test_owner_cleanup_refusals(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        inv = self.runner.launch(attempt["id"], "worker")
        self.wait_for(Path(inv["inbox"]) / "probe.json")
        out = cleanup.owner_cleanup(self.store, repo=REPO, task_id="TASK-1", main_root=self.main, owner="o")
        self.assertEqual(out["skipped"][0]["reasons"], ["live_lease"])
        self.runner.end_attempt(attempt["id"], status="abandoned", outcome="x", task_state="queued")
        out = cleanup.owner_cleanup(self.store, repo=REPO, task_id="TASK-1", main_root=self.main, owner="o")
        self.assertEqual(out["skipped"][0]["reasons"], ["scheduled_for_reuse"])
        self.store.conn.execute("UPDATE tasks SET state = 'cancelled' WHERE task_id = 'TASK-1'")
        wt = self.wt(attempt)
        Path(wt["path"], "wip.txt").write_text("dirty\n")
        out = cleanup.owner_cleanup(self.store, repo=REPO, task_id="TASK-1", main_root=self.main, owner="o")
        self.assertEqual(out["skipped"][0]["reasons"], ["dirty"])
        self.assertTrue(Path(wt["path"]).exists())
        self.assertEqual(cleanup.owner_cleanup(self.store, repo=REPO, task_id="TASK-2", main_root=self.main,
                                               owner="o")["removed"], [])
        from prism_factory.errors import NotFound

        with self.assertRaises(NotFound):
            cleanup.owner_cleanup(self.store, repo=REPO, task_id="TASK-99", main_root=self.main, owner="o")
        with self.assertRaises(NotFound):
            cleanup.closeout_attempt(self.store, 999, outcome="x", requested_by="y")


class CleanupCliTests(CleanupTestCase):
    def test_cli(self):
        from prism_factory.context import Context
        from test_plan import ORIGIN

        git(self.main, "remote", "set-url", "origin", ORIGIN)
        self.finish("TASK-1")
        self.lock.release()
        ctx = Context(state_dir=self.state_root, sandbox=self.sandbox)
        code, out, _ = self.cli(["cleanup", "EPIC-1", "--repo", str(self.main)], ctx=ctx)
        self.assertEqual((code, out["code"]), (3, "release_not_verified"))
        self.release("verified")
        code, out, _ = self.cli(["cleanup", "EPIC-1", "--repo", str(self.main)], ctx=ctx)
        self.assertEqual((code, out["code"], len(out["removed"])), (0, "release_cleanup", 1))
        code, out, _ = self.cli(["cleanup", "--task", "TASK-2", "--repo", str(self.main)], ctx=ctx)
        self.assertEqual((code, out["code"]), (0, "task_cleanup"))
        code, out, _ = self.cli(["cleanup", "--repo", str(self.main)], ctx=ctx)
        self.assertEqual((code, out["code"]), (2, "invalid_arguments"))
        self.lock.acquire()


if __name__ == "__main__":
    unittest.main()
