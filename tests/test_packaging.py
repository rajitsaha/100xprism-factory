"""Release packaging: one version across PyPI, npm, and the module; the npm launcher."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
import unittest

from support import ROOT, IsolatedTestCase, write_exe

import prism_factory

BIN = ROOT / "npm" / "bin" / "100xprism-factory.js"
NODE = shutil.which("node")


class VersionTests(unittest.TestCase):
    def test_pyproject_npm_and_module_versions_agree(self):
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        package = json.loads((ROOT / "package.json").read_text())
        self.assertEqual(pyproject["version"], prism_factory.__version__)
        self.assertEqual(package["version"], prism_factory.__version__)
        self.assertEqual(package["name"], pyproject["name"])
        self.assertEqual(list(package["bin"]), list(pyproject["scripts"]))

    def test_npm_package_ships_only_the_launcher(self):
        package = json.loads((ROOT / "package.json").read_text())
        self.assertEqual(package["files"], ["npm/"])
        self.assertTrue((ROOT / package["bin"]["100xprism-factory"]).is_file())
        self.assertTrue(os.access(BIN, os.X_OK))

    def test_the_price_table_is_prism_ledgers_file_not_a_copy(self):
        ours = ROOT / "src" / "prism_factory" / "_prism_pricing.py"
        self.assertTrue(ours.is_symlink())
        self.assertEqual(ours.resolve(), (ROOT / "prism-ledger/src/prism_ledger/scanner/pricing.py").resolve())


@unittest.skipUnless(NODE, "node is required for the npm launcher tests")
class LauncherTests(IsolatedTestCase):
    def launch(self, args: list[str], **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([NODE, str(BIN), *args], capture_output=True, text=True, timeout=60,
                              env={"HOME": str(self.home), **env})

    def runner(self, name: str, exit_code: int = 0) -> str:
        """A stand-in runner that prints its own name and arguments, one per line."""
        bindir = self.tmp / f"bin-{name}"
        write_exe(bindir / name, f'#!/bin/sh\necho "{name}"\nfor a in "$@"; do echo "$a"; done\nexit {exit_code}\n')
        return str(bindir)

    def test_launcher_logic_with_node(self):
        proc = subprocess.run([NODE, "--test", str(ROOT / "tests" / "js" / "launcher.test.mjs")],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr[-3000:])
        self.assertRegex(proc.stdout, r"(#|ℹ) pass [1-9]")
        self.assertRegex(proc.stdout, r"(#|ℹ) fail 0")

    def test_uvx_runs_the_matching_pypi_version(self):
        proc = self.launch(["doctor", "--repo", "a b"], PATH=self.runner("uvx"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        spec = f"100xprism-factory=={prism_factory.__version__}"
        self.assertEqual(proc.stdout.splitlines(),
                         ["uvx", "--from", spec, "100xprism-factory", "doctor", "--repo", "a b"])

    def test_pipx_is_the_fallback_and_exit_codes_pass_through(self):
        proc = self.launch(["status", "EPIC-1"], PATH=self.runner("pipx", exit_code=4))
        self.assertEqual(proc.returncode, 4)
        spec = f"100xprism-factory=={prism_factory.__version__}"
        self.assertEqual(proc.stdout.splitlines(),
                         ["pipx", "run", "--spec", spec, "100xprism-factory", "status", "EPIC-1"])

    def test_override_runs_an_installed_cli_directly(self):
        cli = write_exe(self.tmp / "cli", '#!/bin/sh\necho "direct $*"\n')
        proc = self.launch(["version"], PATH=self.runner("uvx"), PRISM_FACTORY_CLI=str(cli))
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "direct version"))

    def test_no_runner_explains_what_to_install(self):
        proc = self.launch(["version"], PATH=str(self.tmp / "empty"))
        self.assertEqual(proc.returncode, 127)
        self.assertIn("uv or pipx", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_unrunnable_override_reports_the_failure(self):
        proc = self.launch(["version"], PATH="", PRISM_FACTORY_CLI=str(self.tmp / "missing"))
        self.assertEqual(proc.returncode, 127)
        self.assertIn("could not run", proc.stderr)

    def test_signal_death_is_not_reported_as_success(self):
        cli = write_exe(self.tmp / "cli", "#!/bin/sh\nkill -TERM $$\n")
        proc = self.launch(["version"], PATH="/usr/bin:/bin", PRISM_FACTORY_CLI=str(cli))
        self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
