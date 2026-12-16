"""T09 · live dashboard UI: fixture graph, labels, evidence, accessibility, serving."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest
import urllib.request
from importlib import resources
from pathlib import Path

from support import ROOT, IsolatedTestCase

from prism_factory import dashboard
from prism_factory.demo import build_graph_fixture
from prism_factory.store import Store

JS = ROOT / "src" / "prism_factory" / "resources" / "dashboard.js"
HTML = ROOT / "src" / "prism_factory" / "resources" / "dashboard.html"


class FixtureTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.db = self.tmp / "fixture.sqlite3"
        self.fixture = build_graph_fixture(self.db)
        with Store(self.db) as store:
            self.snap = dashboard.snapshot(store, self.fixture["repo"], self.fixture["epic_id"])

    def test_fixture_has_root_six_states_failed_candidate_budget_and_waiting_downstream(self):
        labels = {t["label"] for t in self.snap["tasks"]}
        self.assertTrue({"Running", "Stopped", "Passed", "Failed", "Retired", "Waiting"} <= labels)
        self.assertIn("orchestrator", self.snap)
        ui = next(t for t in self.snap["tasks"] if t["title"] == "Checkout UI")
        self.assertTrue(ui["fix_budget_exhausted"])
        self.assertEqual((ui["evidence"]["ci"]["result"], ui["evidence"]["ci"]["sha"]), ("fail", ui["candidate_sha"]))
        e2e = next(t for t in self.snap["tasks"] if t["title"] == "End-to-end checkout")
        self.assertIn(ui["task_id"], e2e["reason"])
        retired = next(t for t in self.snap["tasks"] if t["label"] == "Retired")
        self.assertIn("successor TASK-9", retired["reason"])

    @unittest.skipUnless(shutil.which("node"), "node is required for the UI logic tests")
    def test_ui_logic_against_fixture_with_node(self):
        fixture = self.tmp / "snapshot.json"
        fixture.write_text(json.dumps(self.snap))
        env = {**os.environ, "FACTORY_FIXTURE": str(fixture), "FACTORY_DASHBOARD_JS": str(JS)}
        proc = subprocess.run(["node", "--test", str(ROOT / "tests" / "js" / "dashboard.test.mjs")],
                              capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-3000:])
        self.assertRegex(proc.stdout, r"(#|ℹ) pass [1-9]")
        self.assertRegex(proc.stdout, r"(#|ℹ) fail 0")


class MarkupTests(unittest.TestCase):
    def setUp(self):
        self.html = HTML.read_text()
        self.js = JS.read_text()

    def test_accessibility_and_layout_hooks(self):
        self.assertIn('aria-live="polite"', self.html)
        self.assertIn('name="viewport"', self.html)
        self.assertRegex(self.html, r"@media \(max-width: \d+px\)")
        self.assertIn(":focus-visible", self.html)
        self.assertIn('<script src="/dashboard.js"></script>', self.html)
        self.assertNotRegex(self.html, r"<script>(?!</script>)", "no inline scripts (CSP script-src 'self')")
        for needle in ('"Task graph"', '"Worktrees"', '"Evidence"', '"Spend"', "aria-pressed", 'el("caption"',
                       "Data may be stale", "focusTask", 'scope: "col"'):
            self.assertIn(needle, self.html + self.js, needle)

    def test_no_external_resources(self):
        self.assertIsNone(re.search(r"https?://(?!www\.w3\.org/2000/svg)", self.html + self.js.replace(
            "https://", "")))

    def test_packaged(self):
        for name in ("dashboard.html", "dashboard.js"):
            self.assertTrue(resources.files("prism_factory").joinpath(f"resources/{name}").is_file(), name)


class ServingTests(IsolatedTestCase):
    def test_server_serves_ui_and_script_with_strict_csp(self):
        db = self.tmp / "fixture.sqlite3"
        fixture = build_graph_fixture(db)
        server = dashboard.DashboardServer(db, repo=fixture["repo"], epic_id=fixture["epic_id"], token="t").start()
        try:
            for path, ctype in (("/", "text/html"), ("/dashboard.js", "text/javascript")):
                with urllib.request.urlopen(f"http://127.0.0.1:{server.port}{path}", timeout=10) as resp:
                    self.assertTrue(resp.headers["Content-Type"].startswith(ctype))
                    csp = resp.headers["Content-Security-Policy"]
                    self.assertIn("script-src 'self';", csp)
                    self.assertIn("frame-ancestors 'none'", csp)
        finally:
            server.stop()

    def test_cli_fixture_dashboard(self):
        from prism_factory.context import Context

        code, out, err = self.cli(["dashboard", "--fixture", "--max-seconds", "0.1"], ctx=Context(state_dir=self.tmp))
        self.assertEqual((code, out["code"]), (0, "dashboard_stopped"))
        self.assertIn("#token=", err)
        os.environ["FACTORY_LEDGER_BIN"] = str(self.tmp / "no-such-ledger")
        try:  # no epic: the integrated dashboard, which needs prism-ledger
            code, out, _ = self.cli(["dashboard"], ctx=Context(state_dir=self.tmp))
        finally:
            os.environ.pop("FACTORY_LEDGER_BIN", None)
        self.assertEqual(out["code"], "ledger_missing")


if __name__ == "__main__":
    unittest.main()
