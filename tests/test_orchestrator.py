"""The agent session that drives Factory is recorded per day and epic, and nothing else is."""

from __future__ import annotations

import argparse
import json
import os
from unittest import mock

from support import IsolatedTestCase, make_repo
from test_plan import ORIGIN, REPO, sample

from prism_factory import cli, orchestrator
from prism_factory.context import Context
from prism_factory.plan import save_draft
from prism_factory.store import Store, provision_sqlite

CLAUDE = "9b470ce6-e87d-44bb-81ed-f1bad462363f"
CODEX = "01a27eed-ffab-72a3-9c1e-2b0c4d5e6f70"


class CallingSessionTests(IsolatedTestCase):
    def test_names_the_claude_or_codex_session_running_the_command(self):
        self.assertEqual(orchestrator.calling_session({"CLAUDE_CODE_SESSION_ID": CLAUDE}), ("claude-code", CLAUDE))
        self.assertEqual(orchestrator.calling_session({"CODEX_THREAD_ID": f" {CODEX} "}), ("codex", CODEX))
        self.assertIsNone(orchestrator.calling_session({}))
        self.assertIsNone(orchestrator.calling_session())  # the test environment clears both

    def test_factory_workers_and_odd_values_are_never_the_orchestrator(self):
        self.assertIsNone(orchestrator.calling_session({"CLAUDE_CODE_SESSION_ID": CLAUDE, "FACTORY_INVOCATION_ID": "I1"}))
        self.assertIsNone(orchestrator.calling_session({"CLAUDE_CODE_SESSION_ID": "../../etc"}))
        self.assertIsNone(orchestrator.calling_session({"CLAUDE_CODE_SESSION_ID": "x" * 200}))
        self.assertEqual(orchestrator.calling_session({"CLAUDE_CODE_SESSION_ID": "bad id", "CODEX_THREAD_ID": CODEX}),
                         ("codex", CODEX))

    def test_only_commands_that_change_factory_count(self):
        self.assertIn("task.retry", orchestrator.ORCHESTRATING)
        self.assertIn("run", orchestrator.ORCHESTRATING)
        for read_only in ("status", "dashboard", "doctor", "intake", "version", "release.status", "usage.record"):
            self.assertNotIn(read_only, orchestrator.ORCHESTRATING)


class RecordTests(IsolatedTestCase):
    """Recording against a real store; the Postgres suite reruns these unchanged."""

    def open_store(self):
        db = self.tmp / "state" / "factory.sqlite3"
        provision_sqlite(db)
        return Store(db)

    def setUp(self):
        super().setUp()
        self.store = self.open_store()
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)

    def tearDown(self):
        self.store.close()
        super().tearDown()

    def rows(self):
        return [dict(r) for r in self.store.conn.execute(
            "SELECT epic_pk, tool, session_id, day, commands, first_at, last_at FROM orchestrator_sessions"
            " ORDER BY day, epic_pk, tool")]

    def epic_pk(self):
        return int(self.store.conn.execute("SELECT id FROM epics WHERE epic_id = 'EPIC-1'").fetchone()[0])

    def test_counts_commands_per_session_day_and_epic(self):
        claude = ("claude-code", CLAUDE)
        at = "2026-12-17T10:00:00.000000Z"
        self.assertTrue(orchestrator.record(self.store, repo=REPO, epic_id="EPIC-1", session=claude, now=at))
        self.assertTrue(orchestrator.record(self.store, repo=REPO, task_id="TASK-1", session=claude,
                                            now="2026-12-17T11:30:00.000000Z"))  # same epic, through its task
        orchestrator.record(self.store, repo=REPO, epic_id="EPIC-1", session=claude, now="2026-12-18T09:00:00.000000Z")
        orchestrator.record(self.store, repo=REPO, session=("codex", CODEX), now=at)  # names no epic
        epic = self.epic_pk()
        self.assertEqual(self.rows(), [
            {"epic_pk": 0, "tool": "codex", "session_id": CODEX, "day": "2026-12-17", "commands": 1,
             "first_at": at, "last_at": at},
            {"epic_pk": epic, "tool": "claude-code", "session_id": CLAUDE, "day": "2026-12-17", "commands": 2,
             "first_at": at, "last_at": "2026-12-17T11:30:00.000000Z"},
            {"epic_pk": epic, "tool": "claude-code", "session_id": CLAUDE, "day": "2026-12-18", "commands": 1,
             "first_at": "2026-12-18T09:00:00.000000Z", "last_at": "2026-12-18T09:00:00.000000Z"},
        ])

    def test_nothing_is_written_without_a_session_or_a_known_repo(self):
        self.assertFalse(orchestrator.record(self.store, repo=REPO, epic_id="EPIC-1", session=None))
        self.assertFalse(orchestrator.record(self.store, repo="github.com/example/other", session=("codex", CODEX)))
        orchestrator.record(self.store, repo=REPO, epic_id="EPIC-99", task_id="TASK-99", session=("codex", CODEX))
        orchestrator.record(self.store, repo=REPO, epic_id="not an epic", session=("codex", CODEX))
        self.assertEqual([(r["epic_pk"], r["commands"]) for r in self.rows()], [(0, 2)])  # unknown epics: no epic


class CommandTests(IsolatedTestCase):
    """The CLI records the calling session after a state-changing command succeeds."""

    def setUp(self):
        super().setUp()
        self.repo = make_repo(self.tmp / "checkout")
        rc, out, _ = self.cli(["install"])
        self.assertEqual(rc, 0, out)
        self.ctx = Context()

    def draft(self):
        return self.cli(["plan", "draft", "--repo", str(self.repo), "--stdin", "--confirm-repo", REPO],
                        stdin=json.dumps(sample()), ctx=self.ctx)

    def recorded(self):
        with cli._open_store(self.ctx) as store:
            return [tuple(r) for r in store.conn.execute(
                "SELECT tool, session_id, commands FROM orchestrator_sessions ORDER BY tool")]

    def test_a_plan_draft_from_a_claude_session_is_recorded(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": CLAUDE}):
            rc, out, _ = self.draft()
            self.assertEqual((rc, out["code"]), (0, "draft_saved"))
            self.cli(["intake", "--repo", str(self.repo), "--stdin"], stdin="EPIC-1", ctx=self.ctx)  # read-only
        self.assertEqual(self.recorded(), [("claude-code", CLAUDE, 1)])

    def test_a_factory_worker_running_a_command_is_not_recorded(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": CLAUDE, "FACTORY_INVOCATION_ID": "I9"}):
            self.assertEqual(self.draft()[0], 0)
        self.assertEqual(self.recorded(), [])

    def test_recording_never_fails_the_command(self):
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": CODEX}), \
                mock.patch.object(orchestrator, "record", side_effect=RuntimeError("disk full")):
            rc, out, err = self.draft()
        self.assertEqual((rc, out["code"]), (0, "draft_saved"))
        self.assertIn("could not record the orchestrating session (RuntimeError)", err)

    def test_release_commands_find_the_repo_from_their_argument(self):
        self.draft()
        args = argparse.Namespace(handler="release.stage", repo=str(self.repo))
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": CODEX}):
            cli._record_orchestrator(self.ctx, args, {"epic_id": "EPIC-1"})
            cli._record_orchestrator(self.ctx, argparse.Namespace(handler="status"), {"repo": REPO})  # read-only
            cli._record_orchestrator(self.ctx, args, ["not", "an", "envelope"])
        self.assertEqual(self.recorded(), [("codex", CODEX, 1)])

    def test_without_a_database_nothing_is_recorded_and_nothing_breaks(self):
        args = argparse.Namespace(handler="task.retry", repo=str(self.repo))
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": CODEX}):
            cli._record_orchestrator(Context(state_dir=self.tmp / "nowhere"), args, {"repo": REPO})
        self.assertEqual(self.recorded(), [])
