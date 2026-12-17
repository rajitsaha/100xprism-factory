"""Tests for value.py: project labels, directory discovery and git delivery value.

Ported from 100xprism's test_value.py; tests of the old 8787 dashboard's value
join move with the dashboard.
"""
import json
import os
import tempfile
import unittest

from prism_ledger.scanner import pricing  # noqa: F401
from prism_ledger.scanner import value as _value

# Never touch the developer's real ~/.100xprism/value.json: every test starts from
# a throwaway store (tests that swap in their own still restore to this one).
_STORE_TMP = tempfile.TemporaryDirectory()
_value.STORE_DIR = _STORE_TMP.name
_value.STORE_PATH = os.path.join(_STORE_TMP.name, "value.json")


def write(path, text):
    with open(path, "w") as f:
        f.write(text)


class LabelTest(unittest.TestCase):
    def test_path_label_matches_dashboard(self):
        """The label the CLI registers must equal the label the dashboard derives
        from the same repo's transcript dir — otherwise cost never joins value."""
        repo = os.path.join(_value.HOME, "personal-github", "100xprism")
        transcript = os.path.join(
            _value.PROJECTS_DIR,
            repo.replace("/", "-"), "session.jsonl")
        self.assertEqual(_value.project_label_for_path(repo),
                         _value.project_label(transcript, {repo.replace("/", "-"): repo}))

    def test_path_label_preserves_dots_and_hyphens(self):
        repo = os.path.join(_value.HOME, ".claude-mem", "100x-prism")
        self.assertEqual(_value.project_label_for_path(repo),
                         "~/.claude-mem/100x-prism")

    def test_transcript_label_uses_resolved_path(self):
        repo = os.path.join(_value.HOME, ".claude-mem", "100x-prism")
        mangled = _value.mangle_path(repo)
        transcript = os.path.join(_value.PROJECTS_DIR, mangled, "session.jsonl")
        self.assertEqual(_value.project_label(transcript, {mangled: repo}),
                         "~/.claude-mem/100x-prism")

    def test_unresolved_transcript_label_does_not_invent_path_separators(self):
        mangled = _value.mangle_path(os.path.join(
            _value.HOME, "idle-timeout", "personal", "work", "reserch"))
        transcript = os.path.join(_value.PROJECTS_DIR, mangled, "session.jsonl")
        label = _value.project_label(transcript, {})
        self.assertEqual(label, "~/idle-timeout-personal-work-reserch (unresolved)")
        self.assertNotIn("/Users/example/person", label)

class ResolveDirTest(unittest.TestCase):
    def test_resolves_hyphenated_segment(self):
        import tempfile
        import os
        with tempfile.TemporaryDirectory() as root:
            # real path has a hyphen IN a segment: <root>/personal-github/100xprism
            target = os.path.join(root, "personal-github", "100xprism")
            os.makedirs(target)
            mangled = target.replace("/", "-")   # lossy: every / and the hyphen are '-'
            self.assertEqual(_value.resolve_real_dir(mangled), target)

    def test_returns_none_when_absent(self):
        self.assertIsNone(_value.resolve_real_dir("-no-such-path-xyz-123"))

    def test_empty_input_returns_none(self):
        self.assertIsNone(_value.resolve_real_dir(""))
        self.assertIsNone(_value.resolve_real_dir("-"))

class AdapterTest(unittest.TestCase):
    def test_claude_parse_emits_windowed_skill_dimensions(self):
        import importlib
        ad = importlib.import_module("prism_ledger.scanner.adapters.claude_code")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "session.jsonl")
            with open(path, "w") as f:
                f.write(json.dumps({
                    "timestamp": "2026-07-09T10:00:00Z",
                    "sessionId": "skill-session",
                    "attributionSkill": "loop",
                    "message": {"role": "assistant", "model": "claude-sonnet-4-5-20250929",
                                 "content": "edited a file",
                                 "usage": {"input_tokens": 10, "output_tokens": 5,
                                           "cache_read_input_tokens": 2,
                                           "cache_creation_input_tokens": 1}},
                }) + "\n")
            parsed = ad.parse_file(path)
        self.assertIn("2026-07-09", parsed["comp_by_day"])
        self.assertIn("loop", parsed["by_skill_model"])
        self.assertIn("claude-sonnet-4-5-20250929", parsed["by_skill_model"]["loop"])
        self.assertEqual(parsed["skill_invocations_by_day"]["2026-07-09"]["loop"], 1)

class ScanHomeTest(unittest.TestCase):

    def test_mangle_path_non_alnum_to_dash(self):
        """mangle_path replaces every non-alphanumeric char with '-'."""
        self.assertEqual(_value.mangle_path("/Users/example/100x-dev"),
                         "-Users-example-100x-dev")
        self.assertEqual(_value.mangle_path("/Users/example/.claude-mem/observer"),
                         "-Users-example--claude-mem-observer")

    def test_scan_home_indexes_hidden_and_hyphenated(self):
        """scan_home index contains mangled keys for hidden + hyphenated dirs."""
        with tempfile.TemporaryDirectory() as root:
            # hyphenated dir
            hyph = os.path.join(root, "100x-dev")
            os.makedirs(hyph)
            # hidden dir (not in _DISCOVER_SKIP)
            hidden = os.path.join(root, ".my-proj")
            os.makedirs(hidden)
            write(os.path.join(hidden, "CLAUDE.md"), "# hidden-proj")
            _, index = _value.scan_home(root)
            # Both dirs must be in the index
            self.assertIn(_value.mangle_path(hyph), index)
            self.assertEqual(index[_value.mangle_path(hyph)], hyph)
            self.assertIn(_value.mangle_path(hidden), index)
            self.assertEqual(index[_value.mangle_path(hidden)], hidden)

    def test_scan_home_markers_still_finds_claude_md(self):
        """scan_home markers finds dirs with CLAUDE.md (no regression on discovery)."""
        with tempfile.TemporaryDirectory() as root:
            proj = os.path.join(root, "myproj")
            os.makedirs(proj)
            write(os.path.join(proj, "CLAUDE.md"), "# myproj")
            markers, _ = _value.scan_home(root)
            self.assertIn(proj, markers)


if __name__ == "__main__":
    unittest.main()
