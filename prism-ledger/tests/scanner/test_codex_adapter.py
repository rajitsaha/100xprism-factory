#!/usr/bin/env python3
import json
import os
import tempfile
import unittest
import unittest.mock

from prism_ledger.scanner.adapters import codex as codex


def _rollout_lines():
    return [
        json.dumps({"timestamp": "2026-07-09T10:00:00.000Z", "type": "session_meta",
                    "payload": {"session_id": "abc-123", "id": "abc-123",
                                "cwd": "/Users/x/proj"}}) + "\n",
        json.dumps({"timestamp": "2026-07-09T10:00:01.000Z", "type": "turn_context",
                    "payload": {"model": "gpt-5.5"}}) + "\n",
        json.dumps({"timestamp": "2026-07-09T10:00:05.000Z", "type": "event_msg",
                    "payload": {"type": "token_count", "info": {"total_token_usage": {
                        "input_tokens": 1000, "cached_input_tokens": 200,
                        "output_tokens": 100, "total_tokens": 1100}}}}) + "\n",
        json.dumps({"timestamp": "2026-07-09T10:00:10.000Z", "type": "event_msg",
                    "payload": {"type": "token_count", "info": {"total_token_usage": {
                        "input_tokens": 3000, "cached_input_tokens": 1200,
                        "output_tokens": 250, "total_tokens": 3250}}}}) + "\n",
    ]


def _reset_rollout_lines():
    """Simulates a mid-session context-compaction reset: event 2's cumulative
    values are LOWER than event 1's, then event 3 resumes counting up from
    event 2's (post-reset) baseline."""
    return [
        json.dumps({"timestamp": "2026-07-09T10:00:00.000Z", "type": "session_meta",
                    "payload": {"session_id": "reset-1", "id": "reset-1",
                                "cwd": "/Users/x/proj"}}) + "\n",
        json.dumps({"timestamp": "2026-07-09T10:00:01.000Z", "type": "turn_context",
                    "payload": {"model": "gpt-5.5"}}) + "\n",
        # event 1: baseline -> input=800, cache_read=200, output=100
        json.dumps({"timestamp": "2026-07-09T10:00:05.000Z", "type": "event_msg",
                    "payload": {"type": "token_count", "info": {"total_token_usage": {
                        "input_tokens": 1000, "cached_input_tokens": 200,
                        "output_tokens": 100, "total_tokens": 1100}}}}) + "\n",
        # event 2: RESET — all three fields drop below event 1's readings.
        # Should be treated as a new baseline: input=400, cache_read=100, output=50
        json.dumps({"timestamp": "2026-07-09T10:05:00.000Z", "type": "event_msg",
                    "payload": {"type": "token_count", "info": {"total_token_usage": {
                        "input_tokens": 500, "cached_input_tokens": 100,
                        "output_tokens": 50, "total_tokens": 550}}}}) + "\n",
        # event 3: deltas against event 2's (post-reset) baseline, NOT event 1's.
        # input=max((900-500)-(300-100),0)=200, cache_read=300-100=200, output=120-50=70
        json.dumps({"timestamp": "2026-07-09T10:06:00.000Z", "type": "event_msg",
                    "payload": {"type": "token_count", "info": {"total_token_usage": {
                        "input_tokens": 900, "cached_input_tokens": 300,
                        "output_tokens": 120, "total_tokens": 1200}}}}) + "\n",
    ]


class TestCodexAdapter(unittest.TestCase):
    def _write(self, lines):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with os.fdopen(fd, "w") as f:
            f.writelines(lines)
        self.addCleanup(os.remove, path)
        return path

    def test_cumulative_deltas_computed_correctly(self):
        s = codex.parse_file(self._write(_rollout_lines()))
        # first event: input_tokens=1000, cached=200 -> cache_read=200, input=800
        # second event delta: (3000-1000)=2000 total-in, (1200-200)=1000 cached -> input=1000, cache_read=1000
        self.assertEqual(s["totals"]["cache_read"], 200 + 1000)
        self.assertEqual(s["totals"]["input"], 800 + 1000)
        self.assertEqual(s["totals"]["output"], 100 + 150)
        self.assertEqual(s["totals"]["cache_write"], 0)

    def test_rollout_splits_cache_writes_in_cumulative_deltas(self):
        lines = [json.loads(line) for line in _rollout_lines()]
        lines[-2]["payload"]["info"]["total_token_usage"]["cache_write_input_tokens"] = 50
        lines[-1]["payload"]["info"]["total_token_usage"]["cache_write_input_tokens"] = 100
        summary = codex.parse_file(self._write([json.dumps(line) + "\n" for line in lines]))
        self.assertEqual(summary["totals"], {"input": 1700, "cache_read": 1200, "cache_write": 100, "output": 250})

    def test_cumulative_counter_reset_treated_as_new_baseline(self):
        s = codex.parse_file(self._write(_reset_rollout_lines()))
        totals = s["totals"]

        # (a) no negative numbers anywhere in totals
        for key, val in totals.items():
            self.assertGreaterEqual(val, 0, f"{key} went negative: {val}")

        # (b) the reset event's tokens are still counted, not clamped to 0:
        #     event1 (800/200/100) + event2-as-new-baseline (400/100/50)
        #     + event3-vs-event2 (200/200/70)
        self.assertEqual(totals["input"], 800 + 400 + 200)
        self.assertEqual(totals["cache_read"], 200 + 100 + 200)
        self.assertEqual(totals["output"], 100 + 50 + 70)

        # (c) event 3 deltas against event 2's (post-reset) baseline, not
        #     event 1's pre-reset baseline — verified implicitly by the exact
        #     totals above (a delta against event 1 would give different,
        #     larger numbers for input/output and wrongly-clamped negatives
        #     for cache_read).
        self.assertEqual(s["msgs"], 3)

    def test_session_metadata_captured(self):
        s = codex.parse_file(self._write(_rollout_lines()))
        self.assertEqual(s["session_id"], "abc-123")
        self.assertEqual(s["cwd"], "/Users/x/proj")

    def test_model_from_turn_context_used_for_by_model(self):
        s = codex.parse_file(self._write(_rollout_lines()))
        self.assertIn("gpt-5.5", s["by_model"])
        self.assertEqual(s["by_model"]["gpt-5.5"]["output"], 250)

def _subthread_lines():
    """A forked sub-agent thread: its first reading's running total includes a
    counter inherited from the parent thread; only last_token_usage is its own."""
    def count(total, last):
        return json.dumps({"timestamp": "2026-12-16T17:13:51.288Z", "type": "event_msg",
                           "payload": {"type": "token_count", "info": {
                               "total_token_usage": total, "last_token_usage": last}}}) + "\n"
    inherited = {"input_tokens": 2000, "cached_input_tokens": 1500, "output_tokens": 91, "total_tokens": 2091}
    call1 = {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 5, "total_tokens": 105}
    call2 = {"input_tokens": 200, "cached_input_tokens": 150, "output_tokens": 10, "total_tokens": 210}
    after1 = {k: inherited[k] + call1[k] for k in call1}
    after2 = {k: after1[k] + call2[k] for k in call2}
    return [
        json.dumps({"timestamp": "2026-12-16T17:13:51.257Z", "type": "session_meta",
                    "payload": {"id": "child-thread", "session_id": "root-session",
                                "parent_thread_id": "root-session", "subagent_history_start_ordinal": 5,
                                "cwd": "/Users/x/proj"}}) + "\n",
        json.dumps({"timestamp": "2026-12-16T17:13:51.260Z", "type": "turn_context",
                    "payload": {"model": "gpt-5.5"}}) + "\n",
        count(after1, call1),
        count(after1, call1),  # a repeated reading is not a new call
        count(after2, call2),
    ]


class TestSubagentThreads(unittest.TestCase):
    def _parse(self, lines):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with os.fdopen(fd, "w") as f:
            f.writelines(lines)
        self.addCleanup(os.remove, path)
        return path, codex.parse_file(path)

    def test_inherited_counter_is_not_credited(self):
        _, s = self._parse(_subthread_lines())
        self.assertEqual(s["totals"], {"input": 90, "output": 15, "cache_read": 210, "cache_write": 0})

    def test_subthread_is_a_subagent_of_the_root_session(self):
        from prism_ledger.scanner import collector
        path, s = self._parse(_subthread_lines())
        self.assertEqual((s["session_id"], s["agent_id"]), ("root-session", "child-thread"))
        self.assertEqual(s["main_tokens"], {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0})
        self.assertEqual(s["subagent_tokens"], s["totals"])
        self.assertEqual(collector.contribution_key("codex", path, s), "codex:root-session:child-thread")
        _, root = self._parse(_rollout_lines())
        self.assertEqual(collector.contribution_key("codex", "root.jsonl", root), "codex:abc-123:main")



class TestEdgePaths(unittest.TestCase):
    """Malformed events, cache failures and scan reporting."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def _rollout(self, name, lines):
        path = os.path.join(self.tmp, name)
        with open(path, "w") as f:
            f.writelines(lines)
        return path

    def test_events_that_carry_no_usable_counts_are_skipped(self):
        def event(payload):
            return json.dumps({"timestamp": "2026-07-09T10:00:00Z", "type": "event_msg", "payload": payload}) + "\n"
        lines = _rollout_lines()
        lines[2:2] = [
            json.dumps({"type": "session_meta", "payload": {"session_id": "later", "id": "later"}}) + "\n",
            json.dumps({"type": "turn_context", "payload": {}}) + "\n",
            event({"type": "agent_message"}),
            event({"type": "token_count", "info": {}}),
        ]
        s = codex.parse_file(self._rollout("a.jsonl", lines))
        self.assertEqual(s["session_id"], "abc-123")
        self.assertEqual(s["totals"], {"input": 1800, "output": 250, "cache_read": 1200, "cache_write": 0})
        # cached > input cannot be split into uncached input: dropped, never negative
        bad = _rollout_lines()[:2] + [event({"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 10, "cached_input_tokens": 50, "output_tokens": 1, "total_tokens": 11}}})]
        s = codex.parse_file(self._rollout("b.jsonl", bad))
        self.assertEqual(s["totals"], {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0})

if __name__ == "__main__":
    unittest.main()
