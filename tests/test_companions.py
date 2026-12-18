"""install keeps 100xprism and prism-ledger current, and `dashboard` with no epic opens the integrated view."""

from __future__ import annotations

import json
import os
import unittest

from support import IsolatedTestCase, mock_env, write_exe

from prism_factory import companions as comp


def which_from(found: dict):
    return lambda name: found.get(name)


class Recorder:
    def __init__(self, results=None):
        self.calls, self.results = [], results or {}

    def __call__(self, argv, timeout=comp.TIMEOUT):
        self.calls.append(argv)
        return self.results.get(argv[0], (True, "ok"))


class PrismTests(unittest.TestCase):
    def test_installs_latest_then_refreshes_setup(self):
        run = Recorder()
        row = comp.install_prism(which_from({"npm": "/bin/npm", "100xprism": "/bin/100xprism"}), run)
        self.assertTrue(row["ok"])
        self.assertEqual(run.calls, [["npm", "install", "-g", "100xprism@latest"], ["/bin/100xprism", "install", "--no-open"]])

    def test_without_npm_reports_a_fix(self):
        row = comp.install_prism(which_from({}), Recorder())
        self.assertFalse(row["ok"])
        self.assertIn("brew install node", row["hint"])

    def test_npm_failure_is_reported_not_raised(self):
        run = Recorder({"npm": (False, "EACCES: permission denied")})
        row = comp.install_prism(which_from({"npm": "/bin/npm"}), run)
        self.assertEqual((row["ok"], row["detail"]), (False, "EACCES: permission denied"))
        self.assertIn("npm install -g 100xprism@latest", row["hint"])

    def test_not_on_path_after_install(self):
        row = comp.install_prism(which_from({"npm": "/bin/npm"}), Recorder())
        self.assertFalse(row["ok"])
        self.assertIn("npm prefix -g", row["hint"])

    def test_setup_failure_is_reported(self):
        run = Recorder({"/bin/100xprism": (False, "boom")})
        row = comp.install_prism(which_from({"npm": "/bin/npm", "100xprism": "/bin/100xprism"}), run)
        self.assertEqual((row["ok"], row["detail"]), (False, "boom"))
        self.assertIn("100xprism install", row["hint"])


class LedgerTests(unittest.TestCase):
    def test_prefers_uv(self):
        run = Recorder()
        row = comp.install_ledger(which_from({"uv": "/bin/uv", "pipx": "/bin/pipx", "prism-ledger": "/bin/prism-ledger"}), run)
        self.assertTrue(row["ok"])
        self.assertEqual(run.calls[0], ["uv", "tool", "install", "--upgrade", "prism-ledger"])
        self.assertEqual(run.calls[1], ["/bin/prism-ledger", "--version"])
        self.assertEqual(row["version"], "ok")

    def test_falls_back_to_pipx(self):
        run = Recorder()
        comp.install_ledger(which_from({"pipx": "/bin/pipx", "prism-ledger": "/bin/prism-ledger"}), run)
        self.assertEqual(run.calls[0], ["pipx", "install", "--force", "prism-ledger"])

    def test_without_uv_or_pipx_reports_a_fix(self):
        row = comp.install_ledger(which_from({}), Recorder())
        self.assertFalse(row["ok"])
        self.assertIn("brew install uv", row["hint"])

    def test_install_failure_is_reported(self):
        row = comp.install_ledger(which_from({"uv": "/bin/uv"}), Recorder({"uv": (False, "No solution found")}))
        self.assertEqual((row["ok"], row["detail"]), (False, "No solution found"))
        self.assertIn("uv tool install --upgrade prism-ledger", row["hint"])

    def test_not_on_path_after_install(self):
        row = comp.install_ledger(which_from({"uv": "/bin/uv"}), Recorder())
        self.assertFalse(row["ok"])
        self.assertIn("uv tool update-shell", row["hint"])

    def test_install_restarts_the_ledger_services_on_the_new_code(self):
        run = Recorder()
        with mock_env(FACTORY_LEDGER_SERVICE=None):
            row = comp.install_ledger(which_from({"uv": "/bin/uv", "prism-ledger": "/bin/prism-ledger"}), run)
        self.assertEqual(run.calls[-1], ["/bin/prism-ledger", "service", "install"])
        self.assertEqual((row["ok"], row["service"]), (True, "installed"))

    def test_service_failure_is_reported_without_failing_the_install(self):
        def run(argv, timeout=comp.TIMEOUT):
            return (False, "Bootstrap failed: 5") if argv[1:] == ["service", "install"] else (True, "ok")

        with mock_env(FACTORY_LEDGER_SERVICE=None):
            row = comp.install_ledger(which_from({"uv": "/bin/uv", "prism-ledger": "/bin/prism-ledger"}), run)
        self.assertEqual((row["ok"], row["service"], row["detail"]), (True, "failed", "Bootstrap failed: 5"))
        self.assertIn("prism-ledger service install", row["hint"])

    def test_services_can_be_switched_off(self):
        run = Recorder()
        with mock_env(FACTORY_LEDGER_SERVICE="off"):
            row = comp.install_ledger(which_from({"uv": "/bin/uv", "prism-ledger": "/bin/prism-ledger"}), run)
        self.assertNotIn(["/bin/prism-ledger", "service", "install"], run.calls)
        self.assertNotIn("service", row)
        self.assertTrue(comp.services_enabled({}))
        for off in ("off", "0", "false", "no", "OFF"):
            self.assertFalse(comp.services_enabled({"FACTORY_LEDGER_SERVICE": off}))


class PortalTests(IsolatedTestCase):
    URL = "https://portal.example"
    FOUND = {"uv": "/bin/uv", "prism-ledger": "/bin/prism-ledger"}

    def ledger(self, run=None, login=True, **kw):
        steps = []

        def record(argv, timeout=comp.TIMEOUT):
            steps.append(argv[1:])
            return run(argv) if run else (True, "ok")

        def sign_in(argv):
            steps.append(argv[1:])
            return login

        with mock_env(FACTORY_LEDGER_SERVICE=kw.pop("service", None)):
            return comp.install_ledger(which_from(self.FOUND), record, kw.pop("portal", self.URL), login=sign_in, **kw), steps

    def save_device(self, text):
        path = self.home / ".config" / "prism-ledger" / "device.json"
        path.parent.mkdir(parents=True)
        path.write_text(text)

    def test_collects_locally_then_signs_in_then_uploads(self):
        row, steps = self.ledger()
        self.assertEqual(steps[-6:], [["--version"], ["scan"], ["service", "install"], ["login", "--portal", self.URL],
                                      ["push"], ["service", "install"]])
        self.assertEqual((row["ok"], row["portal"], row["upload"], row["service"], row["hint"]),
                         (True, "connected", "done", "installed", None))

    def test_without_services_it_still_signs_in_and_uploads(self):
        _, steps = self.ledger(service="off")
        self.assertEqual(steps[-3:], [["scan"], ["login", "--portal", self.URL], ["push"]])

    def test_a_failed_first_upload_says_how_to_retry(self):
        row, steps = self.ledger(lambda argv: (False, "portal down") if argv[1:] == ["push"] else (True, "ok"))
        self.assertEqual((row["portal"], row["upload"]), ("connected", "failed"))
        self.assertIn("portal down", row["hint"])
        self.assertEqual(steps[-1], ["service", "install"])  # the hourly job retries too

    def test_device_code_is_passed_on(self):
        _, steps = self.ledger(device_code=True)
        self.assertIn(["login", "--portal", self.URL, "--device-code"], steps)

    def test_a_connected_machine_is_not_asked_again(self):
        self.save_device(json.dumps({"portal": self.URL, "token": "t"}))
        row, steps = self.ledger()
        self.assertEqual(steps[-2:], [["--version"], ["service", "install"]])
        self.assertEqual(row["portal"], "already connected")
        row, steps = self.ledger(portal="https://other.example")  # a different portal signs in again
        self.assertIn(["login", "--portal", "https://other.example"], steps)

    def test_unreadable_device_files_mean_not_connected(self):
        self.save_device("not json")
        self.assertIsNone(comp.connected_portal())

    def test_a_declined_sign_in_still_installs_and_says_what_to_run(self):
        row, steps = self.ledger(login=False)
        self.assertEqual((row["ok"], row["portal"], row["service"]), (True, "not connected", "installed"))
        self.assertIn(f"100xprism-factory install --portal {self.URL}", row["hint"])
        self.assertIn(["service", "install"], steps)  # collecting locally did not wait for the sign-in
        self.assertNotIn(["push"], steps)

    def test_both_failures_are_reported(self):
        from unittest import mock

        def run(argv):
            return (False, "}") if argv[1:] == ["service", "install"] else (True, "ok")

        with mock.patch.object(comp.sys, "platform", "linux"):
            row, _ = self.ledger(run, login=False)
        self.assertIn("--portal", row["hint"])
        self.assertIn("crontab -e", row["hint"])

    def test_portal_is_reported_when_the_ledger_cannot_be_installed(self):
        row = comp.install_ledger(which_from({}), Recorder(), self.URL)
        self.assertEqual((row["ok"], row["portal"]), (False, "not connected"))

    def test_login_output_stays_off_stdout(self):
        import subprocess
        import sys

        code = ("from prism_factory import companions as c; "
                "p = ['--portal', 'https://portal.example']; "
                "print(c._login(['sh', '-c', 'echo link', *p]), c._login(['sh', '-c', 'exit 1', *p]), "
                "c._login(['/no/such', *p]))")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                             env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
        self.assertEqual(out.stdout.strip(), "True False False")
        self.assertIn("\nlink\n", out.stderr)
        self.assertIn("Press Ctrl-C to skip", out.stderr)

    def test_ctrl_c_skips_the_sign_in(self):
        import contextlib
        import io
        from unittest import mock

        with mock.patch.object(comp.subprocess, "run", side_effect=KeyboardInterrupt), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(comp._login(["x", "login", "--portal", self.URL]))

    def test_portal_address_rules(self):
        self.assertEqual(comp.portal_origin(" https://portal.example/ "), self.URL)
        self.assertEqual(comp.portal_origin("http://localhost:8800"), "http://localhost:8800")
        for bad in ("http://portal.example", "portal.example", "https://portal.example/connect", "https://u:p@portal.example",
                    "https://portal.example?x=1", "https://[bad", ""):
            with self.assertRaises(comp.InvalidInput, msg=bad):
                comp.portal_origin(bad)

    def test_install_passes_the_portal_on(self):
        from unittest import mock

        calls = []
        with mock_env(FACTORY_COMPANIONS="on"), \
                mock.patch.object(comp, "install_companions", lambda **kw: calls.append(kw) or [
                    {"name": "prism-ledger", "ok": True, "version": "1", "hint": None, "upload": "done"}]):
            code, out, err = self.cli(["install", "--portal", self.URL + "/", "--device-code"])
        self.assertEqual(code, 0, out)
        self.assertEqual(calls, [{"portal": self.URL, "device_code": True}])
        self.assertIn(f"Connected to {self.URL}; this machine's usage is uploaded", err)

    def test_invalid_combinations_are_refused_before_any_write(self):
        for argv, switch, expected in ((["--portal", "http://portal.example"], "on", "invalid_portal"),
                                       (["--portal", self.URL, "--no-companions"], "on", "portal_needs_companions"),
                                       (["--portal", self.URL], "off", "portal_needs_companions"),
                                       (["--device-code"], "on", "device_code_needs_portal")):
            with mock_env(FACTORY_COMPANIONS=switch):
                code, out, _ = self.cli(["install", *argv])
            self.assertEqual((code, out["code"]), (2, expected))
        self.assertFalse((self.home / ".claude" / "skills" / "factory").exists())


class HistoryChoiceTests(IsolatedTestCase):
    URL = "https://portal.example"

    def setUp(self):
        super().setUp()
        self.env = mock_env(PRISM_LEDGER_DATABASE_URL=None)
        self.env.__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)

    def quiet(self, fn, *args):
        import contextlib
        import io

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = fn(*args)
        return result, err.getvalue()

    def answer(self, *lines):
        feed = iter([*(line + "\n" for line in lines), "", ""])
        return self.quiet(comp.ask_history, lambda: next(feed))

    def test_answers(self):
        for lines, expected in (((""  ,), (None, True)), (("1",), (None, True)), (("what", "1"), (None, True)),
                                (("2", self.URL + "/"), (self.URL, True)), (("2", ""), (None, True)),
                                ((), (None, False)), (("2",), (None, False))):
            self.assertEqual(self.answer(*lines)[0], expected, lines)
        result, err = self.answer("2", "http://portal.example", self.URL)
        self.assertEqual(result, (self.URL, True))
        self.assertIn("Give --portal the portal's address only", err)

    def choose(self, portal=None, local=False, interactive=True, ask=lambda: ("asked", True)):
        return self.quiet(comp.choose_history, portal, local, interactive, ask)

    def test_asks_once_and_only_at_a_terminal(self):
        self.assertEqual(self.choose()[0], ("asked", True))
        self.assertEqual(self.choose(interactive=False)[0], (None, False))
        comp.save_choice(None)
        self.assertEqual(self.choose()[0], (None, False))

    def test_flags_win(self):
        self.assertEqual(self.choose(portal=self.URL + "/")[0], (self.URL, True))
        self.assertEqual(self.choose(local=True)[0], (None, True))

    def test_an_unfinished_sign_in_resumes_at_a_terminal_only(self):
        comp.save_choice(self.URL)
        self.assertEqual(self.choose()[0], (self.URL, False))
        result, err = self.choose(interactive=False)
        self.assertEqual(result, (None, False))
        self.assertIn(f"install --portal {self.URL}", err)

    def test_a_machine_already_set_up_is_not_asked(self):
        folder = self.home / ".config" / "prism-ledger"
        folder.mkdir(parents=True)
        (folder / ".env").write_text("OTHER=1\n")
        self.assertEqual(self.choose()[0], ("asked", True))
        (folder / ".env").write_text("PRISM_LEDGER_DATABASE_URL=postgresql://x\n")
        self.assertEqual(self.choose()[0], (None, False))
        (folder / ".env").unlink()
        with mock_env(PRISM_LEDGER_DATABASE_URL="postgresql://x"):
            self.assertEqual(self.choose()[0], (None, False))
        (folder / "device.json").write_text(json.dumps({"portal": self.URL, "token": "t"}))
        self.assertEqual(self.choose()[0], (None, False))
        self.assertIn("prism-ledger logout", self.choose(local=True)[1])

    def test_install_remembers_the_answer(self):
        from unittest import mock

        with mock_env(FACTORY_COMPANIONS="on"), mock.patch.object(comp, "install_companions", lambda **kw: []):
            self.cli(["install"])  # no terminal: nothing asked, nothing remembered
            self.assertIsNone(comp.saved_choice())
            self.cli(["install", "--portal", self.URL])
            self.assertEqual(comp.saved_choice(), {"portal": self.URL})
            self.cli(["install", "--local"])
            self.assertEqual(comp.saved_choice(), {"portal": None})
            code, out, _ = self.cli(["install", "--local", "--portal", self.URL])
        self.assertEqual((code, out["code"]), (2, "invalid_arguments"))


class RunAndSwitchTests(unittest.TestCase):
    def test_run_reports_last_line_and_status(self):
        self.assertEqual(comp._run(["sh", "-c", "echo one; echo two"]), (True, "two"))
        self.assertEqual(comp._run(["sh", "-c", "exit 3"]), (False, "exit 3"))
        self.assertFalse(comp._run(["/no/such/binary"])[0])
        self.assertEqual(comp._run(["sleep", "5"], timeout=0.2), (False, "timed out after 0s"))

    def test_enabled_switch(self):
        self.assertTrue(comp.enabled({}))
        for off in ("off", "0", "false", "no", "OFF"):
            self.assertFalse(comp.enabled({"FACTORY_COMPANIONS": off}))


class InstallCompanionsTests(IsolatedTestCase):
    def test_install_runs_companions_when_enabled(self):
        calls = []
        with mock_env(FACTORY_COMPANIONS="on"):
            from unittest import mock

            with mock.patch.object(comp, "install_companions", lambda **kw: calls.append(kw) or [{"name": "x", "ok": True,
                                   "version": "1", "hint": None}]):
                code, out, err = self.cli(["install"])
        self.assertEqual(code, 0, out)
        self.assertEqual(calls, [{"portal": None, "device_code": False}])
        self.assertEqual(out["companions"][0]["name"], "x")
        self.assertIn("x: ready (v1)", err)

    def test_no_companions_flag_and_test_default_skip_them(self):
        with mock_env(FACTORY_COMPANIONS="on"):
            code, out, _ = self.cli(["install", "--no-companions"])
        self.assertEqual(code, 0, out)
        self.assertIsNone(out["companions"])
        code, out, _ = self.cli(["install"])  # FACTORY_COMPANIONS=off in tests
        self.assertIsNone(out["companions"])


class OverviewDashboardTests(IsolatedTestCase):
    def test_missing_ledger_explains_how_to_get_it(self):
        from prism_factory.context import Context

        with mock_env(FACTORY_LEDGER_BIN=str(self.bin / "no-such-ledger")):
            code, out, _ = self.cli(["dashboard"], ctx=Context(state_dir=self.tmp))
        self.assertEqual(out["code"], "ledger_missing")
        self.assertIn("100xprism-factory install", out["message"])

    def test_runs_ledger_dashboard_with_this_factory_database(self):
        from prism_factory.context import Context

        log = self.tmp / "ledger.log"
        fake = write_exe(self.bin / "prism-ledger", f'#!/bin/sh\necho "$@ $FACTORY_SQLITE_PATH" > "{log}"\n')
        with mock_env(FACTORY_LEDGER_BIN=str(fake)):
            code, out, err = self.cli(["dashboard", "--port", "8799", "--open"], ctx=Context(state_dir=self.tmp))
        self.assertEqual((code, out["code"], out["port"]), (0, "dashboard_stopped", 8799))
        self.assertEqual(log.read_text().strip(), f"dashboard --port 8799 --open {self.tmp / 'factory.sqlite3'}")
        self.assertIn("Integrated dashboard", err)

    def test_runs_ledger_dashboard_with_this_factory_postgres(self):
        from prism_factory.context import Context

        log = self.tmp / "ledger.log"
        (self.tmp / "backend.json").write_text(json.dumps({"backend": "postgres", "managed": False}))
        fake = write_exe(self.bin / "prism-ledger", f'#!/bin/sh\necho "$PRISM_LEDGER_FACTORY_DATABASE_URL|'
                                                    f'${{FACTORY_SQLITE_PATH:-none}}" > "{log}"\n')
        with mock_env(FACTORY_LEDGER_BIN=str(fake), FACTORY_DATABASE_URL="postgresql://u:p@db/factory",
                      PRISM_LEDGER_FACTORY_DATABASE_URL="postgresql://stale/other", FACTORY_SQLITE_PATH=None):
            code, out, _ = self.cli(["dashboard"], ctx=Context(state_dir=self.tmp))
        self.assertEqual((code, out["code"]), (0, "dashboard_stopped"))
        self.assertEqual(log.read_text().strip(), "postgresql://u:p@db/factory|none")

    def test_ledger_failure_is_a_conflict(self):
        from prism_factory.context import Context

        fake = write_exe(self.bin / "prism-ledger", "#!/bin/sh\nexit 4\n")
        with mock_env(FACTORY_LEDGER_BIN=str(fake)):
            code, out, _ = self.cli(["dashboard"], ctx=Context(state_dir=self.tmp))
        self.assertEqual(out["code"], "dashboard_failed")

    def test_max_seconds_stops_a_running_dashboard(self):
        from prism_factory.context import Context

        fake = write_exe(self.bin / "prism-ledger", "#!/bin/sh\nsleep 5\n")
        with mock_env(FACTORY_LEDGER_BIN=str(fake)):
            code, out, _ = self.cli(["dashboard", "--max-seconds", "0.2"], ctx=Context(state_dir=self.tmp))
        self.assertEqual((code, out["code"], out["port"]), (0, "dashboard_stopped", 8766))


if __name__ == "__main__":
    unittest.main()
