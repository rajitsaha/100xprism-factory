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

            with mock.patch.object(comp, "install_companions", lambda: calls.append(1) or [{"name": "x", "ok": True,
                                   "version": "1", "hint": None}]):
                code, out, err = self.cli(["install"])
        self.assertEqual(code, 0, out)
        self.assertEqual(calls, [1])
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
