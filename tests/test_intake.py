"""T02 · resolve the repo and classify /factory input."""

from __future__ import annotations

import unittest
from pathlib import Path

from support import IsolatedTestCase, git, make_repo, write_exe

from prism_factory.context import Context
from prism_factory.errors import Conflict, FactoryError, InvalidInput, NotFound
from prism_factory.intake import EmptyLookup, classify_input, resolve
from prism_factory.repo import canonicalize_origin, discover_repo, redact_url


class FakeLookup:
    def __init__(self, epics=None, tasks=None, repos=(), fail=False):
        self.epics = epics or {}
        self.tasks = tasks or {}
        self.repos = set(repos)
        self.fail = fail
        self.calls: list[tuple] = []

    def _check(self, *call):
        self.calls.append(call)
        if self.fail:
            raise RuntimeError("database is locked")

    def repo_known(self, repo):
        self._check("repo_known", repo)
        return repo in self.repos

    def get_epic(self, repo, epic_id):
        self._check("get_epic", repo, epic_id)
        return self.epics.get((repo, epic_id))

    def get_task(self, repo, task_id):
        self._check("get_task", repo, task_id)
        return self.tasks.get((repo, task_id))


REPO = "github.com/example/checkout"


class ClassifyTests(unittest.TestCase):
    def test_feature_text_is_preserved_exactly(self):
        text = "  Show card availability\n$(rm -rf /); `id` | tee >out && echo 'x' \"y\"\n"
        c = classify_input(text)
        self.assertEqual((c.intent, c.item_id), ("feature", None))
        self.assertEqual(c.text, text)

    def test_exact_ids_case_insensitive_and_trimmed(self):
        self.assertEqual(classify_input("EPIC-42").item_id, "EPIC-42")
        self.assertEqual(classify_input("  task-107\n").item_id, "TASK-107")
        self.assertEqual(classify_input("Epic-7").intent, "epic")
        self.assertEqual(classify_input("tAsK-1").intent, "task")

    def test_malformed_prefixed_tokens_are_invalid(self):
        for token in ("TASK-0", "TASK-007", "EPIC-", "EPIC-abc", "TASK107", "TASK_107", "task-1x", "EPIC-−1", "TASK-١"):
            with self.subTest(token=token), self.assertRaises(InvalidInput) as caught:
                classify_input(token)
            self.assertEqual(caught.exception.code, "invalid_input")
            self.assertEqual(caught.exception.exit_code, 2)

    def test_valid_id_followed_by_text_is_ambiguous(self):
        for text in ("TASK-107 continue", "epic-42\nplease resume"):
            with self.subTest(text=text), self.assertRaises(InvalidInput) as caught:
                classify_input(text)
            self.assertEqual(caught.exception.code, "ambiguous_input")

    def test_prefixed_feature_sentences_are_feature_text(self):
        for text in ("Task-based retry for checkout", "Epics should load faster", "TASK-0 is not an id here"):
            with self.subTest(text=text):
                self.assertEqual(classify_input(text).intent, "feature")

    def test_unicode_digits_are_not_ids(self):
        with self.assertRaises(InvalidInput):
            classify_input("TASK-１２")  # full-width digits

    def test_empty_input_is_invalid(self):
        with self.assertRaises(InvalidInput):
            classify_input("  \n\t ")


class ResolveTests(unittest.TestCase):
    def test_feature_requests_repo_confirmation_when_repo_unknown(self):
        out = resolve(classify_input("Add card status"), REPO, FakeLookup())
        self.assertEqual(out["code"], "intake_required")
        self.assertTrue(out["repo_confirmation_required"])
        out = resolve(classify_input("Add card status"), REPO, FakeLookup(repos=[REPO]))
        self.assertFalse(out["repo_confirmation_required"])
        self.assertEqual(out["next_action"], "draft_plan")

    def test_found_epic_and_task(self):
        lookup = FakeLookup(
            epics={(REPO, "EPIC-1"): {"epic_id": "EPIC-1", "next_action": "publish_plan"}},
            tasks={(REPO, "TASK-2"): {"task_id": "TASK-2", "epic_id": "EPIC-1"}},
        )
        epic = resolve(classify_input("epic-1"), REPO, lookup)
        self.assertEqual((epic["code"], epic["next_action"]), ("epic_found", "publish_plan"))
        task = resolve(classify_input("TASK-2"), REPO, lookup)
        self.assertEqual((task["code"], task["epic_id"]), ("task_found", "EPIC-1"))

    def test_valid_id_missing_from_current_repo_is_not_found(self):
        lookup = FakeLookup(epics={("github.com/other/repo", "EPIC-1"): {"epic_id": "EPIC-1"}})
        for text in ("EPIC-1", "TASK-9"):
            with self.subTest(text=text), self.assertRaises(NotFound) as caught:
                resolve(classify_input(text), REPO, lookup)
            self.assertEqual((caught.exception.code, caught.exception.exit_code), ("not_found", 4))

    def test_failed_lookup_never_falls_back_to_feature(self):
        lookup = FakeLookup(fail=True)
        for text in ("EPIC-1", "TASK-1", "a feature"):
            with self.subTest(text=text), self.assertRaises(FactoryError) as caught:
                resolve(classify_input(text), REPO, lookup)
            self.assertEqual(caught.exception.code, "lookup_failed")

    def test_empty_lookup(self):
        lookup = EmptyLookup()
        self.assertFalse(lookup.repo_known(REPO))
        self.assertIsNone(lookup.get_epic(REPO, "EPIC-1"))
        self.assertIsNone(lookup.get_task(REPO, "TASK-1"))


class OriginTests(unittest.TestCase):
    def test_supported_github_origins_canonicalize(self):
        for url in (
            "https://github.com/Example/Checkout.git",
            "https://github.com/example/checkout",
            "https://github.com/example/checkout/",
            "https://x-access-token:secret@github.com/example/checkout.git",
            "git@github.com:Example/checkout.git",
            "ssh://git@github.com/example/checkout.git",
            "git://github.com/example/checkout",
        ):
            with self.subTest(url=url):
                self.assertEqual(canonicalize_origin(url), (REPO, "example", "checkout"))

    def test_unsupported_origins(self):
        for url in ("https://gitlab.com/example/checkout.git", "/srv/git/checkout.git",
                    "https://github.com/example", "https://github.com/a/b/c", "https://github.com/example/..",
                    "https://evil.example/github.com/example/checkout"):
            with self.subTest(url=url), self.assertRaises(Conflict) as caught:
                canonicalize_origin(url)
            self.assertEqual(caught.exception.code, "origin_unsupported")

    def test_credentials_are_redacted(self):
        self.assertEqual(redact_url("https://tok:pw@github.com/a/b"), "https://github.com/a/b")


class RepoDiscoveryTests(IsolatedTestCase):
    def test_root_and_subdirectory_resolve_to_same_identity(self):
        repo = make_repo(self.tmp / "checkout")
        (repo / "src" / "deep").mkdir(parents=True)
        a = discover_repo(repo)
        b = discover_repo(repo / "src" / "deep")
        self.assertEqual(a, b)
        self.assertEqual(a.root, repo.resolve())
        self.assertEqual(a.canonical, REPO)

    def test_path_outside_any_repo(self):
        (self.tmp / "plain").mkdir()
        with self.assertRaises(Conflict) as caught:
            discover_repo(self.tmp / "plain")
        self.assertEqual((caught.exception.code, caught.exception.exit_code), ("not_a_git_repo", 3))

    def test_missing_path(self):
        with self.assertRaises(InvalidInput) as caught:
            discover_repo(self.tmp / "nope")
        self.assertEqual(caught.exception.code, "path_not_found")

    def test_missing_and_unsupported_origin(self):
        repo = make_repo(self.tmp / "no-origin", origin=None)
        with self.assertRaises(Conflict) as caught:
            discover_repo(repo)
        self.assertEqual(caught.exception.code, "origin_missing")
        git(repo, "remote", "add", "origin", "https://gitlab.com/example/checkout.git")
        with self.assertRaises(Conflict) as caught:
            discover_repo(repo)
        self.assertEqual(caught.exception.code, "origin_unsupported")

    def test_claude_only_repo_absent_from_registry_still_resolves(self):
        repo = make_repo(self.tmp / "claude-only")
        (repo / "CLAUDE.md").write_text("rules\n")
        registry = self.home / ".100xprism" / "tracked-projects"
        registry.parent.mkdir()
        registry.write_text(f"{self.tmp / 'somewhere-else'}\n")
        identity = discover_repo(repo)
        self.assertEqual(identity.hints["instructions"], ["CLAUDE.md"])
        self.assertFalse(identity.hints["registry_entry"])
        self.assertEqual(identity.hints["setup"], "claude_only")

    def test_registry_entry_is_reported(self):
        repo = make_repo(self.tmp / "tracked")
        registry = self.home / ".100xprism" / "tracked-projects"
        registry.parent.mkdir()
        registry.write_text(f"\n{repo}\n")
        self.assertTrue(discover_repo(repo / ".").hints["registry_entry"])
        self.assertEqual(discover_repo(repo).hints["setup"], "100xprism")

    def test_file_path_resolves_its_directory(self):
        repo = make_repo(self.tmp / "file-path")
        self.assertEqual(discover_repo(repo / "README.md").root, repo.resolve())


class IntakeCliTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_repo(self.tmp / "checkout")
        (self.repo / "sub").mkdir()

    def run_intake(self, text, lookup=None, repo=None):
        ctx = Context(lookup=lookup or FakeLookup())
        return self.cli(["intake", "--repo", str(repo or self.repo), "--stdin", "--json"], stdin=text, ctx=ctx)

    def test_feature_envelope_from_subdirectory(self):
        code, out, _ = self.run_intake("Show card availability\nwith `$(whoami)`", repo=self.repo / "sub")
        self.assertEqual(code, 0)
        self.assertEqual(out["schema_version"], 1)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["code"], "intake_required")
        self.assertEqual(out["repo"], REPO)
        self.assertEqual(out["intent"], "feature")
        self.assertIsNone(out["epic_id"])
        self.assertIsNone(out["task_id"])
        self.assertTrue(out["repo_confirmation_required"])

    def test_error_exit_codes(self):
        cases = [("TASK-0", 2, "invalid_input"), ("TASK-107 continue", 2, "ambiguous_input"),
                 ("EPIC-42", 4, "not_found")]
        for text, exit_code, code in cases:
            with self.subTest(text=text):
                rc, out, _ = self.run_intake(text)
                self.assertEqual((rc, out["status"], out["code"]), (exit_code, "error", code))

    def test_failed_lookup_exits_1_and_is_not_a_feature(self):
        lookup = FakeLookup(fail=True)
        rc, out, _ = self.run_intake("EPIC-1", lookup=lookup)
        self.assertEqual((rc, out["code"]), (1, "lookup_failed"))
        self.assertNotIn("intent", out)

    def test_repo_outside_git_exits_3(self):
        (self.tmp / "plain").mkdir()
        rc, out, _ = self.run_intake("feature", repo=self.tmp / "plain")
        self.assertEqual((rc, out["code"]), (3, "not_a_git_repo"))

    def test_stdin_flag_is_required(self):
        rc, out, _ = self.cli(["intake", "--repo", str(self.repo)], stdin="x")
        self.assertEqual((rc, out["code"]), (2, "invalid_arguments"))

    def test_non_utf8_input_is_invalid(self):
        import io
        import sys

        from prism_factory import cli

        class BinIn:
            buffer = io.BytesIO(b"\xff\xfe bad")

        old = sys.stdin
        sys.stdin = BinIn()
        try:
            with self.assertRaises(InvalidInput):
                cli._read_stdin()
        finally:
            sys.stdin = old


class DoctorCliTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_repo(self.tmp / "checkout")

    def test_doctor_reports_repo_docker_versions_and_hints(self):
        write_exe(self.bin / "gh", "#!/bin/sh\necho octocat\n")
        import os

        os.environ["FACTORY_GH_BIN"] = str(self.bin / "gh")
        try:
            rc, out, _ = self.cli(["doctor", "--repo", str(self.repo), "--json"], ctx=Context(lookup=FakeLookup()))
        finally:
            del os.environ["FACTORY_GH_BIN"]
        self.assertEqual(out["repo"], REPO)
        self.assertTrue(out["docker"]["ready"])
        self.assertEqual(out["github"]["login"], "octocat")
        self.assertIn("cli_version", out)
        self.assertIn("skill_version", out)
        self.assertIn("instructions", out["repo_detail"]["hints"])
        self.assertTrue(out["repo_confirmation_required"])
        self.assertIn("suggested_action", out)

    def test_doctor_reports_docker_down_as_error(self):
        self.set_docker("down")
        rc, out, _ = self.cli(["doctor", "--repo", str(self.repo)])
        self.assertEqual((rc, out["status"], out["code"]), (0, "error", "docker_engine_unreachable"))

    def test_github_identity_states(self):
        import os

        from prism_factory import cli

        cases = [
            ("missing", None, False),
            ("#!/bin/sh\nexit 1\n", None, True),
        ]
        for body, login, available in cases:
            with self.subTest(body=body):
                path = self.bin / "no-gh" if body == "missing" else write_exe(self.bin / "gh2", body)
                os.environ["FACTORY_GH_BIN"] = str(path)
                try:
                    ident = cli._github_identity()
                finally:
                    del os.environ["FACTORY_GH_BIN"]
                self.assertEqual((ident["login"], ident["available"]), (login, available))

    def test_doctor_outside_repo_is_error_exit_3(self):
        (self.tmp / "plain").mkdir()
        rc, out, _ = self.cli(["doctor", "--repo", str(self.tmp / "plain")])
        self.assertEqual((rc, out["code"]), (3, "not_a_git_repo"))


if __name__ == "__main__":
    unittest.main()
