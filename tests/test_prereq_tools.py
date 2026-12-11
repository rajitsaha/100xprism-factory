"""Fresh-laptop tool readiness: git, gh, and claude are reported with fixes, never fatal."""

from __future__ import annotations

import unittest

from support import IsolatedTestCase

from prism_factory import prereq


class CheckToolsTests(unittest.TestCase):
    def test_reports_present_and_missing_tools_with_fix_hints(self):
        found = {"git": "/usr/bin/git", "gh": "/opt/homebrew/bin/gh"}
        rows = {r["name"]: r for r in prereq.check_tools(which=lambda name: found.get(name))}

        self.assertEqual(set(rows), {"git", "gh", "claude"})
        self.assertTrue(rows["git"]["ok"])
        self.assertEqual(rows["git"]["path"], "/usr/bin/git")
        self.assertIsNone(rows["git"]["hint"])
        self.assertFalse(rows["claude"]["ok"])
        self.assertIsNone(rows["claude"]["path"])
        self.assertIn("npm install -g @anthropic-ai/claude-code", rows["claude"]["hint"])

    def test_never_raises_when_nothing_is_installed(self):
        rows = prereq.check_tools(which=lambda name: None)
        self.assertTrue(all(not r["ok"] and r["hint"] for r in rows))


class InstallReportsToolsTests(IsolatedTestCase):
    def test_install_output_includes_tool_readiness_without_failing(self):
        code, out, _ = self.cli(["install"])
        self.assertEqual(code, 0, out)
        self.assertEqual({r["name"] for r in out["tools"]}, {"git", "gh", "claude"})
        for row in out["tools"]:
            self.assertEqual(set(row), {"name", "ok", "path", "hint"})


if __name__ == "__main__":
    unittest.main()
