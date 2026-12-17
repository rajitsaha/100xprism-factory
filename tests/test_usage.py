"""T08 · cumulative usage metering and cost attribution."""

from __future__ import annotations

import json
import unittest
from decimal import Decimal

from support import REAL_PRICE_COMMANDS, IsolatedTestCase
from test_plan import ORIGIN, REPO, sample

from prism_factory import usage
from prism_factory.errors import Conflict, InvalidInput, NotFound
from prism_factory.plan import save_draft
from prism_factory.store import Store, provision_sqlite


class UsageTestCase(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.db = self.tmp / "factory.sqlite3"
        provision_sqlite(self.db)
        self.store = Store(self.db)
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)
        self.repo_id = self.store.repo_pk(REPO)

    def tearDown(self):
        self.store.close()
        super().tearDown()

    def fake_invocation(self, inv_id: str, task_id: str = "TASK-1", *, pr: int | None = None) -> None:
        """Insert the minimal attempt/invocation rows an invocation's usage hangs off."""
        conn = self.store.conn
        task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if pr is not None:
            conn.execute("UPDATE tasks SET pr_number = ? WHERE id = ?", (pr, task["id"]))
        attempt = conn.execute("SELECT id FROM attempts WHERE task_pk = ?", (task["id"],)).fetchone()
        if attempt is None:
            conn.execute("INSERT INTO worktrees (repo_id, task_pk, name, path, branch, base_sha, status, created_at)"
                         " VALUES (?, ?, ?, '/x', 'b', 'base', 'active', 'now')", (self.repo_id, task["id"], task_id.lower()))
            wt = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute("INSERT INTO attempts (task_pk, number, worktree_id, lease_token, lease_expires_at, status,"
                         " base_sha, plan_revision, created_at) VALUES (?, 1, ?, 't', 'z', 'succeeded', 'base', 1, 'now')",
                         (task["id"], wt))
            attempt = conn.execute("SELECT id FROM attempts WHERE task_pk = ?", (task["id"],)).fetchone()
        conn.execute("INSERT INTO invocations (id, attempt_id, role, inbox, started_at) VALUES (?, ?, 'worker', '/i', 'now')",
                     (inv_id, attempt["id"]))

    def totals(self, inv):
        return usage.record(self.store, inv)["fields"]


class ExternalReceiptTests(UsageTestCase):
    def test_receipt_replay_breakdown_and_pr_totals(self):
        from prism_factory.context import Context
        from support import make_repo

        repo = make_repo(self.tmp / "checkout", ORIGIN)
        ctx = Context(state_dir=self.tmp)
        arguments = ["usage", "record", "--repo", str(repo), "--stdin", "--session-id", "design-001",
                     "--provider", "codex", "--model", "gpt-6.2-sol", "--activity", "design",
                     "--pr", "42", "--epic", "EPIC-1"]
        receipt = {"usage": {"input_tokens": 400, "output_tokens": 100, "cache_read_tokens": 1200},
                   "activities": {"document_reading": {"input_tokens": 100}}}
        code, result, _ = self.cli(arguments, stdin=json.dumps(receipt), ctx=ctx)
        self.assertEqual(code, 0, result)
        session = result["usage"]
        self.assertEqual(session["cost_source"], "estimated")
        self.assertEqual(Decimal(session["fields"]["cost_usd"]), Decimal("0.00192"))
        self.assertEqual(session["activity_breakdown"]["unallocated"]["input_tokens"], "300")
        self.assertEqual(Decimal(session["activity_breakdown"]["document_reading"]["cost_usd"]), Decimal("0.0002"))
        code, replay, _ = self.cli(arguments, stdin=json.dumps(receipt), ctx=ctx)
        self.assertEqual(code, 0, replay)
        self.assertEqual(session, replay["usage"])
        breakdown_args = ["usage", "breakdown", session["invocation_id"], "--repo", str(repo), "--stdin"]
        code, update, _ = self.cli(breakdown_args, stdin='{"testing":{"output_tokens":20}}', ctx=ctx)
        self.assertEqual(code, 0, update)
        self.assertEqual(update["usage"]["activity_breakdown"]["unallocated"]["output_tokens"], "80")
        self.assertEqual(Decimal(update["usage"]["activity_breakdown"]["testing"]["cost_usd"]), Decimal("0.0002"))
        self.assertEqual(update["usage"]["fields"], session["fields"])
        code, invalid, _ = self.cli(breakdown_args, stdin='{"testing":{"output_tokens":120}}', ctx=ctx)
        self.assertNotEqual(code, 0, invalid)
        rollup = usage.rollup(self.store, repo_id=self.repo_id)
        self.assertEqual(rollup["pr"]["42"]["invocations"], [session["invocation_id"]])
        self.assertEqual(Decimal(rollup["pr"]["42"]["estimated_usd"]), Decimal("0.00192"))

    def test_invalid_receipts_are_rejected_and_unpriced_models_stay_unknown(self):
        from prism_factory.context import Context
        from support import make_repo

        repo = make_repo(self.tmp / "checkout", ORIGIN)
        ctx = Context(state_dir=self.tmp)
        base = ["usage", "record", "--repo", str(repo), "--stdin", "--provider", "codex", "--activity", "design"]
        good = json.dumps({"usage": {"input_tokens": 10, "output_tokens": 5}})
        cases = [
            (["--session-id", "  "], good, "invalid_arguments"),
            (["--session-id", "s", "--pr", "0"], good, "invalid_arguments"),
            (["--session-id", "s"], "[1]", "invalid_usage"),
            (["--session-id", "s"], "{not json", "invalid_json"),
            (["--session-id", "s"], json.dumps({"usage": {}}), "invalid_usage"),
            (["--session-id", "s", "--epic", "EPIC-99"], good, "invalid_usage"),
        ]
        for extra, stdin, expected in cases:
            with self.subTest(extra=extra, stdin=stdin):
                code, out, _ = self.cli(base + extra, stdin=stdin, ctx=ctx)
                self.assertNotEqual(code, 0)
                self.assertEqual(out["code"], expected)
        code, out, _ = self.cli(base + ["--session-id", "unpriced", "--model", "no-such-model"], stdin=good, ctx=ctx)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["usage"]["cost_source"], "unknown")
        self.assertIsNone(out["usage"]["fields"]["cost_usd"])  # unknown, never $0
        code, out, _ = self.cli(["usage", "breakdown", "EXT-x", "--repo", str(repo)], ctx=ctx)
        self.assertEqual((code != 0, out["code"]), (True, "invalid_arguments"))


class MeteringTests(UsageTestCase):
    def test_checkpoint_handoff_exit_is_250_after_replays(self):
        inv = "INV-a"
        self.fake_invocation(inv)
        usage.report(self.store, inv, kind="checkpoint", seq=1, fields={"input_tokens": 100})
        usage.report(self.store, inv, kind="handoff", seq=2, fields={"input_tokens": 200})
        usage.report(self.store, inv, kind="exit", seq=3, fields={"input_tokens": 250})
        self.assertEqual(self.totals(inv)["input_tokens"], "250")
        # Duplicate and out-of-order replays change nothing.
        usage.report(self.store, inv, kind="handoff", seq=2, fields={"input_tokens": 200})
        usage.report(self.store, inv, kind="checkpoint", seq=1, fields={"input_tokens": 100})
        usage.report(self.store, inv, kind="checkpoint", seq=9, fields={"input_tokens": 120})  # late checkpoint
        self.assertEqual(self.totals(inv)["input_tokens"], "250", "exit supersedes every non-exit report")
        rec = usage.record(self.store, inv)
        self.assertEqual(rec["status"], "final")

    def test_out_of_order_arrival(self):
        inv = "INV-b"
        self.fake_invocation(inv)
        usage.report(self.store, inv, kind="handoff", seq=2, fields={"output_tokens": 200})
        usage.report(self.store, inv, kind="checkpoint", seq=1, fields={"output_tokens": 100})
        self.assertEqual(self.totals(inv)["output_tokens"], "200")

    def test_omitted_exit_fields_keep_last_known_values(self):
        inv = "INV-c"
        self.fake_invocation(inv)
        usage.report(self.store, inv, kind="checkpoint", seq=1, fields={"input_tokens": 100, "output_tokens": 10})
        usage.report(self.store, inv, kind="exit", seq=2, fields={"output_tokens": 40})
        self.assertEqual((self.totals(inv)["input_tokens"], self.totals(inv)["output_tokens"]), ("100", "40"))

    def test_missing_exit_report_stays_partial(self):
        inv = "INV-d"
        self.fake_invocation(inv)
        usage.report(self.store, inv, kind="handoff", fields={"input_tokens": 70})
        rec = usage.record(self.store, inv)
        self.assertEqual((rec["status"], rec["fields"]["input_tokens"]), ("partial", "70"))
        self.assertIsNone(rec["fields"]["cost_usd"], "unavailable is not zero")

    def test_conflicting_duplicate_keeps_first_and_records_conflict(self):
        inv = "INV-e"
        self.fake_invocation(inv)
        usage.report(self.store, inv, kind="handoff", seq=2, fields={"input_tokens": 200})
        usage.report(self.store, inv, kind="handoff", seq=2, fields={"input_tokens": 999})
        self.assertEqual(self.totals(inv)["input_tokens"], "200")
        conflict = self.store.conn.execute("SELECT kept, rejected FROM usage_conflicts").fetchone()
        self.assertEqual(tuple(conflict), ("200", "999"))
        self.assertIn("usage.conflict", [e["type"] for e in self.store.events()])

    def test_duplicate_metering_emits_one_revision(self):
        inv = "INV-f"
        self.fake_invocation(inv)
        for _ in range(3):
            usage.report(self.store, inv, kind="handoff", seq=1, fields={"input_tokens": 5})
        updates = [e for e in self.store.events() if e["type"] == "usage.updated"]
        self.assertEqual(len(updates), 1)

    def test_auto_sequence_and_aliases_and_validation(self):
        inv = "INV-g"
        self.fake_invocation(inv)
        usage.report(self.store, inv, kind="checkpoint",
                     fields={"usage": {"cache_read_input_tokens": 3, "cache_creation_input_tokens": 4}})
        usage.report(self.store, inv, kind="checkpoint", fields={"total_cost_usd": "0.0001234"},
                     cost_source="provider", model="claude-opus-5-5")
        rec = usage.record(self.store, inv)
        self.assertEqual((rec["fields"]["cache_read_tokens"], rec["fields"]["cache_creation_tokens"]), ("3", "4"))
        self.assertEqual(rec["fields"]["cost_usd"], "0.0001234", "stored at source precision")
        self.assertEqual((rec["cost_source"], rec["model"]), ("provider", "claude-opus-5-5"))
        for bad in ({"input_tokens": -1}, {"input_tokens": "NaN"}, {"input_tokens": "abc"}):
            with self.subTest(bad=bad), self.assertRaises(InvalidInput):
                usage.report(self.store, inv, kind="checkpoint", fields=bad)
        with self.assertRaises(InvalidInput):
            usage.report(self.store, inv, kind="bogus", fields={})
        with self.assertRaises(InvalidInput):
            usage.report(self.store, inv, kind="exit", fields={}, cost_source="guess")
        with self.assertRaises(NotFound):
            usage.record(self.store, "INV-none")

    def test_parse_claude_stream(self):
        log = self.tmp / "session.log"
        lines = ["not json", json.dumps({"type": "assistant", "message": "nope"}),
                 json.dumps({"type": "user", "message": {"usage": {"input_tokens": 99}}}),
                 json.dumps({"type": "assistant", "message": {"id": "a", "model": "m1", "usage": {
                     "input_tokens": 1, "output_tokens": 5, "cache_read_input_tokens": 10}}}),
                 json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 2}}}),
                 '{"type": "assistant", broken']
        log.write_text("\n".join(lines) + "\n")
        parsed = usage.parse_claude_stream(log)
        self.assertEqual(parsed, {"fields": {"input_tokens": "3", "cache_read_input_tokens": "10",
                                             "cache_creation_input_tokens": "0"}, "model": "m1", "messages": 2})
        self.assertEqual(usage.normalize(parsed["fields"]),
                         {"input_tokens": "3", "cache_read_tokens": "10", "cache_creation_tokens": "0"})
        log.write_text(json.dumps({"type": "system"}) + "\n")
        self.assertIsNone(usage.parse_claude_stream(log))
        self.assertIsNone(usage.parse_claude_stream(self.tmp / "missing.log"))

    def test_parse_claude_stream_is_bounded(self):
        from unittest import mock

        log = self.tmp / "session.log"
        def event(i):
            return json.dumps({"type": "assistant", "message": {"id": f"m{i}", "usage": {"input_tokens": 1}}})

        huge = json.dumps({"type": "assistant", "message": {"id": "big", "usage": {"input_tokens": 1000},
                                                            "pad": "x" * 300}})
        log.write_text("\n".join([event(1), huge, event(2), event(3), event(4)]) + "\n")
        with mock.patch.object(usage, "STREAM_MAX_LINE", 200):
            parsed = usage.parse_claude_stream(log)
        self.assertEqual((parsed["fields"]["input_tokens"], parsed["messages"]), ("4", 4), "the overlong line is skipped")
        with mock.patch.object(usage, "STREAM_MAX_LINE", 100), mock.patch.object(usage, "STREAM_MAX_MESSAGES", 2):
            self.assertEqual(usage.parse_claude_stream(log)["messages"], 2)
        with mock.patch.object(usage, "STREAM_MAX_LINE", 100), mock.patch.object(usage, "STREAM_MAX_BYTES", 150):
            self.assertEqual(usage.parse_claude_stream(log)["messages"], 1)
        log.write_text(huge)  # an overlong last line without a newline
        with mock.patch.object(usage, "STREAM_MAX_LINE", 100):
            self.assertIsNone(usage.parse_claude_stream(log))

    def test_parse_claude_result(self):
        log = "noise\n" + json.dumps({"type": "result", "total_cost_usd": 0.42, "duration_ms": 1500,
                                      "usage": {"input_tokens": 10, "output_tokens": 5},
                                      "modelUsage": {"claude-opus-5-5": {}}}) + "\n"
        parsed = usage.parse_claude_result(log)
        self.assertEqual(parsed["model"], "claude-opus-5-5")
        self.assertEqual(usage.normalize(parsed["fields"]), {"input_tokens": "10", "output_tokens": "5",
                                                             "cost_usd": "0.42", "active_seconds": "1.5"})
        self.assertIsNone(usage.parse_claude_result("{not json}\n{\"type\": \"other\"}"))
        self.assertEqual(usage.display_usd("3.005"), "$3.00")
        self.assertEqual(usage.display_usd(None), "unavailable")


class AttributionTests(UsageTestCase):
    def test_six_dollar_shared_pr_splits_equally_across_two_features(self):
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)  # EPIC-2
        self.fake_invocation("INV-pr", "TASK-1", pr=12)
        usage.report(self.store, "INV-pr", kind="exit", fields={"cost_usd": "6"}, cost_source="provider")
        usage.set_pr_allocation(self.store, repo_id=self.repo_id, pr_number=12,
                                weights={"EPIC-1": "0.5", "EPIC-2": "0.5"})
        roll = usage.rollup(self.store, repo_id=self.repo_id)
        self.assertEqual(roll["pr"]["12"]["total_usd"], "6")
        self.assertEqual(Decimal(roll["feature"]["EPIC-1"]["total_usd"]), Decimal("3"))
        self.assertEqual(Decimal(roll["feature"]["EPIC-2"]["total_usd"]), Decimal("3"))
        self.assertEqual(roll["product"]["total_usd"], "6", "shared PR spend is counted once for the product")
        with self.assertRaises(InvalidInput):
            usage.set_pr_allocation(self.store, repo_id=self.repo_id, pr_number=12, weights={"EPIC-1": "0.6"})
        with self.assertRaises(InvalidInput):
            usage.set_pr_allocation(self.store, repo_id=self.repo_id, pr_number=12,
                                    weights={"EPIC-1": "1.5", "EPIC-2": "-0.5"})

    def test_rollup_example_from_the_readme(self):
        # Two PRs ($4.50, $3.00) plus shared planning and a discarded attempt ($2.50) → $10.00 feature spend.
        self.fake_invocation("INV-1", "TASK-1", pr=1)
        self.fake_invocation("INV-2", "TASK-2", pr=2)
        self.fake_invocation("INV-3", "TASK-3")  # discarded attempt, never reached a PR
        for inv, cost in (("INV-1", "4.50"), ("INV-2", "3.00"), ("INV-3", "1.25")):
            usage.report(self.store, inv, kind="exit", fields={"cost_usd": cost}, cost_source="provider")
        usage.report(self.store, "INV-plan", kind="exit", fields={"cost_usd": "1.25"}, cost_source="provider",
                     repo_id=self.repo_id, role="supervisor")
        usage.attribute(self.store, "INV-plan", epic_id="EPIC-1")
        roll = usage.rollup(self.store, repo_id=self.repo_id)
        self.assertEqual(Decimal(roll["feature"]["EPIC-1"]["total_usd"]), Decimal("10.00"))
        self.assertEqual(Decimal(roll["pr"]["1"]["total_usd"]), Decimal("4.50"))
        self.assertEqual(Decimal(roll["product"]["total_usd"]), Decimal("10.00"))

    def test_unattributed_intake_is_visible_then_moves_without_reingest(self):
        usage.report(self.store, "INV-intake", kind="exit", fields={"cost_usd": "0.75", "input_tokens": 900},
                     cost_source="provider", repo_id=self.repo_id, role="supervisor")
        roll = usage.rollup(self.store, repo_id=self.repo_id)
        self.assertEqual(roll["unattributed"]["total_usd"], "0.75")
        self.assertEqual(roll["product"]["total_usd"], "0")
        reports_before = self.store.conn.execute("SELECT COUNT(*) FROM usage_reports").fetchone()[0]
        usage.attribute(self.store, "INV-intake", epic_id="EPIC-1")
        roll = usage.rollup(self.store, repo_id=self.repo_id)
        self.assertEqual(roll["unattributed"]["total_usd"], "0")
        self.assertEqual(roll["feature"]["EPIC-1"]["total_usd"], "0.75")
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM usage_reports").fetchone()[0], reports_before)
        usage.attribute(self.store, "INV-intake", product=True)
        self.assertEqual(usage.rollup(self.store, repo_id=self.repo_id)["product"]["product_wide"]["total_usd"], "0.75")
        self.fake_invocation("INV-task")
        usage.report(self.store, "INV-task", kind="exit", fields={"cost_usd": "1"}, cost_source="provider")
        with self.assertRaises(Conflict):
            usage.attribute(self.store, "INV-task", epic_id="EPIC-1")
        with self.assertRaises(NotFound):
            usage.attribute(self.store, "INV-missing", epic_id="EPIC-1")

    def test_unknown_and_estimated_costs_stay_distinct(self):
        self.fake_invocation("INV-u")
        self.fake_invocation("INV-est", "TASK-2")
        usage.report(self.store, "INV-u", kind="exit", fields={"input_tokens": 50})
        usage.report(self.store, "INV-est", kind="exit", fields={"cost_usd": "0.10"}, cost_source="estimated")
        feature = usage.rollup(self.store, repo_id=self.repo_id)["feature"]["EPIC-1"]
        self.assertEqual((feature["provider_usd"], feature["estimated_usd"], feature["unknown_cost_invocations"]),
                         ("0", "0.10", 1))

    def test_fractional_precision_sums_exactly(self):
        for i in range(10):
            inv = f"INV-p{i}"
            self.fake_invocation(inv, "TASK-1" if i % 2 else "TASK-2")
            usage.report(self.store, inv, kind="exit", fields={"cost_usd": "0.1"}, cost_source="provider")
        self.assertEqual(usage.rollup(self.store, repo_id=self.repo_id)["product"]["total_usd"], "1.0")

    def test_period_filter_and_infra_costs_are_separate(self):
        self.fake_invocation("INV-x")
        usage.report(self.store, "INV-x", kind="exit", fields={"cost_usd": "2"}, cost_source="provider")
        usage.record_infra_cost(self.store, repo_id=self.repo_id, kind="ci", scope="pr", scope_ref="1",
                                amount_usd="0.30", source="github-actions")
        roll = usage.rollup(self.store, repo_id=self.repo_id, since="2999-01-01")
        self.assertEqual(roll["product"]["total_usd"], "0")
        self.assertEqual(roll["infrastructure"][0]["amount_usd"], "0.30")
        with self.assertRaises(InvalidInput):
            usage.record_infra_cost(self.store, repo_id=self.repo_id, kind="coffee", scope="pr", scope_ref=None,
                                    amount_usd="1", source="x")


class HostileTelemetryTests(UsageTestCase):
    def test_out_of_range_and_malformed_values_are_rejected(self):
        self.fake_invocation("INV-h")
        for bad in ({"input_tokens": "1e400"}, {"cost_usd": "9" * 40}, {"cost_usd": "1e-40"}):
            with self.subTest(bad=bad), self.assertRaises(InvalidInput):
                usage.report(self.store, "INV-h", kind="checkpoint", fields=bad)
        with self.assertRaises(InvalidInput):
            usage.normalize(["not", "a", "dict"])
        self.assertIsNone(usage.parse_claude_result('{"type": "result", "usage": "nope"}') and None)
        parsed = usage.parse_claude_result('{"type": "result", "usage": "nope", "total_cost_usd": 1}')
        self.assertEqual(parsed["fields"], {"total_cost_usd": 1})



class SharedPriceSourceTests(unittest.TestCase):
    """Factory prices through prism-ledger, then an older 100xprism, then its own snapshot."""

    def setUp(self):
        import os
        import tempfile
        from unittest import mock

        self.bin = tempfile.mkdtemp()
        patcher = mock.patch.dict(os.environ, {"PATH": f"{self.bin}:/usr/bin:/bin"})
        patcher.start()
        self.addCleanup(patcher.stop)
        commands = mock.patch.object(usage, "PRICE_COMMANDS", REAL_PRICE_COMMANDS)
        commands.start()
        self.addCleanup(commands.stop)

    def tool(self, name, script):
        import os

        path = f"{self.bin}/{name}"
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\n" + script + "\n")
        os.chmod(path, 0o755)

    def test_prefers_prism_ledger_then_100xprism_then_the_snapshot(self):
        fallback = lambda: "snapshot"  # noqa: E731
        self.assertEqual(usage._shared_economics({"sessions": []}, fallback), "snapshot")
        self.tool("100xprism", 'cat >/dev/null; [ "$1" = usage-economics ] && echo \'["from-100xprism"]\'')
        self.assertEqual(usage._shared_economics({"sessions": []}, fallback), ["from-100xprism"])
        # An older prism-ledger without the command exits non-zero: the next source answers.
        self.tool("prism-ledger", "cat >/dev/null; exit 2")
        self.assertEqual(usage._shared_economics({"sessions": []}, fallback), ["from-100xprism"])
        self.tool("prism-ledger", 'cat >/dev/null; [ "$1" = price ] && echo \'["from-ledger"]\'')
        self.assertEqual(usage._shared_economics({"sessions": []}, fallback), ["from-ledger"])
        self.tool("prism-ledger", "cat >/dev/null; echo not-json")
        self.tool("100xprism", "cat >/dev/null; exit 1")
        self.assertEqual(usage._shared_economics({"sessions": []}, fallback), "snapshot")


if __name__ == "__main__":
    unittest.main()
