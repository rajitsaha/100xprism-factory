"""T01 · install the Factory skill and run from a checkout."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from support import ROOT, IsolatedTestCase, python_cmd, tree_snapshot, write_exe

from prism_factory import __version__, install, paths


class InstallSkillTests(IsolatedTestCase):
    def skill_path(self) -> Path:
        return self.home / ".claude" / "skills" / "factory" / "SKILL.md"

    def test_first_install_writes_versioned_skill_in_isolated_home(self):
        code, out, err = self.cli(["install"])
        self.assertEqual(code, 0, out)
        self.assertEqual(out["code"], "skill_installed")
        self.assertEqual(out["skill_path"], str(self.skill_path()))
        self.assertEqual(out["version"], __version__)
        text = self.skill_path().read_text()
        self.assertIn("name: factory", text)
        self.assertIn(f"100xprism-factory {__version__}", text)
        self.assertNotIn("{{VERSION}}", text)
        self.assertIn(str(self.skill_path()), err)

    def test_second_install_is_byte_identical(self):
        self.cli(["install"])
        before = tree_snapshot(self.home / ".claude")
        code, out, _ = self.cli(["install"])
        self.assertEqual(code, 0)
        self.assertEqual(out["code"], "skill_unchanged")
        self.assertEqual(tree_snapshot(self.home / ".claude"), before)

    def test_upgrade_replaces_unchanged_factory_owned_file(self):
        with paths_lock(self):
            install.install_skill(version="0.0.1")
        self.assertIn("0.0.1", self.skill_path().read_text())
        code, out, _ = self.cli(["install"])
        self.assertEqual(code, 0, out)
        self.assertEqual(out["code"], "skill_upgraded")
        self.assertIn(__version__, self.skill_path().read_text())

    def test_user_authored_skill_is_a_conflict_and_left_intact(self):
        self.skill_path().parent.mkdir(parents=True)
        self.skill_path().write_bytes(b"my own skill\n")
        code, out, _ = self.cli(["install"])
        self.assertEqual(code, 3)
        self.assertEqual(out["code"], "skill_conflict")
        self.assertEqual(out["path"], str(self.skill_path()))
        self.assertEqual(self.skill_path().read_bytes(), b"my own skill\n")

    def test_locally_modified_generated_skill_is_a_conflict(self):
        self.cli(["install"])
        modified = self.skill_path().read_bytes() + b"\nlocal edit\n"
        self.skill_path().write_bytes(modified)
        with paths_lock(self):
            with self.assertRaises(Exception) as caught:
                install.install_skill(version="9.9.9")
        self.assertEqual(caught.exception.code, "skill_conflict")
        self.assertEqual(self.skill_path().read_bytes(), modified)

    def test_symlinked_destination_is_rejected(self):
        real = self.tmp / "elsewhere"
        real.mkdir()
        skills = self.home / ".claude" / "skills"
        skills.mkdir(parents=True)
        (skills / "factory").symlink_to(real, target_is_directory=True)
        code, out, _ = self.cli(["install"])
        self.assertEqual(code, 3)
        self.assertEqual(out["code"], "destination_symlink")
        self.assertEqual(list(real.iterdir()), [])

    def test_unrelated_settings_and_skills_stay_byte_identical(self):
        claude = self.home / ".claude"
        (claude / "skills" / "other").mkdir(parents=True)
        (claude / "skills" / "other" / "SKILL.md").write_bytes(b"---\nname: other\n---\nkeep\n")
        (claude / "settings.json").write_bytes(b'{"theme":  "dark"}\n')
        before = {k: v for k, v in tree_snapshot(claude).items()}
        self.assertEqual(self.cli(["install"])[0], 0)
        after = tree_snapshot(claude)
        for key, value in before.items():
            self.assertEqual(after[key], value, key)

    def test_interrupted_upgrade_still_recognizes_owned_file(self):
        with paths_lock(self):
            install.install_skill(version="0.0.1")
        # Simulate a crash after the manifest recorded the new hash but before
        # the skill was replaced: the old bytes must still upgrade cleanly.
        real_atomic = install.atomic_write

        def crash_on_skill(path, data, mode=0o644):
            if path.name == "SKILL.md":
                raise KeyboardInterrupt
            return real_atomic(path, data, mode)

        install.atomic_write = crash_on_skill
        try:
            with self.assertRaises(KeyboardInterrupt), paths_lock(self):
                install.install_skill(version="0.0.2")
        finally:
            install.atomic_write = real_atomic
        self.assertIn("0.0.1", self.skill_path().read_text())
        self.assertEqual([p.name for p in self.skill_path().parent.iterdir() if p.name.endswith(".tmp")], [])
        with paths_lock(self):
            _, outcome = install.install_skill(version="0.0.2")
        self.assertEqual(outcome, "upgraded")


class DockerReadinessTests(IsolatedTestCase):
    def assert_blocked_without_writes(self, expected_code: str):
        code, out, err = self.cli(["install"])
        self.assertEqual(code, 3)
        self.assertEqual(out["code"], expected_code)
        self.assertIn("Docker", out["message"])
        self.assertFalse((self.home / ".claude").exists(), "skill dir must not be created")
        self.assertFalse(self.state_root.exists(), "no Factory state or database may be created")

    def test_missing_docker_cli_blocks_install_before_writes(self):
        self.set_docker("missing")
        self.assert_blocked_without_writes("docker_cli_missing")

    def test_unreachable_engine_blocks_install_before_writes(self):
        self.set_docker("down")
        self.assert_blocked_without_writes("docker_engine_unreachable")

    def test_unreachable_engine_does_not_replace_existing_skill(self):
        self.cli(["install"])
        before = tree_snapshot(self.home / ".claude")
        self.set_docker("down")
        with paths_lock(self):
            install.install_skill(version="0.0.1")  # make an upgrade pending
        pending = tree_snapshot(self.home / ".claude")
        self.assertNotEqual(pending, before)
        code, out, _ = self.cli(["install"])
        self.assertEqual(out["code"], "docker_engine_unreachable")
        self.assertEqual(tree_snapshot(self.home / ".claude"), pending)


class DevLauncherTests(IsolatedTestCase):
    def launch(self, *argv: str, extra_env: dict | None = None) -> tuple[int, dict, str]:
        env = {**os.environ, **(extra_env or {})}
        proc = subprocess.run(
            [*python_cmd(), str(ROOT / "scripts" / "dev_factory.py"), *argv],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )
        lines = [l for l in proc.stdout.splitlines() if l.strip()]
        self.assertEqual(len(lines), 1, proc.stdout + proc.stderr)
        try:
            return proc.returncode, json.loads(lines[0]), proc.stderr
        except ValueError:
            self.fail(f"non-JSON stdout: {proc.stdout!r} stderr: {proc.stderr[-800:]!r}")

    def test_loads_checkout_even_with_installed_binary_and_package(self):
        # An "installed" Factory on PATH and on PYTHONPATH must not win.
        fake_site = self.tmp / "site"
        pkg = fake_site / "prism_factory"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("raise SystemExit('installed copy loaded')\n")
        write_exe(self.bin / "100xprism-factory", "#!/bin/sh\necho installed\n")
        code, out, err = self.launch(
            "version",
            extra_env={"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "PYTHONPATH": str(fake_site)},
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out["mode"], "dev")
        self.assertEqual(out["source_root"], str(ROOT))
        self.assertIn(str(ROOT), err)

    def test_state_stays_outside_checkout(self):
        code, out, _ = self.launch("version")
        self.assertEqual(code, 0)
        dev_root = self.state_root / "dev"
        dirs = list(dev_root.iterdir())
        self.assertEqual(len(dirs), 1)
        self.assertEqual(dirs[0].name, paths.checkout_key(ROOT))
        self.assertFalse(paths.is_within(dirs[0], ROOT))

    def test_dev_mode_rejects_workers_github_and_deploys(self):
        for argv in (["task", "run", "TASK-1"], ["plan", "publish", "EPIC-1"], ["release", "stage", "EPIC-1", "--policy", "p.json"]):
            code, out, _ = self.launch(*argv)
            self.assertEqual(code, 3, argv)
            self.assertEqual(out["code"], "capability_denied", argv)
            self.assertEqual(out["source_root"], str(ROOT))

    def test_dev_mode_rejects_install(self):
        code, out, _ = self.launch("install")
        self.assertEqual(code, 3)
        self.assertEqual(out["code"], "capability_denied")
        self.assertFalse((self.home / ".claude").exists())

    def test_missing_docker_blocks_first_use_before_state(self):
        for mode, expected in (("missing", "docker_cli_missing"), ("down", "docker_engine_unreachable")):
            with self.subTest(mode=mode):
                self.set_docker(mode)
                code, out, _ = self.launch("version")
                self.assertEqual(code, 3)
                self.assertEqual(out["code"], expected)
                self.assertEqual(out["source_root"], str(ROOT))
                self.assertFalse(self.state_root.exists())


class InvalidArgumentsTests(IsolatedTestCase):
    def test_unknown_command_uses_error_envelope(self):
        code, out, _ = self.cli(["bogus"])
        self.assertEqual(code, 2)
        self.assertEqual(out["status"], "error")
        self.assertEqual(out["code"], "invalid_arguments")
        self.assertEqual(out["schema_version"], 1)

    def test_version_and_installed_mode_has_no_source_root(self):
        code, out, _ = self.cli(["version"])
        self.assertEqual((code, out["code"], out["mode"]), (0, "version", "installed"))
        self.assertNotIn("source_root", out)

    def test_version_flag_matches_the_version_command(self):
        self.assertEqual(self.cli(["--version"])[:2], self.cli(["version"])[:2])

    def test_unexpected_failure_exits_1_with_envelope(self):
        from prism_factory import cli

        original = cli._HANDLERS["version"]
        cli._HANDLERS["version"] = lambda ctx, args: 1 / 0
        try:
            code, out, err = self.cli(["version"])
        finally:
            cli._HANDLERS["version"] = original
        self.assertEqual((code, out["code"]), (1, "unexpected_error"))
        self.assertIn("ZeroDivisionError", err)

    def test_installed_mode_allows_guarded_commands_past_capability_check(self):
        for argv in (["task", "run", "TASK-1"], ["plan", "publish", "EPIC-1"], ["release", "stage", "EPIC-1", "--policy", "p.json"]):
            code, out, _ = self.cli(argv)
            self.assertNotEqual(out["code"], "capability_denied", argv)


class EdgeCaseTests(IsolatedTestCase):
    def test_unsupported_database_rejected_before_writes(self):
        from prism_factory.errors import Conflict

        with self.assertRaises(Conflict) as caught:
            install.install(database="oracle")
        self.assertEqual(caught.exception.code, "unsupported_database")
        self.assertFalse((self.home / ".claude").exists())

    def test_skill_path_that_is_a_file_or_directory_conflicts(self):
        skills = self.home / ".claude" / "skills"
        skills.mkdir(parents=True)
        (skills / "factory").write_text("not a dir")
        with paths_lock(self), self.assertRaises(Exception) as caught:
            install.install_skill()
        self.assertEqual(caught.exception.code, "skill_conflict")
        (skills / "factory").unlink()
        (skills / "factory" / "SKILL.md").mkdir(parents=True)
        with paths_lock(self), self.assertRaises(Exception) as caught:
            install.install_skill()
        self.assertEqual(caught.exception.code, "skill_conflict")

    def test_corrupt_or_foreign_manifest_is_not_ownership(self):
        skill_dir = self.home / ".claude" / "skills" / "factory"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("someone else's\n")
        for manifest in ("{not json", json.dumps({"owner": "other", "written_sha256": []})):
            (skill_dir / install.MANIFEST_NAME).write_text(manifest)
            with paths_lock(self), self.assertRaises(Exception) as caught:
                install.install_skill()
            self.assertEqual(caught.exception.code, "skill_conflict")

    def test_atomic_write_cleans_up_temp_file_on_failure(self):
        target = self.tmp / "out.txt"
        with self.assertRaises(TypeError):
            install.atomic_write(target, "not bytes")  # type: ignore[arg-type]
        self.assertEqual(list(self.tmp.glob(".out.txt.*")), [])

    def test_claude_config_dir_and_xdg_overrides(self):
        from support import mock_env

        with mock_env(CLAUDE_CONFIG_DIR=str(self.tmp / "cfg"), XDG_STATE_HOME=str(self.tmp / "xdg")):
            self.assertEqual(paths.installed_skill_dir(), self.tmp / "cfg" / "skills" / "factory")
            self.assertEqual(paths.state_root(), self.tmp / "xdg" / "100xprism-factory")
            # The lock directory ignores XDG_STATE_HOME by design.
            self.assertEqual(paths.lock_dir(), self.home / ".local" / "state" / "100xprism-factory" / "locks")
            self.assertEqual(paths.default_database_path().parent, self.tmp / "xdg" / "100xprism-factory")

    def test_dev_state_inside_checkout_is_rejected(self):
        from prism_factory.context import dev_context
        from support import mock_env

        checkout = self.tmp / "checkout"
        checkout.mkdir()
        with mock_env(XDG_STATE_HOME=str(checkout / "state")):
            with self.assertRaises(Exception) as caught:
                dev_context(checkout)
        self.assertEqual(caught.exception.code, "state_inside_checkout")

    def test_dev_context_paths(self):
        from prism_factory.context import dev_context

        checkout = self.tmp / "checkout"
        checkout.mkdir()
        ctx = dev_context(checkout)
        self.assertEqual(ctx.database_path, paths.dev_state_dir(checkout) / "factory.sqlite3")
        self.assertEqual(ctx.envelope_extras(), {"mode": "dev", "source_root": str(checkout)})
        ctx.require("local_draft")

    def test_docker_probe_timeout_and_oserror(self):
        from unittest import mock

        from prism_factory import prereq

        with mock.patch.object(prereq.subprocess, "run", side_effect=prereq.subprocess.TimeoutExpired("docker", 1)):
            self.assertEqual(prereq.check_docker().code, "docker_engine_unreachable")
        with mock.patch.object(prereq.subprocess, "run", side_effect=OSError("exec format error")):
            self.assertEqual(prereq.check_docker().code, "docker_cli_missing")
        write_exe(self.bin / "docker", "#!/bin/sh\nexit 0\n")  # succeeds with no version
        self.assertEqual(prereq.check_docker().code, "docker_engine_unreachable")
        with mock.patch.dict(os.environ, {"FACTORY_DOCKER_BIN": "definitely-not-a-docker-binary"}):
            self.assertEqual(prereq.check_docker().code, "docker_cli_missing")


class paths_lock:
    """Hold the installer lock like ``install.install`` does."""

    def __init__(self, case: IsolatedTestCase):
        self.cm = install.file_lock(paths.lock_dir() / "install.lock")

    def __enter__(self):
        return self.cm.__enter__()

    def __exit__(self, *exc):
        return self.cm.__exit__(*exc)


if __name__ == "__main__":
    unittest.main()
