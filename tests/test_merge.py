"""EXEC-03 · who merges an approved head: the decision, Factory's own merge, and the human hand-off."""

from __future__ import annotations

import copy
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace

from test_gates import GatesTestCase
from test_plan import REPO, SAMPLE

from prism_factory.cli import tick_line
from prism_factory.dashboard import snapshot
from prism_factory.errors import Conflict, FactoryError
from prism_factory.merge import ChangedFile, Observation, clean_text, decide
from prism_factory.scheduler import Scheduler


def obs(**changes) -> Observation:
    base = dict(mode="decide", mergeable="MERGEABLE", human_changes_requested=False, findings=[], merge_risk="low",
                merge_reason="small", human_review_checks=[], files=[ChangedFile("src/app/status.py", 20, 3)],
                planned_paths=["src/app"], fix_attempts=0, attempts=1, ci_checks=2)
    base.update(changes)
    return Observation(**base)


class DecideTests(unittest.TestCase):
    def test_a_clean_low_risk_head_merges(self):
        decision = decide(obs())
        self.assertEqual((decision.outcome, decision.reasons), ("merge", []))
        self.assertEqual(decision.as_detail()["signals"]["changed_lines"], 23)

    def test_waits_while_github_computes_mergeability(self):
        for value in (None, "UNKNOWN"):
            self.assertEqual(decide(obs(mergeable=value)).outcome, "wait")

    def test_hard_gates_hold_in_every_mode(self):
        for mode in ("auto", "decide"):
            for change, text in (({"mergeable": "CONFLICTING"}, "conflicting"),
                                 ({"human_changes_requested": True}, "a human requested changes"),
                                 ({"findings": [{"severity": "important", "message": "x"}]}, "important review"),
                                 ({"human_review_checks": ["a11y"]}, "recorded review: a11y"),
                                 ({"files": [ChangedFile(".github/workflows/ci.yml", 1, 0)]}, "CI definitions")):
                with self.subTest(mode=mode, change=change):
                    decision = decide(obs(mode=mode, **change))
                    self.assertEqual(decision.outcome, "human")
                    self.assertTrue(any(text in r for r in decision.reasons), decision.reasons)

    def test_human_mode_and_unknown_modes_never_merge(self):
        self.assertEqual(decide(obs(mode="human")).reasons, ["merge mode is human"])
        self.assertEqual(decide(obs(mode="sometimes")).outcome, "human")

    def test_auto_skips_the_risk_signals(self):
        risky = obs(mode="auto", merge_risk="high", files=[ChangedFile("src/prism_factory/sandbox.py", 900, 0)],
                    fix_attempts=2, attempts=3, ci_checks=0, findings=[{"severity": "minor"}])
        self.assertEqual(decide(risky).outcome, "merge")

    def test_each_doubt_leaves_the_merge_to_a_human(self):
        cases = {
            "sensitive": ({"files": [ChangedFile("src/prism_factory/sandbox.py", 1, 1)]}, "sensitive paths"),
            "sensitive name": ({"files": [ChangedFile("src/app/.env.prod", 1, 0)], "planned_paths": ["src"]},
                               "sensitive paths"),
            "extra": ({"files": [ChangedFile("src/app/infra/x.tf", 1, 0)], "sensitive_extra": ["*.tf"]},
                      "sensitive paths"),
            "drift": ({"files": [ChangedFile("docs/x.md", 1, 0)]}, "outside the planned paths"),
            "no plan": ({"planned_paths": []}, "lists no paths"),
            "no files": ({"files": []}, "no changed files"),
            "lines": ({"files": [ChangedFile("src/app/a.py", 300, 200)]}, "large change"),
            "files": ({"files": [ChangedFile(f"src/app/f{i}.py", 1, 0) for i in range(11)]}, "large change"),
            "finding": ({"findings": [{"severity": "minor"}]}, "left 1 finding"),
            "risk": ({"merge_risk": "medium", "merge_reason": "touches release"}, "medium (touches release)"),
            "no risk": ({"merge_risk": None}, "no rating"),
            "fixes": ({"fix_attempts": 1}, "fix attempt"),
            "retry": ({"attempts": 2}, "2 attempt(s)"),
            "ci": ({"ci_checks": 0}, "no CI check"),
        }
        for name, (change, text) in cases.items():
            with self.subTest(name):
                decision = decide(obs(**change))
                self.assertEqual(decision.outcome, "human")
                self.assertTrue(any(text in r for r in decision.reasons), decision.reasons)

    def test_many_sensitive_paths_are_summarized(self):
        files = [ChangedFile(f"src/app/migrations/{i}.sql", 1, 0) for i in range(7)]
        reason = decide(obs(files=files)).reasons[0]
        self.assertTrue(reason.endswith("…"), reason)

    def test_planned_paths_match_files_directories_and_globs(self):
        files = [ChangedFile("src/app/a.py"), ChangedFile("tests/test_a.py"), ChangedFile("lib/x.js")]
        self.assertEqual(decide(obs(files=files, planned_paths=["src/app/", "tests/test_a.py", "lib/*.js"])).outcome,
                         "merge")


def plan_with_paths() -> dict:
    doc = copy.deepcopy(SAMPLE)
    doc["requirements"][0]["acceptance_check_ids"] = ["checkout-e2e", "checkout-accessibility"]
    for task in doc["tasks"]:
        task["paths"] = ["status.txt"]
    return {"requirements": doc["requirements"], "tasks": doc["tasks"]}


class MergeStepTests(GatesTestCase):
    policy = {"required_checks": ["test"], "regression_checks": ["test"], "fix_budget": 2, "merge": "decide"}
    plan_changes = plan_with_paths()

    def ready(self, task_id=None, files=(("status.txt", 3, 0),)):
        task = self.to_awaiting_merge(task_id)
        number = task["pr_number"]
        self.gh.prs[number] = replace(self.gh.prs[number], mergeable="MERGEABLE")
        self.gh.changed_files[number] = list(files)
        return task

    def test_factory_merges_a_low_risk_head_and_regression_still_gates_verified(self):
        task = self.ready()
        out = self.gates.merge_step(self.T1)
        self.assertEqual((out["outcome"], out["pr"]), ("merged", task["pr_number"]))
        self.assertEqual(self.gh.merged_by_factory, [(task["pr_number"], task["approved_head_sha"])])
        self.assertIsNone(self.gates.merge_step(self.T1), "a merged PR has nothing left to decide")
        out = self.gates.advance(self.T1)
        self.assertEqual(out["state"], "merged_waiting_regression")
        merge = self.store.conn.execute("SELECT check_id, detail FROM evidence WHERE kind = 'merge'").fetchone()
        self.assertEqual((merge["check_id"], json.loads(merge["detail"])["merged_by"]), ("factory_merge", "factory-bot"))
        reasons = [json.loads(r[0])["reason"] for r in self.store.conn.execute(
            "SELECT payload FROM events WHERE type = 'task.state' AND entity_id = ?", (self.T1,))]
        self.assertIn("factory_merge_observed", reasons)
        self.gh.set_checks(self.state()["merge_sha"], test="success")
        self.assertEqual(self.gates.advance(self.T1)["state"], "verified")
        events = [r[0] for r in self.store.conn.execute("SELECT type FROM events WHERE type = 'task.merged_by_factory'")]
        self.assertEqual(events, ["task.merged_by_factory"])

    def test_doubt_leaves_the_merge_to_a_human_with_one_note_per_head(self):
        task = self.ready(files=[("src/prism_factory/sandbox.py", 1, 1), ("status.txt", 1, 0)])
        out = self.gates.merge_step(self.T1)
        self.assertEqual(out["outcome"], "human")
        self.assertTrue(out["fresh"])
        self.assertIn("sensitive paths", out["reasons"][0])
        self.assertEqual(len(self.gh.comments), 1)
        self.assertIn("task merge-mode TASK-4 auto", self.gh.comments[0][1])
        again = self.gates.merge_step(self.T1)
        self.assertFalse(again["fresh"])
        self.assertEqual(len(self.gh.comments), 1)
        snap = snapshot(self.store, REPO, "EPIC-2")
        row = next(t for t in snap["tasks"] if t["task_id"] == self.T1)
        self.assertTrue(row["reason"].startswith("waiting for a human merge: touches sensitive paths"))
        self.assertEqual(row["merge"]["mode"], "decide")
        self.assertEqual(row["merge"]["decision"]["outcome"], "human")
        # The owner answers with a per-task mode; Factory merges on the next step.
        out = self.gates.set_merge_mode(self.T1, "auto", owner="owner")
        self.assertEqual((out["merge_mode"], out["effective"]), ("auto", "auto"))
        self.assertEqual(self.gates.merge_step(self.T1)["outcome"], "merged")
        self.assertEqual(self.gh.merged_by_factory[0][0], task["pr_number"])

    def test_a_failed_note_still_records_the_decision(self):
        self.ready(files=[("docs/elsewhere.md", 1, 0)])
        self.gh.fail_next["comment_pr"] = FactoryError("github_error", "rate limited")
        out = self.gates.merge_step(self.T1)
        self.assertEqual((out["outcome"], out["fresh"]), ("human", True))
        self.assertEqual(self.gh.comments, [])

    def test_a_refused_merge_waits_for_the_owner(self):
        self.ready()
        self.gh.fail_next["merge_pr"] = FactoryError("github_error", "GraphQL: not allowed\nPull request is protected")
        out = self.gates.merge_step(self.T1)
        self.assertEqual(out["reasons"], ["GitHub refused the merge: Pull request is protected"])
        out = self.gates.merge_step(self.T1)
        self.assertEqual(out["reasons"], ["GitHub refused the merge: Pull request is protected"])
        self.assertFalse(out["fresh"], "the same refusal is reported once")
        self.assertEqual(self.gh.merged_by_factory, [])
        self.gates.set_merge_mode(self.T1, None, owner="owner")
        self.assertEqual(self.gates.merge_step(self.T1)["outcome"], "merged")

    def test_a_retryable_failure_keeps_trying_and_a_merge_github_finished_is_still_factorys(self):
        from prism_factory.github import GitHubTimeout

        task = self.ready()
        self.gh.fail_next["merge_pr"] = FactoryError("github_error", "Base branch was modified. Review and try again")
        self.assertIsNone(self.gates.merge_step(self.T1))
        self.gh.fail_next["merge_pr"] = GitHubTimeout("gh pr merge timed out")
        self.assertIsNone(self.gates.merge_step(self.T1))
        status = self.store.conn.execute("SELECT status FROM external_actions WHERE kind = 'task_merge'").fetchone()
        self.assertEqual(status[0], "pending")
        # The timed-out merge actually landed on GitHub: the audit trail still names Factory.
        self.gh.merge(task["pr_number"])
        self.gh.prs[task["pr_number"]] = replace(self.gh.prs[task["pr_number"]], merged_by="factory-bot")
        self.assertEqual(self.gates.advance(self.T1)["state"], "merged_waiting_regression")
        check = self.store.conn.execute("SELECT check_id FROM evidence WHERE kind = 'merge'").fetchone()[0]
        self.assertEqual(check, "factory_merge")

    def test_a_human_merge_after_factory_tried_is_recorded_as_human(self):
        task = self.ready()
        self.gh.fail_next["merge_pr"] = FactoryError("github_error", "not allowed")
        self.gates.merge_step(self.T1)
        self.gh.merge(task["pr_number"])  # the owner merged it by hand
        self.gates.advance(self.T1)
        self.assertEqual(self.store.conn.execute("SELECT check_id FROM evidence WHERE kind = 'merge'").fetchone()[0],
                         "human_merge")

    def test_never_merges_on_a_stale_candidate_a_pending_revision_or_a_changed_base(self):
        task = self.ready()
        number = task["pr_number"]
        self.gh.stale_bases.add(number)
        self.assertIsNone(self.gates.merge_step(self.T1), "the target moved after CI ran")
        self.gh.stale_bases.clear()
        self.store.conn.execute("UPDATE epics SET status = 'draft' WHERE epic_id = 'EPIC-2'")
        self.assertIsNone(self.gates.merge_step(self.T1), "a plan revision is pending")
        self.store.conn.execute("UPDATE epics SET status = 'approved' WHERE epic_id = 'EPIC-2'")
        self.gh.prs[number] = replace(self.gh.prs[number], base="release")
        self.assertIsNone(self.gates.merge_step(self.T1))
        self.gh.prs[number] = replace(self.gh.prs[number], base="main", repo="github.com/someone/fork")
        self.assertIsNone(self.gates.merge_step(self.T1))
        self.assertEqual(self.gh.merged_by_factory, [])

    def test_ci_definition_changes_go_to_a_human_even_in_auto(self):
        self.ready(files=[("status.txt", 1, 0), (".github/workflows/ci.yml", 2, 2)])
        self.gates.set_merge_mode(self.T1, "auto", owner="owner")
        out = self.gates.merge_step(self.T1)
        self.assertEqual(out["outcome"], "human")
        self.assertIn("changes CI definitions", out["reasons"][0])
        self.assertIn("hold in every merge mode", self.gh.comments[0][1])
        self.assertNotIn("merge-mode TASK-4 auto", self.gh.comments[0][1])

    def test_human_review_checks_need_an_acceptance_on_this_head_and_revision(self):
        from unittest import mock

        task = self.ready()
        real_doc = self.gates.doc

        def with_review_check(t):
            doc = copy.deepcopy(real_doc(t))
            doc["requirements"][0]["acceptance_check_ids"].append("checkout-a11y")
            return doc

        patcher = mock.patch.object(self.gates, "doc", side_effect=with_review_check)
        patcher.start()
        self.addCleanup(patcher.stop)
        out = self.gates.merge_step(self.T1)
        self.assertIn("recorded review: checkout-a11y", out["reasons"][0])
        with self.store.transaction() as conn:
            self.gates._evidence(conn, self.gates.task(self.T1), kind="acceptance", check_id="checkout-a11y", result="pass",
                                 sha="e" * 40, sha_kind="head", source="owner")
        self.assertEqual(self.gates.merge_step(self.T1)["outcome"], "human", "an acceptance of another head")
        with self.store.transaction() as conn:
            self.gates._evidence(conn, self.gates.task(self.T1), kind="acceptance", check_id="checkout-a11y", result="pass",
                                 sha=task["approved_head_sha"], sha_kind="head", source="owner")
        self.assertEqual(self.gates.merge_step(self.T1)["outcome"], "merged")

    def test_conflict_resolutions_are_not_churn(self):
        task = self.ready()
        with self.store.transaction() as conn:
            conn.execute("UPDATE attempts SET outcome = 'merge_conflict' WHERE task_pk = ?", (task["id"],))
        self.assertEqual(self.gates.observe_merge(self.gates.task(self.T1), self.gh.prs[task["pr_number"]]).attempts, 0)

    def test_human_mode_is_quiet_and_other_states_have_nothing_to_decide(self):
        self.assertIsNone(self.gates.merge_step(self.T1), "a queued task has nothing to decide")
        self.ready()
        self.gates.set_merge_mode(self.T1, "human", owner="owner")
        out = self.gates.merge_step(self.T1)
        self.assertEqual((out["outcome"], out["quiet"]), ("human", True))
        self.assertEqual(self.gh.comments, [])

    def test_waits_for_mergeability_and_for_one_merge_per_tick(self):
        task = self.ready()
        number = task["pr_number"]
        self.gh.prs[number] = replace(self.gh.prs[number], mergeable="UNKNOWN")
        self.assertIsNone(self.gates.merge_step(self.T1))
        self.gh.prs[number] = replace(self.gh.prs[number], mergeable="MERGEABLE")
        self.assertEqual(self.gates.merge_step(self.T1, allow_merge=False)["outcome"], "queued")
        self.gh.prs[number] = replace(self.gh.prs[number], head_sha="f" * 40)
        self.assertIsNone(self.gates.merge_step(self.T1), "a moved head goes back through evaluate()")

    def test_merge_mode_validation(self):
        with self.assertRaises(Conflict) as caught:
            self.gates.set_merge_mode(self.T1, "always", owner="owner")
        self.assertEqual(caught.exception.code, "invalid_merge_mode")
        self.store.conn.execute("UPDATE tasks SET state = 'verified' WHERE task_id = ?", (self.T1,))
        with self.assertRaises(Conflict) as caught:
            self.gates.set_merge_mode(self.T1, "auto", owner="owner")
        self.assertEqual(caught.exception.code, "task_finished")


class CleanTextTests(unittest.TestCase):
    def test_untrusted_text_cannot_mention_format_or_escape(self):
        self.assertEqual(clean_text("@team `x`\x1b[2J"), "@\u200bteam 'x' [2J")
        self.assertEqual(len(clean_text("y" * 500, limit=50)), 50)
        reason = decide(obs(merge_risk="medium", merge_reason="@org see " + "z" * 400)).reasons[0]
        self.assertIn("@\u200borg", reason)
        self.assertLess(len(reason), 260)


class MergePassTests(unittest.TestCase):
    def test_one_merge_per_tick_and_fresh_human_decisions_only(self):
        rows = [{"task_id": t, "state": s} for t, s in (("TASK-1", "awaiting_human_merge"), ("TASK-2", "queued"),
                                                         ("TASK-3", "awaiting_human_merge"),
                                                         ("TASK-4", "awaiting_human_merge"),
                                                         ("TASK-5", "awaiting_human_merge"),
                                                         ("TASK-6", "awaiting_human_merge"))]
        calls = []

        def merge_step(task_id, *, allow_merge):
            calls.append((task_id, allow_merge))
            if task_id == "TASK-4":
                raise Conflict("github_timeout", "slow")
            return {"TASK-1": {"outcome": "merged", "pr": 7},
                    "TASK-3": {"outcome": "human", "reasons": ["big"], "fresh": True},
                    "TASK-5": {"outcome": "human", "reasons": ["big"], "fresh": False},
                    "TASK-6": None}[task_id]

        fake = SimpleNamespace(tasks=lambda: rows, gates=SimpleNamespace(merge_step=merge_step))
        summary = {"skipped": {}}
        Scheduler._merge_pass(fake, summary)
        self.assertEqual(calls, [("TASK-1", True), ("TASK-3", False), ("TASK-4", False), ("TASK-5", False),
                                 ("TASK-6", False)])
        self.assertEqual(summary, {"skipped": {"TASK-4": "github_timeout"}, "merged": ["TASK-1 (#7)"],
                                   "needs_merge": {"TASK-3": ["big"]}})
        line = tick_line(3, {**summary, "states": {}}, {})
        self.assertIn("merged TASK-1 (#7)", line)
        self.assertIn("needs your merge: TASK-3 · big", line)



class GhCliMergeTests(unittest.TestCase):
    def test_merge_files_and_comment_commands(self):
        from unittest import mock

        from prism_factory.github import GhCli

        gh = GhCli("example/checkout")
        pages = [[{"filename": "a.py", "additions": 3, "deletions": 1}],
                 {"filename": "b.py", "status": "renamed", "previous_filename": ".github/workflows/ci.yml"}]
        with mock.patch.object(gh, "_json", return_value=pages) as js:
            self.assertEqual(gh.pr_files(7), [("a.py", 3, 1), ("b.py", 0, 0), (".github/workflows/ci.yml", 0, 0)])
        self.assertEqual(js.call_args[0][0][:3], ["api", "--paginate", "--slurp"])
        with mock.patch.object(gh, "_json", return_value=None):
            self.assertEqual(gh.pr_files(7), [])
        with mock.patch.object(gh, "_run", return_value="") as run:
            gh.merge_pr(7, head_sha="a" * 40)
            gh.comment_pr(7, "why")
        self.assertEqual(run.call_args_list[0][0][0], ["pr", "merge", "7", "--repo", "example/checkout", "--squash",
                                                       "--admin", "--match-head-commit", "a" * 40])
        self.assertEqual(run.call_args_list[1][1], {"stdin": "why"})
        with self.assertRaises(Conflict):
            gh.merge_pr(7, head_sha="main")

    def test_failed_log_reads_the_actions_job_log_up_to_its_last_error(self):
        from unittest import mock

        from prism_factory.errors import FactoryError
        from prism_factory.github import CheckRun, GhCli, log_excerpt

        gh = GhCli("example/checkout")
        log = "\n".join([f"2026-12-06T10:29:5{i % 10}.1605628Z line {i}" for i in range(300)]
                        + ["2026-12-06T10:30:29.5498786Z ##[error]Process completed with exit code 134.",
                           "2026-12-06T10:30:30.0000000Z Post job cleanup."])
        run = CheckRun("test", "completed", "failure", "a" * 40, "https://x/job/9", "9", None, "github-actions")
        with mock.patch.object(gh, "_run", return_value=log) as call:
            excerpt = gh.failed_log(run)
        self.assertEqual(call.call_args[0][0], ["api", "repos/example/checkout/actions/jobs/9/logs"])
        rows = excerpt.splitlines()
        self.assertEqual((len(rows), rows[-1], rows[-2]),
                         (120, "##[error]Process completed with exit code 134.", "line 299"))
        self.assertLessEqual(len(log_excerpt("x" * 50000)), 12000)
        self.assertEqual(log_excerpt("plain\nlog"), "plain\nlog")
        with mock.patch.object(gh, "_run", side_effect=FactoryError("github_error", "gone")):
            self.assertIsNone(gh.failed_log(run))
        with mock.patch.object(gh, "_run", return_value=""):
            self.assertIsNone(gh.failed_log(run))
        with mock.patch.object(gh, "_run") as call:
            self.assertIsNone(gh.failed_log(CheckRun("ext", "completed", "failure", "a" * 40, "", "9", None, "circleci")))
            self.assertIsNone(gh.failed_log(CheckRun("t", "completed", "failure", "a" * 40, "", None)))
        call.assert_not_called()

    def test_candidate_is_current_only_on_the_target_tip(self):
        from unittest import mock

        from prism_factory.github import Commit, GhCli

        gh = GhCli("example/checkout")
        cand, tip = "c" * 40, "d" * 40
        replies = {"repos/example/checkout/pulls/7": {"merge_commit_sha": cand},
                   "repos/example/checkout/branches/release%2F1": {"commit": {"sha": tip}}}
        with mock.patch.object(gh, "_json", side_effect=lambda args: replies[args[1]]), \
                mock.patch.object(gh, "commit", return_value=Commit(cand, "t" * 40, [tip, "a" * 40])):
            self.assertTrue(gh.candidate_is_current(7, cand, "release/1"))
            self.assertFalse(gh.candidate_is_current(7, "e" * 40, "release/1"), "GitHub rebuilt the test merge")
            self.assertFalse(gh.candidate_is_current(7, None, "release/1"))
        with mock.patch.object(gh, "_json", side_effect=lambda args: replies[args[1]]), \
                mock.patch.object(gh, "commit", return_value=Commit(cand, "t" * 40, ["f" * 40, "a" * 40])):
            self.assertFalse(gh.candidate_is_current(7, cand, "release/1"), "built on an older tip")


if __name__ == "__main__":
    unittest.main()
