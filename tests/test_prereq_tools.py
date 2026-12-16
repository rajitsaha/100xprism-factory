"""Fresh-laptop tool readiness: git, gh, claude, and the factory CLI itself are reported with fixes, never fatal."""

from __future__ import annotations

import unittest

from support import IsolatedTestCase

from prism_factory import prereq


class CheckToolsTests(unittest.TestCase):
    def test_reports_present_and_missing_tools_with_fix_hints(self):
        found = {"git": "/usr/bin/git", "gh": "/opt/homebrew/bin/gh"}
        rows = {r["name"]: r for r in prereq.check_tools(which=lambda name: found.get(name))}

        self.assertEqual(set(rows), {"git", "gh", "claude", "codex", "100xprism-factory"})
        self.assertTrue(rows["git"]["ok"])
        self.assertEqual(rows["git"]["path"], "/usr/bin/git")
        self.assertIsNone(rows["git"]["hint"])
        self.assertFalse(rows["claude"]["ok"])
        self.assertIsNone(rows["claude"]["path"])
        self.assertIn("npm install -g @anthropic-ai/claude-code", rows["claude"]["hint"])
        self.assertFalse(rows["100xprism-factory"]["ok"])
        self.assertIn("PATH", rows["100xprism-factory"]["hint"])

    def test_never_raises_when_nothing_is_installed(self):
        rows = prereq.check_tools(which=lambda name: None)
        self.assertTrue(all(not r["ok"] and r["hint"] for r in rows))


class CliPathHintTests(unittest.TestCase):
    def test_npx_run_says_to_install_globally(self):
        hint = prereq.cli_path_hint(env={"npm_command": "exec", "PATH": ""}, argv0="/x/100xprism-factory")
        self.assertIn("npm install -g 100xprism-factory", hint)

    def test_pip_user_install_names_the_missing_folder(self):
        hint = prereq.cli_path_hint(env={"PATH": "/usr/bin"}, argv0="/Users/me/Library/Python/3.12/bin/100xprism-factory")
        self.assertIn('export PATH="/Users/me/Library/Python/3.12/bin:$PATH', hint)

    def test_uv_install_mentions_update_shell(self):
        hint = prereq.cli_path_hint(env={"PATH": "/usr/bin"}, argv0="/home/me/.local/bin/100xprism-factory")
        self.assertIn("/home/me/.local/bin", hint)
        self.assertIn("uv tool update-shell", hint)

    def test_unknown_launch_gives_every_fix(self):
        hint = prereq.cli_path_hint(env={"PATH": "/usr/bin"}, argv0="-m")
        for fix in ("uv tool update-shell", "pipx ensurepath", "site --user-base"):
            self.assertIn(fix, hint)


class InstallReportsToolsTests(IsolatedTestCase):
    def test_install_output_includes_tool_readiness_without_failing(self):
        code, out, _ = self.cli(["install"])
        self.assertEqual(code, 0, out)
        self.assertEqual({r["name"] for r in out["tools"]}, {"git", "gh", "claude", "codex", "100xprism-factory"})
        for row in out["tools"]:
            self.assertEqual(set(row), {"name", "ok", "path", "hint"})


if __name__ == "__main__":
    unittest.main()
