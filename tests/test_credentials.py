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

from prism_factory import credentials, paths, worktrees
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

    def test_codex_worker_uses_private_auth_and_meters_cached_reads(self):
        from prism_factory.providers import Providers

        self.runner.providers = Providers("codex", "codex")
        self.mode = "hang"
        auth = self.tmp / "auth.json"
        auth.write_text(json.dumps({"tokens": {"access_token": "fake", "refresh_token": "private"}}))
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.tmp), CODEX_API_KEY="", OPENAI_API_KEY=""):
            attempt = self.runner.start_attempt("TASK-1")
            with mock.patch.object(self.launcher, "start", wraps=self.launcher.start) as start:
                inv = self.runner.launch(attempt["id"], "worker")
        env = start.call_args.kwargs["env"]
        self.assertNotIn("CLAUDE_CONFIG_DIR", env)
        carried = Path(env["CODEX_HOME"]) / "auth.json"
        self.assertNotIn("private", carried.read_text())
        self.assertEqual(json.loads(inv["context"])["provider"], "codex")
        (Path(inv["inbox"]) / "session.log").write_text(json.dumps({
            "type": "turn.completed", "usage": {"input_tokens": 15, "cached_input_tokens": 10, "output_tokens": 3}}))
        self.runner.shutdown_invocation(inv["id"])
        self.assertFalse(carried.exists())
        self.assertTrue(auth.exists())
        row = dict(self.store.conn.execute(
            "SELECT field, value FROM usage_fields WHERE invocation_id = ?", (inv["id"],)))
        self.assertEqual((int(row["input_tokens"]), int(row["cache_read_tokens"])), (5, 10))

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

    def carried_logins(self):
        return list(paths.state_root().rglob(credentials.FILENAME))

    def test_setup_failure_removes_the_carried_login(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        installed = []
        real_install = credentials.install

        def install(config_dir, login):
            installed.append(real_install(config_dir, login))
            return installed[-1]

        # Fails after the login is installed, before the invocation is recorded.
        with mock.patch.object(credentials, "install", side_effect=install), \
                mock.patch.object(PassThroughSandbox, "self_test", side_effect=RuntimeError("policy not enforced")):
            with self.assertRaises(Conflict) as caught:
                self.runner.launch(attempt["id"], "worker")
        self.assertEqual(caught.exception.code, "session_failed_to_start")
        self.assertEqual(len(installed), 1, "the login was carried before setup failed")
        self.assertEqual(self.carried_logins(), [])

    def test_interrupted_launch_removes_the_carried_login(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        with mock.patch.object(PassThroughSandbox, "self_test", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.runner.launch(attempt["id"], "worker")
        self.assertEqual(self.carried_logins(), [])

    def test_launcher_failure_removes_the_carried_login(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        with mock.patch.object(self.launcher, "start", side_effect=OSError("no terminal")):
            with self.assertRaises(Conflict) as caught:
                self.runner.launch(attempt["id"], "worker")
        self.assertEqual(caught.exception.code, "session_failed_to_start")
        self.assertEqual(self.inv_row(caught.exception.details["invocation_id"])["status"], "failed")
        self.assertEqual(self.carried_logins(), [])

    def test_login_is_removed_even_if_stopping_an_unrecorded_session_fails(self):
        from prism_factory import sessions
        from prism_factory.runner import Runner

        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        started = []
        real_start = self.launcher.start

        def start(*args, **kwargs):
            started.append(real_start(*args, **kwargs))
            return started[-1]

        real_event = Runner._event

        def event(runner_self, conn, kind, *args, **kwargs):
            if kind == "session.started":
                raise RuntimeError("database is locked")
            return real_event(runner_self, conn, kind, *args, **kwargs)

        try:
            with mock.patch.object(self.launcher, "start", side_effect=start), \
                    mock.patch.object(Runner, "_event", autospec=True, side_effect=event), \
                    mock.patch.object(sessions, "shutdown", side_effect=RuntimeError("kill failed")):
                with self.assertRaises(RuntimeError):
                    self.runner.launch(attempt["id"], "worker")
            self.assertEqual(self.carried_logins(), [])
        finally:
            for handle in started:
                sessions.shutdown(handle, launcher=self.launcher, grace=1.0)

    def test_restart_between_session_exit_and_deletion_removes_the_login(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        inv = self.runner.launch(attempt["id"], "worker")
        carried = Path(inv["inbox"]) / "claude-config" / credentials.FILENAME
        self.assertTrue(carried.is_file())

        class Crash(BaseException):
            pass

        # The controller dies right after the session's exit is confirmed, before deleting the login.
        with mock.patch.object(credentials, "remove", side_effect=Crash):
            with self.assertRaises(Crash):
                self.runner.shutdown_invocation(inv["id"])
        self.assertTrue(carried.is_file())
        self.assertNotEqual(self.inv_row(inv["id"])["cleanup_status"], "confirmed",
                            "the exit is not recorded as confirmed while the login still exists")
        restarted = self.make_runner()
        report = restarted.reconcile()
        self.assertIn(inv["id"], report["exited"])
        self.assertFalse(carried.exists())
        self.assertEqual(self.inv_row(inv["id"])["cleanup_status"], "confirmed")

    def test_reconcile_sweeps_logins_no_live_session_owns(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        live = self.runner.launch(attempt["id"], "worker")
        live_login = Path(live["inbox"]) / "claude-config" / credentials.FILENAME
        root = worktrees.inboxes_root(self.runner.repo)
        # A crash between installing the login and recording the invocation leaves no row.
        orphan = root / "TASK-1" / "attempt-1" / "worker" / "INV-crashed" / "claude-config"
        orphan.mkdir(parents=True)
        credentials.install(orphan, {"claudeAiOauth": {"accessToken": "a"}})
        # An older controller confirmed the exit, then died before deleting the login.
        self.runner.shutdown_invocation(live["id"])
        credentials.install(live_login.parent, {"claudeAiOauth": {"accessToken": "a"}})
        attempt2 = self.runner.start_attempt("TASK-2")
        running = self.runner.launch(attempt2["id"], "worker")
        running_login = Path(running["inbox"]) / "claude-config" / credentials.FILENAME

        from prism_factory import runner as runner_mod

        # Pin the running session as alive: proc_start is not observable on every host.
        with mock.patch.object(runner_mod.sessions, "is_owned_alive", return_value=True):
            report = self.make_runner().reconcile()
            self.assertIn(running["id"], report["still_running"])
            self.assertEqual(sorted(report["credentials_removed"]), sorted(["INV-crashed", live["id"]]))
            self.assertFalse((orphan / credentials.FILENAME).exists())
            self.assertFalse(live_login.exists())
            self.assertTrue(running_login.is_file(), "a running session keeps its login")
            self.assertNotIn("credentials_removed", self.make_runner().reconcile(), "swept once")
        self.runner.shutdown_invocation(running["id"])
        self.assertEqual(self.carried_logins(), [])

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
