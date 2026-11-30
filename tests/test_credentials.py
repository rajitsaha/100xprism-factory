"""Workers carry the orchestrator's Claude Code subscription login (access token only)."""

from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path
from unittest import mock

from support import IsolatedTestCase
from test_runner import PassThroughSandbox, RunnerTestCase

from prism_factory import credentials
from prism_factory.errors import Conflict


class LoginTests(IsolatedTestCase):
    def write_login(self, **oauth):
        path = Path(os.environ["FACTORY_CLAUDE_CREDENTIALS_FILE"])
        path.write_text(json.dumps({"claudeAiOauth": oauth, "mcpOAuth": {"x": "secret"}}))

    def test_carries_access_token_only(self):
        self.write_login(accessToken="a", refreshToken="r", refreshTokenExpiresAt=1, expiresAt=(time.time() + 7200) * 1000,
                         subscriptionType="max")
        login = credentials.session_login(min_valid_seconds=600)
        self.assertEqual(login["claudeAiOauth"]["accessToken"], "a")
        self.assertNotIn("refreshToken", json.dumps(login))
        self.assertNotIn("mcpOAuth", login)

    def test_expiring_or_missing_login_is_refused(self):
        self.write_login(accessToken="a", expiresAt=(time.time() + 60) * 1000)
        with self.assertRaises(Conflict) as caught:
            credentials.session_login(min_valid_seconds=600)
        self.assertEqual(caught.exception.code, "claude_login_expiring")
        self.write_login(refreshToken="r")
        with self.assertRaises(Conflict) as caught:
            credentials.session_login(min_valid_seconds=0)
        self.assertEqual(caught.exception.code, "claude_login_missing")
        Path(os.environ["FACTORY_CLAUDE_CREDENTIALS_FILE"]).write_text("{not json")
        with self.assertRaises(Conflict) as caught:
            credentials.session_login(min_valid_seconds=0)
        self.assertEqual(caught.exception.code, "claude_login_unreadable")

    def test_environment_auth_needs_no_carried_login(self):
        for var in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
            with self.subTest(var=var), mock.patch.dict(os.environ, {var: "x"}):
                self.assertIsNone(credentials.session_login(min_valid_seconds=0))

    def test_falls_back_to_the_config_dir_file(self):
        del os.environ["FACTORY_CLAUDE_CREDENTIALS_FILE"]
        claude = self.home / ".claude"
        claude.mkdir()
        (claude / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "f"}}))
        with mock.patch.object(credentials.sys, "platform", "linux"):
            self.assertEqual(credentials.session_login(min_valid_seconds=0)["claudeAiOauth"]["accessToken"], "f")
            (claude / ".credentials.json").unlink()
            with self.assertRaises(Conflict):
                credentials.session_login(min_valid_seconds=0)

    def test_install_is_private_and_create_only(self):
        path = credentials.install(self.tmp, {"claudeAiOauth": {"accessToken": "a"}})
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        with self.assertRaises(FileExistsError):
            credentials.install(self.tmp, {})
        self.assertTrue(credentials.remove(self.tmp))
        self.assertFalse(credentials.remove(self.tmp))


class SessionCarryTests(RunnerTestCase):
    sandbox = PassThroughSandbox()

    def test_session_gets_login_while_running_and_it_is_removed_after_exit(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        inv = self.runner.launch(attempt["id"], "worker")
        carried = Path(inv["inbox"]) / "claude-config" / ".credentials.json"
        self.assertTrue(carried.is_file())
        self.assertEqual(json.loads(carried.read_text())["claudeAiOauth"]["accessToken"], "fake-access")
        self.assertNotIn("refresh", carried.read_text())
        self.assertEqual(json.loads(inv["context"])["login"], "operator_subscription")
        self.runner.shutdown_invocation(inv["id"])
        self.assertFalse(carried.exists(), "the carried login is deleted once exit is confirmed")

    def test_expiring_login_blocks_launch_without_a_session(self):
        Path(os.environ["FACTORY_CLAUDE_CREDENTIALS_FILE"]).write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": "a", "expiresAt": (time.time() + 30) * 1000}}))
        with self.assertRaises(Conflict) as caught:
            self.runner.start_attempt("TASK-1")
        self.assertEqual(caught.exception.code, "claude_login_expiring")
        # Refused before anything changed: no attempt, no session, no inbox.
        self.assertIsNone(self.store.conn.execute("SELECT 1 FROM attempts").fetchone())
        self.assertIsNone(self.store.conn.execute("SELECT 1 FROM invocations").fetchone())
        self.assertEqual(self.task_state(), "queued")

    def test_session_command_override(self):
        import sys
        from unittest import mock

        from prism_factory.runner import Runner, session_command_override

        self.assertIsNone(session_command_override())
        with mock.patch.dict(os.environ, {"FACTORY_SESSION_COMMAND": f"{sys.executable} -c 'print(1)'"}):
            build = session_command_override()
            self.assertEqual(build(None), [sys.executable, "-c", "print(1)"])
            runner = Runner(self.store, repo="github.com/example/checkout", root=self.main, lock=self.lock)
            self.assertIs(runner.command.__class__, build.__class__)

    def test_carry_can_be_disabled(self):
        runner = self.make_runner(carry_login=False)
        self.mode = "hang"
        attempt = runner.start_attempt("TASK-1")
        inv = runner.launch(attempt["id"], "worker")
        self.assertFalse((Path(inv["inbox"]) / "claude-config" / ".credentials.json").exists())
        self.assertEqual(json.loads(inv["context"])["login"], "none")
        runner.shutdown_invocation(inv["id"])


if __name__ == "__main__":
    unittest.main()
