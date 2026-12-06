"""T07 · schedule dependencies and reconcile on restart."""

from __future__ import annotations

import json
import time
import unittest
from unittest import mock

from fakes import FakeGitHub
from support import make_repo
from test_gates import GatesTestCase
from test_plan import ORIGIN, REPO, sample

from prism_factory.context import Context
from prism_factory.errors import Conflict
from prism_factory.gates import Gates
from prism_factory.plan import load_revision, publish_plan, save_draft, sync_plan
from prism_factory.runner import Runner
from prism_factory.scheduler import Scheduler, _overlap
from prism_factory.store import ControllerLock


class SchedulerTestCase(GatesTestCase):
    policy = {"required_checks": ["test"], "regression_checks": ["test"], "fix_budget": 2, "max_parallel": 2,
              "merge": "human"}

    def setUp(self):
        super().setUp()
        self.sched = Scheduler(self.store, self.gates, repo=REPO, epic_id="EPIC-2", lock=self.lock)
        self.A, self.B, self.C = self.T1, self.T2, self.T3

    def running_sessions(self):
        return {r["task_id"] for r in self.store.conn.execute(
            "SELECT DISTINCT t.task_id FROM invocations i JOIN attempts a ON a.id = i.attempt_id"
            " JOIN tasks t ON t.id = a.task_pk WHERE i.status = 'running'")}

    def settle(self, task_id):
        """Drive one task from launched worker to awaiting human merge."""
        self.wait_handoffs(task_id)
        self.gates.advance(task_id)  # accept worker, publish, launch reviewer
        self.wait_handoffs(task_id)
        self.gates.advance(task_id)  # accept review, CI pending
        return self.pass_ci(task_id)

    def verify(self, task_id):
        self.assertEqual(self.settle(task_id)["state"], "awaiting_human_merge")
        out, _ = self.merge_and_regress(task_id)
        self.assertEqual(out["state"], "verified")

    def attempts(self, task_id):
        return self.store.conn.execute(
            "SELECT COUNT(*) FROM attempts a JOIN tasks t ON t.id = a.task_pk WHERE t.task_id = ?",
            (task_id,)).fetchone()[0]


class ParallelEpicTests(SchedulerTestCase):
    def test_a_and_b_run_concurrently_and_c_waits_for_both_verified(self):
        self.mode = "hang"  # keep both sessions alive to observe concurrency
        out = self.sched.tick()
        self.assertEqual(out["launched"], [self.A, self.B])
        deadline = time.monotonic() + 10
        while self.running_sessions() != {self.A, self.B} and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.running_sessions(), {self.A, self.B})
        self.assertIn("waiting for", out["blockers"][self.C])
        for tid in (self.A, self.B):
            self.runner.end_attempt(self.gates.current_attempt(self.gates.task(tid))["id"], status="failed",
                                    outcome="test", task_state="queued")
        self.mode = "success"
        self.sched.tick()
        self.verify(self.A)
        self.assertNotIn(self.C, self.sched.tick()["launched"], "C still waits for B")
        self.assertEqual(self.sched.blockers()[self.C], f"waiting for {self.B}")
        self.verify(self.B)
        out = self.sched.tick()
        self.assertEqual(out["launched"], [self.C])

    def test_c_still_waits_after_restart(self):
        self.sched.tick()
        self.verify(self.A)
        # Restart: drop every in-memory object and rebuild from SQLite.
        self.runner = self.make_runner()
        self.gates = Gates(self.store, self.gh, self.runner, repo=REPO, root=self.main, lock=self.lock)
        self.sched = Scheduler(self.store, self.gates, repo=REPO, epic_id="EPIC-2", lock=self.lock)
        out = self.sched.tick()
        self.assertNotIn(self.C, out["launched"])
        self.assertEqual(out["states"][self.A], "verified")
        self.verify(self.B)
        self.assertEqual(self.sched.tick()["launched"], [self.C])

    def test_duplicate_ticks_and_events_do_not_duplicate_work(self):
        self.mode = "hang"
        self.sched.tick()
        before = (self.attempts(self.A), self.attempts(self.B), len(self.store.events()))
        for _ in range(3):
            out = self.sched.tick()
            self.assertEqual(out["launched"], [])
        self.assertEqual((self.attempts(self.A), self.attempts(self.B)), before[:2])
        launches = [e for e in self.store.events() if e["type"] == "attempt.started"]
        self.assertEqual(len(launches), 2)

    def test_restart_mid_attempt_keeps_live_session_and_accepts_saved_handoff(self):
        self.mode = "hang"
        self.sched.tick()
        # The controller restarts while A's session is still working.
        restarted = Scheduler(self.store, Gates(self.store, self.gh, self.make_runner(), repo=REPO, root=self.main,
                                                lock=self.lock), repo=REPO, epic_id="EPIC-2", lock=self.lock)
        out = restarted.tick()
        self.assertEqual(sorted(out["reconcile"]["still_running"]), sorted(
            r["id"] for r in self.store.conn.execute("SELECT id FROM invocations WHERE status = 'running'")))
        self.assertEqual(out["launched"], [])
        self.assertEqual(self.attempts(self.A), 1)

    def test_done_and_run_loop(self):
        self.store.conn.execute("UPDATE tasks SET state = 'verified' WHERE epic_pk = ?", (self.sched.epic_pk,))
        out = self.sched.run(interval=0, max_ticks=5, sleep=lambda s: None)
        self.assertTrue(out["done"])
        self.assertEqual(out["ticks"], 1)


class SlotTests(SchedulerTestCase):
    policy = {"required_checks": ["test"], "regression_checks": ["test"], "fix_budget": 2, "max_parallel": 1}

    def test_max_parallelism(self):
        self.mode = "hang"
        out = self.sched.tick()
        self.assertEqual(out["launched"], [self.A])
        self.assertEqual(out["skipped"][self.B], "no_worker_slot")
        self.assertEqual(self.sched.blockers()[self.B], "waiting for a worker slot")
        self.assertEqual(self.attempts(self.B), 0)
        # The refused reservation left no orphan clone behind it.
        self.assertEqual(self.store.conn.execute(
            "SELECT COUNT(*) FROM worktrees w JOIN tasks t ON t.id = w.task_pk WHERE t.task_id = ?",
            (self.B,)).fetchone()[0], 0)

    def test_paused_task_is_not_scheduled(self):
        self.gates.pause(self.A)
        out = self.sched.tick()
        self.assertEqual(out["launched"], [self.B])
        with self.assertRaises(Conflict):
            self.runner.start_attempt(self.A)


class LaunchFailureTests(SchedulerTestCase):
    def test_a_worker_that_cannot_start_blocks_its_task_and_the_run_continues(self):
        from prism_factory import paths

        def broken(*args, **kwargs):
            raise RuntimeError("iTerm got an error")

        with mock.patch.object(self.runner.launcher, "start", side_effect=broken):
            out = self.sched.tick()
        self.assertEqual(out["launched"], [])
        self.assertEqual(out["skipped"], {self.A: "session_failed_to_start", self.B: "session_failed_to_start"})
        for task_id in (self.A, self.B):
            task = self.gates.task(task_id)
            self.assertEqual((task["state"], task["blocked_reason"], task["blocked_action"]),
                             ("blocked", "session_failed_to_start", "retry_or_cancel"))
            self.assertIn("iTerm got an error", task["blocked_decision"])
        self.assertEqual({r[0] for r in self.store.conn.execute("SELECT outcome FROM attempts")}, {"failed_to_start"})
        self.assertEqual(list(paths.state_root().rglob(".credentials.json")), [])
        # The next tick neither crashes nor relaunches a blocked task.
        self.assertEqual(self.sched.tick()["launched"], [])

    def test_a_refused_login_holds_launches_without_side_effects_until_fixed(self):
        from prism_factory import credentials

        refusal = Conflict("claude_login_expiring", "The Claude login expires soon; run `claude` and `/login`.")
        with mock.patch.object(credentials, "session_login", side_effect=refusal):
            out = self.sched.tick()
        self.assertEqual((out["held"], out["launched"], out["skipped"]), ("claude_login_expiring", [], {}))
        self.assertEqual((self.gates.task(self.A)["state"], self.gates.task(self.B)["state"]), ("queued", "queued"))
        self.assertIsNone(self.store.conn.execute("SELECT 1 FROM attempts").fetchone(), "no attempt rows pile up")
        self.mode = "hang"
        self.assertEqual(self.sched.tick()["launched"], [self.A, self.B], "the run resumes once the login is fixed")
        for task_id in (self.A, self.B):
            self.gates.cancel(task_id, reason="test cleanup")

    def test_a_held_tick_keeps_review_leases_and_fix_budgets(self):
        from prism_factory import credentials

        self.mode = "hang"
        self.sched.tick()
        attempt = self.gates.current_attempt(self.gates.task(self.A))
        self.store.conn.execute("UPDATE tasks SET state = 'reviewing' WHERE task_id = ?", (self.A,))
        self.store.conn.execute("UPDATE attempts SET lease_expires_at = '2000-01-01T00:00:00.000000Z' WHERE id = ?",
                                (self.gates.current_attempt(self.gates.task(self.B))["id"],))
        before = attempt["lease_expires_at"]
        refusal = Conflict("claude_login_missing", "No Claude login.")
        time.sleep(0.01)
        with mock.patch.object(credentials, "session_login", side_effect=refusal):
            self.sched._launch_hold()
            self.assertGreater(self.gates.current_attempt(self.gates.task(self.A))["lease_expires_at"], before)
            task = self.gates.task(self.A)
            with self.assertRaises(Conflict):
                self.gates.schedule_fix(task, reason="ci_failed", notes="CI NOTES")
        self.assertEqual(self.gates.task(self.A)["fix_attempts"], 0, "a refused fix spends no budget")
        self.assertEqual(self.gates.current_attempt(self.gates.task(self.A))["status"], "active")
        with mock.patch.object(self.runner, "preflight", side_effect=Conflict("boom", "unexpected")):
            with self.assertRaises(Conflict):
                self.sched._launch_hold()
        for task_id in (self.A, self.B):
            self.gates.cancel(task_id, reason="test cleanup")


class IdleFlagTests(SchedulerTestCase):
    def test_idle_minutes_reach_the_runner(self):
        import argparse

        from support import git

        from prism_factory import cli

        git(self.main, "remote", "set-url", "origin", ORIGIN)
        self.lock.release()
        ctx = Context(state_dir=self.state_root, github=self.gh, sandbox=self.runner.sandbox, command=self.command)
        for minutes, expected in ((15, 900), (2.5, 150), (0, 0)):
            args = argparse.Namespace(repo=str(self.main), launcher="headless", idle_minutes=minutes)
            with cli._open_controller(ctx, args) as c:
                self.assertEqual(c.runner.idle_timeout, expected)
        with cli._open_controller(ctx, argparse.Namespace(repo=str(self.main))) as c:
            from prism_factory.runner import DEFAULT_IDLE_TIMEOUT

            self.assertEqual(c.runner.idle_timeout, DEFAULT_IDLE_TIMEOUT)
        self.lock.acquire()

    def test_session_minutes_reach_the_runner_with_a_lease_that_outlives_the_session(self):
        import argparse

        from support import git

        from prism_factory import cli

        git(self.main, "remote", "set-url", "origin", ORIGIN)
        self.lock.release()
        ctx = Context(state_dir=self.state_root, github=self.gh, sandbox=self.runner.sandbox, command=self.command)
        for minutes, timeout, lease in ((180, 10800, 10800), (30, 1800, 3600), (7.5, 450, 3600)):
            args = argparse.Namespace(repo=str(self.main), launcher="headless", session_minutes=minutes)
            with cli._open_controller(ctx, args) as c:
                self.assertEqual((c.runner.session_timeout, c.runner.lease_seconds), (timeout, lease))
        with cli._open_controller(ctx, argparse.Namespace(repo=str(self.main))) as c:
            self.assertEqual((c.runner.session_timeout, c.runner.lease_seconds), (3600, 3600))
        self.lock.acquire()


class TickReportTests(SchedulerTestCase):
    def test_run_reports_every_tick(self):
        self.store.conn.execute("UPDATE tasks SET state = 'verified' WHERE epic_pk = ?", (self.sched.epic_pk,))
        seen = []
        self.sched.run(interval=0, max_ticks=3, sleep=lambda s: None, on_tick=lambda n, s: seen.append(n))
        self.assertEqual(seen, [1])

    def test_a_transient_github_failure_does_not_end_the_run(self):
        from unittest import mock

        from prism_factory import scheduler as sched_mod
        from prism_factory.cli import tick_line
        from prism_factory.errors import FactoryError

        blip = FactoryError("github_error", "gh api failed: TLS handshake timeout")
        seen = []
        real_tick = self.sched.tick
        calls = iter([blip, blip, None])

        def flaky():
            err = next(calls)
            if err:
                raise err
            return real_tick()

        with mock.patch.object(self.sched, "tick", side_effect=flaky):
            out = self.sched.run(interval=0, max_ticks=3, sleep=lambda s: None, on_tick=lambda n, s: seen.append(s))
        self.assertEqual([s.get("failed_ticks") for s in seen], [1, 2, None])
        self.assertIn("tick failed (2 in a row), retrying next tick: github_error", tick_line(2, seen[1], {}))
        self.assertEqual(out["ticks"], 3)
        # A long outage, or a failure that is not a GitHub blip, still ends the run.
        with mock.patch.object(sched_mod, "MAX_FAILED_TICKS", 2), \
                mock.patch.object(self.sched, "tick", side_effect=blip), self.assertRaises(FactoryError):
            self.sched.run(interval=0, max_ticks=5, sleep=lambda s: None)
        with mock.patch.object(self.sched, "tick", side_effect=FactoryError("bug", "x")), \
                self.assertRaises(FactoryError):
            self.sched.run(interval=0, max_ticks=5, sleep=lambda s: None)

    def test_a_github_blip_on_one_task_skips_only_that_task(self):
        from unittest import mock

        from prism_factory.errors import FactoryError

        self.store.conn.execute("UPDATE tasks SET state = 'waiting_ci' WHERE task_id = ?", (self.A,))
        with mock.patch.object(self.gates, "advance", side_effect=FactoryError("github_timeout", "slow")):
            out = self.sched.tick()
        self.assertEqual(out["skipped"][self.A], "github_timeout")
        with mock.patch.object(self.gates, "advance", side_effect=FactoryError("bug", "x")), \
                self.assertRaises(FactoryError):
            self.sched.tick()
        self.store.conn.execute("UPDATE tasks SET state = 'awaiting_human_merge' WHERE task_id = ?", (self.A,))
        with mock.patch.object(self.gates, "advance", return_value={"state": "awaiting_human_merge"}), \
                mock.patch.object(self.gates, "merge_step", side_effect=FactoryError("github_error", "down")):
            self.assertEqual(self.sched.tick()["skipped"][self.A], "github_error")
        with mock.patch.object(self.gates, "advance", return_value={"state": "awaiting_human_merge"}), \
                mock.patch.object(self.gates, "merge_step", side_effect=FactoryError("bug", "x")), \
                self.assertRaises(FactoryError):
            self.sched.tick()

    def test_tick_line(self):
        from prism_factory.cli import tick_line

        self.assertIn("stopped idle INV-9", tick_line(3, {"idle": ["INV-9"]}, {}))
        summary = {"states": {"TASK-1": "running", "TASK-2": "queued", "TASK-3": "blocked"},
                   "launched": ["TASK-1"], "reconcile": {"accepted": ["INV-1"], "exited": ["INV-2"]},
                   "skipped": {"TASK-2": "no_worker_slot", "TASK-3": "session_failed_to_start"}}
        self.assertIn("launches held: claude_login_expiring", tick_line(2, {"held": "claude_login_expiring"}, {}))
        line = tick_line(4, summary, {"TASK-1": "queued", "TASK-3": "blocked"})
        self.assertEqual(line, "factory: tick 4 · 1 blocked, 1 queued, 1 running · handoff accepted INV-1 · "
                               "session exited INV-2 · launched TASK-1 · TASK-1 queued→running · "
                               "held TASK-3 session_failed_to_start")
        self.assertEqual(tick_line(1, {}, {}), "factory: tick 1 · no tasks")


class RevisionHoldTests(SchedulerTestCase):
    """revision-invalidation: a re-approved revision that changes a requirement holds dependents and staging."""

    def revise(self, text, **kw):
        doc = sample(policy=self.policy)
        doc["requirements"][0]["text"] = text
        doc["tasks"] = [{**t, "id": tid, "depends_on": [self.A, self.B] if t["depends_on"] else []}
                        for t, tid in zip(doc["tasks"], (self.A, self.B, self.C))]
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=doc, epic_id="EPIC-2")
        pr = publish_plan(self.store, self.gh, self.lock, repo=REPO, root=self.main, epic_id="EPIC-2")["plan_pr"]
        self.gh.merge(pr)
        out = sync_plan(self.store, self.gh, self.lock, repo=REPO, epic_id="EPIC-2", **kw)
        self.sched = Scheduler(self.store, self.gates, repo=REPO, epic_id="EPIC-2", lock=self.lock)
        return out

    def running_invocations(self):
        return [r["id"] for r in self.store.conn.execute(
            "SELECT id FROM invocations WHERE status IN ('starting', 'running')")]

    def launch_hanging(self):
        """A and B each have a live worker session when the revision is approved."""
        self.mode = "hang"
        self.assertEqual(self.sched.tick()["launched"], [self.A, self.B])
        deadline = time.monotonic() + 10
        while self.running_sessions() != {self.A, self.B} and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.running_sessions(), {self.A, self.B})

    def assert_held(self, *task_ids):
        for task_id in task_ids:
            row = self.state(task_id)
            self.assertEqual((row["state"], row["blocked_reason"]), ("blocked", "plan_revision_changed"), task_id)

    def test_revision_stops_running_sessions_and_a_timeout_tick_keeps_the_hold(self):
        self.launch_hanging()
        out = self.revise("Show card availability and why it is unavailable", runner=self.runner)
        self.assertEqual(len(out["sessions_stopped"]), 2)
        self.assertEqual(self.running_invocations(), [], "the superseded sessions were shut down")
        self.assertEqual((self.live_sessions(self.A), self.live_sessions(self.B)), (0, 0))
        self.assert_held(self.A, self.B)
        self.runner.session_timeout = 0  # every session started before now would time out
        self.assertEqual(self.runner.enforce_timeouts(), [])
        tick = self.sched.tick()
        self.assertEqual(tick["launched"], [])
        self.assert_held(self.A, self.B)
        self.assertEqual(self.sched.blockers()[self.C], f"waiting for {self.A}, {self.B}")

    def test_without_a_runner_the_next_tick_stops_sessions_without_requeueing(self):
        self.launch_hanging()
        self.revise("Show card availability and why it is unavailable")  # e.g. synced by another process
        self.assertEqual(len(self.running_invocations()), 2, "nothing stopped them yet")
        self.runner.session_timeout = 0  # the old sessions are past their timeout
        self.assertEqual(self.runner.enforce_timeouts(), [], "an ended attempt is stopped, not timed out")
        self.assertEqual(self.running_invocations(), [])
        self.assert_held(self.A, self.B)
        superseded = [e for e in self.store.events() if e["type"] == "session.superseded"]
        self.assertEqual(len(superseded), 2)
        self.sched.tick()
        self.assert_held(self.A, self.B)

    def test_an_unconfirmed_stop_is_retried_but_reported_once(self):
        from unittest import mock

        self.launch_hanging()
        self.revise("Show card availability and why it is unavailable")
        unconfirmed = {"confirmed": False, "steps": ["term_sent"]}
        with mock.patch("prism_factory.runner.sessions.shutdown", return_value=unconfirmed) as stop:
            first = self.runner.shutdown_stale_sessions()
            second = self.runner.shutdown_stale_sessions()
            self.runner.enforce_timeouts()
        self.assertEqual(len(first), 2)
        self.assertEqual(second, [], "already reported")
        self.assertEqual(stop.call_count, 6, "each unconfirmed stop is still retried")
        superseded = [e for e in self.store.events() if e["type"] == "session.superseded"]
        self.assertEqual(len(superseded), 2)
        self.assertEqual(self.runner.shutdown_stale_sessions(), [])  # the real stop now confirms
        self.assertEqual(self.running_invocations(), [])
        self.assertEqual(len([e for e in self.store.events() if e["type"] == "session.superseded"]), 2)

    def test_ending_an_already_superseded_attempt_never_moves_the_task(self):
        self.launch_hanging()
        self.revise("Show card availability and why it is unavailable", runner=self.runner)
        attempt = self.gates.current_attempt(self.gates.task(self.A))
        self.assertEqual(attempt["status"], "superseded")
        self.runner.end_attempt(attempt["id"], status="failed", outcome="session_timeout", task_state="queued")
        self.assert_held(self.A)

    def test_revision_holds_dependents_and_staging_until_reverified(self):
        from prism_factory.release import ReleaseController

        for task_id in (self.A, self.B):
            self.to_awaiting_merge(task_id)
            self.merge_and_regress(task_id)
        self.assertEqual(self.sched.ready(), [self.C], "both prerequisites verified")
        out = self.revise("Show card availability and why it is unavailable, announced to screen readers")
        self.assertEqual({t: e["held"] for t, e in out["invalidated"].items()}, {self.A: True, self.B: True,
                                                                                  self.C: False})
        states = {r["task_id"]: r["state"] for r in self.sched.tasks()}
        self.assertEqual(states, {self.A: "blocked", self.B: "blocked", self.C: "queued"})
        self.assertEqual(self.sched.ready(), [], "the dependent is held")
        self.assertEqual(self.sched.blockers()[self.C], f"waiting for {self.A}, {self.B}")
        with self.assertRaises(Conflict) as caught:
            self.runner.start_attempt(self.C)
        self.assertEqual(caught.exception.code, "prerequisites_unmet")
        tick = self.sched.tick()
        self.assertEqual(tick["launched"], [])
        releases = ReleaseController(self.store, object(), repo=REPO, lock=self.lock)
        with self.assertRaises(Conflict) as caught:
            releases.pin("EPIC-2")  # staging is held: it needs every task verified
        self.assertEqual(caught.exception.code, "tasks_not_verified")
        self.assertLessEqual({self.A, self.B}, set(caught.exception.details["tasks"]))

        # Retrying without new evidence cannot verify: revision-1 results predate the new contract.
        out = self.gates.authorize_retry(self.A, owner="checkout-team")
        self.assertEqual((out["state"], out["reason"]), ("blocked", "acceptance_incomplete"))
        self.assertEqual(out["acceptance"]["floor"], 2)
        self.assertEqual(out["acceptance"]["missing"], ["checkout-a11y", "checkout-accessibility", "checkout-e2e"])
        # The owner re-runs every acceptance check against the merged SHA under the new revision.
        for task_id in (self.A, self.B):
            for check in ("checkout-a11y", "checkout-accessibility", "checkout-e2e"):
                self.gates.record_acceptance(task_id, check, owner="checkout-team")
            self.assertEqual(self.gates.authorize_retry(task_id, owner="checkout-team")["state"], "verified")
        self.assertEqual(self.sched.ready(), [self.C])
        revs = {r[0] for r in self.store.conn.execute("SELECT DISTINCT revision FROM evidence WHERE kind = 'local_check'")}
        self.assertEqual(revs, {1}, "historical evidence is kept, never rewritten")

    def test_a_no_commit_retry_after_a_revision_needs_a_new_independent_review(self):
        """An old-revision review on an unchanged PR head never counts under the new contract."""
        task = self.to_awaiting_merge(self.A)
        head = task["pr_head_sha"]
        self.revise("Show card availability and why it is unavailable, announced to screen readers")
        self.assert_held(self.A)
        self.assertIsNone(self.state(self.A)["approved_head_sha"])
        self.mode = "success-nocommit"  # the fix worker adds no commit: the PR head stays the same
        self.gates.authorize_retry(self.A, owner="checkout-team")
        self.wait_handoffs(self.A)
        out = self.gates.advance(self.A)
        self.assertEqual(self.state(self.A)["pr_head_sha"], head)
        self.assertEqual(out["state"], "reviewing", out)
        self.assertIn("reviewer", out, "a reviewer is launched against the new contract")
        self.wait_handoffs(self.A)
        out = self.gates.advance(self.A)
        self.assertEqual(out["state"], "awaiting_human_merge", out)
        revisions = [r["revision"] for r in self.store.conn.execute(
            "SELECT e.revision FROM evidence e JOIN tasks t ON t.id = e.task_pk WHERE t.task_id = ?"
            " AND e.kind = 'review' AND e.sha = ? ORDER BY e.id", (self.A, head))]
        self.assertEqual(revisions, [1, 2], "the revision-1 review is kept but a revision-2 review was required")
        reviewers = self.store.conn.execute(
            "SELECT COUNT(*) FROM invocations i JOIN attempts a ON a.id = i.attempt_id JOIN tasks t"
            " ON t.id = a.task_pk WHERE t.task_id = ? AND i.role = 'reviewer'", (self.A,)).fetchone()[0]
        self.assertEqual(reviewers, 2)

    def test_a_revision_mid_release_stops_a_resumed_release_before_deploy(self):
        from prism_factory.release import ReleaseController

        for task_id in (self.A, self.B, self.C):
            self.store.conn.execute("UPDATE tasks SET state = 'verified', merge_sha = ? WHERE task_id = ?",
                                    ("a" * 40, task_id))
        releases = ReleaseController(self.store, object(), repo=REPO, lock=self.lock)
        epic = self.store.conn.execute("SELECT id FROM epics WHERE epic_id = 'EPIC-2'").fetchone()
        with self.store.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO releases (epic_pk, target, sha, baseline_digest, status, policy, evidence, started_at)"
                " VALUES (?, 'staging', ?, 'sha256:base', 'in_progress', '{}', ?, '2026-01-01T00:00:00Z')",
                (epic["id"], "a" * 40, json.dumps({"pinned": "a" * 40, "kind": "release", "built": True})))
        release_id = int(cur.lastrowid)
        self.revise("Show card availability and why it is unavailable, announced to screen readers")
        with self.assertRaises(Conflict) as caught:
            releases.run(release_id, mock.Mock())
        self.assertEqual(caught.exception.code, "tasks_not_verified")
        self.assertLessEqual({self.A, self.B}, set(caught.exception.details["tasks"]))

    def test_unchanged_contract_keeps_verified_tasks_and_dependents_ready(self):
        self.to_awaiting_merge(self.A)
        self.merge_and_regress(self.A)
        doc = load_revision(self.store, REPO, "EPIC-2")
        out = self.revise(doc["requirements"][0]["text"])
        self.assertEqual(out["invalidated"], {})
        self.assertEqual(self.state(self.A)["state"], "verified")


class OwnerActionsDuringRunTests(SchedulerTestCase):
    """The owner acts while ``run`` holds the controller lock (here: ``self.lock``, held by ``self.sched``)."""

    def ctx(self):
        return Context(state_dir=self.state_root, github=self.gh, sandbox=self.runner.sandbox, command=self.command)

    def submit(self, *argv):
        code, out, err = self.cli(["task", *argv, "--repo", str(self.main)], ctx=self.ctx())
        self.assertEqual((code, out["code"], out["request_status"]), (0, "owner_action_submitted", "pending"), err)
        self.assertIn("applies this", err)
        return out["request_id"]

    def request(self, request_id):
        from prism_factory import owner

        return owner.get(self.store, request_id)

    def test_merge_mode_submitted_to_an_active_controller_applies_on_its_next_tick(self):
        from support import git

        git(self.main, "remote", "set-url", "origin", ORIGIN)
        request = self.submit("merge-mode", self.A, "auto")
        self.assertIsNone(self.gates.task(self.A)["merge_mode"], "nothing applied outside the lock")
        self.sched.tick()
        self.assertEqual(self.request(request)["status"], "applied")
        self.assertEqual(self.gates.task(self.A)["merge_mode"], "auto")
        self.submit("merge-mode", self.A, "policy")
        self.sched.tick()
        self.assertIsNone(self.gates.task(self.A)["merge_mode"])
        request = self.submit("accept-merge", self.A)
        self.sched.tick()
        self.assertEqual(self.request(request)["status"], "refused")

    def test_accept_submitted_to_an_active_controller_records_the_owner_attestation(self):
        from support import git

        git(self.main, "remote", "set-url", "origin", ORIGIN)
        task = self.to_awaiting_merge(self.A)
        request = self.submit("accept", self.A, "--check", "checkout-a11y", "--owner", "checkout-team")
        self.assertNotIn("checkout-a11y", self.gates.acceptance(self.gates.task(self.A))["passed"])
        self.sched.tick()
        row = self.request(request)
        self.assertEqual(row["status"], "applied", row)
        self.assertEqual((row["result"]["check_id"], row["result"]["sha"]), ("checkout-a11y", task["pr_head_sha"]))
        ev = self.store.conn.execute(
            "SELECT source, result FROM evidence WHERE kind = 'acceptance' AND check_id = 'checkout-a11y'").fetchall()
        self.assertEqual([tuple(r) for r in ev], [("owner:checkout-team", "pass")])
        # An unknown check is refused when applied, with the reason saved on the request.
        bad = self.submit("accept", self.A, "--check", "nope", "--owner", "checkout-team")
        self.sched.tick()
        self.assertEqual((self.request(bad)["status"], self.request(bad)["result"]["code"]),
                         ("refused", "unknown_acceptance_check"))

    def test_pause_resume_retry_cancel_submitted_to_an_active_controller_apply_under_its_lock(self):
        from support import git

        from prism_factory import owner

        git(self.main, "remote", "set-url", "origin", ORIGIN)
        self.assertEqual(self.sched.tick()["launched"], [self.A, self.B])
        self.assertTrue(self.lock.held)

        # Pause: the command cannot take the lock, so it is queued, not applied and not refused.
        pause = self.submit("pause", self.A, "--owner", "checkout-team")
        self.assertIsNone(self.gates.task(self.A)["pause_requested_at"], "nothing applied outside the lock")
        # Only the lock holder applies requests.
        unheld = ControllerLock("github.com/example/other")
        with self.assertRaises(Conflict) as caught:
            owner.apply_pending(self.store, self.gates, unheld)
        self.assertEqual(caught.exception.code, "controller_lock_required")
        with self.assertRaises(Conflict):
            Scheduler(self.store, self.gates, repo=REPO, epic_id="EPIC-2", lock=unheld).tick()
        self.assertEqual(self.request(pause)["status"], "pending")

        out = self.sched.tick()
        self.assertEqual([(r["request_id"], r["action"], r["status"]) for r in out["owner_requests"]],
                         [(pause, "pause", "applied")])
        self.assertEqual(self.gates.task(self.A)["state"], "paused")
        self.assertEqual(self.live_sessions(self.A), 0)
        self.assertNotIn(self.A, out["launched"])
        row = self.request(pause)
        self.assertEqual((row["status"], row["owner"], row["result"]["state"]), ("applied", "checkout-team", "paused"))
        self.assertIsNotNone(row["applied_at"])
        self.assertNotIn("owner_requests", self.sched.tick(), "a request is applied once")
        self.assertEqual(self.gates.task(self.A)["state"], "paused")

        # Resume, then the same tick may schedule the task again.
        resume = self.submit("resume", self.A)
        self.assertEqual(self.gates.task(self.A)["state"], "paused")
        out = self.sched.tick()
        self.assertEqual(self.request(resume)["status"], "applied")
        self.assertIsNone(self.gates.task(self.A)["pause_requested_at"])
        self.assertNotEqual(out["states"][self.A], "paused")

        # Retry: refused while the task is not blocked, applied once it is.
        early = self.submit("retry", self.A, "--owner", "checkout-team")
        self.sched.tick()
        self.assertEqual((self.request(early)["status"], self.request(early)["result"]["code"]),
                         ("refused", "not_blocked"))
        task = self.gates.task(self.A)
        attempt = self.gates.current_attempt(task)
        if attempt["status"] == "active":
            self.runner.end_attempt(attempt["id"], status="failed", outcome="test")
        self.gates.block(self.gates.task(self.A), "test_block", decision="owner must decide", action="retry_or_cancel")
        retry = self.submit("retry", self.A, "--owner", "checkout-team")
        self.assertEqual(self.gates.task(self.A)["state"], "blocked")
        self.sched.tick()
        row = self.request(retry)
        self.assertEqual((row["status"], row["result"]["reason"]), ("applied", "owner_retry"))
        self.assertNotEqual(self.gates.task(self.A)["state"], "blocked")
        self.assertTrue(any(e["type"] == "task.retry_authorized" and e["payload"]["owner"] == "checkout-team"
                            for e in self.store.events()))

        # Cancel carries its reason through the queue.
        cancel = self.submit("cancel", self.B, "--reason", "not needed")
        self.sched.tick()
        self.assertEqual(self.request(cancel)["status"], "applied")
        task = self.gates.task(self.B)
        self.assertEqual((task["state"], task["cancel_reason"]), ("cancelled", "not needed"))
        self.assertEqual(self.live_sessions(self.B), 0)

        applied = [e["payload"]["request_id"] for e in self.store.events() if e["type"] == "owner.request_applied"]
        self.assertEqual(applied, [pause, resume, retry, cancel])
        self.assertEqual([e["payload"]["request_id"] for e in self.store.events()
                          if e["type"] == "owner.request_refused"], [early])
        self.gates.cancel(self.A, reason="test cleanup")

    def test_unknown_task_is_refused_at_submission_and_transient_failures_stay_pending(self):
        from support import git

        from prism_factory import credentials, owner

        git(self.main, "remote", "set-url", "origin", ORIGIN)
        code, out, _ = self.cli(["task", "pause", "TASK-404", "--repo", str(self.main)], ctx=self.ctx())
        self.assertEqual((code, out["code"]), (4, "not_found"))
        self.assertIsNone(self.store.conn.execute("SELECT 1 FROM owner_requests").fetchone())
        with self.assertRaises(Conflict):
            owner.submit(self.store, REPO, self.A, "explode")
        self.sched.tick()  # A runs once, so it has a clone to retry in
        attempt = self.gates.current_attempt(self.gates.task(self.A))
        if attempt["status"] == "active":
            self.runner.end_attempt(attempt["id"], status="failed", outcome="test")
        self.gates.block(self.gates.task(self.A), "test_block", decision="x", action="retry_or_cancel")
        retry = self.submit("retry", self.A, "--owner", "checkout-team")
        refusal = Conflict("claude_login_missing", "No Claude login.")
        with mock.patch.object(credentials, "session_login", side_effect=refusal):
            out = self.sched.tick()
        self.assertEqual([(r["request_id"], r["status"]) for r in out["owner_requests"]], [(retry, "deferred")])
        self.assertEqual(self.request(retry)["status"], "pending")
        self.assertEqual(self.gates.task(self.A)["state"], "blocked")
        self.sched.tick()
        self.assertEqual(self.request(retry)["status"], "applied", self.request(retry)["result"])
        self.assertEqual(len([e for e in self.store.events() if e["type"] == "task.retry_authorized"]), 1,
                         "the deferred try recorded no authorization")
        for task_id in (self.A, self.B):
            self.gates.cancel(task_id, reason="test cleanup")

    def test_a_deferred_request_holds_later_requests_for_the_same_task(self):
        from support import git

        from prism_factory.github import GitHubTimeout

        git(self.main, "remote", "set-url", "origin", ORIGIN)
        self.sched.tick()
        pause = self.submit("pause", self.A)
        self.sched.tick()
        self.assertEqual((self.request(pause)["status"], self.gates.task(self.A)["state"]), ("applied", "paused"))

        # The owner resumes, then pauses again. The resume times out, so the pause must wait behind it.
        resume = self.submit("resume", self.A)
        pause_again = self.submit("pause", self.A)
        cancel_b = self.submit("cancel", self.B, "--reason", "not needed")
        with mock.patch.object(self.gates, "resume", side_effect=GitHubTimeout("GitHub timed out")):
            out = self.sched.tick()
        self.assertEqual([(r["request_id"], r["status"]) for r in out["owner_requests"]],
                         [(resume, "deferred"), (pause_again, "deferred"), (cancel_b, "applied")],
                         "other tasks' requests are not held")
        self.assertEqual(out["owner_requests"][1]["result"]["code"], "behind_deferred_request")
        self.assertEqual((self.request(resume)["status"], self.request(pause_again)["status"]), ("pending", "pending"))
        self.assertEqual(self.gates.task(self.A)["state"], "paused")

        # Next tick: both apply in submission order, so the owner's last action (pause) wins.
        out = self.sched.tick()
        self.assertEqual([(r["request_id"], r["status"]) for r in out["owner_requests"]],
                         [(resume, "applied"), (pause_again, "applied")])
        self.assertIsNotNone(self.gates.task(self.A)["pause_requested_at"])
        self.assertEqual(self.gates.task(self.A)["state"], "paused")
        applied = [e["payload"]["request_id"] for e in self.store.events() if e["type"] == "owner.request_applied"]
        self.assertEqual(applied, [pause, cancel_b, resume, pause_again])
        self.gates.cancel(self.A, reason="test cleanup")

    def test_tick_line_reports_owner_requests(self):
        from prism_factory.cli import tick_line

        line = tick_line(2, {"owner_requests": [{"action": "pause", "task_id": "TASK-1", "status": "applied"}]}, {})
        self.assertIn("owner pause TASK-1 applied", line)


class OverlapTests(GatesTestCase):
    policy = {"required_checks": ["test"], "regression_checks": ["test"], "max_parallel": 3}

    def setUp(self):
        super().setUp()
        doc = sample(policy=self.policy)
        doc["tasks"][0]["paths"] = ["src/checkout/api"]
        doc["tasks"][1]["paths"] = ["src/checkout/api/status.py"]
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=doc, confirm_repo=REPO)
        publish_plan(self.store, self.gh, self.lock, repo=REPO, root=self.main, epic_id="EPIC-3")
        self.gh.merge(max(self.gh.prs))
        sync_plan(self.store, self.gh, self.lock, repo=REPO, epic_id="EPIC-3")
        self.sched = Scheduler(self.store, self.gates, repo=REPO, epic_id="EPIC-3", lock=self.lock)

    def test_overlapping_paths_serialize_without_a_dependency(self):
        self.mode = "hang"
        a, b = self.sched.ready()[:2]
        out = self.sched.tick()
        self.assertEqual(out["launched"], [a])
        self.assertEqual(out["skipped"][b], "paths_overlap")

    def test_overlap_helper(self):
        self.assertTrue(_overlap(["src/a"], ["src/a/b.py"]))
        self.assertTrue(_overlap(["/src/a/"], ["src/a"]))
        self.assertFalse(_overlap(["src/a"], ["src/ab"]))
        self.assertFalse(_overlap([], ["src"]))


class LockAndPlanTests(SchedulerTestCase):
    def test_requires_the_repo_keyed_lock(self):
        unheld = ControllerLock("github.com/example/other")
        sched = Scheduler(self.store, self.gates, repo=REPO, epic_id="EPIC-2", lock=unheld)
        with self.assertRaises(Conflict) as caught:
            sched.tick()
        self.assertEqual(caught.exception.code, "controller_lock_required")
        with self.assertRaises(Conflict) as caught:
            ControllerLock(REPO).acquire()
        self.assertEqual(caught.exception.code, "controller_locked")

    def test_unknown_or_unapproved_epic(self):
        with self.assertRaises(Conflict):
            Scheduler(self.store, self.gates, repo=REPO, epic_id="EPIC-99", lock=self.lock)
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)
        with self.assertRaises(Conflict) as caught:
            Scheduler(self.store, self.gates, repo=REPO, epic_id="EPIC-3", lock=self.lock)
        self.assertEqual(caught.exception.code, "plan_not_approved")

    def test_priority_then_stable_order(self):
        self.store.conn.execute("UPDATE tasks SET priority = 5 WHERE task_id = ?", (self.B,))
        self.assertEqual(self.sched.ready(), [self.B, self.A])

    def test_pending_issue_actions_are_reconciled(self):
        self.store.conn.execute("UPDATE tasks SET issue_number = NULL WHERE task_id = ?", (self.C,))
        self.store.conn.execute("UPDATE external_actions SET status = 'pending', remote_id = NULL"
                                " WHERE target = ? AND kind = 'issue'", (self.C,))
        out = self.sched.reconcile()
        self.assertEqual(out["pending_actions"], [self.C])
        self.assertIsNotNone(self.store.conn.execute("SELECT issue_number FROM tasks WHERE task_id = ?",
                                                     (self.C,)).fetchone()[0])


class CliTests(SchedulerTestCase):
    def ctx(self):
        return Context(state_dir=self.state_root, github=self.gh, sandbox=self.runner.sandbox, command=self.command)

    def test_run_and_task_commands(self):
        from support import git

        git(self.main, "remote", "set-url", "origin", ORIGIN)  # a GitHub origin, as discover_repo requires
        self.lock.release()  # the CLI takes the lock itself
        self.mode = "hang"
        code, out, _ = self.cli(["run", "EPIC-2", "--repo", str(self.main), "--max-ticks", "1", "--interval", "0",
                                 "--idle-minutes", "15", "--session-minutes", "90"], ctx=self.ctx())
        self.assertEqual((code, out["code"]), (0, "epic_in_progress"), _)
        self.assertIn("factory: tick 1 · ", _)
        self.assertEqual(sorted(out["launched"]), [self.A, self.B])
        for argv, expected in ((["task", "pause", self.A], "task_paused"),
                               (["task", "resume", self.A], "task_resumed"),
                               (["task", "merge-mode", self.A, "auto"], "merge_mode_set"),
                               (["task", "merge-mode", self.A, "policy"], "merge_mode_set"),
                               (["task", "cancel", self.B, "--reason", "not needed"], "task_cancelled")):
            code, out, err = self.cli([*argv, "--repo", str(self.main)], ctx=self.ctx())
            self.assertEqual((code, out["code"]), (0, expected), err)
        code, out, _ = self.cli(["task", "start", self.A, "--repo", str(self.main)], ctx=self.ctx())
        self.assertEqual((code, out["code"]), (0, "worker_launched"))
        code, out, _ = self.cli(["task", "advance", self.A, "--repo", str(self.main)], ctx=self.ctx())
        self.assertEqual(code, 0)
        code, out, _ = self.cli(["task", "retry", self.A, "--repo", str(self.main)], ctx=self.ctx())
        self.assertEqual((code, out["code"]), (3, "not_blocked"))
        accept = ["task", "accept", self.A, "--check", "checkout-a11y", "--repo", str(self.main)]
        code, out, _ = self.cli(accept, ctx=self.ctx())
        self.assertEqual((code, out["code"]), (2, "invalid_arguments"), "an attestation names its owner")
        code, out, _ = self.cli([*accept, "--owner", "  "], ctx=self.ctx())
        self.assertEqual((code, out["code"]), (2, "invalid_arguments"))
        code, out, _ = self.cli([*accept, "--owner", "checkout-team"], ctx=self.ctx())
        self.assertEqual((code, out["code"]), (3, "nothing_to_accept"))
        code, out, _ = self.cli(["task", "accept-merge", self.A, "--repo", str(self.main)], ctx=self.ctx())
        self.assertEqual((code, out["code"]), (3, "not_unverified_merge"))
        code, out, _ = self.cli(["task", "start", "TASK-x", "--repo", str(self.main)], ctx=self.ctx())
        self.assertEqual((code, out["code"]), (2, "invalid_input"))
        code, out, _ = self.cli(["run", "EPIC-2", "--repo", str(self.main), "--launcher", "bogus"], ctx=self.ctx())
        self.assertEqual(code, 2)
        for bad in ("-1", "soon", "nan", "inf", "1", "0.01"):
            code, out, _ = self.cli(["run", "EPIC-2", "--repo", str(self.main), "--idle-minutes", bad], ctx=self.ctx())
            self.assertEqual(code, 2, bad)
        def interrupted(_seconds):
            raise KeyboardInterrupt

        with mock.patch("prism_factory.cli._sleeper", return_value=interrupted):
            code, out, err = self.cli(["run", "EPIC-2", "--repo", str(self.main), "--interval", "0"], ctx=self.ctx())
        self.assertEqual((code, out["code"]), (0, "run_stopped"), err)
        self.assertIn("Running sessions keep going", err)
        self.assertLessEqual({self.A, self.B}, set(out["states"]))
        for bad in ("0", "4", "481", "soon", "nan", "inf", "-60"):
            code, out, _ = self.cli(["run", "EPIC-2", "--repo", str(self.main), "--session-minutes", bad],
                                    ctx=self.ctx())
            self.assertEqual(code, 2, bad)
        self.lock.acquire()

    def test_plan_sync_stops_sessions_of_superseded_attempts(self):
        from support import git

        git(self.main, "remote", "set-url", "origin", ORIGIN)
        self.mode = "hang"
        self.assertEqual(self.sched.tick()["launched"], [self.A, self.B])
        doc = sample(policy=self.policy)
        doc["requirements"][0]["text"] = "Show card availability and why it is unavailable"
        doc["tasks"] = [{**t, "id": tid, "depends_on": [self.A, self.B] if t["depends_on"] else []}
                        for t, tid in zip(doc["tasks"], (self.A, self.B, self.C))]
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=doc, epic_id="EPIC-2")
        self.gh.merge(publish_plan(self.store, self.gh, self.lock, repo=REPO, root=self.main,
                                   epic_id="EPIC-2")["plan_pr"])
        self.lock.release()  # the CLI takes the lock itself
        code, out, err = self.cli(["plan", "sync", "EPIC-2", "--repo", str(self.main)], ctx=self.ctx())
        self.lock.acquire()
        self.assertEqual((code, out["code"]), (0, "plan_approved"), err)
        self.assertEqual(len(out["sessions_stopped"]), 2)
        self.assertEqual(self.store.conn.execute(
            "SELECT COUNT(*) FROM invocations WHERE status IN ('starting', 'running')").fetchone()[0], 0)
        self.assertEqual({self.state(t)["state"] for t in (self.A, self.B)}, {"blocked"})


if __name__ == "__main__":
    unittest.main()
