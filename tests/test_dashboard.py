"""T08 · dashboard data API: ordered events, snapshot + replay, worktree history, server."""

from __future__ import annotations

import json
from decimal import Decimal
import time
import unittest
import urllib.error
import urllib.request

from test_gates import GatesTestCase
from test_plan import REPO

from prism_factory import dashboard, paths, usage, worktrees
from prism_factory.context import Context
from prism_factory.github import CheckRun
from prism_factory.store import Store


class DashboardTestCase(GatesTestCase):
    def snap(self):
        return dashboard.snapshot(self.store, REPO, "EPIC-2")

    def task_view(self, snap, task_id):
        return next(t for t in snap["tasks"] if t["task_id"] == task_id)


class SnapshotTests(DashboardTestCase):
    def test_orchestrator_root_tasks_edges_and_labels(self):
        snap = self.snap()
        self.assertEqual(snap["orchestrator"]["max_parallel"], 2)
        self.assertEqual(snap["epic"]["epic_id"], "EPIC-2")
        self.assertEqual({(e["from"], e["to"]) for e in snap["edges"]}, {(self.T1, self.T3), (self.T2, self.T3)})
        c = self.task_view(snap, self.T3)
        self.assertEqual((c["label"], c["color"]), ("Waiting", "amber"))
        self.assertEqual(c["reason"], f"waiting for {self.T1}, {self.T2}")

    def test_state_to_label_mapping(self):
        base = {"pause_requested_at": None, "paused_from": "running", "blocked_reason": "fix_budget_exhausted",
                "blocked_action": "authorize", "cancel_reason": "rescoped", "successor_task_id": "TASK-9"}
        cases = [
            ("reviewing", "reviewer", "Running"), ("running", "worker", "Running"),
            ("reviewing", None, "Waiting"), ("waiting_ci", None, "Waiting"),
            ("awaiting_human_merge", None, "Waiting"), ("merged_waiting_regression", None, "Waiting"),
            ("queued", None, "Waiting"), ("paused", None, "Stopped"), ("verified", None, "Passed"),
            ("blocked", None, "Failed"), ("cancelled", None, "Retired"), ("draft", None, "Draft"),
        ]
        for state, role, label in cases:
            with self.subTest(state=state, role=role):
                self.assertEqual(dashboard.label_for({**base, "state": state}, live_role=role)[0], label)
        retired = dashboard.label_for({**base, "state": "cancelled"}, live_role=None)[1]
        self.assertIn("successor TASK-9", retired)
        pending = dashboard.label_for({**base, "state": "running", "pause_requested_at": "now"}, live_role="worker")
        self.assertEqual(pending[0], "Running")
        self.assertIn("shutting down for owner pause", pending[1])

    def test_live_reviewer_failed_check_and_exhausted_budget(self):
        self.review_mode = "hang"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        self.step()  # worker accepted; reviewer live
        a = self.task_view(self.snap(), self.T1)
        self.assertEqual((a["label"], a["session"]["role"]), ("Running", "reviewer"))
        self.assertEqual(a["evidence"]["local_check"]["result"], "pass")
        self.runner.shutdown_invocation(a["session"] and self.store.conn.execute(
            "SELECT id FROM invocations WHERE role = 'reviewer'").fetchone()[0])
        # Exhaust the budget on the second task and show the failed candidate SHA.
        self.review_mode = None
        task = self.to_pr(self.T2)
        cand = self.gh.candidate(task["pr_number"])
        self.store.conn.execute("UPDATE tasks SET fix_attempts = 2 WHERE task_id = ?", (self.T2,))
        self.gh.set_checks(cand, test="failure")
        self.gates.advance(self.T2)
        b = self.task_view(self.snap(), self.T2)
        self.assertEqual((b["label"], b["fix_budget_exhausted"]), ("Failed", True))
        self.assertEqual((b["evidence"]["ci"]["result"], b["evidence"]["ci"]["sha"]), ("fail", cand))
        self.assertEqual(self.task_view(self.snap(), self.T3)["reason"], f"waiting for {self.T1}, {self.T2}")
        self.assertEqual(self.snap()["progress"][2]["state"], "blocked")

    def test_check_runs_are_separate_from_usage_and_update_in_place(self):
        task = self.to_pr(self.T1)
        number = task["pr_number"]
        candidate = self.gh.candidate(number)
        self.gh.checks[candidate] = [CheckRun("test", "queued", None, candidate, run_id="123")]
        self.gates.advance(self.T1)
        pending = self.task_view(self.snap(), self.T1)
        self.assertTrue(pending["test_runs"]["local"])
        self.assertEqual(pending["test_runs"]["github"][0]["status"], "queued")

        self.gh.checks[candidate] = [
            CheckRun("test", "completed", "success", candidate, run_id="123")]
        self.gates.advance(self.T1)
        finished = self.task_view(self.snap(), self.T1)
        self.assertEqual([r["conclusion"] for r in finished["test_runs"]["github"]], ["success"])
        self.assertEqual(finished["usage"], pending["usage"])

    def test_snapshot_and_replay_agree(self):
        first = self.snap()
        cursor = first["cursor"]
        self.to_awaiting_merge(self.T1)
        later = dashboard.events(self.store, repo=REPO, after=cursor)
        self.assertTrue(later["events"])
        seqs = [e["seq"] for e in later["events"]]
        self.assertEqual(seqs, sorted(seqs))
        self.assertTrue(all(s > cursor for s in seqs))
        # Replaying task.state events from the old snapshot reaches the new snapshot's states.
        states = {t["task_id"]: t["state"] for t in first["tasks"]}
        for event in later["events"]:
            if event["type"] == "task.state":
                states[event["entity_id"]] = event["payload"]["to"]
            if event["type"] == "attempt.started":
                states[event["entity_id"]] = states.get(event["entity_id"])
        now = {t["task_id"]: t["state"] for t in self.snap()["tasks"]}
        self.assertEqual(states[self.T1], now[self.T1])
        self.assertEqual(dashboard.events(self.store, repo=REPO, after=self.snap()["cursor"])["events"], [])

    def test_events_are_redacted(self):
        with self.store.transaction() as conn:
            Store.append_event(conn, "test.secret", repo_id=self.runner.repo_id, entity_type="x", entity_id="y",
                               payload={"token": "ghp_" + "a" * 36, "note": "url https://u:p@github.com/x"})
        ev = dashboard.events(self.store, repo=REPO, after=0)["events"][-1]
        self.assertEqual(ev["payload"]["token"], "[redacted]")
        self.assertNotIn("u:p@", ev["payload"]["note"])

    def test_paging_and_unknown_repo(self):
        from prism_factory.errors import NotFound

        page = dashboard.events(self.store, repo=REPO, after=0, limit=1)
        self.assertEqual(len(page["events"]), 1)
        self.assertTrue(page["more"])
        with self.assertRaises(NotFound):
            dashboard.events(self.store, repo="github.com/x/y")
        with self.assertRaises(NotFound):
            dashboard.snapshot(self.store, REPO, "EPIC-404")


class WorktreeViewTests(DashboardTestCase):
    def test_removed_worktree_still_shows_telemetry_and_unavailable_values(self):
        attempt = self.runner.start_attempt(self.T1)
        inv = self.runner.launch(attempt["id"], "worker")
        self.wait_handoffs(self.T1)
        self.runner.accept_handoff(inv["id"])  # handoff carries usage {120 in, 30 out}
        self.runner.end_attempt(attempt["id"], status="succeeded", outcome="ok")
        before = dashboard.worktree_view(self.store, attempt["worktree_id"])
        self.assertTrue(worktrees.remove_worktree(self.store, attempt["worktree_id"], main_root=self.main,
                                                  reason="release")["removed"])
        view = dashboard.worktree_view(self.store, attempt["worktree_id"])
        self.assertEqual(view["status"], "removed")
        self.assertEqual(view["attempts"], before["attempts"])
        call = view["attempts"][0]["invocations"][0]
        self.assertEqual((call["tokens"]["input_tokens"], call["tokens"]["output_tokens"]), ("120", "30"))
        self.assertIsNone(call["tokens"]["cache_read_tokens"], "unavailable stays None, not 0")
        self.assertIsNone(call["cost_usd"])
        self.assertEqual(call["cost_source"], "unknown")
        self.assertIsNotNone(call["active_seconds"])
        self.assertEqual(call["context"]["role"], "worker")
        self.assertIn("worktree.removed", [h["type"] for h in view["history"]])
        from prism_factory.errors import NotFound

        with self.assertRaises(NotFound):
            dashboard.worktree_view(self.store, 999)

    def test_codex_pair_reviewer_activity_and_usage(self):
        from prism_factory.providers import resolve

        self.runner.providers = resolve(provider="claude", pair_loop=True)
        self.runner.carry_login = False
        self.review_mode = "hang"
        attempt = self.runner.start_attempt(self.T1)
        self.runner.launch(attempt["id"], "worker")
        reviewer = self.step()["reviewer"]
        task = self.task_view(self.snap(), self.T1)
        live = task["session"]
        self.assertEqual((live["role"], live["provider"], live["model"]), ("reviewer", "codex", "gpt-6.2-sol"))
        inbox = self.inv_row(reviewer)["inbox"]
        with open(f"{inbox}/session.log", "a") as log:
            log.write(json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": 200, "cached_input_tokens": 75, "cache_write_input_tokens": 25, "output_tokens": 20}}) + "\n")
        self.runner.shutdown_invocation(reviewer)
        view = dashboard.worktree_view(self.store, attempt["worktree_id"])
        calls = view["attempts"][0]["invocations"]
        self.assertEqual([i["provider"] for i in calls], ["claude", "codex"])
        self.assertEqual(calls[1]["tokens"]["input_tokens"], "100")
        self.assertEqual(calls[1]["tokens"]["cache_read_tokens"], "75")
        self.assertEqual(calls[1]["tokens"]["cache_creation_tokens"], "25")
        self.assertEqual(calls[1]["context"]["reasoning_effort"], "medium")
        self.assertEqual(calls[1]["cost_source"], "estimated")
        self.assertEqual(Decimal(calls[1]["cost_usd"]), Decimal("0.00047"))
        after = self.task_view(self.snap(), self.T1)
        self.assertIsNone(after["session"])
        self.assertEqual(Decimal(after["usage"]["estimated_usd"]), Decimal("0.00047"))
        self.assertEqual(int(after["usage"]["tokens"]) - int(task["usage"]["tokens"]), 220)

    def test_exit_report_from_claude_result_is_metered(self):
        self.mode = "success-exit"
        attempt = self.runner.start_attempt(self.T1)
        inv = self.runner.launch(attempt["id"], "worker")
        with open(f"{inv['inbox']}/session.log", "a") as fh:
            fh.write(json.dumps({"type": "result", "total_cost_usd": 0.25, "usage": {"input_tokens": 250}}) + "\n")
        self.wait_handoffs(self.T1)
        time.sleep(0.3)
        self.runner.accept_handoff(inv["id"])
        rec = usage.record(self.store, inv["id"])
        self.assertEqual((rec["status"], rec["cost_source"], rec["fields"]["input_tokens"], rec["fields"]["cost_usd"]),
                         ("final", "provider", "250", "0.25"))
        snap = self.snap()
        self.assertEqual(self.task_view(snap, self.T1)["usage"]["spend_usd"], "0.25")
        self.assertEqual(snap["spend"]["feature"]["EPIC-2"]["total_usd"], "0.25")


class ServerTests(DashboardTestCase):
    def setUp(self):
        super().setUp()
        self.server = dashboard.DashboardServer(paths.default_database_path(), repo=REPO, epic_id="EPIC-2",
                                                token="test-token").start()

    def tearDown(self):
        self.server.stop()
        super().tearDown()

    def get(self, path, *, token="test-token", host=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.server.port}{path}")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        if host:
            req.add_header("Host", host)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as err:
            return err.code, err.read(), dict(err.headers)

    def test_authenticated_loopback_status_and_events(self):
        code, body, headers = self.get("/api/status")
        self.assertEqual(code, 200)
        snap = json.loads(body)
        self.assertEqual(snap["epic"]["epic_id"], "EPIC-2")
        self.assertEqual(headers["Cache-Control"], "no-store")
        code, body, _ = self.get(f"/api/events?after={snap['cursor']}")
        self.assertEqual((code, json.loads(body)["events"]), (200, []))
        self.assertEqual(self.get("/api/status", token=None)[0], 401)
        self.assertEqual(self.get("/api/status", token="wrong")[0], 401)
        self.assertEqual(self.get("/api/status", host="evil.example:80")[0], 403)
        self.assertEqual(self.get("/api/nope")[0], 404)
        self.assertEqual(self.get("/api/worktrees/999")[0], 404)
        self.assertEqual(self.get("/api/events?after=abc")[0], 400)
        code, body, _ = self.get("/", token=None)
        self.assertEqual(code, 200)
        self.assertIn(b"<", body)
        self.assertIn("#token=", self.server.url)

    def test_cli_status_and_dashboard(self):
        ctx = Context(state_dir=self.state_root)
        from support import git

        git(self.main, "remote", "set-url", "origin", "https://github.com/example/checkout.git")
        code, out, _ = self.cli(["status", "EPIC-2", "--repo", str(self.main)], ctx=ctx)
        self.assertEqual((code, out["code"], out["epic"]["epic_id"]), (0, "status", "EPIC-2"))
        code, out, err = self.cli(["dashboard", "EPIC-2", "--repo", str(self.main), "--max-seconds", "0.1"], ctx=ctx)
        self.assertEqual((code, out["code"]), (0, "dashboard_stopped"))
        self.assertIn("#token=", err)


class HostileSessionTelemetryTests(DashboardTestCase):
    def test_bad_usage_never_breaks_a_handoff(self):
        attempt = self.runner.start_attempt(self.T1)
        inv = self.runner.launch(attempt["id"], "worker")
        self.wait_handoffs(self.T1)
        doc = {"usage": {"input_tokens": "1e999"}, "usage_seq": 2 ** 70}
        self.runner._meter(inv["id"], "checkpoint", doc)
        self.runner._meter(inv["id"], "checkpoint", {"usage": {"input_tokens": 5}, "usage_seq": True})
        self.assertIn("usage.rejected", [e["type"] for e in self.store.events()])
        with open(f"{inv['inbox']}/session.log", "a") as fh:
            fh.write('{"type": "result", "total_cost_usd": "1e999", "modelUsage": {"x": 1}}\n')
        out = self.runner.accept_handoff(inv["id"])
        self.assertTrue(out["accepted"])
        self.assertTrue(out["cleanup"]["confirmed"])


if __name__ == "__main__":
    unittest.main()
