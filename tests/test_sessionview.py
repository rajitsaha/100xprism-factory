"""The iTerm2 session window: a read-only, readable view of a session's stream-json log."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import unittest

from support import IsolatedTestCase

from prism_factory import sessionview
from prism_factory.sessionview import follow, main, render, session_alive


def line(event: dict) -> str:
    return json.dumps(event)


class RenderTests(unittest.TestCase):
    def test_init_text_tools_results_and_final_result(self):
        self.assertEqual(render(line({"type": "system", "subtype": "init", "model": "claude-opus-5-5", "cwd": "/w"})),
                         [("head", "● session started · model claude-opus-5-5 · /w")])
        rows = render(line({"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "hidden"},
            {"type": "text", "text": "Reading the gate.\nThen fixing it."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "python3 -m unittest  tests/test_gates.py"}},
            {"type": "tool_use", "name": "TodoWrite", "input": {"todos": []}},
            "not a block"]}}))
        self.assertEqual(rows, [("plain", "Reading the gate."), ("plain", "Then fixing it."),
                                ("tool", "▶ Bash python3 -m unittest tests/test_gates.py"), ("tool", "▶ TodoWrite")])
        rows = render(line({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "ok\nmore\nlines"},
            {"type": "tool_result", "is_error": True, "content": [{"type": "text", "text": "boom"}]},
            {"type": "tool_result", "content": ""},
            {"type": "text", "text": "ignored"}]}}))
        self.assertEqual(rows, [("dim", "  ↳ ok  (+2 lines)"), ("error", "  ↳ boom"), ("dim", "  ↳ (no output)")])
        rows = render(line({"type": "result", "subtype": "success", "num_turns": 12, "duration_ms": 95_000,
                            "total_cost_usd": 0.8412, "result": "Handoff written."}))
        self.assertEqual(rows, [("head", "■ session result · success · 12 turns · 95s · $0.84"),
                                ("plain", "Handoff written.")])
        self.assertEqual(render(line({"type": "result", "is_error": True}))[0],
                         ("error", "■ session result · done · ? turns · 0s"))

    def test_plain_lines_long_text_and_redaction(self):
        self.assertEqual(render(""), [])
        self.assertEqual(render("sandbox-exec: denied"), [("plain", "sandbox-exec: denied")])
        self.assertEqual(render("[1, 2]"), [("plain", "[1, 2]")])
        self.assertEqual(render(line({"type": "rate_limit_event"})), [])
        token = "ghp_" + "a" * 30
        self.assertNotIn(token, str(render(f"leaked {token}")))
        self.assertNotIn(token, str(render(line({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": f"echo {token}"}}]}}))))
        long_text = "\n".join(f"line {i}" for i in range(sessionview.MAX_TEXT_LINES + 5))
        rows = render(line({"type": "assistant", "message": {"content": [{"type": "text", "text": long_text}]}}))
        self.assertEqual(rows[-1], ("dim", "  … 5 more lines"))
        self.assertTrue(sessionview._clip("x" * 500).endswith("…"))
        self.assertEqual(sessionview._tool_summary("not a dict"), "")


class FollowTests(IsolatedTestCase):
    def test_prints_complete_and_trailing_lines_then_stops_when_the_session_is_gone(self):
        log = self.tmp / "session.log"
        log.write_text(line({"type": "system", "subtype": "init", "model": "m", "cwd": "/w"}) + "\npartial")
        out = io.StringIO()
        count = follow(log, 1, out=out, alive=lambda pid: False, sleep=lambda s: None)
        self.assertEqual(count, 2)
        self.assertEqual(out.getvalue(), "● session started · model m · /w\npartial\n")

    def test_waits_for_the_log_and_for_new_lines(self):
        log = self.tmp / "session.log"
        out = io.StringIO()
        ticks = {"n": 0}

        def sleep(seconds):
            ticks["n"] += 1
            if ticks["n"] == 2:
                log.write_text("first\n")

        count = follow(log, 1, out=out, alive=lambda pid: ticks["n"] < 8, sleep=sleep, poll=1, idle_check=2)
        self.assertEqual((count, out.getvalue()), (1, "first\n"))

    def test_stop_request_ends_the_view(self):
        out = io.StringIO()
        self.assertEqual(follow(self.tmp / "missing.log", 1, out=out, alive=lambda pid: True,
                                sleep=lambda s: None, stop=lambda: True), 0)

    def test_control_characters_never_reach_the_terminal(self):
        out = io.StringIO()
        hostile = "ok\x1b]52;c;ZXZpbA==\x07 \x1b[2J\x9b31m\rtab\there"
        sessionview._write(out, render(hostile) + render(line({"type": "assistant", "message": {"content": [
            {"type": "text", "text": hostile}]}})), color=True)
        text = out.getvalue()
        self.assertNotIn("\x1b]", text)
        self.assertNotIn("\x1b[2J", text)
        self.assertNotIn("\x9b", text)
        self.assertNotIn("\x07", text)
        self.assertNotIn("\r", text)
        self.assertIn("\t", text)
        self.assertEqual(sessionview.printable("a\x1bb\nc"), "a\ufffdb\ufffdc")

    def test_color_output(self):
        out = io.StringIO()
        sessionview._write(out, [("tool", "▶ Bash"), ("plain", "text")], color=True)
        self.assertEqual(out.getvalue(), "\033[1m▶ Bash\033[0m\ntext\n")


class AliveTests(unittest.TestCase):
    def test_live_exited_and_zombie_processes(self):
        self.assertTrue(session_alive(os.getpid()))
        done = subprocess.Popen([sys.executable, "-c", "pass"])
        done.wait()
        self.assertFalse(session_alive(done.pid))
        zombie = subprocess.Popen([sys.executable, "-c", "pass"])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            stat = subprocess.run(["ps", "-o", "stat=", "-p", str(zombie.pid)], capture_output=True,
                                  text=True).stdout.strip()
            if stat.startswith("Z"):
                break
            time.sleep(0.05)
        self.assertFalse(session_alive(zombie.pid), "an unreaped exited session counts as gone")
        zombie.wait()

    def test_a_reused_pid_is_not_the_session(self):
        from prism_factory.sessions import process_start_time

        self.assertTrue(session_alive(os.getpid(), process_start_time(os.getpid())))
        self.assertFalse(session_alive(os.getpid(), "Thu Jan  1 00:00:00 1970"))


class MainTests(IsolatedTestCase):
    def test_header_body_footer_and_pidfile(self):
        log = self.tmp / "session.log"
        log.write_text("hello\n")
        pidfile = self.tmp / "viewer.pid"
        done = subprocess.Popen([sys.executable, "-c", "pass"])
        done.wait()
        out = io.StringIO()
        slept = []
        code = main(["--pid", str(done.pid), "--pidfile", str(pidfile), "--title", "task-1 worker", "--linger", "5",
                     str(log)], out=out, sleep=slept.append)
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Factory session · task-1 worker", text)
        self.assertIn("closing it does not stop the session", text)
        self.assertIn("hello", text)
        self.assertIn("Session ended. This window closes in 5s.", text)
        self.assertEqual(slept[-1], 5.0)
        self.assertFalse(pidfile.exists())

    def test_terminal_gets_the_title_and_colors(self):
        class Tty(io.StringIO):
            def isatty(self):
                return True

        out = Tty()
        main(["--pid", "999999", "--title", "task-1 worker\x07x", "--linger", "0", str(self.tmp / "none.log")],
             out=out, sleep=lambda s: None)
        self.assertTrue(out.getvalue().startswith("\033]0;task-1 worker\ufffdx\007\033[1;36mFactory session"))

    def test_a_planted_pidfile_or_symlink_is_never_written_or_removed(self):
        target = self.tmp / "victim.txt"
        target.write_text("keep me")
        link = self.tmp / "inbox.viewer.pid"
        link.symlink_to(target)
        out = io.StringIO()
        main(["--pid", "999999", "--pidfile", str(link), "--linger", "0", str(self.tmp / "none.log")], out=out,
             sleep=lambda s: None)
        self.assertEqual(target.read_text(), "keep me")
        self.assertTrue(link.is_symlink(), "a file the viewer did not create is not removed")
        planted = self.tmp / "other.viewer.pid"
        planted.write_text("1")
        main(["--pid", "999999", "--pidfile", str(planted), "--linger", "0", str(self.tmp / "none.log")], out=out,
             sleep=lambda s: None)
        self.assertEqual(planted.read_text(), "1")

    def test_pidfile_in_a_missing_directory_is_skipped(self):
        self.assertIsNone(sessionview._claim_pidfile(self.tmp / "gone" / "x.viewer.pid"))
        claimed = sessionview._claim_pidfile(self.tmp / "x.viewer.pid")
        self.assertEqual(claimed.read_text(), str(os.getpid()))
        self.assertEqual(oct(claimed.stat().st_mode & 0o777), "0o600")
        self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.endswith(".tmp")], [])

    def test_interrupt_and_no_pidfile(self):
        def interrupt(seconds):
            raise KeyboardInterrupt

        out = io.StringIO()
        self.assertEqual(main(["--pid", str(os.getpid()), str(self.tmp / "none.log")], out=out, sleep=interrupt), 0)


if __name__ == "__main__":
    unittest.main()
