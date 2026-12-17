"""Which agent codes and which reviews: provider choice and pair-loop settings validation."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from prism_factory import providers
from prism_factory.errors import InvalidInput


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        env = {k: v for k, v in os.environ.items() if k not in ("FACTORY_PROVIDER", "FACTORY_PAIR_LOOP")}
        patcher = mock.patch.dict(os.environ, {**env, "HOME": str(self.home)}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def configure(self, pair_loop):
        path = self.home / ".100xprism" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(pair_loop if isinstance(pair_loop, str) else json.dumps({"pair_loop": pair_loop}))

    def test_an_unknown_provider_is_refused(self):
        with self.assertRaises(InvalidInput) as caught:
            providers.resolve("gemini")
        self.assertEqual(caught.exception.code, "invalid_provider")

    def test_codex_alone_reviews_with_the_codex_reviewer_defaults(self):
        out = providers.resolve("codex")
        self.assertEqual((out.worker, out.reviewer, out.reviewer_model, out.reviewer_reasoning_effort),
                         ("codex", "codex", providers.CODEX_REVIEWER_MODEL, providers.CODEX_REVIEWER_EFFORT))
        with mock.patch.dict(os.environ, {"FACTORY_PROVIDER": "codex"}):
            self.assertEqual(providers.resolve().worker, "codex")
        self.assertEqual(providers.resolve().worker, "claude")

    def test_pair_loop_defaults_and_swaps_roles_for_the_chosen_coder(self):
        out = providers.resolve(pair_loop=True)  # no config file: claude codes, codex reviews
        self.assertEqual((out.worker, out.reviewer, out.max_rounds), ("claude", "codex", 3))
        self.assertEqual(out.reviewer_model, providers.CODEX_REVIEWER_MODEL)
        self.configure({"coder": "claude", "reviewer": "codex", "coder_model": "opus", "max_rounds": 2})
        swapped = providers.resolve("codex", pair_loop=True)
        self.assertEqual((swapped.worker, swapped.reviewer, swapped.reviewer_model), ("codex", "claude", "opus"))
        with mock.patch.dict(os.environ, {"FACTORY_PAIR_LOOP": "1"}):
            self.assertEqual(providers.resolve().max_rounds, 2)

    def test_bad_pair_loop_settings_are_refused_with_one_clear_error(self):
        for bad in ({"coder": "claude", "reviewer": "claude"}, {"max_rounds": 0}, {"max_rounds": True},
                    {"coder_model": " "}, {"reviewer_model": 5}, {"coder_reasoning_effort": "extreme"},
                    "not json", json.dumps({"pair_loop": []})):
            with self.subTest(bad=bad):
                self.configure(bad)
                with self.assertRaises(InvalidInput) as caught:
                    providers.resolve(pair_loop=True)
                self.assertEqual(caught.exception.code, "invalid_pair_loop")


if __name__ == "__main__":
    unittest.main()
