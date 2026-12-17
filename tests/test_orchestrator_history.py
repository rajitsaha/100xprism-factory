"""Past orchestration is read from the agents' own transcripts, and only what Factory confirmed counts."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

from support import IsolatedTestCase, make_repo
from test_plan import ORIGIN, REPO, sample

from prism_factory import orchestrator_history as history
from prism_factory.context import Context
from prism_factory.plan import save_draft
from prism_factory.store import Store, provision_sqlite
from prism_factory import cli

CLAUDE = "9b470ce6-e87d-44bb-81ed-f1bad462363f"
CODEX = "01a27eed-ffab-72a3-9c1e-2b0c4d5e6f70"


def answer(code="retry_authorized", status="ok", **fields):
    return json.dumps({"schema_version": 1, "status": status, "code": code, "repo": REPO, **fields})


def write_jsonl(path: Path, records) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def claude_turn(tool_id, command, output, *, at="2026-12-14T09:00:00.5Z", session=CLAUDE, name="Bash", as_list=False):
    result = [{"type": "text", "text": output}] if as_list else output
    return [
        {"type": "assistant", "sessionId": session, "timestamp": at,
         "message": {"content": [{"type": "tool_use", "id": tool_id, "name": name, "input": {"command": command}}]}},
        {"type": "user", "sessionId": session, "timestamp": at,
         "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": result}]}},
    ]


class CommandLineTests(IsolatedTestCase):
    def test_finds_state_changing_factory_commands_however_the_shell_line_is_written(self):
        for line in ("100xprism-factory task retry TASK-1 --repo .",
                     "cd ~/work/shop && ~/.local/bin/100xprism-factory run EPIC-1 --max-ticks 1",
                     "for t in TASK-1 TASK-2; do 100xprism-factory task accept $t; done",
                     "100xprism-factory plan publish EPIC-1 | tail -1",
                     "echo go; (100xprism-factory cleanup EPIC-1)"):
            self.assertTrue(history.orchestrates(line), line)

    def test_ignores_help_read_only_commands_and_mentions(self):
        for line in ("100xprism-factory task retry --help", "100xprism-factory run -h | head",
                     "100xprism-factory status --repo .", "100xprism-factory task show TASK-1",
                     "100xprism-factory plan", "gh pr list --repo acme/100xprism-factory",
                     "grep -n prism-factory-run notes.md"):
            self.assertFalse(history.orchestrates(line), line)
        self.assertTrue(history.orchestrates("100xprism-factory run --help; 100xprism-factory task advance TASK-1"))


class AnswerTests(IsolatedTestCase):
    def test_reads_each_successful_answer_even_when_the_shell_cut_it_short(self):
        output = "\n".join([answer(task_id="TASK-1", message="Retry authorized; the next run starts it.")[:-20], "noise", answer("plan_published", epic_id="EPIC-1")])
        self.assertEqual([(a["code"], a.get("task_id"), a.get("epic_id")) for a in history.answers(output)],
                         [("retry_authorized", "TASK-1", None), ("plan_published", None, "EPIC-1")])
        pretty = json.dumps(json.loads(answer(task_id="TASK-2")), indent=2)
        self.assertEqual([a["task_id"] for a in history.answers(pretty)], ["TASK-2"])

    def test_failures_read_only_answers_and_broken_repos_do_not_count(self):
        for output in (answer(status="error"), answer("status"), answer("ready"), "no json here",
                       answer().replace(REPO, "github.c\n[{"), answer().replace(REPO, ""),
                       '{"schema_version": 1, "status": "ok", "code": "x"}'):
            self.assertEqual(list(history.answers(output)), [], output)

    def test_the_answer_owns_its_first_fields_not_nested_ones(self):
        nested = json.dumps({"schema_version": 1, "status": "ok", "code": "task_advanced", "repo": REPO,
                             "task_id": "TASK-1", "next": {"task_id": "TASK-9", "status": "blocked"}})
        self.assertEqual([a["task_id"] for a in history.answers(nested)], ["TASK-1"])


class TranscriptTests(IsolatedTestCase):
    def test_claude_code_bash_calls_pair_with_their_results(self):
        root = self.tmp / "claude" / "projects"
        write_jsonl(root / "-work-shop" / f"{CLAUDE}.jsonl", [
            "not json", "[1, 2]",
            *claude_turn("t1", "100xprism-factory task retry TASK-1", answer(task_id="TASK-1")),
            *claude_turn("t2", "ls", "file"),  # not Factory: never kept
            *claude_turn("t3", "100xprism-factory run EPIC-1", answer("run_stopped", epic_id="EPIC-1"), as_list=True),
            *claude_turn("t4", "100xprism-factory run EPIC-1", "x", name="Read"),
            *claude_turn("t5", "100xprism-factory run EPIC-1", "x", at="yesterday"),
            {"type": "user", "message": {"content": "plain text"}},
            {"type": "user", "message": {"content": ["odd", {"type": "tool_result", "tool_use_id": "nobody"}]}},
        ])
        write_jsonl(root / "-work-shop" / CLAUDE / "subagents" / "agent-1.jsonl",
                    claude_turn("s1", "100xprism-factory task advance TASK-2", answer("task_advanced", task_id="TASK-2"),
                                at="2026-12-14T23:59:59+00:00"))
        calls = list(history.claude_calls(root))
        self.assertEqual([(c.tool, c.session_id, c.at) for c in calls], [
            ("claude-code", CLAUDE, "2026-12-14T23:59:59.000000Z"),
            ("claude-code", CLAUDE, "2026-12-14T09:00:00.500000Z"),
            ("claude-code", CLAUDE, "2026-12-14T09:00:00.500000Z")])
        self.assertEqual([(c.repo, c.epic_id, c.task_id) for c in history.commands(calls)],
                         [(REPO, None, "TASK-2"), (REPO, None, "TASK-1"), (REPO, "EPIC-1", None)])

    def test_codex_commands_carry_the_root_session_id(self):
        root = self.tmp / "codex" / "sessions"
        command = {"type": "event_msg", "timestamp": "2026-12-15T10:00:00Z", "payload": {"type": "item_completed", "item": {
            "type": "CommandExecution", "id": "exec-1", "command": ["/bin/zsh", "-lc", "100xprism-factory task retry TASK-1"],
            "aggregated_output": answer(task_id="TASK-1"), "exit_code": 0}}}
        write_jsonl(root / "2026" / "12" / "15" / "rollout-a.jsonl", [
            {"type": "event_msg", "payload": "odd"},
            {"type": "event_msg", "timestamp": "2026-12-15T09:00:00Z", "payload": {"type": "item_completed", "item": {
                "type": "CommandExecution", "id": "exec-0", "command": "100xprism-factory run EPIC-1"}}},  # before session_meta
            {"type": "session_meta", "payload": {"id": "thread-child", "session_id": CODEX, "parent_thread_id": "p"}},
            {"type": "session_meta", "payload": {"id": "ignored"}},
            command, command,  # the same item twice is one command
            {"type": "event_msg", "timestamp": "2026-12-15T10:01:00Z", "payload": {"type": "item_completed", "item": {
                "type": "AgentMessage", "id": "m1"}}},
            {"type": "response_item", "timestamp": "2026-12-15T10:02:00Z", "payload": {
                "type": "function_call", "name": "shell", "call_id": "c1",
                "arguments": json.dumps({"command": ["bash", "-lc", "100xprism-factory plan publish EPIC-1"]})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1",
                                                  "output": {"output": answer("plan_published", epic_id="EPIC-1")}}},
            {"type": "response_item", "timestamp": "2026-12-15T10:03:00Z", "payload": {
                "type": "function_call", "name": "exec_command", "call_id": "c2",
                "arguments": json.dumps({"cmd": "100xprism-factory cleanup EPIC-1"})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c2", "output": answer("cleaned")}},
            {"type": "response_item", "timestamp": "2026-12-15T10:04:00Z", "payload": {
                "type": "function_call", "name": "shell", "call_id": "c3", "arguments": "{broken"}},
            {"type": "response_item", "timestamp": "2026-12-15T10:05:00Z", "payload": {
                "type": "function_call", "name": "shell", "call_id": "c4", "arguments": json.dumps({"command": []})}},
        ])
        calls = list(history.codex_calls(root))
        self.assertEqual([(c.session_id, c.at[:16], c.command) for c in calls], [
            (CODEX, "2026-12-15T10:00", "100xprism-factory task retry TASK-1"),
            (CODEX, "2026-12-15T10:02", "100xprism-factory plan publish EPIC-1"),
            (CODEX, "2026-12-15T10:03", "100xprism-factory cleanup EPIC-1")])
        self.assertEqual(len(list(history.commands(calls))), 3)

    def test_timestamps_without_a_zone_are_utc_and_empty_results_are_empty(self):
        root = self.tmp / "claude" / "projects"
        turn = claude_turn("t1", "100xprism-factory run EPIC-1", "", at="2026-12-14T09:00:00")
        turn[1]["message"]["content"][0]["content"] = None
        path = write_jsonl(root / "p" / f"{CLAUDE}.jsonl", turn)
        path.write_text("\n\n" + path.read_text(encoding="utf-8"), encoding="utf-8")  # blank lines are skipped
        self.assertEqual([(c.at, c.output) for c in history.claude_calls(root)], [("2026-12-14T09:00:00.000000Z", "")])

    def test_unreadable_transcripts_bad_sessions_and_default_folders(self):
        folder = self.tmp / "claude" / "projects" / "unreadable.jsonl"
        folder.mkdir(parents=True)  # a folder named like a transcript cannot be opened
        self.assertEqual(list(history.claude_calls(self.tmp / "claude" / "projects")), [])
        bad = history.Call("claude-code", "../etc", "2026-12-14T00:00:00Z", "100xprism-factory run EPIC-1", answer())
        self.assertEqual(list(history.commands([bad])), [])
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp / "cc"), "CODEX_HOME": str(self.tmp / "cx")}):
            self.assertEqual(history.default_roots(), (self.tmp / "cc" / "projects", self.tmp / "cx" / "sessions"))


class BackfillTests(IsolatedTestCase):
    """Writing against a real store; the Postgres suite reruns these unchanged."""

    def open_store(self):
        db = self.tmp / "state" / "factory.sqlite3"
        provision_sqlite(db)
        return Store(db)

    def setUp(self):
        super().setUp()
        self.store = self.open_store()
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)
        self.epic = int(self.store.conn.execute("SELECT id FROM epics WHERE epic_id = 'EPIC-1'").fetchone()[0])

    def tearDown(self):
        self.store.close()
        super().tearDown()

    def rows(self):
        return [tuple(r) for r in self.store.conn.execute(
            "SELECT epic_pk, tool, session_id, day, commands, first_at, last_at FROM orchestrator_sessions"
            " ORDER BY day, epic_pk, tool")]

    def found(self):
        c = history.Command
        return [c("claude-code", CLAUDE, "2026-12-14T09:00:00.000000Z", REPO, "EPIC-1", None),
                c("claude-code", CLAUDE, "2026-12-14T11:00:00.000000Z", REPO, None, "TASK-1"),
                c("claude-code", CLAUDE, "2026-12-14T10:00:00.000000Z", REPO, None, None),
                c("codex", CODEX, "2026-12-13T08:00:00.000000Z", REPO, None, "TASK-1"),
                c("codex", CODEX, "2026-12-13T08:00:00.000000Z", "github.com/other/repo", None, None),
                c("codex", CODEX, "2026-12-13T09:00:00.000000Z", "github.com/other/repo", None, None)]

    def test_writes_one_row_per_session_day_and_epic(self):
        result = history.backfill(self.store, self.found())
        self.assertEqual(self.rows(), [
            (self.epic, "codex", CODEX, "2026-12-13", 1, "2026-12-13T08:00:00.000000Z", "2026-12-13T08:00:00.000000Z"),
            (0, "claude-code", CLAUDE, "2026-12-14", 1, "2026-12-14T10:00:00.000000Z", "2026-12-14T10:00:00.000000Z"),
            (self.epic, "claude-code", CLAUDE, "2026-12-14", 2, "2026-12-14T09:00:00.000000Z", "2026-12-14T11:00:00.000000Z")])
        self.assertEqual((result["rows"], result["commands"], result["unattributed_commands"], result["days"]),
                         (3, 4, 1, ["2026-12-13", "2026-12-14"]))
        self.assertEqual(result["skipped"], {"unknown_repo": 2, "before_since": 0})
        self.assertEqual(result["sessions"], [{"tool": "claude-code", "session_id": CLAUDE},
                                              {"tool": "codex", "session_id": CODEX}])

    def test_rerunning_changes_nothing_and_never_moves_first_at_or_lowers_a_count(self):
        history.backfill(self.store, self.found())
        before = self.rows()
        history.backfill(self.store, self.found())
        self.assertEqual(self.rows(), before)
        with self.store.transaction() as conn:  # the live recorder counted more, and earlier, on one day
            conn.execute("UPDATE orchestrator_sessions SET commands = 9, first_at = '2026-12-14T00:00:00.000000Z'"
                         " WHERE tool = 'claude-code' AND epic_pk > 0")
        later = history.Command("claude-code", CLAUDE, "2026-12-14T23:00:00.000000Z", REPO, "EPIC-1", None)
        history.backfill(self.store, [*self.found(), later])
        row = [r for r in self.rows() if r[1] == "claude-code" and r[0] == self.epic][0]
        self.assertEqual(row[4:], (9, "2026-12-14T00:00:00.000000Z", "2026-12-14T23:00:00.000000Z"))
        history.backfill(self.store, [history.Command("codex", CODEX, f"2026-12-13T0{h}:00:00.000000Z", REPO, None, "TASK-1")
                                      for h in range(1, 5)])
        self.assertEqual([r[4] for r in self.rows() if r[1] == "codex"], [4])  # more found than stored: raised

    def test_dry_run_and_since(self):
        result = history.backfill(self.store, self.found(), since="2026-12-14", dry_run=True)
        self.assertEqual((result["rows"], result["written"], result["skipped"]["before_since"]), (2, False, 3))
        self.assertEqual(self.rows(), [])
        self.assertEqual(history.backfill(self.store, [])["rows"], 0)


class CommandTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_repo(self.tmp / "checkout")
        rc, out, _ = self.cli(["install"])
        self.assertEqual(rc, 0, out)
        self.ctx = Context()
        rc, out, _ = self.cli(["plan", "draft", "--repo", str(self.repo), "--stdin", "--confirm-repo", REPO],
                              stdin=json.dumps(sample()), ctx=self.ctx)
        self.assertEqual(rc, 0, out)
        write_jsonl(self.tmp / "cc" / "p" / f"{CLAUDE}.jsonl",
                    claude_turn("t1", "100xprism-factory task retry TASK-1", answer(task_id="TASK-1")))

    def run_backfill(self, *extra):
        return self.cli(["usage", "orchestration", "--claude-dir", str(self.tmp / "cc"),
                         "--codex-dir", str(self.tmp / "none"), *extra], ctx=self.ctx)

    def test_previews_then_records_past_orchestration(self):
        rc, out, _ = self.run_backfill("--dry-run")
        self.assertEqual((rc, out["code"], out["orchestration"]["commands"]), (0, "orchestration_previewed", 1))
        rc, out, _ = self.run_backfill("--since", "2026-12-01")
        self.assertEqual((rc, out["code"], out["orchestration"]["rows"]), (0, "orchestration_backfilled", 1))
        with cli._open_store(self.ctx) as store:
            self.assertEqual([tuple(r) for r in store.conn.execute(
                "SELECT tool, session_id, day, commands FROM orchestrator_sessions")],
                [("claude-code", CLAUDE, "2026-12-14", 1)])

    def test_a_bad_since_is_refused_and_default_folders_are_used(self):
        rc, out, _ = self.run_backfill("--since", "last week")
        self.assertEqual((rc, out["code"]), (2, "invalid_input"))
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp / "empty"), "CODEX_HOME": str(self.tmp / "empty")}):
            rc, out, _ = self.cli(["usage", "orchestration"], ctx=self.ctx)
        self.assertEqual((rc, out["orchestration"]["rows"]), (0, 0))
