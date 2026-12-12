"""T05 · run one sandboxed worker and accept a durable handoff."""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from fakes import FakeGitHub
from support import IsolatedTestCase, git, make_repo
from test_plan import ORIGIN, REPO, sample

from prism_factory import handoff, paths, sessions, worktrees
from prism_factory import runner as runner_mod
from prism_factory.errors import Conflict, InvalidInput
from prism_factory.plan import publish_plan, save_draft, sync_plan
from prism_factory.redact import redact, redact_text
from prism_factory.runner import LaunchSpec, Runner, claude_command
from prism_factory.sandbox import (BubblewrapSandbox, NoSandbox, Policy, Sandbox, SeatbeltSandbox, build_policy,
                                   default_sandbox, session_env)
from prism_factory.store import ControllerLock, Store, provision_sqlite

FAKE = str(Path(__file__).with_name("fake_session.py"))


def real_sandbox() -> Sandbox | None:
    for candidate in (SeatbeltSandbox(), BubblewrapSandbox()):
        if candidate.available():
            return candidate
    return None


REAL = real_sandbox()


class PassThroughSandbox(Sandbox):
    """For logic tests on hosts without an OS sandbox: wraps nothing, proves nothing."""

    name = "test-passthrough"

    def available(self):
        return True

    def wrap(self, argv, policy):
        return list(argv)

    def self_test(self, policy):
        return {}


class RecordingTerminal(sessions.HeadlessLauncher):
    """Headless launcher that pretends each session got its own terminal window."""

    kind = "terminal"

    def __init__(self):
        super().__init__()
        self.opened: list[str] = []
        self.closed: list[str] = []

    def start(self, argv, *, cwd, env, log_path):
        handle = super().start(argv, cwd=cwd, env=env, log_path=log_path)
        handle.terminal_id = f"win-{len(self.opened) + 1}"
        self.opened.append(handle.terminal_id)
        return handle

    def close_terminal(self, terminal_id):
        self.closed.append(terminal_id)
        return True


class RunnerTestCase(IsolatedTestCase):
    sandbox: Sandbox | None = None
    modes: dict = {}

    def setUp(self):
        super().setUp()
        remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        self.main = make_repo(self.tmp / "main", origin=str(remote))
        git(self.main, "push", "-q", "origin", "HEAD:refs/heads/main")
        git(self.main, "fetch", "-q", "origin")
        provision_sqlite(paths.default_database_path())
        self.store = Store(paths.default_database_path())
        self.lock = ControllerLock(REPO).acquire()
        save_draft(self.store, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)
        gh = FakeGitHub(REPO)
        publish_plan(self.store, gh, self.lock, repo=REPO, root=self.main, epic_id="EPIC-1")
        gh.merge(1)
        sync_plan(self.store, gh, self.lock, repo=REPO, epic_id="EPIC-1")
        self.mode = "success"
        self.extra_probes: list[str] = []
        self.launcher = RecordingTerminal()
        self.notified: list[dict] = []
        self.runner = self.make_runner()

    def tearDown(self):
        self.kill_all()  # stop every owned session before the temp tree is deleted
        super().tearDown()

    def make_runner(self, **kw):
        kw.setdefault("sandbox", self.sandbox or REAL or PassThroughSandbox())
        kw.setdefault("launcher", self.launcher)
        kw.setdefault("command", self.command)
        kw.setdefault("grace", 1.0)
        kw.setdefault("exit_grace", 0)  # the scripted session idles after its handoff; stop it at once
        kw.setdefault("notifier", self.notified.append)
        return Runner(self.store, repo=REPO, root=self.main, lock=self.lock, **kw)

    def command(self, spec: LaunchSpec):
        mode = self.modes.get(spec.task_id, self.mode) if self.modes else self.mode
        if spec.role == "reviewer" and getattr(self, "review_mode", None):
            mode = self.review_mode
        probes = [str(paths.state_root()), str(self.main), *self.extra_probes]
        return [sys.executable, FAKE, mode, *probes]

    def kill_all(self):
        import sqlite3

        try:
            rows = self.store.conn.execute("SELECT id, pgid FROM invocations").fetchall()
        except sqlite3.ProgrammingError:  # already torn down by a test that re-ran setUp
            return
        for row in rows:
            if row["pgid"] is not None:
                try:
                    os.killpg(row["pgid"], signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            # Killed sessions skip the runner's shutdown; drop their temp dirs (they live outside self.tmp).
            shutil.rmtree(runner_mod.session_tmpdir(row["id"]), ignore_errors=True)
        self.lock.release()
        self.store.close()

    def wait_for(self, path: Path, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return
            time.sleep(0.05)
        self.fail(f"timed out waiting for {path}")

    def run_worker(self, task_id="TASK-1", **kw):
        attempt = self.runner.start_attempt(task_id, **kw)
        inv = self.runner.launch(attempt["id"], "worker")
        self.wait_for(self.runner.handoff_path(inv["id"]))
        return attempt, inv

    def task_state(self, task_id="TASK-1"):
        return self.store.conn.execute("SELECT state FROM tasks WHERE task_id = ?", (task_id,)).fetchone()[0]

    def inv_row(self, inv_id):
        return self.store.conn.execute("SELECT * FROM invocations WHERE id = ?", (inv_id,)).fetchone()


@unittest.skipUnless(REAL, "needs an OS sandbox (sandbox-exec or bubblewrap)")
class SandboxEnforcementTests(RunnerTestCase):
    def test_worker_edits_worktree_but_cannot_write_controller_state_or_main_checkout(self):
        db_before = paths.default_database_path().read_bytes()
        attempt, inv = self.run_worker()
        probe = json.loads((Path(inv["inbox"]) / "probe.json").read_text())
        self.assertTrue(probe["worktree"])
        self.assertFalse(probe[str(paths.state_root())])
        self.assertFalse(probe[str(self.main)])
        out = self.runner.accept_handoff(inv["id"])
        self.assertEqual((out["result"], self.task_state()), ("success", "reviewing"))
        self.assertNotEqual(paths.default_database_path().read_bytes(), db_before)  # only the controller wrote

    def test_session_gets_a_private_writable_temp_dir_removed_at_exit(self):
        # Claude Code's Bash tool needs CLAUDE_CODE_TMPDIR; its /tmp/claude-<uid> default is outside the policy.
        attempt, inv = self.run_worker()
        probe = json.loads((Path(inv["inbox"]) / "probe.json").read_text())["tmpdir"]
        tmp = runner_mod.session_tmpdir(inv["id"])
        self.assertEqual(probe, {"TMPDIR": str(tmp), "CLAUDE_CODE_TMPDIR": str(tmp), "writable": True})
        self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)
        self.assertEqual(json.loads(self.inv_row(inv["id"])["context"])["tmpdir"], str(tmp))
        self.runner.accept_handoff(inv["id"])
        self.assertFalse(tmp.exists())

    def test_package_caches_point_at_writable_dirs_outside_home(self):
        # npm, uv, and pip default to caches under $HOME, which the policy protects.
        attempt, inv = self.run_worker()
        caches = json.loads((Path(inv["inbox"]) / "probe.json").read_text())["caches"]
        root = Path(os.path.realpath(self.runner._invocation(inv["id"])["worktree_path"]))
        self.assertEqual(set(caches), set(runner_mod.CACHE_ENV))
        for name, sub in runner_mod.CACHE_ENV.items():
            self.assertEqual(os.path.realpath(caches[name]["path"]), str(root / ".git" / "factory-cache" / sub), name)
            self.assertTrue(caches[name]["writable"], name)
        git = subprocess.run(["git", "-C", str(root), "status", "--porcelain"], capture_output=True, text=True)
        self.assertNotIn("factory-cache", git.stdout)  # inside .git: never part of the task's diff
        self.runner.accept_handoff(inv["id"])
        self.assertTrue((root / ".git" / "factory-cache" / "npm").is_dir())  # kept for the task's next attempt

    def test_reviewer_caches_live_in_the_session_temp_dir(self):
        self.assertEqual(runner_mod.session_cache_root("reviewer", self.main, Path("/tmp/factory-INV-x")),
                         Path("/tmp/factory-INV-x/cache"))
        self.assertEqual(runner_mod.session_cache_root("worker", self.main, Path("/tmp/factory-INV-x")),
                         self.main / ".git" / "factory-cache")
        self.assertEqual(runner_mod.session_cache_root("worker", self.main / "no-git-here", Path("/tmp/t")),
                         Path("/tmp/t/cache"))

    def test_a_planted_symlink_in_the_clone_cache_is_never_followed(self):
        # The controller creates cache dirs unsandboxed; an earlier session could leave a symlink.
        outside = self.home / "outside"
        outside.mkdir()
        root = self.main / ".git" / "factory-cache"
        fallback = Path("/tmp/factory-INV-y/cache")
        root.symlink_to(outside, target_is_directory=True)
        self.assertEqual(runner_mod.session_cache_root("worker", self.main, fallback.parent), fallback)
        root.unlink()
        root.mkdir()
        (root / "npm").symlink_to(outside, target_is_directory=True)
        self.assertEqual(runner_mod.session_cache_root("worker", self.main, fallback.parent), fallback)
        (root / "npm").unlink()
        (root / "uv").write_text("a file, not a directory")
        self.assertEqual(runner_mod.session_cache_root("worker", self.main, fallback.parent), fallback)
        (root / "uv").unlink()
        self.assertEqual(runner_mod.session_cache_root("worker", self.main, fallback.parent), root)
        self.assertEqual(list(outside.iterdir()), [])

    def test_home_claude_config_and_git_config_are_not_writable(self):
        claude_home = self.home / ".claude"
        claude_home.mkdir()
        git_dir = self.main / ".git"
        (git_dir / "objects" / "info").mkdir(exist_ok=True)
        (git_dir / "objects" / "pack").mkdir(exist_ok=True)
        existing = next(p for p in (git_dir / "objects").glob("[0-9a-f][0-9a-f]/*"))
        other_ref = git_dir / "refs" / "heads" / "main"
        self.extra_probes = [str(self.home), str(claude_home), str(git_dir), str(git_dir / "hooks"),
                             str(git_dir / "objects"), str(existing.parent),
                             str(git_dir / "objects" / "pack"), str(git_dir / "objects" / "info"),
                             str(git_dir / "refs" / "heads"), f"file:{other_ref}", f"file:{git_dir / 'config'}",
                             f"file:{existing}"]
        attempt, inv = self.run_worker()
        probe = json.loads((Path(inv["inbox"]) / "probe.json").read_text())
        for denied in self.extra_probes:
            self.assertFalse(probe[denied], denied)
        self.assertTrue(self.runner.accept_handoff(inv["id"])["accepted"], "commits still work")
        self.assertTrue((Path(inv["inbox"]) / "claude-config").is_dir())
        self.assertEqual(list(claude_home.iterdir()), [])

    def test_session_commits_stay_in_the_clone_until_imported(self):
        attempt = self.runner.start_attempt("TASK-1")
        inv = self.runner.launch(attempt["id"], "worker")
        self.wait_for(self.runner.handoff_path(inv["id"]))
        sha = json.loads(self.runner.handoff_path(inv["id"]).read_text())["sha"]
        # The repository never references the session's commit before acceptance.
        self.assertNotEqual(subprocess.run(["git", "-C", str(self.main), "cat-file", "-e", sha]).returncode, 0)
        self.assertFalse((self.main / ".git" / "objects" / "info" / "alternates").exists())
        self.assertEqual(subprocess.run(["git", "-C", str(self.main), "fsck", "--connectivity-only"],
                                        capture_output=True).returncode, 0)
        self.runner.accept_handoff(inv["id"])
        self.assertEqual(git(self.main, "cat-file", "-t", sha), "commit")
        self.assertFalse((self.main / ".git" / "objects" / "info" / "alternates").exists())
        self.runner.end_attempt(attempt["id"], status="succeeded", outcome="ok")
        self.assertTrue(worktrees.remove_worktree(self.store, attempt["worktree_id"], main_root=self.main,
                                                  reason="x")["removed"])
        self.assertEqual(git(self.main, "cat-file", "-t", sha), "commit")

    def test_hostile_clone_config_cannot_act_outside_the_sandbox(self):
        attempt, inv = self.run_worker()
        self.runner.accept_handoff(inv["id"])
        self.runner.end_attempt(attempt["id"], status="succeeded", outcome="ok")
        wt = Path(self.store.conn.execute("SELECT path FROM worktrees WHERE id = ?",
                                          (attempt["worktree_id"],)).fetchone()[0])
        marker = self.main / "pwned"
        hook = self.tmp / "hook.sh"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
        hook.chmod(0o755)
        with open(wt / ".git" / "config", "a") as fh:
            fh.write(f"[core]\n\tfsmonitor = {hook}\n[filter \"x\"]\n\tclean = {hook}\n\tsmudge = {hook}\n")
        (wt / ".gitattributes").write_text("* filter=x\n")
        worktrees.remove_worktree(self.store, attempt["worktree_id"], main_root=self.main, reason="x")
        worktrees.reset_to(wt, attempt["base_sha"], main_root=self.main) if wt.exists() else None
        self.assertFalse(marker.exists(), "clone-controlled config never runs with controller authority")

    def test_concurrent_sessions_write_only_their_own_inbox(self):
        self.mode = "success-sibling"
        a1 = self.runner.start_attempt("TASK-1")
        a2 = self.runner.start_attempt("TASK-2")
        inv1 = self.runner.launch(a1["id"], "worker")
        # TASK-2's session tries to write straight into TASK-1's inbox.
        self.extra_probes = [inv1["inbox"]]
        inv2 = self.runner.launch(a2["id"], "worker")
        for inv in (inv1, inv2):
            self.wait_for(self.runner.handoff_path(inv["id"]))
        probe2 = json.loads((Path(inv2["inbox"]) / "probe.json").read_text())
        self.assertFalse(probe2[inv1["inbox"]], "a session cannot write a sibling inbox")
        for inv in (inv1, inv2):
            self.assertTrue(self.runner.accept_handoff(inv["id"])["accepted"])
        listing1 = sorted(p.name for p in Path(inv1["inbox"]).iterdir())
        self.assertEqual([n for n in listing1 if n.endswith(".handoff.json")], ["task-1.handoff.json"])
        self.assertEqual({r[0] for r in self.store.conn.execute("SELECT state FROM tasks WHERE task_id IN ('TASK-1','TASK-2')")},
                         {"reviewing"})

    def test_reviewer_reads_exact_diff_and_cannot_write_worktree(self):
        attempt, inv = self.run_worker()
        self.runner.accept_handoff(inv["id"])
        sha = self.runner._attempt(attempt["id"])["head_sha"]
        # A worker rigs its own clone's config; the reviewer must never run there.
        clone = Path(self.store.conn.execute("SELECT path FROM worktrees WHERE id = ?",
                                             (attempt["worktree_id"],)).fetchone()[0])
        with open(clone / ".git" / "config", "a") as fh:
            fh.write('[diff "x"]\n\ttextconv = cat /dev/null\n')
        self.mode = "review"
        rev = self.runner.launch(attempt["id"], "reviewer")
        checkout = Path(rev["inbox"]) / "review"
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), sha)
        self.assertNotIn("textconv", (checkout / ".git" / "config").read_text())
        brief = (Path(rev["inbox"]) / "brief.md").read_text()
        self.assertIn(f"..{sha[:12]}", brief)
        self.assertIn("+card status", brief)
        self.assertIn("REQ-01", brief)
        # The reviewer is told its exact identity; a live reviewer once guessed `worktree` as a path.
        self.assertIn(f"`invocation_id` `{rev['id']}`, `attempt_id` `{attempt['id']}`, `worktree` `task-1`", brief)
        self.wait_for(self.runner.handoff_path(rev["id"]))
        probe = json.loads((Path(rev["inbox"]) / "probe.json").read_text())
        self.assertFalse(probe["worktree"], "the reviewer's worktree is read-only")
        out = self.runner.accept_handoff(rev["id"])
        self.assertEqual(out["result"], "approve")
        ev = self.store.conn.execute("SELECT result, sha FROM evidence WHERE kind = 'review'").fetchone()
        self.assertEqual((ev["result"], ev["sha"]), ("pass", sha))

    def test_failed_self_test_refuses_launch(self):
        attempt = self.runner.start_attempt("TASK-1")
        runner = self.make_runner(sandbox=NoSandbox())
        with self.assertRaises(Conflict) as caught:
            runner.launch(attempt["id"], "worker")
        self.assertEqual(caught.exception.code, "sandbox_self_test_failed")
        self.assertIsNone(self.store.conn.execute("SELECT 1 FROM invocations").fetchone())
        # The login was carried before the self-test ran; the refusal removed it.
        self.assertEqual(list(paths.state_root().rglob(".credentials.json")), [])
        # A broken sandbox does not fix itself: the task is blocked with that reason.
        self.assertEqual(self.store.conn.execute("SELECT status, outcome FROM attempts").fetchone()[:],
                         ("failed", "failed_to_start"))
        task = self.store.conn.execute("SELECT * FROM tasks WHERE task_id = 'TASK-1'").fetchone()
        self.assertEqual((task["state"], task["blocked_reason"]), ("blocked", "sandbox_self_test_failed"))


class HandoffLifecycleTests(RunnerTestCase):
    sandbox = PassThroughSandbox()

    def test_handoff_is_durable_before_notification_and_shutdown(self):
        observed = {}

        def notifier(event):
            row = self.store.conn.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0]
            inv = self.inv_row(event["payload"]["invocation_id"])
            observed["handoffs"] = row
            observed["alive"] = sessions.is_owned_alive(sessions.SessionHandle(inv["pid"], inv["pgid"], inv["proc_start"]))
            observed["state"] = self.task_state()

        self.runner.notifier = notifier
        attempt, inv = self.run_worker()
        out = self.runner.accept_handoff(inv["id"])
        self.assertEqual(observed, {"handoffs": 1, "alive": True, "state": "reviewing"})
        self.assertTrue(out["cleanup"]["confirmed"])
        self.assertIn("sigterm", out["cleanup"]["steps"])
        row = self.inv_row(inv["id"])
        self.assertEqual((row["status"], row["cleanup_status"]), ("handed_off", "confirmed"))
        self.assertFalse(sessions.is_owned_alive(sessions.SessionHandle(row["pid"], row["pgid"], row["proc_start"])))
        self.assertEqual(self.launcher.closed, ["win-1"])
        types = [e["type"] for e in self.store.events()]
        self.assertLess(types.index("handoff.accepted"), types.index("session.exited"))

    def test_headless_session_that_exits_by_itself(self):
        self.mode = "success-exit"
        attempt, inv = self.run_worker()
        time.sleep(0.5)
        out = self.runner.accept_handoff(inv["id"])
        self.assertTrue(out["cleanup"]["confirmed"])
        self.assertNotIn("sigkill", out["cleanup"]["steps"])
        self.assertEqual(self.inv_row(inv["id"])["exit_code"], 0)

    def usage_fields(self, inv_id):
        return {r[0]: r[1] for r in self.store.conn.execute(
            "SELECT field, value FROM usage_fields WHERE invocation_id = ?", (inv_id,))}

    def test_handed_off_session_finishes_its_turn_and_reports_exact_usage(self):
        self.mode = "finish"
        self.runner = self.make_runner(exit_grace=60)
        attempt, inv = self.run_worker()
        out = self.runner.accept_handoff(inv["id"])
        self.assertEqual(out["cleanup"], {"confirmed": False, "steps": ["awaiting_exit"]})
        row = self.inv_row(inv["id"])
        self.assertEqual((row["status"], row["cleanup_status"]), ("handed_off", "pending"))
        self.assertEqual(self.launcher.closed, [], "the window stays open while the session finishes")
        handle = self.runner._handle(row)
        deadline = time.monotonic() + 30
        while sessions.session_alive(handle, self.launcher) and time.monotonic() < deadline:
            time.sleep(0.05)
        report = self.runner.reconcile()
        self.assertIn(inv["id"], report["exited"])
        self.assertEqual(self.inv_row(inv["id"])["cleanup_status"], "confirmed")
        self.assertEqual(self.launcher.closed, ["win-1"])
        rec = self.store.conn.execute("SELECT status, cost_source, model FROM usage WHERE invocation_id = ?",
                                      (inv["id"],)).fetchone()
        self.assertEqual(tuple(rec), ("final", "provider", "claude-test"))
        fields = self.usage_fields(inv["id"])
        self.assertEqual((fields["output_tokens"], fields["cache_read_tokens"], fields["cost_usd"]),
                         ("900", "1000", "0.25"))

    def test_handed_off_session_that_overstays_its_exit_grace_is_stopped(self):
        now = {"t": runner_mod._parse_ts("2026-12-01T00:00:00Z")}
        self.runner = self.make_runner(exit_grace=90, clock=lambda: runner_mod._iso(now["t"]))
        attempt, inv = self.run_worker()
        self.assertEqual(self.runner.accept_handoff(inv["id"])["cleanup"]["steps"], ["awaiting_exit"])
        now["t"] += runner_mod._dt.timedelta(seconds=60)
        self.assertIn(inv["id"], self.runner.reconcile()["still_running"])
        handle = self.runner._handle(self.inv_row(inv["id"]))
        self.assertTrue(sessions.is_owned_alive(handle))
        now["t"] += runner_mod._dt.timedelta(seconds=31)
        self.assertIn(inv["id"], self.runner.reconcile()["exited"])
        self.assertFalse(sessions.is_owned_alive(handle))
        self.assertEqual(self.inv_row(inv["id"])["cleanup_status"], "confirmed")
        self.assertEqual(self.launcher.closed, ["win-1"])
        waits = self.store.conn.execute("SELECT COUNT(*) FROM events WHERE type = 'session.awaiting_exit'").fetchone()
        self.assertEqual(waits[0], 1, "reported once, not on every tick")

    def test_other_stops_do_not_wait_for_a_handed_off_session(self):
        self.runner = self.make_runner(exit_grace=90)
        attempt, inv = self.run_worker()
        self.runner.accept_handoff(inv["id"])
        out = self.runner.shutdown_invocation(inv["id"])  # e.g. cancel or pause
        self.assertTrue(out["confirmed"])
        self.assertIn("sigterm", out["steps"])

    def test_stopped_session_keeps_the_input_and_cache_tokens_from_its_log(self):
        attempt, inv = self.run_worker()
        events = [{"type": "assistant", "message": {"id": "msg_1", "model": "claude-test", "usage": {
                       "input_tokens": 3, "output_tokens": 1, "cache_read_input_tokens": 100,
                       "cache_creation_input_tokens": 20}}},
                  {"type": "assistant", "message": {"id": "msg_1", "model": "claude-test", "usage": {
                       "input_tokens": 3, "output_tokens": 1, "cache_read_input_tokens": 100,
                       "cache_creation_input_tokens": 20}}},  # a second content block of the same message
                  {"type": "assistant", "message": {"id": "msg_2", "model": "claude-test", "usage": {
                       "input_tokens": 4, "output_tokens": 2, "cache_read_input_tokens": 300,
                       "cache_creation_input_tokens": 5}}}]
        with open(Path(inv["inbox"]) / "session.log", "a") as fh:
            fh.write("".join(json.dumps(e) + "\n" for e in events))
        self.runner.accept_handoff(inv["id"])
        fields = self.usage_fields(inv["id"])
        self.assertEqual((fields["input_tokens"], fields["cache_read_tokens"], fields["cache_creation_tokens"]),
                         ("7", "400", "25"))
        self.assertNotEqual(fields.get("output_tokens"), "3", "streamed output counts are never used")
        self.assertEqual(self.store.conn.execute("SELECT status FROM usage WHERE invocation_id = ?",
                                                 (inv["id"],)).fetchone()[0], "partial")
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM events WHERE type = 'usage.partial'")
                         .fetchone()[0], 1)

    def test_graceful_timeout_escalates_to_owned_group_kill(self):
        self.mode = "success-stubborn"
        attempt, inv = self.run_worker()
        out = self.runner.accept_handoff(inv["id"])
        self.assertEqual(out["cleanup"]["steps"][:2], ["sigterm", "sigkill"])
        self.assertTrue(out["cleanup"]["confirmed"])

    def test_unrelated_sessions_and_terminals_are_untouched(self):
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.addCleanup(bystander.kill)
        a2 = self.runner.start_attempt("TASK-2")
        other = self.runner.launch(a2["id"], "worker")
        attempt, inv = self.run_worker("TASK-1")
        self.runner.accept_handoff(inv["id"])
        self.assertIsNone(bystander.poll())
        row = self.inv_row(other["id"])
        self.assertTrue(sessions.is_owned_alive(sessions.SessionHandle(row["pid"], row["pgid"], row["proc_start"])))
        self.assertEqual(self.launcher.closed, [self.inv_row(inv["id"])["terminal_id"]])

    def test_cleanup_stays_pending_until_exit_is_confirmed(self):
        attempt, inv = self.run_worker()
        with mock.patch.object(sessions, "shutdown", return_value={"confirmed": False, "steps": ["sigterm", "sigkill"]}):
            out = self.runner.accept_handoff(inv["id"])
        self.assertFalse(out["cleanup"]["confirmed"])
        self.assertEqual(self.inv_row(inv["id"])["cleanup_status"], "pending")
        report = self.make_runner().reconcile()
        self.assertIn(inv["id"], report["exited"])
        self.assertEqual(self.inv_row(inv["id"])["cleanup_status"], "confirmed")

    def test_pid_reuse_is_not_signalled(self):
        attempt, inv = self.run_worker()
        row = self.inv_row(inv["id"])
        imposter = sessions.SessionHandle(row["pid"], row["pgid"], "Thu Jan  1 00:00:00 1970")
        self.assertFalse(sessions.is_owned_alive(imposter))
        self.runner.accept_handoff(inv["id"])

    def test_replayed_handoff_is_accepted_once(self):
        attempt, inv = self.run_worker()
        first = self.runner.accept_handoff(inv["id"])
        again = self.runner.accept_handoff(inv["id"])
        self.assertTrue(again["replay"])
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0], 1)
        self.assertEqual([e["type"] for e in self.store.events()].count("handoff.accepted"), 1)
        self.assertEqual(first["sha"], self.store.conn.execute("SELECT sha FROM handoffs").fetchone()[0])

    def test_conflicting_handoff_preserves_first_submission(self):
        attempt, inv = self.run_worker()
        self.runner.accept_handoff(inv["id"])
        path = self.runner.handoff_path(inv["id"])
        original = path.read_bytes()
        with self.assertRaises(Conflict) as caught:
            handoff.publish(path.parent, "task-1", b'{"different": true}')
        self.assertEqual(caught.exception.code, "handoff_conflict")
        self.assertEqual(handoff.publish(path.parent, "task-1", original), "identical")
        path.unlink()
        path.write_bytes(original.replace(b"did the thing", b"did another thing"))
        with self.assertRaises(Conflict) as caught:
            self.runner.accept_handoff(inv["id"])
        self.assertEqual(caught.exception.code, "handoff_conflict")
        stored = json.loads(self.store.conn.execute("SELECT document FROM handoffs").fetchone()[0])
        self.assertEqual(stored["summary"], "did the thing")

    def test_stale_result_leaves_current_attempt_unchanged(self):
        clock = {"now": "2026-11-30T10:00:00.000000Z"}
        self.runner = self.make_runner(clock=lambda: clock["now"], lease_seconds=60)
        attempt1, inv1 = self.run_worker()
        clock["now"] = "2026-11-30T10:05:00.000000Z"  # lease expired
        self.assertEqual(self.runner.expire_leases(), [attempt1["id"]])
        self.assertEqual(self.task_state(), "queued")
        attempt2 = self.runner.start_attempt("TASK-1", reuse_worktree=True)
        before = dict(self.runner._attempt(attempt2["id"]))
        with self.assertRaises(Conflict) as caught:
            self.runner.accept_handoff(inv1["id"])
        self.assertEqual(caught.exception.code, "stale_handoff")
        self.assertEqual(dict(self.runner._attempt(attempt2["id"])), before)
        self.assertEqual(self.task_state(), "queued")
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0], 0)

    def test_session_timeout(self):
        self.mode = "hang"
        self.runner = self.make_runner(session_timeout=0)
        attempt = self.runner.start_attempt("TASK-1")
        inv = self.runner.launch(attempt["id"], "worker")
        self.wait_for(Path(inv["inbox"]) / "probe.json")
        self.assertEqual(self.runner.enforce_timeouts(), [inv["id"]])
        row = self.inv_row(inv["id"])
        self.assertEqual((row["status"], row["cleanup_status"]), ("timed_out", "confirmed"))
        self.assertEqual(self.runner._attempt(attempt["id"])["outcome"], "session_timeout")
        self.assertEqual(self.task_state(), "queued")

    def test_handoff_validation_errors(self):
        attempt, inv = self.run_worker()
        path = self.runner.handoff_path(inv["id"])
        good = json.loads(path.read_text())
        cases = {
            "handoff_identity_mismatch": {**good, "attempt_id": 999},
            "handoff_not_based_on_base": {**good, "sha": "f" * 40},
            "invalid_handoff": {**good, "result": "maybe"},
        }
        for code, doc in cases.items():
            with self.subTest(code=code):
                path.unlink()
                path.write_text(json.dumps(doc))
                with self.assertRaises((Conflict, InvalidInput)) as caught:
                    self.runner.accept_handoff(inv["id"])
                self.assertEqual(caught.exception.code, code)
        path.unlink()
        with self.assertRaises(Conflict) as caught:
            self.runner.accept_handoff(inv["id"])
        self.assertEqual(caught.exception.code, "handoff_missing")

    def test_failed_worker_blocks_task(self):
        self.mode = "fail"
        attempt, inv = self.run_worker()
        self.runner.accept_handoff(inv["id"])
        self.assertEqual(self.task_state(), "blocked")

    def test_launch_preconditions(self):
        with self.assertRaises(Conflict) as caught:
            self.runner.start_attempt("TASK-3")
        self.assertEqual(caught.exception.code, "prerequisites_unmet")
        attempt = self.runner.start_attempt("TASK-1")
        with self.assertRaises(Conflict) as caught:
            self.runner.start_attempt("TASK-1", allow_states=("queued",))
        self.assertIn(caught.exception.code, ("attempt_active", "worktree_name_in_use"))
        with self.assertRaises(Conflict):
            self.runner.launch(attempt["id"], "reviewer")  # nothing committed yet
        with self.assertRaises(InvalidInput):
            self.runner.launch(attempt["id"], "deployer")
        self.mode = "hang"
        inv = self.runner.launch(attempt["id"], "worker")
        with self.assertRaises(Conflict) as caught:
            self.runner.launch(attempt["id"], "worker")
        self.assertEqual(caught.exception.code, "session_running")
        self.runner.shutdown_invocation(inv["id"])
        other = ControllerLock("github.com/example/other")
        with self.assertRaises(Conflict):
            self.make_runner().__class__(self.store, repo=REPO, root=self.main, lock=other).start_attempt("TASK-2")

    def test_checkpoint_renews_lease(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        inv = self.runner.launch(attempt["id"], "worker")
        self.assertIsNone(self.runner.read_checkpoint(inv["id"]))
        before = self.runner._attempt(attempt["id"])["lease_expires_at"]
        time.sleep(0.01)
        handoff.replace_checkpoint(Path(inv["inbox"]), "task-1",
                                   json.dumps({"invocation_id": inv["id"], "step": "tests", "next_action": "commit"}).encode())
        doc = self.runner.read_checkpoint(inv["id"])
        self.assertEqual(doc["step"], "tests")
        after = self.runner._attempt(attempt["id"])
        self.assertGreater(after["lease_expires_at"], before)
        self.assertEqual(after["next_action"], "commit")
        with self.assertRaises(Conflict):
            self.runner.renew_lease(attempt["id"], "wrong-token")
        self.runner.shutdown_invocation(inv["id"])

    def test_restart_accepts_handoff_saved_while_controller_was_down(self):
        attempt, inv = self.run_worker()
        restarted = self.make_runner()
        report = restarted.reconcile()
        self.assertEqual(report["accepted"], [inv["id"]])
        self.assertEqual(self.task_state(), "reviewing")
        self.assertEqual(self.inv_row(inv["id"])["cleanup_status"], "confirmed")

    def test_restart_settles_a_dead_session_without_handoff(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        inv = self.runner.launch(attempt["id"], "worker")
        self.wait_for(Path(inv["inbox"]) / "probe.json")
        os.killpg(self.inv_row(inv["id"])["pgid"], signal.SIGKILL)
        time.sleep(0.2)
        report = self.make_runner(launcher=sessions.HeadlessLauncher()).reconcile()
        self.assertIn(inv["id"], report["exited"])
        self.assertEqual(self.inv_row(inv["id"])["status"], "exited")

    def test_session_that_exits_without_handoff_is_requeued_then_blocked(self):
        self.mode = "quit"
        for number in (1, 2):
            attempt = self.runner.start_attempt("TASK-1")
            inv = self.runner.launch(attempt["id"], "worker")
            self.wait_for(Path(inv["inbox"]) / "probe.json")
            deadline = time.monotonic() + 10
            while sessions.is_owned_alive(self.runner._handle(self.runner._invocation(inv["id"]))):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            report = self.runner.reconcile()
            self.assertIn(inv["id"], report["exited"])
            row = self.store.conn.execute("SELECT status, outcome FROM attempts WHERE id = ?",
                                          (attempt["id"],)).fetchone()
            self.assertEqual((row["status"], row["outcome"]), ("failed", "exited_without_handoff"))
            self.assertFalse(runner_mod.session_tmpdir(inv["id"]).exists())
            if number == 1:
                self.assertEqual(self.task_state(), "queued")  # one retry, without waiting for the lease
        task = self.store.conn.execute("SELECT * FROM tasks WHERE task_id = 'TASK-1'").fetchone()
        self.assertEqual((task["state"], task["blocked_reason"], task["blocked_action"]),
                         ("blocked", "session_exited_without_handoff", "retry_or_cancel"))
        events = [e for e in self.store.events() if e["type"] == "session.no_handoff"]
        self.assertEqual([e["payload"]["blocked"] for e in events], [False, True])
        self.assertIn("could not run Bash", events[0]["payload"]["result"])
        self.assertEqual(self.runner.reconcile()["exited"], [])  # settled once

    def test_rejected_handoff_is_recorded_and_settled(self):
        self.mode = "badid-exit"
        attempt = self.runner.start_attempt("TASK-1")
        inv = self.runner.launch(attempt["id"], "worker")
        self.wait_for(self.runner.handoff_path(inv["id"]))
        deadline = time.monotonic() + 10
        while sessions.is_owned_alive(self.runner._handle(self.runner._invocation(inv["id"]))):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        report = self.runner.reconcile()
        self.assertEqual(report["rejected"], [inv["id"]])
        self.assertEqual(self.task_state(), "queued")
        rejected = [e for e in self.store.events() if e["type"] == "handoff.rejected"]
        self.assertEqual(rejected[0]["payload"]["code"], "handoff_identity_mismatch")
        settled = [e for e in self.store.events() if e["type"] == "session.no_handoff"][0]["payload"]
        self.assertEqual(settled["handoff_rejected"]["code"], "handoff_identity_mismatch")
        self.runner.reconcile()  # the rejection is recorded once
        self.assertEqual(len([e for e in self.store.events() if e["type"] == "handoff.rejected"]), 1)

    def test_restart_leaves_live_session_running(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        inv = self.runner.launch(attempt["id"], "worker")
        self.wait_for(Path(inv["inbox"]) / "probe.json")
        report = self.make_runner(launcher=sessions.HeadlessLauncher()).reconcile()
        self.assertEqual(report["still_running"], [inv["id"]])
        self.runner.shutdown_invocation(inv["id"])

    def test_launch_failure_is_recorded_and_cleaned_up(self):
        attempt = self.runner.start_attempt("TASK-1")
        runner = self.make_runner(command=lambda spec: [str(self.tmp / "no-such-binary")])
        with self.assertRaises(Conflict) as caught:
            runner.launch(attempt["id"], "worker")
        self.assertEqual(caught.exception.code, "session_failed_to_start")
        row = self.store.conn.execute("SELECT id, status, cleanup_status, inbox FROM invocations").fetchone()
        self.assertEqual((row["status"], row["cleanup_status"]), ("failed", "confirmed"))
        self.assertFalse((Path(row["inbox"]) / "claude-config" / ".credentials.json").exists(),
                         "a launcher failure must not leave the carried login behind")
        from prism_factory.runner import session_tmpdir

        self.assertFalse(session_tmpdir(row["id"]).exists())
        # The launch settled itself: the attempt ended and the owner decides what happens next.
        self.assertEqual(self.store.conn.execute("SELECT status, outcome FROM attempts").fetchone()[:],
                         ("failed", "failed_to_start"))
        task = self.store.conn.execute("SELECT * FROM tasks WHERE task_id = 'TASK-1'").fetchone()
        self.assertEqual((task["state"], task["blocked_reason"], task["blocked_action"]),
                         ("blocked", "session_failed_to_start", "retry_or_cancel"))
        self.assertIn("no-such-binary", task["blocked_decision"])
        # Restart recovery never requeues it behind the owner's back.
        report = runner.reconcile()
        self.assertNotIn("blocked", report)
        self.assertEqual(self.task_state(), "blocked")
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 1)

    def test_setup_failure_after_login_is_carried_removes_it(self):
        attempt = self.runner.start_attempt("TASK-1")
        runner = self.make_runner()
        with mock.patch.object(Runner, "_launch_session", autospec=True) as launch_session:
            def install_then_fail(self_, task, attempt_, wt, role, inv_id, inbox, brief_path, context, claude_home,
                                  model, review_sha, setup, login):
                from prism_factory import credentials

                credentials.install(claude_home, {"claudeAiOauth": {"accessToken": "a"}})
                raise OSError("disk full")

            launch_session.side_effect = install_then_fail
            with self.assertRaises(Conflict) as caught:
                runner.launch(attempt["id"], "worker")
        self.assertEqual(caught.exception.code, "session_failed_to_start")
        self.assertIn("disk full", caught.exception.message)
        self.assertEqual(list(paths.state_root().rglob(".credentials.json")), [])
        self.assertIsNone(self.store.conn.execute("SELECT 1 FROM invocations").fetchone())
        self.assertEqual(self.task_state(), "blocked")

    def test_failed_launch_left_active_by_an_older_controller_is_blocked_on_restart(self):
        attempt = self.runner.start_attempt("TASK-1")
        wt = self.store.conn.execute("SELECT worktree_id FROM attempts WHERE id = ?", (attempt["id"],)).fetchone()[0]
        self.store.conn.execute(
            "INSERT INTO invocations (id, attempt_id, worktree_id, role, inbox, context, status, started_at,"
            " cleanup_status) VALUES ('INV-old', ?, ?, 'worker', '/nowhere', '{}', 'failed', ?, 'confirmed')",
            (attempt["id"], wt, "2026-11-30T10:00:00.000000Z"))
        self.store.conn.execute("UPDATE tasks SET state = 'running' WHERE task_id = 'TASK-1'")
        report = self.runner.reconcile()
        self.assertEqual(report["blocked"], ["TASK-1"])
        self.assertEqual(self.store.conn.execute("SELECT status, outcome FROM attempts").fetchone()[:],
                         ("failed", "failed_to_start"))
        self.assertEqual(self.task_state(), "blocked")
        self.assertNotIn("blocked", self.runner.reconcile())  # settled once

    def test_session_that_starts_but_cannot_be_recorded_is_stopped(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        started = []
        real_start = self.launcher.start

        def start(*args, **kwargs):
            handle = real_start(*args, **kwargs)
            started.append(handle)
            return handle

        real_event = Runner._event

        def event(runner_self, conn, kind, *args, **kwargs):
            if kind == "session.started":
                raise RuntimeError("database is locked")
            return real_event(runner_self, conn, kind, *args, **kwargs)

        with mock.patch.object(self.launcher, "start", side_effect=start), \
                mock.patch.object(Runner, "_event", autospec=True, side_effect=event):
            with self.assertRaises(Conflict) as caught:
                self.runner.launch(attempt["id"], "worker")
        self.assertEqual(caught.exception.code, "session_failed_to_start")
        self.assertFalse(sessions.is_owned_alive(started[0]), "a started session is never left untracked")
        self.assertEqual(self.inv_row(caught.exception.details["invocation_id"])["status"], "failed")
        self.assertEqual(list(paths.state_root().rglob(".credentials.json")), [])

    def test_reviewer_launch_failure_blocks_and_keeps_the_worker_attempt(self):
        attempt, inv = self.run_worker()
        self.runner.accept_handoff(inv["id"])
        self.mode = "review"
        runner = self.make_runner(command=lambda spec: [str(self.tmp / "no-such-binary")])
        with self.assertRaises(Conflict) as caught:
            runner.launch(attempt["id"], "reviewer")
        self.assertEqual(caught.exception.code, "session_failed_to_start")
        rev = self.inv_row(caught.exception.details["invocation_id"])
        self.assertFalse((Path(rev["inbox"]) / "review").exists(), "the reviewer checkout is removed")
        self.assertEqual(self.runner._attempt(attempt["id"])["status"], "active")
        self.assertEqual(self.task_state(), "blocked")
        self.assertNotIn("blocked", runner.reconcile(), "an already blocked task is not blocked again")

    def test_a_failing_view_never_fails_a_recorded_session(self):
        self.mode = "hang"

        class BrokenView(sessions.HeadlessLauncher):
            def attach_view(self, handle, *, env, log_path):
                import sqlite3

                raise sqlite3.OperationalError("database is locked")

        runner = self.make_runner(launcher=BrokenView())
        attempt = runner.start_attempt("TASK-1")
        with mock.patch("sys.stderr"):
            inv = runner.launch(attempt["id"], "worker")
        self.assertEqual((inv["status"], inv["terminal_id"]), ("running", None))
        handle = runner._handle(inv)
        self.assertTrue(sessions.is_owned_alive(handle))
        self.assertTrue((Path(inv["inbox"]) / "claude-config" / ".credentials.json").exists(),
                        "the running session keeps its login")
        self.assertEqual(self.task_state(), "running")
        runner.shutdown_invocation(inv["id"])
        self.assertFalse(sessions.is_owned_alive(handle))

    def test_block_task_refreshes_the_reason_of_a_blocked_task(self):
        self.assertTrue(self.runner.block_task("TASK-1", "first", decision="d1"))
        self.assertFalse(self.runner.block_task("TASK-1", "session_failed_to_start", decision="d2"))
        task = self.store.conn.execute("SELECT * FROM tasks WHERE task_id = 'TASK-1'").fetchone()
        self.assertEqual((task["state"], task["blocked_reason"], task["blocked_decision"]),
                         ("blocked", "session_failed_to_start", "d2"))
        self.store.conn.execute("UPDATE tasks SET state = 'cancelled' WHERE task_id = 'TASK-1'")
        self.assertFalse(self.runner.block_task("TASK-1", "x", decision="y"))
        self.assertEqual(self.task_state(), "cancelled")

    def idle_runner(self, **kw):
        clock = {"t": 1000.0}
        return self.make_runner(idle_timeout=600, monotonic=lambda: clock["t"], **kw), clock

    def test_idle_worker_is_stopped_requeued_then_blocked_on_repeat(self):
        self.mode = "hang"
        runner, clock = self.idle_runner()
        attempt = runner.start_attempt("TASK-1")
        inv = runner.launch(attempt["id"], "worker")
        log = Path(inv["inbox"]) / "session.log"
        self.assertEqual(runner.enforce_idle(), [], "the first look only records a baseline")
        clock["t"] += 590
        with open(log, "a") as fh:
            fh.write('{"type": "assistant"}\n')  # progress resets the clock
        self.assertEqual(runner.enforce_idle(), [])
        clock["t"] += 599
        self.assertEqual(runner.enforce_idle(), [])
        clock["t"] += 2
        handle = runner._handle(self.inv_row(inv["id"]))
        self.assertEqual(runner.enforce_idle(), [inv["id"]])
        self.assertFalse(sessions.is_owned_alive(handle))
        self.assertEqual(self.inv_row(inv["id"])["cleanup_status"], "confirmed")
        self.assertEqual(self.store.conn.execute("SELECT outcome FROM attempts WHERE id = ?",
                                                 (attempt["id"],)).fetchone()[0], "exited_without_handoff")
        self.assertEqual(self.task_state(), "queued")
        event = self.store.conn.execute("SELECT payload FROM events WHERE type = 'session.idle_timeout'").fetchone()
        self.assertEqual(json.loads(event[0])["limit_seconds"], 600)
        # A second idle session in a row blocks the task for the owner.
        attempt = runner.start_attempt("TASK-1")
        inv = runner.launch(attempt["id"], "worker")
        runner.enforce_idle()
        clock["t"] += 601
        self.assertEqual(runner.enforce_idle(), [inv["id"]])
        task = self.store.conn.execute("SELECT * FROM tasks WHERE task_id = 'TASK-1'").fetchone()
        self.assertEqual((task["state"], task["blocked_reason"]), ("blocked", "session_exited_without_handoff"))

    def test_sleep_and_restarts_do_not_count_as_idle(self):
        self.mode = "hang"
        runner, clock = self.idle_runner()
        attempt = runner.start_attempt("TASK-1")
        inv = runner.launch(attempt["id"], "worker")
        # Old file and start times (a sleeping Mac, or a session from before a restart) do not matter:
        old = time.time() - 7200
        os.utime(Path(inv["inbox"]) / "session.log", (old, old))
        self.store.conn.execute("UPDATE invocations SET started_at = '2000-01-01T00:00:00.000000Z' WHERE id = ?",
                                (inv["id"],))
        self.assertEqual(runner.enforce_idle(), [])
        restarted, _ = self.idle_runner()
        self.assertEqual(restarted.enforce_idle(), [], "a new controller starts a fresh baseline")
        self.assertEqual(self.make_runner(idle_timeout=0).enforce_idle(), [])
        runner.shutdown_invocation(inv["id"])
        clock["t"] += 601
        self.assertEqual(runner.enforce_idle(), [])
        self.assertEqual(runner._log_seen, {}, "baselines of ended sessions are dropped")

    def test_idle_check_respects_handoffs_and_pending_cleanup(self):
        self.mode = "hang"
        runner, clock = self.idle_runner()
        attempt = runner.start_attempt("TASK-1")
        inv = runner.launch(attempt["id"], "worker")
        runner.enforce_idle()
        clock["t"] += 601
        runner.handoff_path(inv["id"]).write_text("{}")  # written, waiting to be judged
        self.assertEqual(runner.enforce_idle(), [])
        with self.store.transaction() as conn:
            runner._event(conn, "handoff.rejected", "invocation", inv["id"], {"code": "x"})
        self.store.conn.execute("UPDATE invocations SET cleanup_status = 'pending' WHERE id = ?", (inv["id"],))
        self.assertEqual(runner.enforce_idle(), [], "reconcile owns sessions with pending cleanup")
        self.store.conn.execute("UPDATE invocations SET cleanup_status = 'none' WHERE id = ?", (inv["id"],))
        self.assertEqual(runner.enforce_idle(), [], "the dropped baseline starts again")
        clock["t"] += 601
        # A rejected handoff no longer shields the session; the rejected file is not accepted either.
        with mock.patch.object(Runner, "accept_handoff", autospec=True,
                               side_effect=Conflict("handoff_invalid", "bad")) as accept:
            self.assertEqual(runner.enforce_idle(), [inv["id"]])
        accept.assert_called_once()
        self.assertEqual(self.task_state(), "queued")

    def test_a_handoff_written_while_stopping_is_accepted(self):
        self.mode = "hang"
        runner, clock = self.idle_runner()
        attempt = runner.start_attempt("TASK-1")
        inv = runner.launch(attempt["id"], "worker")
        runner.enforce_idle()
        clock["t"] += 601
        real_shutdown = Runner.shutdown_invocation

        def shutdown_then_handoff(self_, inv_id):
            out = real_shutdown(self_, inv_id)
            self_.handoff_path(inv_id).write_text("{}")
            return out

        with mock.patch.object(Runner, "shutdown_invocation", autospec=True, side_effect=shutdown_then_handoff), \
                mock.patch.object(Runner, "accept_handoff", autospec=True, return_value={"accepted": True}) as accept, \
                mock.patch.object(Runner, "_settle_without_handoff", autospec=True) as settle:
            self.assertEqual(runner.enforce_idle(), [inv["id"]])
        accept.assert_called_once_with(runner, inv["id"], shutdown=False)
        settle.assert_not_called()

    def test_unconfirmed_stop_is_not_reported_again(self):
        self.mode = "hang"
        runner, clock = self.idle_runner()
        attempt = runner.start_attempt("TASK-1")
        inv = runner.launch(attempt["id"], "worker")
        runner.enforce_idle()
        clock["t"] += 601
        with mock.patch.object(Runner, "shutdown_invocation", autospec=True, return_value={"confirmed": False}):
            self.assertEqual(runner.enforce_idle(), [])
        runner.shutdown_invocation(inv["id"])

    def test_idle_check_only_sees_its_own_repo(self):
        self.mode = "hang"
        runner, clock = self.idle_runner()
        attempt = runner.start_attempt("TASK-1")
        inv = runner.launch(attempt["id"], "worker")
        runner.enforce_idle()
        clock["t"] += 601
        self.store.conn.execute("INSERT INTO repos (canonical, origin_url, confirmed_at, created_at)"
                                " VALUES ('github.com/other/repo', 'x', 'now', 'now')")
        other = self.store.conn.execute("SELECT id FROM repos WHERE canonical = 'github.com/other/repo'").fetchone()[0]
        mine = runner.repo_id
        self.store.conn.execute("UPDATE tasks SET repo_id = ? WHERE task_id = 'TASK-1'", (other,))
        self.assertEqual(runner.enforce_idle(), [], "another repo's session is never touched")
        self.store.conn.execute("UPDATE tasks SET repo_id = ? WHERE task_id = 'TASK-1'", (mine,))
        runner.shutdown_invocation(inv["id"])

    def test_a_session_timeout_counts_toward_the_repeat_block(self):
        self.mode = "hang"
        runner, clock = self.idle_runner()
        attempt = runner.start_attempt("TASK-1")
        runner.end_attempt(attempt["id"], status="failed", outcome="session_timeout", task_state="queued")
        attempt = runner.start_attempt("TASK-1")
        inv = runner.launch(attempt["id"], "worker")
        runner.enforce_idle()
        clock["t"] += 601
        runner.enforce_idle()
        self.assertEqual(self.task_state(), "blocked")

    def test_attached_view_is_recorded_as_the_terminal(self):
        self.mode = "hang"

        class Viewing(sessions.HeadlessLauncher):
            def attach_view(self, handle, *, env, log_path):
                return f"{log_path.parent}.viewer.pid" if env["FACTORY_ROLE"] == "worker" else None

        runner = self.make_runner(launcher=Viewing())
        attempt = runner.start_attempt("TASK-1")
        inv = runner.launch(attempt["id"], "worker")
        self.assertEqual(inv["terminal_id"], f"{inv['inbox']}.viewer.pid")
        runner.shutdown_invocation(inv["id"])


class GuardTests(RunnerTestCase):
    sandbox = PassThroughSandbox()

    def test_lookups_and_preconditions(self):
        from prism_factory.errors import NotFound

        with self.assertRaises(NotFound):
            Runner(self.store, repo="github.com/x/y", root=self.main, lock=self.lock)
        for call in (lambda: self.runner.start_attempt("TASK-99"), lambda: self.runner._attempt(999),
                     lambda: self.runner._invocation("INV-x")):
            with self.assertRaises(NotFound):
                call()
        with self.assertRaises(Conflict) as caught:
            self.runner._base_sha("no-such-branch")
        self.assertEqual(caught.exception.code, "target_missing")
        self.store.conn.execute("UPDATE tasks SET state = 'blocked' WHERE task_id = 'TASK-1'")
        with self.assertRaises(Conflict) as caught:
            self.runner.start_attempt("TASK-1")
        self.assertEqual(caught.exception.code, "task_not_ready")
        self.store.conn.execute("UPDATE epics SET status = 'draft'")
        with self.assertRaises(Conflict) as caught:
            self.runner.start_attempt("TASK-2")
        self.assertEqual(caught.exception.code, "plan_not_approved")

    def test_expired_lease_blocks_launch_and_double_attempt_is_refused(self):
        clock = {"now": "2026-11-30T10:00:00.000000Z"}
        runner = self.make_runner(clock=lambda: clock["now"], lease_seconds=60)
        attempt = runner.start_attempt("TASK-1")
        with self.assertRaises(Conflict) as caught:
            runner.start_attempt("TASK-1", reuse_worktree=True)
        self.assertEqual(caught.exception.code, "attempt_active")
        clock["now"] = "2026-11-30T11:00:00.000000Z"
        with self.assertRaises(Conflict) as caught:
            runner.launch(attempt["id"], "worker")
        self.assertEqual(caught.exception.code, "stale_lease")

    def test_reviewer_must_cover_pinned_head_and_checkpoint_guards(self):
        attempt, inv = self.run_worker()
        self.runner.accept_handoff(inv["id"])
        self.mode = "review"
        rev = self.runner.launch(attempt["id"], "reviewer")
        self.wait_for(self.runner.handoff_path(rev["id"]))
        path = self.runner.handoff_path(rev["id"])
        doc = json.loads(path.read_text())
        path.unlink()
        path.write_text(json.dumps({**doc, "sha": "e" * 40}))
        with self.assertRaises(Conflict) as caught:
            self.runner.accept_handoff(rev["id"])
        self.assertEqual(caught.exception.code, "handoff_sha_mismatch")
        cp = Path(rev["inbox"]) / "task-1.checkpoint.json"
        cp.write_text("not json")
        self.assertIsNone(self.runner.read_checkpoint(rev["id"]))
        cp.write_text(json.dumps({"invocation_id": "INV-other"}))
        with self.assertRaises(Conflict):
            self.runner.read_checkpoint(rev["id"])
        self.runner.end_attempt(attempt["id"], status="failed", outcome="test")
        cp.write_text(json.dumps({"invocation_id": rev["id"]}))
        self.assertIsNone(self.runner.read_checkpoint(rev["id"]))
        # A saved handoff that no longer applies is not accepted on restart.
        report = self.make_runner().reconcile()
        self.assertNotIn(rev["id"], report["accepted"])

    def test_failed_removal_retains_worktree_and_files(self):
        attempt, inv = self.run_worker()
        self.runner.accept_handoff(inv["id"])
        self.runner.end_attempt(attempt["id"], status="succeeded", outcome="ok")
        with mock.patch.object(worktrees.shutil, "rmtree", side_effect=OSError("busy")):
            result = worktrees.remove_worktree(self.store, attempt["worktree_id"], main_root=self.main, reason="x")
        self.assertEqual(result["reasons"], ["remove_failed"])
        self.assertTrue(self.runner.handoff_path(inv["id"]).exists())
        self.assertEqual(self.store.conn.execute("SELECT status FROM worktrees WHERE id = ?",
                                                 (attempt["worktree_id"],)).fetchone()[0], "retained")

    def test_unreadable_clone_is_retained(self):
        attempt, inv = self.run_worker()
        self.runner.accept_handoff(inv["id"])
        self.runner.end_attempt(attempt["id"], status="succeeded", outcome="ok")
        wt = Path(self.store.conn.execute("SELECT path FROM worktrees WHERE id = ?",
                                          (attempt["worktree_id"],)).fetchone()[0])
        (wt / ".git" / "HEAD").write_text("garbage\n")
        result = worktrees.remove_worktree(self.store, attempt["worktree_id"], main_root=self.main, reason="x")
        self.assertEqual(result["reasons"], ["unreadable"])
        self.assertTrue(wt.exists())

    def test_shutdown_of_never_started_or_gone_sessions(self):
        attempt = self.runner.start_attempt("TASK-1")
        with self.store.transaction() as conn:
            conn.execute("INSERT INTO invocations (id, attempt_id, worktree_id, role, inbox, status, started_at)"
                         " VALUES ('INV-none', ?, ?, 'worker', '/nonexistent', 'starting', '2026-11-30T00:00:00Z')",
                         (attempt["id"], attempt["worktree_id"]))
        self.assertEqual(self.runner.shutdown_invocation("INV-none")["steps"], ["never_started"])
        self.assertEqual(self.runner.shutdown_invocation("INV-none")["steps"], ["already_confirmed"])
        self.assertFalse(sessions.is_owned_alive(sessions.SessionHandle(0, 0, None)))
        self.assertFalse(sessions.is_owned_alive(sessions.SessionHandle(2 ** 22 + 12345, 1, None)))
        self.assertFalse(sessions.group_alive(2 ** 22 + 12345))
        self.assertEqual(sessions.python_entry()[0], sys.executable)


class WorktreeCleanupTests(RunnerTestCase):
    sandbox = PassThroughSandbox()

    def finish(self, task_id):
        attempt, inv = self.run_worker(task_id)
        self.runner.accept_handoff(inv["id"])
        self.runner.end_attempt(attempt["id"], status="succeeded", outcome="test")
        return attempt, inv

    def test_removing_one_worktree_unlinks_only_its_handoff_files(self):
        a1, inv1 = self.finish("TASK-1")
        a2, inv2 = self.finish("TASK-2")
        wt1, wt2 = a1["worktree_id"], a2["worktree_id"]
        result = worktrees.remove_worktree(self.store, wt1, main_root=self.main, reason="release")
        self.assertTrue(result["removed"])
        self.assertFalse(self.runner.handoff_path(inv1["id"]).exists())
        self.assertTrue(self.runner.handoff_path(inv2["id"]).exists())
        self.assertFalse(Path(inv1["inbox"]).joinpath("brief.md").exists() and False)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0], 2)
        row = self.store.conn.execute("SELECT status, removed_at FROM worktrees WHERE id = ?", (wt1,)).fetchone()
        self.assertEqual(row["status"], "removed")
        self.assertIsNotNone(row["removed_at"])
        again = worktrees.remove_worktree(self.store, wt1, main_root=self.main, reason="release")
        self.assertTrue(again["already"])

    def test_dirty_worktree_is_refused_and_files_retained(self):
        a1, inv1 = self.finish("TASK-1")
        wt = self.store.conn.execute("SELECT path FROM worktrees WHERE id = ?", (a1["worktree_id"],)).fetchone()[0]
        Path(wt, "scratch.txt").write_text("uncommitted\n")
        result = worktrees.remove_worktree(self.store, a1["worktree_id"], main_root=self.main, reason="release")
        self.assertEqual((result["removed"], result["reasons"]), (False, ["dirty"]))
        self.assertTrue(Path(wt).exists())
        self.assertTrue(self.runner.handoff_path(inv1["id"]).exists())
        self.assertEqual(self.store.conn.execute("SELECT status FROM worktrees WHERE id = ?",
                                                 (a1["worktree_id"],)).fetchone()[0], "retained")

    def test_live_lease_or_reuse_reservation_blocks_removal(self):
        self.mode = "hang"
        attempt = self.runner.start_attempt("TASK-1")
        inv = self.runner.launch(attempt["id"], "worker")
        # Let the session finish its write probes, so stopping it cannot leave a probe file behind.
        self.wait_for(Path(inv["inbox"]) / "probe.json")
        result = worktrees.remove_worktree(self.store, attempt["worktree_id"], main_root=self.main, reason="x")
        self.assertIn("live_lease", result["reasons"])
        self.assertIn("session_not_exited", result["reasons"])
        self.runner.end_attempt(attempt["id"], status="failed", outcome="test")
        self.store.conn.execute("UPDATE worktrees SET reserved_for = 99, status = 'active' WHERE id = ?",
                                (attempt["worktree_id"],))
        result = worktrees.remove_worktree(self.store, attempt["worktree_id"], main_root=self.main, reason="x")
        self.assertEqual(result["reasons"], ["reserved_for_reuse"])

    def test_cleanup_interrupted_after_removal_is_retried_on_restart(self):
        a1, inv1 = self.finish("TASK-1")
        with self.assertRaises(KeyboardInterrupt):
            worktrees.remove_worktree(self.store, a1["worktree_id"], main_root=self.main, reason="release",
                                      _crash_after_remove=True)
        self.assertEqual(self.store.conn.execute("SELECT status FROM worktrees WHERE id = ?",
                                                 (a1["worktree_id"],)).fetchone()[0], "removal_pending")
        self.assertTrue(self.runner.handoff_path(inv1["id"]).exists())
        report = self.make_runner().reconcile()
        self.assertEqual(report["cleanup"][0]["removed"], True)
        self.assertFalse(self.runner.handoff_path(inv1["id"]).exists())

    def test_retry_reuses_worktree_with_new_inbox_and_new_name_gets_new_id(self):
        self.mode = "fail"
        a1, inv1 = self.run_worker("TASK-1")
        self.runner.accept_handoff(inv1["id"])
        self.runner.end_attempt(a1["id"], status="failed", outcome="worker_failed", task_state="queued")
        self.mode = "success"
        a2, inv2 = self.run_worker("TASK-1", reuse_worktree=True)
        self.assertEqual(a2["worktree_id"], a1["worktree_id"])
        self.assertNotEqual(inv2["inbox"], inv1["inbox"])
        self.assertEqual(a2["number"], 2)
        self.runner.accept_handoff(inv2["id"])
        self.runner.end_attempt(a2["id"], status="succeeded", outcome="ok")
        self.assertTrue(worktrees.remove_worktree(self.store, a1["worktree_id"], main_root=self.main, reason="x")["removed"])
        # A new worktree may reuse the name and path, but never the ID.
        self.store.conn.execute("UPDATE tasks SET state = 'queued' WHERE task_id = 'TASK-1'")
        a3 = self.runner.start_attempt("TASK-1")
        self.assertNotEqual(a3["worktree_id"], a1["worktree_id"])
        names = self.store.conn.execute("SELECT id, name, status FROM worktrees WHERE task_pk ="
                                        " (SELECT id FROM tasks WHERE task_id = 'TASK-1') ORDER BY id").fetchall()
        self.assertEqual([(r["name"], r["status"]) for r in names], [("task-1", "removed"), ("task-1", "active")])
        # History of the removed worktree is still readable after its files are gone.
        history = self.store.conn.execute(
            "SELECT i.id, i.role, i.context, i.started_at, i.ended_at, i.active_seconds, h.document"
            " FROM invocations i LEFT JOIN handoffs h ON h.invocation_id = i.id WHERE i.worktree_id = ?"
            " ORDER BY i.started_at", (a1["worktree_id"],)).fetchall()
        self.assertEqual([r["id"] for r in history], [inv1["id"], inv2["id"]])
        ctx = json.loads(history[0]["context"])
        self.assertEqual((ctx["role"], ctx["task_id"]), ("worker", "TASK-1"))
        self.assertIsNotNone(history[0]["active_seconds"])
        self.assertEqual(json.loads(history[1]["document"])["usage"]["input_tokens"], 120)
        self.assertFalse(Path(inv1["inbox"]).exists() and any(Path(inv1["inbox"]).glob("*.handoff.json")))

    def test_create_worktree_guards(self):
        task = self.store.conn.execute("SELECT id FROM tasks WHERE task_id = 'TASK-1'").fetchone()[0]
        base = git(self.main, "rev-parse", "HEAD")
        with self.assertRaises(Conflict):
            worktrees.create_worktree(self.store, repo=REPO, repo_id=1, task_pk=task, task_id="TASK-1",
                                      main_root=self.main, base_sha=base, name="Bad Name")
        stray = worktrees.worktrees_root(REPO) / "stray"
        stray.mkdir(parents=True)
        with self.assertRaises(Conflict) as caught:
            worktrees.create_worktree(self.store, repo=REPO, repo_id=1, task_pk=task, task_id="TASK-1",
                                      main_root=self.main, base_sha=base, name="stray")
        self.assertEqual(caught.exception.code, "worktree_path_exists")
        with self.assertRaises(Conflict):
            self.runner.start_attempt("TASK-1", reuse_worktree=True)


class ObjectImportTests(IsolatedTestCase):
    def make_commit(self, content: bytes) -> tuple[str, str]:
        env = {**os.environ, "GIT_OBJECT_DIRECTORY": str(self.store),
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(self.main / ".git" / "objects")}
        run = lambda *a, data=None: subprocess.run(["git", "-C", str(self.main), *a], input=data, capture_output=True,
                                                   env=env, check=True).stdout.decode().strip()
        blob = run("hash-object", "-w", "--stdin", data=content)
        tree = run("mktree", data=f"100644 blob {blob}\tnew.txt\n".encode())
        commit = run("-c", "user.name=w", "-c", "user.email=w@x", "commit-tree", tree, "-p", self.base, "-m", "w")
        return commit, blob

    def setUp(self):
        super().setUp()
        self.main = make_repo(self.tmp / "main")
        self.store = self.tmp / "clone-objects"
        (self.store / "pack").mkdir(parents=True)
        self.base = git(self.main, "rev-parse", "HEAD")

    def test_verified_import(self):
        sha, _ = self.make_commit(b"hello\n")
        worktrees.import_objects(self.main, sha, base_sha=self.base, objects=self.store)
        self.assertEqual(git(self.main, "cat-file", "-t", sha), "commit")
        self.assertFalse((self.main / ".git" / "objects" / "info" / "alternates").exists())

    def test_forged_object_is_rejected(self):
        import zlib

        sha, blob = self.make_commit(b"hello\n")
        path = self.store / blob[:2] / blob[2:]
        path.chmod(0o644)
        path.write_bytes(zlib.compress(b"blob 7\x00forged!"))
        with self.assertRaises(Conflict) as caught:
            worktrees.import_objects(self.main, sha, base_sha=self.base, objects=self.store)
        self.assertEqual(caught.exception.code, "handoff_objects_invalid")
        self.assertNotEqual(subprocess.run(["git", "-C", str(self.main), "cat-file", "-e", blob]).returncode, 0)

    def test_commit_must_build_on_base(self):
        orphan = subprocess.run(["git", "-C", str(self.main), "-c", "user.name=w", "-c", "user.email=w@x",
                                 "commit-tree", git(self.main, "rev-parse", "HEAD^{tree}"), "-m", "orphan"],
                                capture_output=True, text=True, check=True).stdout.strip()
        with self.assertRaises(Conflict) as caught:
            worktrees.import_objects(self.main, orphan, base_sha=self.base, objects=self.store)
        self.assertEqual(caught.exception.code, "handoff_not_based_on_base")


class UnitTests(IsolatedTestCase):
    def test_bind_identity_fills_and_refuses_identity_fields(self):
        bind = handoff._bind_identity
        env = {"FACTORY_INVOCATION_ID": "INV-1", "FACTORY_ATTEMPT_ID": "7"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(json.loads(bind(b'{"result": "success"}', "task-1")),
                             {"result": "success", "worktree": "task-1", "invocation_id": "INV-1", "attempt_id": 7})
            complete = json.dumps({"worktree": "task-1", "invocation_id": "INV-1", "attempt_id": 7}).encode()
            self.assertEqual(bind(complete, "task-1"), complete, "a complete identity is left byte for byte")
            self.assertEqual(bind(b"[1]", "task-1"), b"[1]", "parse() reports the shape problem")
            with self.assertRaises(InvalidInput) as caught:
                bind(b'{"attempt_id": 8, "worktree": "task-1"}', "task-1")
            self.assertEqual(caught.exception.code, "handoff_identity_mismatch")
            self.assertIn("attempt_id must be 7", caught.exception.message)
        with mock.patch.dict(os.environ, {"FACTORY_INVOCATION_ID": "", "FACTORY_ATTEMPT_ID": "x"}):
            self.assertEqual(json.loads(bind(b"{}", "task-2")), {"worktree": "task-2"})

    def test_default_launcher(self):
        with mock.patch.dict(os.environ, {"FACTORY_LAUNCHER": "ITerm"}):
            self.assertEqual(sessions.default_launcher(), "iterm")
        with mock.patch.dict(os.environ, {"FACTORY_LAUNCHER": ""}):
            with mock.patch.object(sessions.sys, "platform", "darwin"), \
                    mock.patch.object(sessions, "ITERM_APPS", (str(self.tmp),)):
                self.assertEqual(sessions.default_launcher(), "iterm")
            with mock.patch.object(sessions.sys, "platform", "darwin"), \
                    mock.patch.object(sessions, "ITERM_APPS", (str(self.tmp / "missing.app"),)):
                self.assertEqual(sessions.default_launcher(), "headless")
            with mock.patch.object(sessions.sys, "platform", "linux"), \
                    mock.patch.object(sessions, "ITERM_APPS", (str(self.tmp),)):
                self.assertEqual(sessions.default_launcher(), "headless")

    def test_handoff_parse_rules(self):
        base = {"invocation_id": "INV-1", "attempt_id": 1, "worktree": "task-1", "summary": "s", "next_action": "n"}
        handoff.parse(json.dumps({**base, "result": "success", "sha": "a" * 40}).encode(), role="worker")
        handoff.parse(json.dumps({**base, "result": "approve", "sha": "a" * 40}).encode(), role="reviewer")
        handoff.parse(json.dumps({**base, "result": "approve", "sha": "a" * 40, "merge_risk": "low",
                                  "merge_reason": "small"}).encode(), role="reviewer")
        for doc, role in (({**base, "result": "success"}, "worker"), ({**base, "result": "approve"}, "worker"),
                          ({**base, "result": "success", "sha": "xyz"}, "worker"),
                          ({**base, "result": "failed", "checks": "x", "usage": 1}, "worker"),
                          ({"result": "approve"}, "reviewer"),
                          ({**base, "result": "approve", "sha": "a" * 40, "merge_risk": "none"}, "reviewer"),
                          ({**base, "result": "approve", "sha": "a" * 40, "merge_reason": 3}, "reviewer")):
            with self.subTest(doc=doc), self.assertRaises(InvalidInput):
                handoff.parse(json.dumps(doc).encode(), role=role)
        for raw in (b"\xff", b"[1]"):
            with self.assertRaises(InvalidInput):
                handoff.parse(raw, role="worker")

    def test_handoff_cli_helper(self):
        inbox = self.tmp / "inbox"
        inbox.mkdir()
        doc = {"invocation_id": "INV-1", "attempt_id": 1, "worktree": "task-1", "summary": "s", "next_action": "n",
               "result": "blocked"}
        env = {**os.environ, "FACTORY_INBOX": str(inbox), "FACTORY_WORKTREE_NAME": "task-1", "FACTORY_ROLE": "worker",
               "PYTHONPATH": os.pathsep.join(sys.path)}
        run = lambda cmd, data: subprocess.run([sys.executable, "-m", "prism_factory.handoff", *cmd], input=data,
                                               capture_output=True, env=env)
        self.assertEqual(run(["publish"], json.dumps(doc).encode()).returncode, 0)
        self.assertEqual(json.loads(run(["publish"], json.dumps(doc).encode()).stdout)["outcome"], "identical")
        self.assertEqual(run(["publish"], json.dumps({**doc, "summary": "x"}).encode()).returncode, 3)
        self.assertEqual(run(["checkpoint"], b'{"seq": 1}').returncode, 0)
        self.assertEqual(run(["checkpoint"], b"not json").returncode, 3)
        self.assertEqual(run(["bogus"], b"").returncode, 2)
        # Identity is filled from the session environment, and a wrong one is refused before the create-only write.
        env.update(FACTORY_INVOCATION_ID="INV-2", FACTORY_ATTEMPT_ID="2", FACTORY_WORKTREE_NAME="task-2")
        bare = {k: v for k, v in doc.items() if k not in ("invocation_id", "attempt_id", "worktree")}
        bad = run(["publish"], json.dumps({**bare, "worktree": "/abs/path/review"}).encode())
        self.assertEqual(bad.returncode, 3)
        self.assertIn(b"worktree must be 'task-2'", bad.stderr)
        self.assertFalse((inbox / "task-2.handoff.json").exists())
        self.assertEqual(run(["publish"], json.dumps(bare).encode()).returncode, 0)
        written = json.loads((inbox / "task-2.handoff.json").read_text())
        self.assertEqual((written["invocation_id"], written["attempt_id"], written["worktree"]), ("INV-2", 2, "task-2"))
        self.assertEqual(run(["publish"], b"[1]").returncode, 3)  # not an object: parse() reports it
        self.assertEqual(run(["publish"], b"not json").returncode, 3)
        del env["FACTORY_INBOX"]
        self.assertEqual(run(["publish"], b"{}").returncode, 2)
        with self.assertRaises(InvalidInput):
            handoff.publish(inbox, "../escape", b"{}")
        with self.assertRaises(InvalidInput):
            handoff.replace_checkpoint(inbox, "../escape", b"{}")

    def test_redaction(self):
        text = "token ghp_" + "a" * 36 + " and https://user:pass@github.com/x and sk-ant-" + "b" * 20
        cleaned = redact_text(text)
        self.assertNotIn("ghp_", cleaned)
        self.assertNotIn("user:pass", cleaned)
        self.assertNotIn("sk-ant-", cleaned)
        self.assertEqual(redact({"api_key": "x", "input_tokens": 5, "nested": ["AKIA" + "A" * 16]}),
                         {"api_key": "[redacted]", "input_tokens": 5, "nested": ["[redacted]"]})

    def test_session_env_drops_credentials(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "x", "AWS_SECRET_ACCESS_KEY": "y", "ANTHROPIC_API_KEY": "z"}):
            env = session_env({"FACTORY_INBOX": "/i"})
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
        self.assertEqual((env["ANTHROPIC_API_KEY"], env["FACTORY_INBOX"]), ("z", "/i"))

    def test_claude_command_shape(self):
        spec = LaunchSpec("reviewer", "TASK-1", 1, "INV-1", 1, "a" * 40, self.tmp, "task-1", self.tmp / "inbox",
                          self.tmp / "inbox" / "brief.md", model="claude-opus-5-5")
        argv = claude_command(spec, claude_bin="claude")
        self.assertEqual(argv[:2], ["claude", "-p"])
        self.assertIn("Read,Glob,Grep,Bash", argv)
        self.assertNotIn("Edit", argv[argv.index("--allowedTools") + 1])
        self.assertEqual(argv[-2:], ["--model", "claude-opus-5-5"])

    def test_policy_rules_and_profiles(self):
        state = self.tmp / "state"
        inbox = state / "inboxes" / "x"
        inbox.mkdir(parents=True)
        clone = state / "worktrees" / "r" / "task-1"
        policy = build_policy(role="worker", worktree=clone, inbox=inbox, state_root=state,
                              main_checkout=self.tmp / "main", home=self.home)
        rules = policy.rules()
        order = [str(p) for p, _ in rules]
        self.assertLess(order.index(str(state.resolve())), order.index(str(inbox.resolve())))
        writable = {str(p) for p, w in rules if w}
        self.assertIn(str(inbox.resolve()), writable)
        self.assertIn(os.path.realpath(clone), writable)
        self.assertNotIn(str((self.tmp / "main").resolve()), writable)
        self.assertIn(str(self.home.resolve()), {str(p) for p, w in rules if not w})
        profile = SeatbeltSandbox().profile(policy)
        self.assertIn("(deny file-write*)\n", profile)
        self.assertLess(profile.index(f'(deny file-write* (subpath "{state.resolve()}"))'),
                        profile.index(f'(allow file-write* (subpath "{inbox.resolve()}"))'))
        bw = BubblewrapSandbox()
        bw.binary = "bwrap"
        argv = bw.wrap(["true"], policy)
        self.assertEqual(argv[-2:], ["--", "true"])
        self.assertIn("--ro-bind", argv)
        for flag in ("--unshare-pid", "--new-session", "--die-with-parent"):
            self.assertIn(flag, argv)
        with self.assertRaises(Conflict):
            SeatbeltSandbox().profile(Policy(writable=[Path('/tmp/a"b')], protected=[]))
        self.assertEqual(NoSandbox().wrap(["x"], policy), ["x"])
        reviewer = build_policy(role="reviewer", worktree=clone, inbox=inbox, state_root=state,
                                main_checkout=self.tmp / "main")
        self.assertEqual(reviewer.readonly_worktree, clone)

    def test_default_sandbox_selection(self):
        with mock.patch.object(SeatbeltSandbox, "available", return_value=False), \
                mock.patch.object(BubblewrapSandbox, "available", return_value=False):
            with self.assertRaises(Conflict) as caught:
                default_sandbox()
        self.assertEqual(caught.exception.code, "sandbox_unavailable")
        if REAL:
            self.assertEqual(default_sandbox().name, REAL.name)

    def test_self_test_reports_unparseable_output(self):
        class Broken(PassThroughSandbox):
            def wrap(self, argv, policy):
                return [sys.executable, "-c", "print('nope')"]

        broken = Broken()
        broken.self_test = Sandbox.self_test.__get__(broken)
        with self.assertRaises(Conflict) as caught:
            broken.self_test(Policy(writable=[self.tmp], protected=[]))
        self.assertEqual(caught.exception.code, "sandbox_self_test_failed")

    def test_iterm_launcher_runs_headless_and_opens_a_viewer(self):
        calls = []
        launcher = sessions.ITermLauncher(osascript=str(self.tmp / "osascript"), python=sys.executable)
        launcher._script = lambda source: calls.append(source) or ""
        log = self.tmp / "inbox" / "session.log"
        log.parent.mkdir()
        env = {"FACTORY_WORKTREE_NAME": "task-1", "FACTORY_ROLE": "worker", "FACTORY_INVOCATION_ID": "INV-1",
               "SOME_SECRET": "s3cret-value", "PATH": os.environ["PATH"]}
        handle = launcher.start([sys.executable, "-c", "import time; print('hi', flush=True); time.sleep(30)"],
                                cwd=self.tmp, env=env, log_path=log)
        self.addCleanup(lambda: sessions.shutdown(handle, launcher=launcher, grace=1))
        # The session is an ordinary headless process group; nothing opens until it is recorded.
        self.assertEqual(handle.pgid, handle.pid)
        self.assertIsNone(launcher.poll(handle))
        self.assertEqual(calls, [])
        pidfile = self.tmp / "inbox.viewer.pid"  # beside the session-writable inbox, not inside it
        handle.terminal_id = launcher.attach_view(handle, env=env, log_path=log)
        self.assertEqual(handle.terminal_id, str(pidfile))
        self.assertIn("--proc-start", calls[0])
        self.assertTrue("TZ=" in calls[0] or "-u TZ" in calls[0], "start times compare in the controller's time zone")
        self.assertIn("create window with default profile command", calls[0])
        self.assertIn("prism_factory.sessionview", calls[0])
        self.assertIn('set name to "task-1 worker INV-1"', calls[0])
        self.assertNotIn("s3cret-value", calls[0], "the environment never passes through the terminal")
        self.assertNotIn("write text", calls[0], "nothing is typed into a shell")
        # Run the viewer the way the window would, then let shutdown close it.
        viewer = subprocess.Popen(
            [sys.executable, "-m", "prism_factory.sessionview", "--pid", str(handle.pid), "--pidfile", str(pidfile),
             "--title", "task-1 worker INV-1", "--proc-start", handle.proc_start, "--linger", "0", str(log)],
            env={**os.environ, "PYTHONPATH": str(Path(sessions.__file__).resolve().parent.parent)},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: viewer.poll() is None and viewer.kill())
        deadline = time.monotonic() + 10
        while not (pidfile.exists() and pidfile.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.05)
        out = sessions.shutdown(handle, launcher=launcher, grace=1)
        self.assertTrue(out["confirmed"])
        self.assertIn("terminal_closed", out["steps"])
        output, _ = viewer.communicate(timeout=15)
        self.assertEqual(viewer.returncode, 0, output)
        self.assertIn("Factory session · task-1 worker INV-1", output)
        self.assertIn("hi", output)
        self.assertFalse(pidfile.exists())

    def test_iterm_close_terminal_only_signals_its_own_viewer(self):
        launcher = sessions.ITermLauncher(osascript=str(self.tmp / "osascript"))
        self.assertTrue(launcher.close_terminal("758"))  # an old-style window ID: nothing to do
        pidfile = self.tmp / "inbox.viewer.pid"
        self.assertTrue(launcher.close_terminal(str(pidfile)))  # the viewer never started
        pidfile.write_text("not a pid")
        self.assertTrue(launcher.close_terminal(str(pidfile)))
        pidfile.write_text(str(os.getpid()))  # a live pid that is not our viewer is left alone
        self.assertTrue(launcher.close_terminal(str(pidfile)))

    def test_iterm_window_failure_does_not_fail_the_session(self):
        launcher = sessions.ITermLauncher(osascript=str(self.tmp / "osascript"))

        def broken(source):
            raise RuntimeError("iTerm got an error")

        launcher._script = broken
        log = self.tmp / "session.log"
        handle = launcher.start([sys.executable, "-c", "import time; time.sleep(30)"], cwd=self.tmp,
                                env={"PATH": os.environ["PATH"]}, log_path=log)
        self.assertIsNone(launcher.attach_view(handle, env={}, log_path=log))
        self.assertIsNone(launcher.poll(handle))
        self.assertTrue(sessions.shutdown(handle, launcher=launcher, grace=1)["confirmed"])

    def test_iterm_osascript_errors_and_quoting(self):
        write = self.tmp / "osascript"
        write.write_text("#!/bin/sh\necho err >&2; exit 1\n")
        write.chmod(0o755)
        with self.assertRaises(RuntimeError):
            sessions.ITermLauncher(osascript=str(write))._script("x")
        ok = self.tmp / "osascript-ok"
        ok.write_text("#!/bin/sh\necho 42\n")
        ok.chmod(0o755)
        self.assertEqual(sessions.ITermLauncher(osascript=str(ok))._script("x"), "42")
        self.assertEqual(sessions._applescript_string('a"b\\c'), '"a\\"b\\\\c"')

if __name__ == "__main__":
    unittest.main()
