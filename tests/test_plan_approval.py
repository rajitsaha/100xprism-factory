"""T04 · approve a plan PR and reconcile implementation issues."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from dataclasses import replace

from fakes import FakeGitHub
from support import IsolatedTestCase, make_repo, mock_env, write_exe
from test_plan import ORIGIN, REPO, sample

from prism_factory.context import Context
from prism_factory.errors import Conflict, FactoryError
from prism_factory.github import GhCli, GitHubTimeout, marker
from prism_factory.plan import (changed_contracts, contract_floor, load_revision, plan_artifact, plan_artifact_path,
                                publish_plan, reconcile_issues, save_draft, sync_plan, task_acceptance_checks,
                                validate_draft)
from prism_factory.store import ControllerLock, Store, provision_sqlite


class ApprovalTestCase(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.db = self.tmp / "state" / "factory.sqlite3"
        provision_sqlite(self.db)
        self.store = Store(self.db)
        self.gh = FakeGitHub(REPO)
        self.lock = ControllerLock(REPO).acquire()
        self.saved = save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)

    def tearDown(self):
        self.lock.release()
        self.store.close()
        super().tearDown()

    def publish(self):
        return publish_plan(self.store, self.gh, self.lock, repo=REPO, root=self.tmp, epic_id="EPIC-1")

    def epic(self):
        return self.store.conn.execute("SELECT * FROM epics WHERE epic_id = 'EPIC-1'").fetchone()

    def task_states(self):
        return {r["task_id"]: r["state"] for r in self.store.conn.execute("SELECT task_id, state FROM tasks")}


class PublishTests(ApprovalTestCase):
    def test_publish_opens_pr_with_plan_artifact_and_marker(self):
        out = self.publish()
        self.assertEqual((out["plan_pr"], out["plan_status"]), (1, "awaiting_approval"))
        pr = self.gh.prs[1]
        self.assertEqual((pr.base, pr.head_ref), ("main", "factory/plan/epic-1-r1"))
        self.assertIn(marker(f"{REPO}#EPIC-1:r1:plan_pr"), pr.extra["body"])
        artifact = json.loads(self.gh.branch_files["factory/plan/epic-1-r1"][plan_artifact_path("EPIC-1")])
        self.assertEqual((artifact["epic_id"], artifact["revision"]), ("EPIC-1", 1))
        self.assertEqual(self.epic()["status"], "awaiting_approval")
        self.assertEqual(self.gh.issues, {}, "no issues before approval")

    def test_publish_is_idempotent_and_adopts_after_timeout(self):
        self.gh.timeout_after_create.add("create_pr")
        with self.assertRaises(GitHubTimeout):
            self.publish()
        action = self.store.conn.execute("SELECT status FROM external_actions WHERE kind='plan_pr'").fetchone()
        self.assertEqual(action["status"], "pending")
        out = self.publish()  # finds the PR created before the timeout
        self.assertEqual(out["plan_pr"], 1)
        self.assertEqual(len(self.gh.prs), 1)
        self.assertEqual(self.publish()["plan_pr"], 1)
        self.assertEqual(len(self.gh.prs), 1)

    def test_publish_requires_lock_and_no_open_questions(self):
        other = ControllerLock("github.com/example/other")
        with self.assertRaises(Conflict) as caught:
            publish_plan(self.store, self.gh, other, repo=REPO, root=self.tmp, epic_id="EPIC-1")
        self.assertEqual(caught.exception.code, "controller_lock_required")
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample(open_questions=["Which PSPs?"]),
                   epic_id="EPIC-1")
        with self.assertRaises(Conflict) as caught:
            self.publish()
        self.assertEqual(caught.exception.code, "open_questions")
        self.assertEqual(self.gh.prs, {})


class ApprovalTests(ApprovalTestCase):
    def sync(self, **kw):
        return sync_plan(self.store, self.gh, self.lock, repo=REPO, epic_id="EPIC-1", **kw)

    def test_valid_approval_creates_issues_once(self):
        self.publish()
        merge_sha = self.gh.merge(1)
        out = self.sync()
        self.assertEqual((out["plan_status"], out["approved_revision"], out["approved_commit"]),
                         ("approved", 1, merge_sha))
        self.assertEqual(sorted(out["issues"]), ["TASK-1", "TASK-2", "TASK-3"])
        self.assertEqual(set(self.task_states().values()), {"queued"})
        epic = self.epic()
        self.assertEqual(epic["approved_digest"], load_revision(self.store, REPO, "EPIC-1")["digest"])
        self.assertTrue(epic["policy_digest"])
        again = self.sync()
        self.assertEqual(again["issues"], out["issues"])
        self.assertEqual(len(self.gh.issues), 3)
        types = [e["type"] for e in self.store.events()]
        self.assertEqual(types.count("plan.approved"), 1)
        self.assertEqual(types.count("task.issue_linked"), 3)

    def test_unmerged_or_closed_plan_is_not_approved(self):
        self.publish()
        for state in ("OPEN", "CLOSED"):
            self.gh.prs[1] = replace(self.gh.prs[1], state=state)
            with self.assertRaises(Conflict) as caught:
                self.sync()
            self.assertEqual(caught.exception.code, "plan_not_merged")
        self.assertEqual(self.gh.issues, {})
        self.assertEqual(set(self.task_states().values()), {"draft"})

    def test_wrong_repo_or_target(self):
        self.publish()
        self.gh.merge(1)
        self.gh.prs[1] = replace(self.gh.prs[1], repo="github.com/attacker/checkout")
        with self.assertRaises(Conflict) as caught:
            self.sync()
        self.assertEqual(caught.exception.code, "wrong_repo")
        self.gh.prs[1] = replace(self.gh.prs[1], repo=REPO, base="release")
        with self.assertRaises(Conflict) as caught:
            self.sync()
        self.assertEqual(caught.exception.code, "wrong_target")
        self.assertEqual(self.gh.issues, {})

    def test_changed_plan_revision_blocks_approval(self):
        self.publish()
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample(goal="Changed goal"), epic_id="EPIC-1")
        self.gh.merge(1)
        with self.assertRaises(Conflict) as caught:
            self.sync()
        self.assertEqual(caught.exception.code, "revision_changed")
        self.assertEqual(self.gh.issues, {})

    def test_artifact_must_match_the_saved_revision(self):
        self.publish()
        path = plan_artifact_path("EPIC-1")
        tampered = json.loads(self.gh.branch_files["factory/plan/epic-1-r1"][path])
        tampered["plan"]["goal"] = "Something else"
        cases = {
            "artifact_missing": None,
            "artifact_mismatch": json.dumps(tampered),
        }
        for code, content in cases.items():
            with self.subTest(code=code):
                sha = self.gh.merge(1, merge_sha=f"sha-{code}")
                if content is None:
                    del self.gh.files[(sha, path)]
                else:
                    self.gh.files[(sha, path)] = content
                with self.assertRaises(Conflict) as caught:
                    self.sync()
                self.assertEqual(caught.exception.code, code)
        for bad in ("not json", json.dumps({"plan": "x"}), json.dumps({"epic_id": "EPIC-9", "plan": {"epic_id": "EPIC-9"}})):
            sha = self.gh.merge(1, merge_sha="sha-bad")
            self.gh.files[(sha, path)] = bad
            with self.assertRaises(Conflict) as caught:
                self.sync()
            self.assertEqual(caught.exception.code, "artifact_mismatch")

    def test_approved_artifact_must_belong_to_expected_pr(self):
        self.publish()
        with self.assertRaises(Conflict) as caught:
            self.sync(pr_number=99)
        self.assertEqual(caught.exception.code, "wrong_plan_pr")

    def test_unpublished_plan(self):
        with self.assertRaises(Conflict) as caught:
            self.sync()
        self.assertEqual(caught.exception.code, "plan_not_published")

    def test_timeout_after_remote_issue_created_is_reconciled(self):
        self.publish()
        self.gh.merge(1)
        self.gh.timeout_after_create.add("create_issue")
        with self.assertRaises(GitHubTimeout):
            self.sync()
        self.assertEqual(self.epic()["status"], "approved")
        pending = self.store.conn.execute("SELECT op_key FROM external_actions WHERE status='pending'").fetchall()
        self.assertEqual(len(pending), 1)
        out = self.sync()
        self.assertEqual(len(self.gh.issues), 3, "the timed-out issue is adopted, not duplicated")
        self.assertEqual(sorted(out["issues"].values()), sorted(self.gh.issues))

    def test_marker_is_not_searched_on_first_attempt(self):
        self.publish()
        self.gh.merge(1)
        self.sync()
        searches = [c for c in self.gh.calls if c[0] in ("find_issue_by_marker", "find_pr_by_head")]
        self.assertEqual(searches, [], "a first attempt never adopts a pre-existing remote item")

    def test_issue_planted_by_someone_else_is_never_adopted(self):
        self.publish()
        self.gh.merge(1)
        self.gh.timeout_after_create.add("create_issue")
        with self.assertRaises(GitHubTimeout):
            self.sync()
        planted = next(iter(self.gh.issues.values()))
        self.gh.issues[planted.number] = replace(planted, author="attacker")
        with self.assertRaises(Conflict) as caught:
            self.sync()
        self.assertEqual(caught.exception.code, "untrusted_issue")
        linked = self.store.conn.execute("SELECT COUNT(*) FROM tasks WHERE issue_number IS NOT NULL").fetchone()[0]
        self.assertEqual(linked, 0)

    def test_foreign_or_fork_plan_pr_is_never_adopted(self):
        self.gh.timeout_after_create.add("create_pr")
        with self.assertRaises(GitHubTimeout):
            self.publish()
        self.gh.prs[1] = replace(self.gh.prs[1], author="attacker")
        with self.assertRaises(Conflict) as caught:
            self.publish()
        self.assertEqual(caught.exception.code, "untrusted_pr")
        self.gh.prs[1] = replace(self.gh.prs[1], author="factory-bot", cross_repository=True)
        out = self.publish()  # the fork PR is ignored and Factory opens its own
        self.assertNotEqual(out["plan_pr"], 1)

    def test_issues_only_after_approval(self):
        with self.assertRaises(Conflict) as caught:
            reconcile_issues(self.store, self.gh, self.lock, repo=REPO, epic_id="EPIC-1")
        self.assertEqual(caught.exception.code, "plan_not_approved")

    def test_publish_after_approval_is_refused(self):
        self.publish()
        self.gh.merge(1)
        self.sync()
        with self.assertRaises(Conflict) as caught:
            self.publish()
        self.assertEqual(caught.exception.code, "plan_already_approved")


class RevisionInvalidationTests(ApprovalTestCase):
    """revision-invalidation: approving a revision that changes a requirement invalidates affected verification."""

    def setUp(self):
        super().setUp()
        self.publish()
        self.gh.merge(1)
        sync_plan(self.store, self.gh, self.lock, repo=REPO, epic_id="EPIC-1")

    def approve(self, document):
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=document, epic_id="EPIC-1")
        out = self.publish()
        self.gh.merge(out["plan_pr"])
        return sync_plan(self.store, self.gh, self.lock, repo=REPO, epic_id="EPIC-1")

    def mark(self, task_id, state, *, attempt=False, merge_sha=None):
        row = self.store.conn.execute("SELECT id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        with self.store.transaction() as conn:
            conn.execute("UPDATE tasks SET state = ?, merge_sha = ?, approved_head_sha = ? WHERE id = ?",
                         (state, merge_sha, "a" * 40 if merge_sha else None, row["id"]))
            if attempt:
                conn.execute("INSERT INTO attempts (task_pk, number, lease_token, lease_expires_at, base_sha,"
                             " plan_revision, created_at) VALUES (?, 1, 't', '2999-01-01T00:00:00Z', ?, 1, 'now')",
                             (row["id"], "b" * 40))

    def split_doc(self, *, text=None, check_desc=None):
        """TASK-1 keeps REQ-01; TASK-2 and TASK-3 move to a separate REQ-02 (optionally edited)."""
        doc = sample()
        doc["requirements"].append({"id": "REQ-02", "text": text or "Render the status",
                                    "acceptance_check_ids": ["checkout-e2e"]})
        doc["tasks"][1]["requirement_ids"] = ["REQ-02"]
        doc["tasks"][2]["requirement_ids"] = ["REQ-01", "REQ-02"]
        if check_desc:
            doc["checks"][1]["description"] = check_desc
        return doc

    def test_changed_requirement_invalidates_verified_and_in_flight_tasks(self):
        self.mark("TASK-1", "verified", merge_sha="m" * 40)
        self.mark("TASK-2", "awaiting_human_merge", attempt=True)
        doc = sample()
        doc["requirements"][0]["text"] = "Show card availability, the reason it is unavailable, and announce both"
        doc["tasks"][2]["depends_on"] = ["TASK-1", "TASK-2"]
        out = self.approve(doc)
        self.assertEqual(sorted(out["invalidated"]), ["TASK-1", "TASK-2", "TASK-3"])
        self.assertEqual(out["invalidated"]["TASK-3"], {"from_state": "queued", "requirements": ["REQ-01"],
                                                         "held": False})
        rows = {r["task_id"]: r for r in self.store.conn.execute("SELECT * FROM tasks")}
        self.assertEqual({t: rows[t]["state"] for t in rows}, {"TASK-1": "blocked", "TASK-2": "blocked",
                                                              "TASK-3": "queued"})
        self.assertEqual(rows["TASK-1"]["blocked_reason"], "plan_revision_changed")
        self.assertIn("REQ-01", rows["TASK-1"]["blocked_decision"])
        self.assertEqual(rows["TASK-1"]["merge_sha"], "m" * 40, "the observed merge stays on record")
        self.assertIsNone(rows["TASK-2"]["approved_head_sha"], "an unmerged approval no longer stands")
        attempt = self.store.conn.execute("SELECT status, outcome FROM attempts").fetchone()
        self.assertEqual(tuple(attempt), ("superseded", "plan_revision_changed"), "an old-brief handoff is stale")
        events = [json.loads(r["payload"]) for r in self.store.conn.execute(
            "SELECT payload FROM events WHERE type = 'task.verification_invalidated' ORDER BY seq")]
        self.assertEqual([(e["was"], e["from_revision"], e["to_revision"]) for e in events],
                         [("verified", 1, 2), ("awaiting_human_merge", 1, 2)])
        approved = json.loads(self.store.conn.execute(
            "SELECT payload FROM events WHERE type = 'plan.approved' ORDER BY seq DESC LIMIT 1").fetchone()[0])
        self.assertEqual((approved["previous_revision"], approved["revision"]), (1, 2))

    def test_only_tasks_whose_contract_changed_are_invalidated(self):
        for task_id in ("TASK-1", "TASK-2"):
            self.mark(task_id, "verified", merge_sha=task_id.lower() + "0" * 34)
        out = self.approve(self.split_doc())  # TASK-1's requirements and checks are unchanged
        self.assertEqual(sorted(out["invalidated"]), ["TASK-2", "TASK-3"])
        self.assertEqual(out["invalidated"]["TASK-2"]["requirements"], ["REQ-01", "REQ-02"])
        self.assertEqual(self.task_states()["TASK-1"], "verified")
        self.assertEqual(self.task_states()["TASK-2"], "blocked")

    def test_goal_only_revision_keeps_verification(self):
        self.mark("TASK-1", "verified", merge_sha="m" * 40)
        out = self.approve(sample(goal="Show card availability (reworded goal)"))
        self.assertEqual(out["invalidated"], {})
        self.assertEqual(self.task_states()["TASK-1"], "verified")

    def test_changed_check_description_invalidates(self):
        self.mark("TASK-1", "verified", merge_sha="m" * 40)
        doc = sample()
        doc["checks"][0]["description"] = "Checkout shows card availability within 200 ms"
        out = self.approve(doc)
        self.assertEqual(out["invalidated"]["TASK-1"]["requirements"], ["REQ-01"])
        self.assertEqual(self.task_states()["TASK-1"], "blocked")

    def test_paused_task_resumes_into_the_hold(self):
        self.mark("TASK-1", "paused")
        self.approve(sample(requirements=[{**sample()["requirements"][0], "text": "Changed requirement"}]))
        row = self.store.conn.execute("SELECT * FROM tasks WHERE task_id = 'TASK-1'").fetchone()
        self.assertEqual((row["state"], row["paused_from"], row["blocked_reason"]),
                         ("paused", "blocked", "plan_revision_changed"))

    def test_invalidation_survives_a_controller_restart(self):
        self.mark("TASK-1", "verified", merge_sha="m" * 40)
        self.approve(sample(requirements=[{**sample()["requirements"][0], "text": "Changed requirement"}]))
        self.lock.release()
        self.store.close()
        self.store = Store(self.db)  # a new controller process reads the same SQLite state
        self.lock = ControllerLock(REPO).acquire()
        row = self.store.conn.execute("SELECT * FROM tasks WHERE task_id = 'TASK-1'").fetchone()
        self.assertEqual((row["state"], row["blocked_reason"]), ("blocked", "plan_revision_changed"))
        self.assertEqual(contract_floor(self.store, REPO, "EPIC-1", "TASK-1", 2), 2)
        # Re-syncing the approved revision never re-applies or reverses the hold.
        out = sync_plan(self.store, self.gh, self.lock, repo=REPO, epic_id="EPIC-1")
        self.assertEqual(out["invalidated"], {})
        self.assertEqual(self.task_states()["TASK-1"], "blocked")

    def test_contract_floor_skips_revisions_that_were_never_approved(self):
        changed = sample(requirements=[{**sample()["requirements"][0], "text": "Changed requirement"}])
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=changed, epic_id="EPIC-1")
        self.publish()  # revision 2 changes TASK-1's contract but is never approved
        out = self.approve(sample(goal="Reworded"))  # revision 3: TASK-1's contract equals revision 1's
        self.assertEqual(out["approved_revision"], 3)
        self.assertEqual(out["invalidated"], {})
        self.assertEqual(contract_floor(self.store, REPO, "EPIC-1", "TASK-1", 3), 1,
                         "revision-1 evidence still counts; the unapproved draft never governed it")

    def test_contract_helpers(self):
        self.approve(sample(goal="Reworded"))
        self.approve(self.split_doc())
        self.assertEqual(contract_floor(self.store, REPO, "EPIC-1", "TASK-1", 3), 1, "unchanged since revision 1")
        self.assertEqual(contract_floor(self.store, REPO, "EPIC-1", "TASK-2", 3), 3)
        doc = load_revision(self.store, REPO, "EPIC-1", 3)
        self.assertEqual([c["id"] for c in task_acceptance_checks(doc, "TASK-1")],
                         ["checkout-a11y", "checkout-accessibility", "checkout-e2e"])
        self.assertEqual(task_acceptance_checks(doc, "TASK-99"), [])
        old = load_revision(self.store, REPO, "EPIC-1", 3)
        new = self.split_doc(check_desc="Announce the status politely")
        new = {**new, "tasks": [{**t, "id": t["id"]} for t in new["tasks"]]}
        self.assertEqual(changed_contracts(old, new), {"TASK-1": ["REQ-01"], "TASK-3": ["REQ-01"]})


class ControllerLockTests(IsolatedTestCase):
    def test_second_controller_for_same_repo_is_refused_across_checkouts_and_stores(self):
        first = ControllerLock(REPO).acquire()
        try:
            with mock_env(XDG_STATE_HOME=str(self.tmp / "other-state")):
                with self.assertRaises(Conflict) as caught:
                    ControllerLock(REPO).acquire()
            self.assertEqual(caught.exception.code, "controller_locked")
            self.assertIn("pid=", caught.exception.message)
            ControllerLock("github.com/example/other").acquire().release()
            # A separate process (another checkout / store path) is refused too.
            code = (
                "import sys; sys.path.insert(0, %r)\n"
                "from prism_factory.store import ControllerLock\n"
                "from prism_factory.errors import Conflict\n"
                "try:\n    ControllerLock(%r).acquire()\nexcept Conflict as e:\n    print(e.code)\n"
            ) % (str(self.tmp.parent), REPO)
            env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
            out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                                 cwd=self.tmp, check=True).stdout.strip()
            self.assertEqual(out, "controller_locked")
        finally:
            first.release()
        with ControllerLock(REPO) as again:
            self.assertTrue(again.held)
            self.assertIs(again.acquire(), again)
        self.assertFalse(again.held)


class PolicyTests(unittest.TestCase):
    def test_default_and_custom_policy(self):
        self.assertEqual(validate_draft(sample())["policy"]["merge"], "decide")
        doc = sample(policy={"max_parallel": 3, "fix_budget": 1, "required_checks": ["test"]})
        self.assertEqual(validate_draft(doc)["policy"]["max_parallel"], 3)
        self.assertEqual(validate_draft(sample(policy={"conflict_budget": 0}))["policy"]["conflict_budget"], 0)
        for mode in ("human", "auto", "decide"):
            self.assertEqual(validate_draft(sample(policy={"merge": mode}))["policy"]["merge"], mode)
        doc = validate_draft(sample(policy={"merge_sensitive_paths": ["infra/*"]}))
        self.assertEqual(doc["policy"]["merge_sensitive_paths"], ["infra/*"])

    def test_invalid_policy(self):
        from prism_factory.errors import InvalidInput

        for policy in ("x", {"max_parallel": 0}, {"fix_budget": True}, {"conflict_budget": 21}, {"merge": "always"},
                       {"merge_sensitive_paths": "infra/*"}, {"bogus": 1}):
            with self.subTest(policy=policy), self.assertRaises(InvalidInput):
                validate_draft(sample(policy=policy))


class PlanCliGitHubTests(IsolatedTestCase):
    def test_publish_and_sync_through_cli_with_fake_github(self):
        repo = make_repo(self.tmp / "checkout")
        gh = FakeGitHub(REPO)
        ctx = Context(state_dir=self.tmp / "state", github=gh)
        provision_sqlite(ctx.database_path)
        rc, out, _ = self.cli(["plan", "draft", "--repo", str(repo), "--stdin", "--confirm-repo", REPO],
                              stdin=json.dumps(sample()), ctx=ctx)
        self.assertEqual(rc, 0, out)
        rc, out, err = self.cli(["plan", "publish", "epic-1", "--repo", str(repo)], ctx=ctx)
        self.assertEqual((rc, out["code"], out["plan_pr"]), (0, "plan_published", 1))
        rc, out, _ = self.cli(["plan", "sync", "EPIC-1", "--repo", str(repo)], ctx=ctx)
        self.assertEqual((rc, out["code"]), (3, "plan_not_merged"))
        gh.merge(1)
        rc, out, _ = self.cli(["plan", "sync", "EPIC-1", "--repo", str(repo)], ctx=ctx)
        self.assertEqual((rc, out["code"], len(out["issues"])), (0, "plan_approved", 3))
        held = ControllerLock(REPO).acquire()
        try:
            rc, out, _ = self.cli(["plan", "sync", "EPIC-1", "--repo", str(repo)], ctx=ctx)
            self.assertEqual((rc, out["code"]), (3, "controller_locked"))
        finally:
            held.release()


class GhCliTests(IsolatedTestCase):
    """The real adapter builds fixed argv and passes bodies on stdin."""

    def fake_gh(self, script: str):
        path = write_exe(self.bin / "gh", "#!/usr/bin/env python3\n" + script)
        os.environ["FACTORY_GH_BIN"] = str(path)
        self.addCleanup(os.environ.pop, "FACTORY_GH_BIN", None)

    def test_issue_create_passes_body_on_stdin_and_parses_number(self):
        log = self.tmp / "log.json"
        self.fake_gh(
            "import json, sys\n"
            "a = sys.argv[1:]\n"
            "if a[:2] == ['api', 'user']:\n    print('factory-bot'); sys.exit(0)\n"
            f"json.dump({{'argv': a, 'stdin': sys.stdin.read()}}, open({str(log)!r}, 'w'))\n"
            "print('https://github.com/example/checkout/issues/42')\n")
        issue = GhCli("example/checkout").create_issue("T $(x)", "body `rm -rf`", labels=["factory"])
        self.assertEqual((issue.number, issue.author), (42, "factory-bot"))
        call = json.loads(log.read_text())
        self.assertEqual(call["argv"][:6], ["issue", "create", "--repo", "example/checkout", "--title", "T $(x)"])
        self.assertIn("--label", call["argv"])
        self.assertEqual(call["stdin"], "body `rm -rf`")

    def test_pr_and_marker_parsing(self):
        pr_json = {"number": 7, "state": "MERGED", "baseRefName": "main", "headRefName": "factory/plan/epic-1-r1",
                   "headRefOid": "abc", "mergeCommit": {"oid": "def"}, "url": "https://github.com/Example/Checkout/pull/7",
                   "mergedBy": {"login": "human"}, "reviewDecision": "APPROVED", "mergeable": "MERGEABLE"}
        issues = [{"number": 3, "title": "t", "body": "x " + marker("k:1"), "url": "u", "state": "OPEN"},
                  {"number": 4, "title": "t", "body": "mentions factory:op=k:1 without marker", "url": "u"}]
        self.fake_gh(
            "import json, sys\n"
            "a = sys.argv[1:]\n"
            f"pr = {json.dumps(pr_json)!r}\n"
            f"issues = {json.dumps(issues)!r}\n"
            "if a[:2] == ['pr', 'view']: print(pr)\n"
            "elif a[:2] == ['pr', 'list']: print('[' + pr + ']')\n"
            "elif a[:2] == ['issue', 'list']: print(issues)\n"
            "elif a[0] == 'api' and 'missing' in a[-1]: sys.stderr.write('HTTP 404: Not Found'); sys.exit(1)\n"
            "elif a[0] == 'api' and 'contents' in a[-1]: print('{\"plan\": 1}', end='')\n"
            "elif a[0] == 'api' and a[-1].endswith('/reviews'): print(json.dumps([{'commit_id': 'abc', 'state': 'APPROVED'}, {'commit_id': 'abc', 'state': 'COMMENTED'}, {'commit_id': 'old', 'state': 'CHANGES_REQUESTED'}]))\n"
            "elif a[0] == 'api' and 'check-runs' in a[-1]: print(json.dumps({'check_runs': [{'name': 'test', 'status': 'completed', 'conclusion': 'success', 'head_sha': 'abc', 'html_url': 'h', 'id': 9}]}))\n"
            "else: sys.stderr.write('boom'); sys.exit(1)\n")
        gh = GhCli("example/checkout")
        pr = gh.get_pr(7)
        self.assertEqual((pr.repo, pr.merge_commit, pr.merged, pr.merged_by), ("github.com/example/checkout", "def", True, "human"))
        self.assertEqual(gh.find_pr_by_head("factory/plan/epic-1-r1").number, 7)
        self.assertEqual(gh.find_issue_by_marker("k:1").number, 3)
        self.assertIsNone(gh.find_issue_by_marker("k:2"))
        self.assertEqual(gh.read_file(".factory/plans/EPIC-1.json", "def"), '{"plan": 1}')
        self.assertIsNone(gh.read_file("missing", "def"))
        self.assertEqual(gh.latest_review(7, "abc"), "APPROVED")
        self.assertIsNone(gh.latest_review(7, "zzz"))
        self.assertEqual(gh.check_runs("abc")[0].conclusion, "success")
        with self.assertRaises(FactoryError):
            gh._run(["unknown"])

    def test_missing_gh_and_bad_slug_and_timeout(self):
        os.environ["FACTORY_GH_BIN"] = str(self.bin / "nope")
        self.addCleanup(os.environ.pop, "FACTORY_GH_BIN", None)
        with self.assertRaises(Conflict) as caught:
            GhCli("example/checkout").get_pr(1)
        self.assertEqual(caught.exception.code, "gh_missing")
        with self.assertRaises(Conflict):
            GhCli("example/checkout; rm -rf /")
        self.fake_gh("import time; time.sleep(5)\n")
        with self.assertRaises(GitHubTimeout):
            GhCli("example/checkout", timeout=0.5).get_pr(1)

    def test_publish_file_never_touches_a_working_tree(self):
        from support import git

        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        repo = make_repo(self.tmp / "checkout", origin=str(remote))
        git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
        (repo / "dirty.txt").write_text("operator's uncommitted work\n")
        # A symlinked directory at the target path must not redirect the write.
        outside = self.tmp / "outside"
        outside.mkdir()
        (repo / ".factory").symlink_to(outside, target_is_directory=True)
        git(repo, "add", ".factory")
        git(repo, "commit", "-qm", "symlink")
        git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
        gh = GhCli("example/checkout")
        for bad in ("/etc/passwd", "../x", "a/../../x", ".git/config", "a//b", "a/", "a/./b"):
            with self.subTest(path=bad), self.assertRaises(Conflict):
                gh.publish_file(root=repo, base="main", branch="b", path=bad, content="x", message="m")
        (repo / ".factory").unlink()
        git(repo, "rm", "-q", "--cached", ".factory")
        git(repo, "commit", "-qm", "drop symlink")
        git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
        sha = gh.publish_file(root=repo, base="main", branch="factory/plan/epic-1-r1",
                              path=".factory/plans/EPIC-1.json", content="{}\n", message="plan: EPIC-1 revision 1")
        self.assertEqual(git(remote, "rev-parse", "factory/plan/epic-1-r1"), sha)
        self.assertEqual(git(remote, "show", f"{sha}:.factory/plans/EPIC-1.json"), "{}")
        self.assertEqual((repo / "dirty.txt").read_text(), "operator's uncommitted work\n")
        self.assertFalse((repo / ".factory").exists())
        self.assertEqual(list(outside.iterdir()), [], "nothing written through the old symlink")
        self.assertEqual(git(repo, "worktree", "list").count("\n"), 0)
        self.assertEqual(git(repo, "status", "--porcelain"), "?? dirty.txt")
        gh.push_branch(root=repo, sha=sha, branch="copy")
        self.assertEqual(git(remote, "rev-parse", "copy"), sha)
        with self.assertRaises(FactoryError):
            gh.push_branch(root=repo, sha="no-such-ref", branch="bad")


if __name__ == "__main__":
    unittest.main()
