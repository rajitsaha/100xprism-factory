"""T06 · gate review, repair CI, and verify the human merge."""

from __future__ import annotations

import json
import subprocess
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from fakes import FakeGitHub
from support import git
from test_plan import ORIGIN, REPO, sample
from test_runner import PassThroughSandbox, RunnerTestCase

from prism_factory import sessions
from prism_factory.errors import Conflict, FactoryError
from prism_factory.gates import Gates
from prism_factory.plan import publish_plan, save_draft, sync_plan


class GatesTestCase(RunnerTestCase):
    sandbox = PassThroughSandbox()
    policy = {"required_checks": ["test"], "regression_checks": ["test"], "fix_budget": 2, "merge": "human"}
    plan_changes: dict = {}

    def setUp(self):
        super().setUp()
        # Re-plan with an explicit policy (the base fixture approved the default one).
        self.gh = FakeGitHub(REPO)
        self.store.conn.execute("DELETE FROM external_actions")
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample(policy=self.policy, **self.plan_changes),
                   confirm_repo=REPO)
        publish_plan(self.store, self.gh, self.lock, repo=REPO, root=self.main, epic_id="EPIC-2")
        self.gh.merge(next(iter(self.gh.prs)))
        sync_plan(self.store, self.gh, self.lock, repo=REPO, epic_id="EPIC-2")
        self.gh.prs.clear()
        self.T1, self.T2, self.T3 = "TASK-4", "TASK-5", "TASK-6"
        self.gates = Gates(self.store, self.gh, self.runner, repo=REPO, root=self.main, lock=self.lock)

    # -- helpers -----------------------------------------------------------

    def state(self, task_id=None):
        return self.store.conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id or self.T1,)).fetchone()

    def wait_handoffs(self, task_id):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            rows = self.store.conn.execute(
                "SELECT i.id FROM invocations i JOIN attempts a ON a.id = i.attempt_id JOIN tasks t ON t.id = a.task_pk"
                " WHERE t.task_id = ? AND i.status = 'running'", (task_id,)).fetchall()
            if rows and all(self.runner.handoff_path(r["id"]).exists() for r in rows):
                return
            if not rows:
                return
            time.sleep(0.05)
        self.fail("no handoff")

    def step(self, task_id=None):
        task_id = task_id or self.T1
        self.wait_handoffs(task_id)
        return self.gates.advance(task_id)

    def to_pr(self, task_id=None):
        """Run worker → publish → reviewer → evaluate until CI is pending."""
        task_id = task_id or self.T1
        attempt = self.runner.start_attempt(task_id)
        self.runner.launch(attempt["id"], "worker")
        out = self.step(task_id)  # accept worker handoff, publish, launch reviewer
        self.assertIn("reviewer", out)
        out = self.step(task_id)  # accept review, evaluate
        self.assertEqual(out["state"], "waiting_ci", out)
        return self.state(task_id)

    def pass_ci(self, task_id=None):
        task = self.state(task_id)
        self.gh.set_checks(self.gh.candidate(task["pr_number"]), test="success")
        return self.gates.advance(task_id or self.T1)

    def to_awaiting_merge(self, task_id=None):
        self.to_pr(task_id)
        out = self.pass_ci(task_id)
        self.assertEqual(out["state"], "awaiting_human_merge", out)
        return self.state(task_id)

    def accept_human(self, task_id=None, check="checkout-a11y"):
        """The owner records the plan's human_review acceptance check on the approved head."""
        return self.gates.record_acceptance(task_id or self.T1, check, owner="checkout-team",
                                            url="https://example.invalid/review")

    def merge_and_regress(self, task_id=None, result="success", accept=True):
        task = self.state(task_id)
        if accept:
            self.accept_human(task_id)
        sha = self.gh.merge(task["pr_number"])
        out = self.gates.advance(task_id or self.T1)
        self.assertEqual(out["state"], "merged_waiting_regression", out)
        self.gh.set_checks(sha, test=result)
        return self.gates.advance(task_id or self.T1), sha

    def live_sessions(self, task_id=None):
        return self.store.conn.execute(
            "SELECT COUNT(*) FROM invocations i JOIN attempts a ON a.id = i.attempt_id JOIN tasks t ON t.id = a.task_pk"
            " WHERE t.task_id = ? AND (i.status IN ('starting', 'running') OR i.cleanup_status = 'pending')",
            (task_id or self.T1,)).fetchone()[0]


class HappyPathTests(GatesTestCase):
    def test_one_task_reaches_verified_after_human_merge_and_regression(self):
        task = self.to_awaiting_merge()
        self.assertEqual(task["approved_head_sha"], task["pr_head_sha"])
        out, sha = self.merge_and_regress()
        self.assertEqual(out["state"], "verified")
        task = self.state()
        self.assertEqual(task["merge_sha"], sha)
        reg = self.store.conn.execute("SELECT sha, sha_kind, result FROM evidence WHERE kind = 'regression'").fetchone()
        self.assertEqual(tuple(reg), (sha, "merged", "pass"))
        self.assertEqual(self.live_sessions(), 0, "no owned Claude session is left running")
        kinds = {r[0] for r in self.store.conn.execute("SELECT kind FROM evidence WHERE task_pk = ?", (task["id"],))}
        self.assertTrue({"local_check", "review", "ci", "merge", "regression"} <= kinds)
        # Factory never merges: the only merge came from the fake human.
        self.assertEqual(self.gh.prs[task["pr_number"]].merged_by, "human")

    def test_verified_dependency_releases_dependent(self):
        with self.assertRaises(Conflict):
            self.runner.start_attempt(self.T3)
        for tid in (self.T1, self.T2):
            self.to_awaiting_merge(tid)
            self.merge_and_regress(tid)
        self.assertTrue(self.runner.start_attempt(self.T3)["id"])

    def test_publish_only_a_locally_checked_head(self):
        self.mode = "badcheck"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        self.wait_handoffs(self.T1)
        head = self.gates.current_attempt(self.gates.task(self.T1))
        out = self.gates.advance(self.T1)  # the head is never published; a fix is scheduled instead
        self.assertEqual((out["state"], out["reason"]), ("running", "local_checks_failed"))
        self.assertEqual(self.gh.prs, {})
        with self.assertRaises(Conflict) as caught:
            self.gates.publish(self.T1)
        self.assertIn(caught.exception.code, ("head_not_locally_checked", "nothing_to_publish"))
        inbox = self.store.conn.execute("SELECT inbox FROM invocations ORDER BY started_at DESC LIMIT 1").fetchone()[0]
        brief = (Path(inbox) / "brief.md").read_text()
        self.assertIn("Your local checks failed", brief)
        self.assertIn("Merge `", brief)
        self.assertEqual(self.state()["fix_attempts"], 1)
        self.assertNotEqual(head["id"], self.gates.current_attempt(self.gates.task(self.T1))["id"])
        with self.assertRaises(Conflict):
            self.gates.publish(self.T2)

    def test_new_attempts_start_from_the_current_target(self):
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", str(self.tmp / "remote.git"), str(other)], check=True)
        (other / "late.txt").write_text("merged elsewhere\n")
        git(other, "add", "late.txt")
        git(other, "commit", "-qm", "a merge that landed after our last fetch")
        git(other, "push", "-q", "origin", "HEAD:refs/heads/main")
        tip = git(other, "rev-parse", "HEAD")
        attempt = self.runner.start_attempt(self.T1)
        self.assertEqual(attempt["base_sha"], tip)


class AcceptanceCatalogTests(GatesTestCase):
    """acceptance-catalog-enforced: a task with any acceptance check lacking passing evidence cannot become verified."""

    def assert_held(self, out, missing):
        self.assertEqual((out["state"], out["reason"]), ("blocked", "acceptance_incomplete"), out)
        self.assertEqual(out["acceptance"]["missing"], missing)
        self.assertEqual(self.state()["state"], "blocked")
        self.assertIn(", ".join(missing), self.state()["blocked_decision"])
        with self.assertRaises(Conflict):
            self.runner.start_attempt(self.T3)  # dependents stay held

    def test_unrecorded_human_review_check_blocks_verification(self):
        self.to_awaiting_merge()
        out, sha = self.merge_and_regress(accept=False)
        self.assert_held(out, ["checkout-a11y"])
        moves = [json.loads(r[0])["to"] for r in self.store.conn.execute(
            "SELECT payload FROM events WHERE type = 'task.state' AND entity_id = ?", (self.T1,))]
        self.assertIn("merged_waiting_regression", moves)
        self.assertNotIn("verified", moves, "never reported verified, not even briefly")
        # The owner records the human review on the merged SHA, then authorizes a retry.
        rec = self.gates.record_acceptance(self.T1, "checkout-a11y", owner="checkout-team", url="https://x.invalid/r")
        self.assertEqual((rec["sha"], rec["acceptance"]["missing"]), (sha, []))
        out = self.gates.authorize_retry(self.T1, owner="checkout-team")
        self.assertEqual(out["state"], "verified")
        ev = self.store.conn.execute("SELECT sha_kind, source, revision FROM evidence WHERE kind = 'acceptance'").fetchone()
        self.assertEqual(tuple(ev), ("merged", "owner:checkout-team", 1))

    def test_worker_that_skips_a_test_check_cannot_verify(self):
        self.mode = "success-partialcheck"  # reports checkout-e2e only
        self.to_awaiting_merge()
        out, _ = self.merge_and_regress()
        self.assert_held(out, ["checkout-accessibility"])

    def test_worker_cannot_self_certify_a_human_review_check(self):
        self.mode = "success-selfcertify"  # the worker also reports checkout-a11y (human_review) as passing
        task = self.to_awaiting_merge()
        claimed = self.store.conn.execute(
            "SELECT kind, result FROM evidence WHERE task_pk = ? AND check_id = 'checkout-a11y'", (task["id"],)).fetchall()
        self.assertEqual(claimed, [], "a worker's claim on a human_review check is not stored as evidence")
        self.assertIn("checkout-a11y", self.gates.acceptance(self.gates.task(self.T1))["missing"])
        out, _ = self.merge_and_regress(accept=False)
        self.assert_held(out, ["checkout-a11y"])
        self.accept_human()  # only the owner's recorded acceptance satisfies it
        self.assertEqual(self.gates.authorize_retry(self.T1, owner="checkout-team")["state"], "verified")

    def test_a_pending_human_review_check_in_a_handoff_does_not_block_publishing(self):
        """#123: a worker lists the human check as pending; the head still publishes and the owner records it."""
        self.mode = "success-humanpending"
        task = self.to_awaiting_merge()
        rows = self.store.conn.execute(
            "SELECT kind FROM evidence WHERE task_pk = ? AND check_id = 'checkout-a11y'", (task["id"],)).fetchall()
        self.assertEqual(rows, [])
        self.assertIn("checkout-a11y", self.gates.acceptance(self.gates.task(self.T1))["missing"])
        out, _ = self.merge_and_regress()  # the owner's acceptance is what satisfies it
        self.assertEqual(out["state"], "verified", out)

    def test_a_stored_failing_human_check_no_longer_blocks_a_head(self):
        """Databases from before #123 hold a worker's 'pending' human check as a failed local check."""
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        self.assertIn("reviewer", self.step(self.T1))  # accepted and published
        task = self.gates.task(self.T1)
        head = self.gates.current_attempt(task)["head_sha"]
        with self.store.transaction() as conn:
            self.gates._evidence(conn, task, kind="local_check", check_id="checkout-a11y", result="fail",
                                 sha=head, sha_kind="head", source="worker")
        self.gates.publish(self.T1)  # the stored human 'fail' is ignored: no Conflict
        with self.store.transaction() as conn:  # a failing *test* check on the head still blocks it
            self.gates._evidence(conn, task, kind="local_check", check_id="checkout-e2e", result="fail",
                                 sha=head, sha_kind="head", source="worker")
        with self.assertRaises(Conflict) as caught:
            self.gates.publish(self.T1)
        self.assertEqual(caught.exception.code, "head_not_locally_checked")

    def test_a_later_failing_result_overrides_an_earlier_pass(self):
        self.to_awaiting_merge()
        self.accept_human()
        self.gates.record_acceptance(self.T1, "checkout-a11y", owner="checkout-team", result="fail")
        out, _ = self.merge_and_regress(accept=False)
        self.assert_held(out, ["checkout-a11y"])

    def test_a_worker_pass_after_an_owner_fail_does_not_satisfy_the_check(self):
        task = self.to_awaiting_merge()
        head = task["approved_head_sha"]
        self.gates.record_acceptance(self.T1, "checkout-e2e", owner="checkout-team", result="fail", sha=head)
        with self.store.transaction() as conn:  # a newer worker claim on the same head
            self.gates._evidence(conn, self.gates.task(self.T1), kind="local_check", check_id="checkout-e2e",
                                 result="pass", sha=head, sha_kind="head", source="worker")
        self.assertIn("checkout-e2e", self.gates.acceptance(self.gates.task(self.T1))["missing"])
        self.gates.record_acceptance(self.T1, "checkout-e2e", owner="checkout-team", result="pass", sha=head)
        self.assertIn("checkout-e2e", self.gates.acceptance(self.gates.task(self.T1))["passed"],
                      "the owner's own later pass clears the fail")

    def test_evidence_for_another_sha_does_not_count(self):
        task = self.to_awaiting_merge()
        self.accept_human()
        with self.store.transaction() as conn:  # pretend the passing results were for some other commit
            conn.execute("UPDATE evidence SET sha = ? WHERE task_pk = ? AND kind IN ('local_check', 'acceptance')",
                         ("d" * 40, task["id"]))
        out, _ = self.merge_and_regress(accept=False)
        self.assert_held(out, ["checkout-a11y", "checkout-accessibility", "checkout-e2e"])

    def test_record_acceptance_validation(self):
        with self.assertRaises(Conflict) as caught:
            self.gates.record_acceptance(self.T1, "checkout-a11y", owner="o")
        self.assertEqual(caught.exception.code, "nothing_to_accept")
        self.to_pr()
        cases = {"unknown_acceptance_check": dict(check_id="not-in-plan"),
                 "sha_not_current": dict(check_id="checkout-a11y", sha="e" * 40),
                 "invalid_result": dict(check_id="checkout-a11y", result="maybe")}
        for code, kwargs in cases.items():
            with self.subTest(code=code):
                with self.assertRaises(Conflict) as caught:
                    self.gates.record_acceptance(self.T1, owner="o", **kwargs)
                self.assertEqual(caught.exception.code, code)
        status = self.gates.acceptance(self.gates.task(self.T1))
        self.assertEqual(status["required"], ["checkout-a11y", "checkout-accessibility", "checkout-e2e"])
        self.assertEqual(status["missing"], status["required"], "nothing is approved before review and CI pass")


class UnpublishedHeadRetryTests(GatesTestCase):
    """#108: a retry starts from its predecessor's accepted but never-published head."""

    def handed_off_then_expired(self, mode):
        """Attempt 1's worker hands off and Factory accepts it, but the lease expires before publishing."""
        self.mode = mode
        first = self.runner.start_attempt(self.T1)
        self.runner.launch(first["id"], "worker")
        self.wait_handoffs(self.T1)
        inv = self.store.conn.execute("SELECT id FROM invocations WHERE attempt_id = ?", (first["id"],)).fetchone()["id"]
        self.runner.accept_handoff(inv)
        self.runner.end_attempt(first["id"], status="expired", outcome="lease_expired", task_state="queued")
        self.assertEqual(self.gh.prs, {}, "nothing was published")
        return self.gates._task_base(self.runner._attempt(first["id"])), self.runner._attempt(first["id"])["head_sha"]

    def retry(self, mode="nocommit"):
        self.mode = mode
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        return attempt, self.step()

    def test_a_retry_that_hands_back_the_unpublished_head_publishes_it(self):
        _, head = self.handed_off_then_expired("success")
        attempt, out = self.retry()  # "no code change needed": the worker hands back the same commit
        self.assertEqual(attempt["base_sha"], head)
        self.assertIn("reviewer", out, out)  # published and under review, not stuck in reviewing
        pr = next(iter(self.gh.prs.values()))
        self.assertEqual(pr.head_sha, head)
        self.assertEqual(self.step()["state"], "waiting_ci")

    def test_a_retry_that_still_has_no_change_from_the_task_base_blocks(self):
        base, head = self.handed_off_then_expired("nocommit")
        self.assertEqual(head, base)
        _, out = self.retry()
        self.assertEqual((out["state"], out["reason"]), ("blocked", "worker_made_no_change"))

    def test_pair_loop_reviews_an_inherited_unreviewed_head(self):
        from prism_factory.providers import Providers
        self.runner.providers = Providers("claude", "codex", max_rounds=3)
        self.runner.carry_login = False
        _, head = self.handed_off_then_expired("success")
        self.review_mode = "review-approve"
        _, out = self.retry()
        self.assertIn("reviewer", out, out)  # reviewed before publishing, not blocked as "no change"
        self.assertEqual(self.step()["state"], "waiting_ci")
        self.assertEqual(next(iter(self.gh.prs.values())).head_sha, head)

    def test_pair_loop_blocks_a_round_that_ignores_review_findings(self):
        from prism_factory.providers import Providers
        self.runner.providers = Providers("claude", "codex", max_rounds=3)
        self.runner.carry_login = False
        self.review_mode = "review-reject"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        self.assertIn("reviewer", self.step())
        self.mode = "nocommit"  # the fix round answers the findings with no change
        self.assertEqual(self.step()["reason"], "review_changes_requested")
        out = self.step()
        self.assertEqual((out["state"], out["reason"]), ("blocked", "worker_made_no_change"))


class HumanReviewOnlyTaskTests(GatesTestCase):
    """A task whose acceptance checks are all human_review has nothing a worker can check locally (#123)."""
    plan_changes = {
        "checks": [{"id": "checkout-a11y", "kind": "human_review", "description": "Verify screen-reader status"}],
        "requirements": [{"id": "REQ-01", "text": "Expose the checkout status to a screen reader",
                          "acceptance_check_ids": ["checkout-a11y"]}],
    }

    def test_publishes_without_local_checks(self):
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        self.assertIn("reviewer", self.step(self.T1))
        task = self.gates.task(self.T1)
        with self.store.transaction() as conn:  # the worker listed no check it could run
            conn.execute("DELETE FROM evidence WHERE task_pk = ? AND kind = 'local_check'", (task["id"],))
        self.gates.publish(self.T1)  # no Conflict: a successful handoff is enough
        self.assertEqual(self.gates.acceptance(self.gates.task(self.T1))["missing"], ["checkout-a11y"])


class CiRepairTests(GatesTestCase):
    def test_failed_check_is_fixed_in_same_task_with_fresh_review(self):
        task = self.to_pr()
        first_head = task["pr_head_sha"]
        cand = self.gh.candidate(task["pr_number"])
        self.gh.set_checks(cand, test="failure")
        self.gh.logs = {"test": "FATAL ERROR: heap out of memory\x1b[0m\n~~~~\ntoken ghp_" + "a" * 36}
        out = self.gates.advance(self.T1)
        self.assertEqual((out["state"], out["reason"]), ("running", "ci_failed"))
        task = self.state()
        self.assertEqual(task["fix_attempts"], 1)
        text = (Path(self.store.conn.execute("SELECT inbox FROM invocations ORDER BY started_at DESC LIMIT 1")
                     .fetchone()[0]) / "brief.md").read_text()
        # A worker cannot reach GitHub, so the brief carries the failing log, made safe.
        self.assertIn("FATAL ERROR: heap out of memory", text)
        self.assertIn(f"The candidate `{cand[:12]}` is your head merged into the current `main`", text)
        self.assertNotIn("ghp_" + "a" * 36, text)
        self.assertNotIn("\x1b", text)
        self.assertEqual(text.count("~~~~"), 2)
        attempts = self.store.conn.execute("SELECT number, status, worktree_id FROM attempts WHERE task_pk = ?"
                                           " ORDER BY number", (task["id"],)).fetchall()
        self.assertEqual([a["status"] for a in attempts], ["superseded", "active"])
        self.assertEqual(attempts[0]["worktree_id"], attempts[1]["worktree_id"])
        brief = Path(self.store.conn.execute("SELECT inbox FROM invocations ORDER BY started_at DESC LIMIT 1")
                     .fetchone()[0]) / "brief.md"
        self.assertIn("Required CI failed", brief.read_text())
        out = self.step()  # accept fix, publish new head, launch fresh reviewer
        self.assertIn("reviewer", out)
        task = self.state()
        self.assertNotEqual(task["pr_head_sha"], first_head)
        stale = self.store.conn.execute("SELECT result FROM evidence WHERE kind = 'review' AND sha = ?",
                                        (first_head,)).fetchone()[0]
        self.assertEqual(stale, "stale")
        self.assertEqual(self.step()["state"], "waiting_ci")
        self.assertEqual(self.pass_ci()["state"], "awaiting_human_merge")
        out, _ = self.merge_and_regress()
        self.assertEqual(out["state"], "verified")
        self.assertEqual(self.live_sessions(), 0)

    def test_duplicate_ci_failure_schedules_one_retry(self):
        task = self.to_pr()
        cand = self.gh.candidate(task["pr_number"])
        self.gh.set_checks(cand, test="failure")
        self.gates.advance(self.T1)
        self.wait_handoffs(self.T1)
        # Same failing run observed again on the old candidate: no second fix.
        self.gates._ci(self.gates.task(self.T1), cand, self.gh.checks[cand], ["test"])
        self.assertEqual(self.state()["fix_attempts"], 1)
        rows = self.store.conn.execute("SELECT COUNT(*) FROM ci_failures").fetchone()[0]
        self.assertEqual(rows, 1)

    def test_exhausted_fix_budget_blocks_until_owner_authorizes(self):
        for _ in range(self.policy["fix_budget"]):
            task = self.to_pr() if not self.state()["pr_number"] else self.state()
            cand = self.gh.candidate(task["pr_number"])
            self.gh.set_checks(cand, test="failure")
            self.assertEqual(self.gates.advance(self.T1)["state"], "running")
            self.step()
            self.step()
        task = self.state()
        self.gh.set_checks(self.gh.candidate(task["pr_number"]), test="failure")
        out = self.gates.advance(self.T1)
        self.assertEqual((out["state"], out["reason"]), ("blocked", "fix_budget_exhausted"))
        self.assertIn("task retry", self.state()["blocked_action"])
        self.assertEqual(self.live_sessions(), 0)
        self.gh.logs = {"test": "E   assert b'PK' == b'PK2'\n##[error]Process completed with exit code 1."}
        out = self.gates.authorize_retry(self.T1, owner="checkout-team")
        self.assertEqual(out["state"], "running")
        self.assertEqual(self.state()["fix_attempts"], self.policy["fix_budget"])
        brief = (Path(self.store.conn.execute("SELECT inbox FROM invocations ORDER BY started_at DESC LIMIT 1")
                      .fetchone()[0]) / "brief.md").read_text()
        # The retried worker cannot reach GitHub: it gets what CI says about the head now.
        self.assertIn("authorized this retry after: fix_budget_exhausted", brief)
        self.assertIn("End of the `test` log", brief)
        self.assertIn("E   assert b'PK' == b'PK2'", brief)
        with self.assertRaises(Conflict):
            self.gates.authorize_retry(self.T1, owner="checkout-team")

    def test_a_worker_that_hands_off_blocked_leaves_its_reason_on_the_task(self):
        self.mode = "fail"
        attempt = self.runner.start_attempt(self.T1)
        inv = self.runner.launch(attempt["id"], "worker")
        self.wait_for(self.runner.handoff_path(inv["id"]))
        self.runner.accept_handoff(inv["id"])
        task = self.state()
        self.assertEqual((task["state"], task["blocked_reason"], task["blocked_action"]),
                         ("blocked", "worker_failed", "retry_or_cancel"))
        self.assertEqual(task["blocked_decision"], "I could not read the failing CI log.")
        self.assertTrue(task["blocked_owner"])

    def test_retry_notes_survive_an_unreachable_github(self):
        task = self.to_pr()
        self.gates.block(self.gates.task(self.T1), "regression_failed", decision="x", action="retry")
        with mock.patch.object(self.gh, "candidate_checks", side_effect=FactoryError("github_error", "down")):
            self.assertEqual(self.gates._retry_ci_notes(self.gates.task(self.T1), self.gh.prs[task["pr_number"]]), "")
        self.assertEqual(self.gates._retry_ci_notes(self.gates.task(self.T1), self.gh.prs[task["pr_number"]]), "")
        with mock.patch.object(self.gh, "failed_log", side_effect=FactoryError("github_error", "down")):
            self.gh.set_checks(self.gh.candidate(task["pr_number"]), test="failure")
            notes = self.gates._retry_ci_notes(self.gates.task(self.T1), self.gh.prs[task["pr_number"]])
        self.assertIn("- `test`: failure", notes)
        self.assertNotIn("End of the", notes)

    def test_retry_against_current_pr_head_after_outside_push(self):
        task = self.to_pr()
        # A human pushes a real commit to the PR branch outside Factory.
        base = task["pr_head_sha"]
        tree = git(self.main, "rev-parse", f"{base}^{{tree}}")
        outside = subprocess.run(["git", "-C", str(self.main), "-c", "user.name=h", "-c", "user.email=h@x",
                                  "commit-tree", tree, "-p", base, "-m", "human tweak"],
                                 capture_output=True, text=True, check=True).stdout.strip()
        self.gh.push_head(task["pr_number"], outside)
        self.gh.prs[task["pr_number"]] = replace(self.gh.prs[task["pr_number"]], review_decision="CHANGES_REQUESTED")
        self.assertEqual(self.gates.advance(self.T1)["reason"], "human_changes_requested")
        self.gh.prs[task["pr_number"]] = replace(self.gh.prs[task["pr_number"]], review_decision=None)
        self.mode = "nocommit"  # the retry launches its worker at once; keep it from moving HEAD
        out = self.gates.authorize_retry(self.T1, owner="checkout-team")
        self.assertEqual(out["state"], "running")
        attempt = self.gates.current_attempt(self.state())
        self.assertEqual(attempt["base_sha"], self.state()["pr_head_sha"])
        self.assertEqual(self.state()["pr_head_sha"], outside)
        path = self.store.conn.execute("SELECT path FROM worktrees WHERE id = ?", (attempt["worktree_id"],)).fetchone()[0]
        self.assertEqual(git(Path(path), "rev-parse", "HEAD"), outside)


class SessionWithoutHandoffTests(GatesTestCase):
    def wait_exit(self):
        deadline = time.monotonic() + 30
        while self.store.conn.execute(
                "SELECT 1 FROM invocations WHERE status IN ('starting', 'running') AND pid IS NOT NULL").fetchone():
            for row in self.store.conn.execute(
                    "SELECT id FROM invocations WHERE status IN ('starting', 'running')").fetchall():
                if not sessions.is_owned_alive(self.runner._handle(self.runner._invocation(row["id"]))):
                    self.runner.reconcile()
                    break
            self.assertLess(time.monotonic(), deadline, "session did not exit")
            time.sleep(0.05)

    def test_reviewer_relaunch_block_and_retry_from_unreviewed_pr_head(self):
        # Live run: the reviewer could not hand off twice; the owner retried; the retry's
        # worker correctly made no new commit, and the reviewer must still launch.
        self.review_mode = "quit"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        first = self.step()
        self.assertIn("reviewer", first)
        self.wait_exit()
        self.assertEqual(self.state()["state"], "reviewing")  # the attempt survives a reviewer exit
        second = self.gates.advance(self.T1)
        self.assertIn("reviewer", second)
        self.assertNotEqual(second["reviewer"], first["reviewer"])
        self.wait_exit()
        task = self.state()
        self.assertEqual((task["state"], task["blocked_reason"]), ("blocked", "session_exited_without_handoff"))
        self.runner.reconcile()  # settled once; nothing further happens
        self.assertEqual(len([e for e in self.store.events() if e["type"] == "session.no_handoff"]), 2)

        pr_head = task["pr_head_sha"]
        self.mode, self.review_mode = "nocommit", None  # retry launches its worker at once
        self.gates.authorize_retry(self.T1, owner="checkout-team")
        retry = self.gates.current_attempt(self.state())
        self.assertEqual(retry["base_sha"], pr_head)
        out = self.step()  # the retry's worker hands off success with no new commit
        self.assertIn("reviewer", out, out)
        rev = self.runner._invocation(out["reviewer"])
        self.assertIn(f"exactly `{pr_head}`", Path(rev["inbox"]).joinpath("brief.md").read_text())
        self.assertEqual(self.step()["state"], "waiting_ci")

    def test_worker_success_without_any_change_blocks(self):
        self.mode = "nocommit"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        out = self.step()
        self.assertEqual((out["state"], out["reason"]), ("blocked", "worker_made_no_change"))
        with self.assertRaises(Conflict) as caught:
            self.runner.launch(attempt["id"], "reviewer")
        self.assertEqual(caught.exception.code, "nothing_to_review")


class GateInvalidationTests(GatesTestCase):
    def test_head_change_invalidates_approval(self):
        task = self.to_awaiting_merge()
        self.gh.push_head(task["pr_number"], "b" * 40)
        out = self.gates.evaluate(self.T1)
        self.assertEqual(out["state"], "reviewing")
        task = self.state()
        self.assertIsNone(task["approved_head_sha"])
        self.assertIsNone(self.gates._review_result(task, "b" * 40))
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM evidence WHERE kind IN ('review', 'ci')"
                                                 " AND result = 'pass'").fetchone()[0], 0)

    def test_candidate_only_change_keeps_review_and_reruns_ci(self):
        task = self.to_awaiting_merge()
        new_cand = self.gh.move_base(task["pr_number"])
        out = self.gates.evaluate(self.T1)
        self.assertEqual(out["state"], "waiting_ci")
        self.assertEqual(self.gates._review_result(self.state(), task["pr_head_sha"]), "pass")
        self.gh.set_checks(new_cand, test="success")
        self.assertEqual(self.gates.evaluate(self.T1)["state"], "awaiting_human_merge")

    def test_wrong_base_closed_pr_and_wrong_repo_block(self):
        task = self.to_pr()
        number = task["pr_number"]
        for change, reason in (({"base": "release"}, "wrong_base"), ({"state": "CLOSED"}, "pr_closed"),
                               ({"repo": "github.com/evil/fork"}, "wrong_repo")):
            with self.subTest(reason=reason):
                original = self.gh.prs[number]
                self.gh.prs[number] = replace(original, **change)
                self.store.conn.execute("UPDATE tasks SET state = 'waiting_ci' WHERE id = ?", (task["id"],))
                out = self.gates.evaluate(self.T1)
                self.assertEqual((out["state"], out["reason"]), ("blocked", reason))
                self.gh.prs[number] = original

    def test_pending_ci_and_missing_review_wait(self):
        task = self.to_pr()
        self.gh.set_checks(self.gh.candidate(task["pr_number"]), test="in_progress")
        self.assertEqual(self.gates.evaluate(self.T1)["state"], "waiting_ci")
        self.store.conn.execute("UPDATE evidence SET result = 'stale' WHERE kind = 'review'")
        self.gh.set_checks(self.gh.candidate(task["pr_number"]), test="success")
        out = self.gates.evaluate(self.T1)
        self.assertEqual((out["state"], out["next_action"]), ("reviewing", "launch_reviewer"))


class MergeTests(GatesTestCase):
    def test_failed_regression_blocks_dependents_then_retry_on_merged_sha(self):
        self.to_awaiting_merge()
        out, sha = self.merge_and_regress(result="failure")
        self.assertEqual((out["state"], out["reason"]), ("blocked", "regression_failed"))
        with self.assertRaises(Conflict):
            self.runner.start_attempt(self.T3)
        self.gh.set_checks(sha, test="success")  # the owner re-ran regression on the merged SHA
        out = self.gates.authorize_retry(self.T1, owner="checkout-team")
        self.assertEqual(out["state"], "verified")
        regs = self.store.conn.execute("SELECT sha, result FROM evidence WHERE kind = 'regression' ORDER BY id").fetchall()
        self.assertEqual([(r["sha"], r["result"]) for r in regs], [(sha, "fail"), (sha, "pass")])

    def test_unverified_merges_block(self):
        cases = {
            "wrong target": lambda n: self.gh.merge(n, base="release"),
            "unreviewed head": lambda n: (self.gh.push_head(n, "c" * 40), self.gh.merge(n)),
            "merge not on target": lambda n: (self.gh.merge(n), self.gh.target_commits.clear()),
        }
        for name, merge in cases.items():
            with self.subTest(name=name):
                self.setUp_fresh()
                task = self.to_awaiting_merge()
                merge(task["pr_number"])
                out = self.gates.advance(self.T1)
                self.assertEqual((out["state"], out["reason"]), ("blocked", "unverified_merge"))
                with self.assertRaises(Conflict):
                    self.runner.start_attempt(self.T3)

    def test_owner_accepts_a_merge_made_after_the_target_moved(self):
        task = self.to_awaiting_merge()
        self.accept_human()  # verification also needs the plan's human_review check (TASK-2)
        number = task["pr_number"]
        self.gh.move_base(number)  # the target moved after CI passed on the approved candidate
        sha = self.gh.merge(number)
        out = self.gates.advance(self.T1)
        self.assertEqual((out["state"], out["reason"]), ("blocked", "unverified_merge"))
        self.gh.set_checks(sha, test="success")
        out = self.gates.accept_merge(self.T1, owner="checkout-team")
        self.assertEqual(out["state"], "verified")
        ev = self.store.conn.execute("SELECT sha, source, detail FROM evidence WHERE check_id = 'owner_accepted_merge'"
                                     ).fetchone()
        self.assertEqual((ev["sha"], ev["source"]), (sha, "owner"))
        self.assertEqual(json.loads(ev["detail"])["accepted_by"], "checkout-team")
        self.assertIsNone(self.state()["blocked_reason"])

    def test_accept_merge_refusals(self):
        with self.assertRaises(Conflict) as ctx:
            self.gates.accept_merge(self.T1, owner="o")
        self.assertEqual(ctx.exception.code, "not_unverified_merge")
        cases = {
            "merged_elsewhere": lambda n: self.gh.merge(n, base="release"),
            "merge_not_on_target": lambda n: (self.gh.move_base(n), self.gh.merge(n)),
            "pr_not_merged": lambda n: (self.gh.move_base(n), self.gh.merge(n)),
        }
        for code, merge in cases.items():
            with self.subTest(code=code):
                self.setUp_fresh()
                task = self.to_awaiting_merge()
                merge(task["pr_number"])
                self.assertEqual(self.gates.advance(self.T1)["reason"], "unverified_merge")
                if code == "merge_not_on_target":
                    self.gh.target_commits.clear()
                if code == "pr_not_merged":
                    self.gh.prs[task["pr_number"]] = replace(self.gh.prs[task["pr_number"]], state="CLOSED")
                with self.assertRaises(Conflict) as ctx:
                    self.gates.accept_merge(self.T1, owner="o")
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual(self.state()["state"], "blocked")

    def setUp_fresh(self):
        self.kill_all()
        self.tearDown()
        self.setUp()

    def test_regression_pending(self):
        task = self.to_awaiting_merge()
        self.gh.merge(task["pr_number"])
        self.assertEqual(self.gates.advance(self.T1)["state"], "merged_waiting_regression")
        self.assertEqual(self.gates.advance(self.T1)["state"], "merged_waiting_regression")


class OwnerControlTests(GatesTestCase):
    def assert_paused_after_exit(self, task_id=None):
        out = self.gates.pause(task_id or self.T1, owner="checkout-team")
        self.assertEqual(out["state"], "paused", out)
        self.assertEqual(self.live_sessions(task_id), 0)
        events = [e for e in self.store.events() if e["type"] in ("session.exited", "task.state")]
        paused = next(i for i, e in enumerate(events) if e["payload"].get("to") == "paused")
        exits = [i for i, e in enumerate(events) if e["type"] == "session.exited"]
        self.assertTrue(all(i < paused for i in exits), "sessions exit before the state changes")
        return out

    def test_pause_from_each_eligible_state(self):
        def queued():
            pass

        def running():
            self.mode = "hang"
            attempt = self.runner.start_attempt(self.T1)
            self.runner.launch(attempt["id"], "worker")

        def reviewing():
            self.mode = "success"
            attempt = self.runner.start_attempt(self.T1)
            self.runner.launch(attempt["id"], "worker")
            self.step()

        def waiting_ci():
            self.to_pr()

        def awaiting():
            self.to_awaiting_merge()

        def merged():
            task = self.to_awaiting_merge()
            self.gh.merge(task["pr_number"])
            self.gates.advance(self.T1)

        def blocked():
            task = self.to_pr()
            self.gh.prs[task["pr_number"]] = replace(self.gh.prs[task["pr_number"]], base="release")
            self.gates.advance(self.T1)

        for name, setup in (("queued", queued), ("running", running), ("reviewing", reviewing),
                            ("waiting_ci", waiting_ci), ("awaiting_human_merge", awaiting),
                            ("merged_waiting_regression", merged), ("blocked", blocked)):
            with self.subTest(state=name):
                self.kill_all()
                self.tearDown()
                self.setUp()
                setup()
                self.assertEqual(self.state()["state"], name)
                out = self.assert_paused_after_exit()
                self.assertEqual(out["paused_from"], name)
                self.assertIsNotNone(self.state()["pause_requested_at"])
                with self.assertRaises(Conflict):
                    self.runner.start_attempt(self.T1)

    def outside_push(self, task):
        """A human pushes a real commit to the PR branch outside Factory."""
        base = task["pr_head_sha"]
        tree = git(self.main, "rev-parse", f"{base}^{{tree}}")
        sha = subprocess.run(["git", "-C", str(self.main), "-c", "user.name=h", "-c", "user.email=h@x",
                              "commit-tree", tree, "-p", base, "-m", "human tweak during pause"],
                             capture_output=True, text=True, check=True).stdout.strip()
        self.gh.push_head(task["pr_number"], sha)
        return sha

    def test_resume_after_head_change_during_pause(self):
        task = self.to_awaiting_merge()
        self.assert_paused_after_exit()
        self.outside_push(task)
        out = self.gates.resume(self.T1)
        self.assertEqual(out["state"], "reviewing")
        self.assertIsNone(self.state()["pause_requested_at"])

    def test_resume_after_pr_head_change_reviews_the_current_head(self):
        task = self.to_awaiting_merge()
        old_head = task["pr_head_sha"]
        paused_attempt = self.gates.current_attempt(task)
        self.assert_paused_after_exit()
        new_head = self.outside_push(task)
        out = self.gates.resume(self.T1)
        # A new owned attempt and a reviewer pinned to the head GitHub shows now.
        self.assertEqual(out["state"], "reviewing")
        self.assertEqual(out["head"], new_head)
        self.assertIn("reviewer", out)
        attempt = self.gates.current_attempt(self.state())
        self.assertNotEqual(attempt["id"], paused_attempt["id"])
        self.assertEqual((attempt["status"], attempt["base_sha"], attempt["head_sha"]), ("active", new_head, new_head))
        inv = self.store.conn.execute("SELECT * FROM invocations WHERE id = ?", (out["reviewer"],)).fetchone()
        self.assertEqual((inv["role"], inv["attempt_id"]), ("reviewer", attempt["id"]))
        self.assertEqual(json.loads(inv["context"])["review_sha"], new_head)
        self.assertEqual(self.state()["pr_head_sha"], new_head)
        self.assertIsNone(self.state()["approved_head_sha"], "the old approval does not carry to the new head")
        old_review = self.store.conn.execute("SELECT result FROM evidence WHERE kind = 'review' AND sha = ?",
                                             (old_head,)).fetchone()[0]
        self.assertEqual(old_review, "stale")
        self.assertEqual(self.gh.prs[task["pr_number"]].head_sha, new_head, "Factory republished no old head")
        # The review is accepted for the current head and the task moves on to its CI.
        out = self.step()
        self.assertEqual(out["state"], "waiting_ci", out)
        self.assertEqual(self.gates._review_result(self.state(), new_head), "pass")
        self.assertEqual(self.pass_ci()["state"], "awaiting_human_merge")
        self.assertEqual(self.state()["approved_head_sha"], new_head)

    def test_resume_of_an_interrupted_review_starts_a_new_reviewer_on_the_same_head(self):
        self.review_mode = "hang"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        self.assertIn("reviewer", self.step())
        head = self.state()["pr_head_sha"]
        self.assert_paused_after_exit()
        self.review_mode = None
        out = self.gates.resume(self.T1)
        self.assertEqual((out["state"], out["head"]), ("reviewing", head))
        self.assertEqual(self.gates.current_attempt(self.state())["status"], "active")
        self.assertEqual(self.step()["state"], "waiting_ci")

    def test_reviewing_task_without_a_live_attempt_is_reviewed_on_advance(self):
        from prism_factory import credentials

        task = self.to_awaiting_merge()
        self.assert_paused_after_exit()
        new_head = self.outside_push(task)
        refusal = Conflict("claude_login_missing", "No Claude login.")
        with mock.patch.object(credentials, "session_login", side_effect=refusal):
            out = self.gates.resume(self.T1)
        self.assertEqual((out["state"], out["held"]), ("reviewing", "claude_login_missing"))
        self.assertEqual(self.gates.current_attempt(self.state())["status"], "abandoned", "nothing was reserved")
        out = self.gates.advance(self.T1)  # the login is back: the next advance reviews the current head
        self.assertEqual((out["state"], out["head"]), ("reviewing", new_head))
        self.assertIn("reviewer", out)

    def test_resume_that_moved_the_task_is_applied_even_if_a_follow_up_step_fails(self):
        from prism_factory.github import GitHubTimeout

        for failure in (GitHubTimeout("checks timed out"), Conflict("worktree_dirty", "dirty clone"),
                        Conflict("session_failed_to_start", "no session")):
            with self.subTest(code=failure.code):
                self.kill_all()
                self.tearDown()
                self.setUp()
                task = self.to_awaiting_merge()
                self.assert_paused_after_exit()
                new_head = self.outside_push(task)
                target = "evaluate" if isinstance(failure, GitHubTimeout) else "review_current_head"
                with mock.patch.object(self.gates, target, side_effect=failure):
                    out = self.gates.resume(self.T1)
                # The task left paused, so the resume happened; the failed step is held, not raised.
                state = "awaiting_human_merge" if target == "evaluate" else "reviewing"
                self.assertEqual((out["state"], out["resumed"], out["held"]), (state, True, failure.code))
                self.assertEqual(self.state()["state"], state)
                self.assertIsNone(self.state()["paused_from"])
                self.assertTrue(any(e["type"] == "task.resume_follow_up_held" for e in self.store.events()))
                for _ in range(2):  # later advances finish the step: observe the new head, then review it
                    out = self.gates.advance(self.T1)
                    if "reviewer" in out:
                        break
                self.assertEqual((out["state"], out["head"]), ("reviewing", new_head))
                self.assertIn("reviewer", out)

    def test_refused_retry_records_no_authorization(self):
        from prism_factory import credentials

        task = self.to_pr()
        self.gh.prs[task["pr_number"]] = replace(self.gh.prs[task["pr_number"]], base="release")
        self.gates.advance(self.T1)
        self.gh.prs[task["pr_number"]] = replace(self.gh.prs[task["pr_number"]], base="main")
        self.assertEqual(self.state()["state"], "blocked")
        self.outside_push(self.state())
        refusal = Conflict("claude_login_missing", "No Claude login.")
        for _ in range(2):
            with mock.patch.object(credentials, "session_login", side_effect=refusal):
                with self.assertRaises(Conflict):
                    self.gates.authorize_retry(self.T1, owner="checkout-team")
        authorized = [e for e in self.store.events() if e["type"] == "task.retry_authorized"]
        self.assertEqual(authorized, [], "a refused retry writes nothing")
        self.assertEqual(self.state()["pr_head_sha"], task["pr_head_sha"], "nor marks the review stale")
        out = self.gates.authorize_retry(self.T1, owner="checkout-team")
        self.assertEqual(out["reason"], "owner_retry")
        self.assertEqual(len([e for e in self.store.events() if e["type"] == "task.retry_authorized"]), 1)

    def test_resume_after_human_merge_during_pause_uses_observed_sha(self):
        task = self.to_awaiting_merge()
        self.accept_human()
        self.assert_paused_after_exit()
        sha = self.gh.merge(task["pr_number"])
        out = self.gates.resume(self.T1)
        self.assertEqual((out["state"], out["merge_sha"]), ("merged_waiting_regression", sha))
        self.gh.set_checks(sha, test="success")
        self.assertEqual(self.gates.advance(self.T1)["state"], "verified")

    def test_resume_after_unverified_merge_during_pause_blocks(self):
        task = self.to_pr()  # CI never passed
        self.assert_paused_after_exit()
        self.gh.merge(task["pr_number"])
        out = self.gates.resume(self.T1)
        self.assertEqual((out["state"], out["reason"]), ("blocked", "unverified_merge"))

    def test_resume_variants(self):
        out = self.gates.pause(self.T1)
        self.assertEqual(self.gates.resume(self.T1)["state"], "queued")
        with self.assertRaises(Conflict):
            self.gates.resume(self.T1)
        task = self.to_awaiting_merge(self.T2)
        self.gates.pause(self.T2)
        self.gh.close(task["pr_number"])
        self.assertEqual(self.gates.resume(self.T2)["reason"], "pr_closed")
        self.gh.prs[task["pr_number"]] = replace(self.gh.prs[task["pr_number"]], state="OPEN")
        self.gates.pause(self.T2)
        self.assertEqual(self.gates.resume(self.T2)["state"], "blocked")
        self.assertEqual(self.gates.pause(self.T2)["state"], "paused")
        self.assertEqual(self.gates.pause(self.T2)["state"], "paused")

    def test_paused_task_never_unlocks_dependents(self):
        self.to_awaiting_merge()
        self.gates.pause(self.T1)
        with self.assertRaises(Conflict):
            self.runner.start_attempt(self.T3)

    def test_cancel_with_successor_from_new_revision(self):
        self.to_pr(self.T2)
        with self.assertRaises(Conflict) as caught:
            self.gates.cancel(self.T2, reason="rescoped", successor="TASK-9")
        self.assertEqual(caught.exception.code, "invalid_successor")
        doc = sample(policy=self.policy)
        doc["tasks"] = [
            {"id": self.T1, "title": "Expose checkout status", "depends_on": [], "requirement_ids": ["REQ-01"]},
            {"id": "ui-v2", "title": "Render checkout status v2", "depends_on": [], "requirement_ids": ["REQ-01"]},
            {"id": self.T3, "title": "Verify end to end", "depends_on": [self.T1, "ui-v2"], "requirement_ids": ["REQ-01"]},
        ]
        with self.assertRaises(Conflict) as caught:
            self.gates.cancel(self.T2, reason="rescoped", successor=self.T1)
        self.assertEqual(caught.exception.code, "successor_not_in_revision")
        rev = save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=doc, epic_id="EPIC-2")
        successor = rev["task_ids"]["ui-v2"]
        out = self.gates.cancel(self.T2, reason="rescoped", successor=successor)
        self.assertEqual((out["state"], out["successor"]), ("cancelled", successor))
        task = self.state(self.T2)
        self.assertEqual((task["cancel_reason"], task["successor_task_id"]), ("rescoped", successor))
        self.assertEqual(self.live_sessions(self.T2), 0)
        for action in (lambda: self.gates.authorize_retry(self.T2, owner="x"),
                       lambda: self.gates.cancel(self.T2, reason="again"),
                       lambda: self.gates.pause(self.T2),
                       lambda: self.runner.start_attempt(self.T2)):
            with self.assertRaises(Conflict):
                action()

    def test_cancel_without_successor(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        self.assertEqual(self.gates.cancel(self.T1, reason="not needed")["state"], "cancelled")
        self.assertEqual(self.live_sessions(), 0)
        self.assertEqual(self.gates.advance(self.T1)["state"], "cancelled")


class EdgePathTests(GatesTestCase):
    def test_unknown_task(self):
        from prism_factory.errors import NotFound

        with self.assertRaises(NotFound):
            self.gates.task("TASK-404")
        self.assertEqual(self.gates.evaluate(self.T1)["state"], "queued")

    def test_pair_loop_stops_at_configured_limit_without_publishing(self):
        from prism_factory.providers import resolve

        config = self.tmp / "home" / ".100xprism" / "config.json"
        config.parent.mkdir(exist_ok=True)
        config.write_text(json.dumps({"pair_loop": {
            "coder": "codex", "reviewer": "claude", "max_rounds": 1,
            "coder_model": "gpt-6.2-sol", "coder_reasoning_effort": "high", "reviewer_model": "sonnet",
        }}))
        swapped = resolve(provider="claude", pair_loop=True)
        self.assertEqual((swapped.worker_model, swapped.reviewer_model, swapped.reviewer_reasoning_effort),
                         ("sonnet", "gpt-6.2-sol", "high"))
        self.runner.providers = resolve(pair_loop=True)
        self.runner.carry_login = False
        self.review_mode = "review-reject"
        attempt = self.runner.start_attempt(self.T1)
        worker = self.runner.launch(attempt["id"], "worker")
        self.assertEqual(json.loads(worker["context"])["provider"], "codex")
        self.assertIn("reviewer", self.step())
        self.assertEqual(self.step()["reason"], "pair_round_limit")
        self.assertFalse(self.gh.prs)

    def test_pair_loop_fixes_locally_before_publishing(self):
        from prism_factory.providers import Providers

        self.runner.providers = Providers("claude", "codex", max_rounds=3)
        self.runner.carry_login = False
        self.review_mode = "review-reject"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        self.assertIn("reviewer", self.step())
        self.assertFalse(self.gh.prs)
        self.assertEqual(self.step()["reason"], "review_changes_requested")
        self.review_mode = "review-approve"
        self.assertIn("reviewer", self.step())
        self.assertFalse(self.gh.prs)
        self.assertEqual(self.step()["state"], "waiting_ci")
        self.assertEqual(len(self.gh.prs), 1)

    def test_reviewer_requested_changes_schedules_fix_with_findings(self):
        self.review_mode = "review-reject"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        self.step()
        out = self.step()
        self.assertEqual((out["state"], out["reason"]), ("running", "review_changes_requested"))
        inbox = self.store.conn.execute("SELECT inbox FROM invocations ORDER BY started_at DESC LIMIT 1").fetchone()[0]
        self.assertIn("independent reviewer requested changes", (Path(inbox) / "brief.md").read_text())

    def test_owner_retry_after_a_rejected_review_carries_the_findings(self):
        self.review_mode = "review-reject"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        out = {}
        for _ in range(12):
            out = self.step()
            if out.get("state") == "blocked":
                break
        self.assertEqual((out["state"], out["reason"]), ("blocked", "fix_budget_exhausted"))
        self.assertEqual(self.gates.authorize_retry(self.T1, owner="checkout-team")["state"], "running")
        inbox = self.store.conn.execute("SELECT inbox FROM invocations ORDER BY started_at DESC LIMIT 1").fetchone()[0]
        brief = (Path(inbox) / "brief.md").read_text()
        self.assertIn("authorized this retry after: fix_budget_exhausted", brief)
        self.assertIn("independent reviewer requested changes", brief)

    def test_duplicate_failure_on_same_candidate_is_ignored(self):
        task = self.to_pr()
        cand = self.gh.candidate(task["pr_number"])
        self.gh.set_checks(cand, test="failure")
        run = self.gh.checks[cand][0]
        self.store.conn.execute(
            "INSERT INTO ci_failures (task_pk, check_name, sha, run_id, kind, action, created_at)"
            " VALUES (?, 'test', ?, ?, 'candidate', 'seen', 'x')", (task["id"], cand, run.run_id))
        out = self.gates.evaluate(self.T1)
        self.assertEqual(out["note"], "duplicate failure ignored")
        self.assertEqual(self.state()["fix_attempts"], 0)

    def test_task_pr_is_adopted_after_ambiguous_create(self):
        from prism_factory.github import GitHubTimeout

        self.gh.timeout_after_create.add("create_pr")
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        self.wait_handoffs(self.T1)
        with self.assertRaises(GitHubTimeout):
            self.gates.advance(self.T1)
        out = self.gates.advance(self.T1)
        self.assertIn("reviewer", out)
        self.assertEqual(len(self.gh.prs), 1)
        self.assertEqual(self.state()["pr_number"], next(iter(self.gh.prs)))

    def test_sync_worktree_paths(self):
        task = self.to_pr()
        wt = self.store.conn.execute("SELECT * FROM worktrees WHERE task_pk = ?", (task["id"],)).fetchone()
        self.gates._sync_worktree(task, wt["head_sha"])  # already there
        Path(wt["path"], "scratch.txt").write_text("dirty\n")
        with self.assertRaises(Conflict) as caught:
            self.gates._sync_worktree(task, wt["base_sha"])
        self.assertEqual(caught.exception.code, "worktree_dirty")
        Path(wt["path"], "scratch.txt").unlink()
        # An outside change that only exists on the remote is fetched first.
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", str(self.tmp / "remote.git"), str(other)], check=True)
        (other / "x.txt").write_text("outside\n")
        git(other, "add", "x.txt")
        git(other, "commit", "-qm", "outside")
        git(other, "push", "-q", "origin", f"HEAD:refs/heads/{wt['branch']}")
        sha = git(other, "rev-parse", "HEAD")
        self.gates._sync_worktree(task, sha)
        self.assertEqual(git(Path(wt["path"]), "rev-parse", "HEAD"), sha)

    def test_pause_waits_for_unconfirmed_exit_and_advance_finishes_it(self):
        from unittest import mock

        from prism_factory import sessions

        self.mode = "hang"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        with mock.patch.object(sessions, "shutdown", return_value={"confirmed": False, "steps": ["sigterm"]}):
            out = self.gates.pause(self.T1)
        self.assertEqual(out["pause"], "pending_session_exit")
        self.assertEqual(self.state()["state"], "running")
        self.assertEqual(self.gates.advance(self.T1)["state"], "paused")

    def test_advance_waits_for_running_reviewer(self):
        self.review_mode = "hang"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        self.assertIn("reviewer", self.step())
        self.assertEqual(self.gates.advance(self.T1)["next_action"], "await_review")

    def test_resume_in_flight_fix_requeues(self):
        task = self.to_pr()
        self.mode = "hang"
        self.gh.set_checks(self.gh.candidate(task["pr_number"]), test="failure")
        self.assertEqual(self.gates.advance(self.T1)["state"], "running")
        self.gates.pause(self.T1)
        self.assertEqual(self.gates.resume(self.T1)["state"], "queued")

    def test_merge_without_ci_evidence_is_unverified(self):
        task = self.to_awaiting_merge()
        self.store.conn.execute("DELETE FROM evidence WHERE kind = 'ci'")
        self.gh.merge(task["pr_number"])
        out = self.gates.advance(self.T1)
        self.assertEqual(out["reason"], "unverified_merge")
        self.assertIn("evidence is missing", self.state()["blocked_decision"])

    def test_no_candidate_yet_is_pending(self):
        from unittest import mock

        self.to_pr()
        with mock.patch.object(self.gh, "candidate_checks", return_value=(None, [])):
            self.assertEqual(self.gates.evaluate(self.T1)["state"], "waiting_ci")


class CiBindingTests(GatesTestCase):
    def runs(self, *specs):
        from prism_factory.github import CheckRun

        return [CheckRun(name, "completed" if concl else "in_progress", concl, "h" * 40, f"u/{i}", run_id=str(i),
                         started_at=started, app=app) for i, (name, concl, started, app) in enumerate(specs)]

    def test_any_failed_run_of_a_required_check_fails(self):
        task = self.to_pr()
        cand = self.gh.candidate(task["pr_number"])
        runs = self.runs(("test", "failure", "2026-11-30T10:00:00Z", "github-actions"),
                         ("test", "success", "2026-11-30T10:05:00Z", "github-actions"))
        self.assertEqual(self.gates._ci(self.gates.task(self.T1), cand, runs, ["test"])["status"], "fail")

    def test_only_runs_after_a_base_move_count(self):
        task = self.to_pr()
        cand = self.gh.candidate(task["pr_number"])
        self.store.conn.execute("UPDATE tasks SET candidate_since = '2026-11-30T10:03:00Z' WHERE id = ?", (task["id"],))
        early = self.runs(("test", "success", "2026-11-30T10:00:00Z", "github-actions"))
        self.assertEqual(self.gates._ci(self.gates.task(self.T1), cand, early, ["test"])["status"], "pending")
        late = self.runs(("test", "success", "2026-11-30T10:04:00Z", "github-actions"))
        self.assertEqual(self.gates._ci(self.gates.task(self.T1), cand, late, ["test"])["status"], "pass")

    def test_base_move_sets_candidate_since(self):
        task = self.to_awaiting_merge()
        self.gh.move_base(task["pr_number"])
        self.gates.evaluate(self.T1)
        self.assertIsNotNone(self.state()["candidate_since"])
        self.gh.push_head(task["pr_number"], "e" * 40)
        self.gates.evaluate(self.T1)
        self.assertIsNone(self.state()["candidate_since"])

    def test_pinned_check_app(self):
        task = self.to_pr()
        cand = self.gh.candidate(task["pr_number"])
        other = self.runs(("test", "success", "2026-11-30T10:00:00Z", "some-other-app"))
        self.assertEqual(self.gates._ci(self.gates.task(self.T1), cand, other, ["test"], app="github-actions")["status"], "pending")
        ours = self.runs(("test", "success", "2026-11-30T10:00:00Z", "github-actions"))
        self.assertEqual(self.gates._ci(self.gates.task(self.T1), cand, ours, ["test"], app="github-actions")["status"], "pass")

    def test_failed_regression_is_not_masked_by_a_later_run(self):
        task = self.to_awaiting_merge()
        sha = self.gh.merge(task["pr_number"])
        self.gates.advance(self.T1)
        from prism_factory.github import CheckRun

        self.gh.checks[sha] = [
            CheckRun("test", "completed", "failure", sha, "u1", "1", "2026-11-30T10:00:00Z", "github-actions"),
            CheckRun("test", "completed", "success", sha, "u2", "2", "2026-11-30T10:05:00Z", "github-actions")]
        self.assertEqual(self.gates.advance(self.T1)["reason"], "regression_failed")

    def test_fix_review_covers_the_whole_change_since_the_task_base(self):
        task = self.to_pr()
        wt_base = self.store.conn.execute("SELECT base_sha FROM worktrees WHERE task_pk = ?", (task["id"],)).fetchone()[0]
        self.gh.set_checks(self.gh.candidate(task["pr_number"]), test="failure")
        self.gates.advance(self.T1)
        out = self.step()
        rev = self.store.conn.execute("SELECT inbox FROM invocations WHERE id = ?", (out["reviewer"],)).fetchone()[0]
        brief = (Path(rev) / "brief.md").read_text()
        self.assertIn(f"`{wt_base[:12]}..", brief)
        self.assertEqual(brief.count("+card status"), 2, "both the original and the fix commits are reviewed")


class CandidateCiBindingTests(GatesTestCase):
    """candidate-ci-binding: CI evidence is bound to the exact merge candidate."""

    def test_ci_evidence_is_read_for_the_candidate_sha(self):
        task = self.to_pr()
        cand = self.gh.candidate(task["pr_number"])
        # A passing run on some other commit is not evidence.
        self.gh.set_checks("f" * 40, test="success")
        self.assertEqual(self.gates.evaluate(self.T1)["state"], "waiting_ci")
        self.gh.set_checks(cand, test="success")
        out = self.gates.evaluate(self.T1)
        self.assertEqual((out["state"], out["candidate"]), ("awaiting_human_merge", cand))
        rows = self.store.conn.execute("SELECT sha, sha_kind FROM evidence WHERE kind = 'ci' AND result = 'pass'"
                                       ).fetchall()
        self.assertEqual({(r["sha"], r["sha_kind"]) for r in rows}, {(cand, "candidate")})
        approval = self.store.conn.execute(
            "SELECT payload FROM events WHERE type = 'task.state' AND payload LIKE '%review_and_ci_passed%'"
            " ORDER BY seq DESC LIMIT 1").fetchone()
        payload = json.loads(approval["payload"])
        self.assertEqual((payload["approved_head_sha"], payload["candidate_sha"]), (task["pr_head_sha"], cand))

    def test_runs_on_other_commits_are_ignored_and_candidate_runs_bind_exactly(self):
        from prism_factory.github import CheckRun

        task = self.to_pr()
        cand, head = self.gh.candidate(task["pr_number"]), task["pr_head_sha"]
        self.store.conn.execute("UPDATE tasks SET candidate_since = '2026-11-30T10:03:00Z' WHERE id = ?", (task["id"],))
        t = self.gates.task(self.T1)

        def run(sha, started):
            return [CheckRun("test", "completed", "success", sha, "u", "1", started, "github-actions")]

        # Some other commit: never evidence, whatever its timing.
        self.assertEqual(self.gates._ci(t, cand, run("9" * 40, "2026-11-30T10:04:00Z"), ["test"], head=head)["status"],
                         "pending")
        # The head (pull_request runs): only after the candidate was observed.
        self.assertEqual(self.gates._ci(t, cand, run(head, "2026-11-30T10:00:00Z"), ["test"], head=head)["status"],
                         "pending")
        self.assertEqual(self.gates._ci(t, cand, run(head, "2026-11-30T10:04:00Z"), ["test"], head=head)["status"],
                         "pass")
        # The candidate SHA itself is bound exactly, regardless of when it started.
        self.store.conn.execute("DELETE FROM evidence WHERE kind = 'ci'")
        self.assertEqual(self.gates._ci(t, cand, run(cand, "2026-11-30T10:00:00Z"), ["test"], head=head)["status"],
                         "pass")

    def test_base_only_change_rejects_the_old_candidates_ci(self):
        task = self.to_awaiting_merge()
        old = task["candidate_sha"]
        new = self.gh.move_base(task["pr_number"])  # target moved; head unchanged
        self.gh.checks[new] = list(self.gh.checks[old])  # old green runs re-reported: still old evidence
        out = self.gates.evaluate(self.T1)
        self.assertEqual(out["state"], "waiting_ci")
        task = self.state()
        self.assertEqual(task["candidate_sha"], new)
        self.assertIsNone(task["approved_head_sha"], "the approval no longer stands")
        stale = self.store.conn.execute("SELECT result FROM evidence WHERE kind = 'ci' AND sha = ?", (old,)).fetchall()
        self.assertTrue(stale and all(r["result"] == "stale" for r in stale))
        # A merge now, before CI on the new candidate passes, is not verified.
        self.gh.merge(task["pr_number"])
        out = self.gates.advance(self.T1)
        self.assertEqual((out["state"], out["reason"]), ("blocked", "unverified_merge"))

    def test_merge_between_polling_ticks_after_base_move_is_rejected(self):
        task = self.to_awaiting_merge()
        # The target moves and the human merges before Factory polls again:
        # Factory never saw the new candidate, but the merged tree is not what CI passed.
        self.gh.move_base(task["pr_number"])
        self.gh.merge(task["pr_number"])
        out = self.gates.advance(self.T1)
        self.assertEqual((out["state"], out["reason"]), ("blocked", "unverified_merge"))
        self.assertIn("does not match the approved candidate", self.state()["blocked_decision"])
        with self.assertRaises(Conflict):
            self.runner.start_attempt(self.T3)

    def test_merge_of_the_approved_candidate_is_verified(self):
        task = self.to_awaiting_merge()
        sha = self.gh.merge(task["pr_number"])
        self.assertEqual(self.gh.commit(sha).tree, self.gh.commit(task["candidate_sha"]).tree)
        self.assertEqual(self.gates.advance(self.T1)["state"], "merged_waiting_regression")

    def test_gh_cli_only_returns_a_candidate_built_from_the_expected_head(self):
        from unittest import mock

        from prism_factory.github import CheckRun, GhCli

        head, cand, old_head = "a" * 40, "c" * 40, "b" * 40
        gh = GhCli("example/checkout")
        pull = {"merge_commit_sha": cand, "head": {"sha": head}}
        runs = {cand: [CheckRun("test", "completed", "success", cand, "u1", "1", "t", "github-actions")],
                head: [CheckRun("test", "completed", "success", head, "u2", "2", "t", "github-actions")]}

        def fake_json(args):
            path = args[1]
            if path.endswith("/pulls/7"):
                return pull
            if path.endswith(f"/git/commits/{cand}"):
                return {"sha": cand, "tree": {"sha": "t" * 40}, "parents": [{"sha": "d" * 40}, {"sha": parent}]}
            raise AssertionError(path)

        with mock.patch.object(gh, "_json", side_effect=fake_json), \
                mock.patch.object(gh, "check_runs", side_effect=lambda sha: list(runs.get(sha, []))):
            parent = head
            got, found = gh.candidate_checks(7, head_sha=head)
            self.assertEqual(got, cand)
            self.assertEqual([r.head_sha for r in found], [cand, head], "candidate runs first")
            # The caller observed another head: no candidate.
            self.assertEqual(gh.candidate_checks(7, head_sha=old_head), (None, []))
            # GitHub has not recomputed the test merge yet (it merges an earlier head).
            parent = old_head
            self.assertEqual(gh.candidate_checks(7, head_sha=head), (None, []))


class CiBindingHardeningTests(GatesTestCase):
    def test_empty_candidate_in_between_does_not_reopen_old_runs(self):
        from unittest import mock

        task = self.to_awaiting_merge()
        with mock.patch.object(self.gh, "candidate_checks", return_value=(None, [])):
            self.gates.evaluate(self.T1)
        self.assertIsNotNone(self.state()["candidate_since"])
        new_cand = self.gh.move_base(task["pr_number"])
        self.gates.evaluate(self.T1)
        self.assertIsNotNone(self.state()["candidate_since"], "only a head change clears candidate_since")
        # A pull_request run (reported on the head) that started before the base
        # moved never counts for the new candidate.
        self.gh.set_checks(task["pr_head_sha"], test="success", started_at="2000-01-01T00:00:00Z")
        self.assertEqual(self.gates.evaluate(self.T1)["state"], "waiting_ci")
        # One reported on the new candidate SHA itself is bound to it exactly.
        self.gh.set_checks(new_cand, test="success", started_at="2000-01-01T00:00:00Z")
        self.assertEqual(self.gates.evaluate(self.T1)["state"], "awaiting_human_merge")

    def test_timestamps_compare_as_instants(self):
        from prism_factory.github import CheckRun

        task = self.to_pr()
        cand = self.gh.candidate(task["pr_number"])
        self.store.conn.execute("UPDATE tasks SET candidate_since = '2026-11-30T11:03:00+01:00' WHERE id = ?",
                                (task["id"],))
        later = [CheckRun("test", "completed", "success", "h", "u", "1", "2026-11-30T10:04:00Z", "github-actions")]
        self.assertEqual(self.gates._ci(self.gates.task(self.T1), cand, later, ["test"])["status"], "pass")
        bogus = [CheckRun("test", "completed", "success", "h", "u", "2", "not-a-time", "github-actions")]
        self.assertEqual(self.gates._ci(self.gates.task(self.T1), cand, bogus, ["test"])["status"], "pending")

    def test_regression_failure_wins_in_any_order(self):
        from prism_factory.github import CheckRun

        task = self.to_awaiting_merge()
        sha = self.gh.merge(task["pr_number"])
        self.gates.advance(self.T1)
        self.gh.checks[sha] = [
            CheckRun("test", "completed", "success", sha, "u2", "2", "2026-11-30T10:05:00Z", "github-actions"),
            CheckRun("test", "completed", "failure", sha, "u1", "1", "2026-11-30T10:00:00Z", "github-actions")]
        self.assertEqual(self.gates.advance(self.T1)["reason"], "regression_failed")

    def test_regression_pending_run_waits(self):
        from prism_factory.github import CheckRun

        task = self.to_awaiting_merge()
        sha = self.gh.merge(task["pr_number"])
        self.gates.advance(self.T1)
        self.gh.checks[sha] = [
            CheckRun("test", "completed", "success", sha, "u2", "2", "2026-11-30T10:05:00Z", "github-actions"),
            CheckRun("test", "in_progress", None, sha, "u3", "3", "2026-11-30T10:06:00Z", "github-actions")]
        self.assertEqual(self.gates.advance(self.T1)["state"], "merged_waiting_regression")


class MergeConflictTests(GatesTestCase):
    def test_conflicting_pr_gets_one_fix_with_the_target_tip(self):
        task = self.to_pr()
        number = task["pr_number"]
        self.gh.prs[number] = replace(self.gh.prs[number], mergeable="CONFLICTING")
        out = self.gates.evaluate(self.T1)
        self.assertEqual((out["state"], out["reason"]), ("running", "merge_conflict"))
        tip = git(self.main, "rev-parse", "origin/main")
        inbox = self.store.conn.execute("SELECT inbox FROM invocations ORDER BY started_at DESC LIMIT 1").fetchone()[0]
        brief = (Path(inbox) / "brief.md").read_text()
        self.assertIn(f"Merge `{tip}`", brief)
        self.assertIn("FULL test suite", brief)
        ev = self.store.conn.execute("SELECT check_id, result FROM evidence WHERE check_id = 'merge_conflict'").fetchone()
        self.assertEqual(tuple(ev), ("merge_conflict", "fail"))
        again = self.gates._conflict(self.gates.task(self.T1), self.gh.prs[number],
                                    self.gates.doc(self.gates.task(self.T1)))
        self.assertEqual(again["note"], "conflict already being fixed")
        self.assertEqual(self.state()["fix_attempts"], 0, "a conflict does not spend the fix budget")

    def test_a_conflict_is_resolved_even_after_the_fix_budget_is_spent(self):
        task = self.to_pr()
        number = task["pr_number"]
        self.store.conn.execute("UPDATE tasks SET fix_attempts = 2 WHERE task_id = ?", (self.T1,))
        self.gh.prs[number] = replace(self.gh.prs[number], mergeable="CONFLICTING")
        out = self.gates.evaluate(self.T1)
        self.assertEqual((out["state"], out["reason"]), ("running", "merge_conflict"))
        self.assertEqual(self.state()["fix_attempts"], 2)

    def test_the_conflict_budget_bounds_automatic_resolutions(self):
        task = self.to_pr()
        number = task["pr_number"]
        with self.store.transaction() as conn:
            for i in range(5):
                conn.execute("INSERT INTO ci_failures (task_pk, check_name, sha, run_id, kind, action, created_at)"
                             " VALUES (?, 'merge_conflict', ?, ?, 'candidate', 'seen', 'x')",
                             (task["id"], f"{i}" * 40, f"tip{i}"))
        self.gh.prs[number] = replace(self.gh.prs[number], mergeable="CONFLICTING")
        out = self.gates.evaluate(self.T1)
        self.assertEqual((out["state"], out["reason"]), ("blocked", "conflict_budget_exhausted"))

    def test_an_owner_retry_of_a_conflict_gets_the_resolution_brief(self):
        self.test_the_conflict_budget_bounds_automatic_resolutions()
        out = self.gates.authorize_retry(self.T1, owner="checkout-team")
        self.assertEqual((out["state"], out["reason"]), ("running", "owner_retry"))
        inbox = self.store.conn.execute("SELECT inbox FROM invocations ORDER BY started_at DESC LIMIT 1").fetchone()[0]
        brief = (Path(inbox) / "brief.md").read_text()
        self.assertIn("authorized this retry after: conflict_budget_exhausted", brief)
        self.assertIn(f"Merge `{git(self.main, 'rev-parse', 'origin/main')}`", brief)
        self.assertIn("FULL test suite", brief)
        task = self.state()
        self.assertEqual((task["blocked_reason"], task["blocked_decision"], task["blocked_action"]),
                         (None, None, None), "a running task no longer shows why it was blocked")


if __name__ == "__main__":
    unittest.main()


class CleanLogTests(unittest.TestCase):
    def test_clean_log_cannot_open_or_close_a_fence(self):
        from prism_factory.gates import clean_log

        for run in ("~~~", "~~~~", "~~~~~", "~" * 9, "```", "`" * 7, "~~~~~ ```` ~~~~"):
            with self.subTest(run=run):
                out = clean_log(f"before\n{run}\nafter")
                self.assertNotIn("~~~", out)
                self.assertNotIn("```", out)
                self.assertIn("before", out)
        self.assertEqual(clean_log("a ~~ b `` c ~ d"), "a ~~ b `` c ~ d", "short runs are left alone")
