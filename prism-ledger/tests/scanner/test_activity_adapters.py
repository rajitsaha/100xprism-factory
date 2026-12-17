#!/usr/bin/env python3
import json
import os
import tempfile
import unittest

from prism_ledger.scanner.adapters import cursor


class CursorActivityTest(unittest.TestCase):
    def test_collects_messages_without_inventing_tokens(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "projects", "Users-test-project",
                                "agent-transcripts", "session-1", "session-1.jsonl")
            os.makedirs(os.path.dirname(path))
            with open(path, "w") as f:
                f.write(json.dumps({"role": "user", "message": {"content": "fix it"}}) + "\n")
                f.write(json.dumps({"role": "assistant", "message": {"content": "done"}}) + "\n")
            real_project = os.path.join(root, "real-project")
            os.makedirs(real_project)
            row = cursor.parse_file(path, {"-Users-test-project": real_project})
            self.assertTrue(row["activity_only"])
            self.assertEqual(row["activity"]["messages"], 2)
            self.assertEqual(row["activity"]["user_messages"], 1)
            self.assertEqual(sum(row["totals"].values()), 0)
            self.assertEqual(row["tool"], "cursor")
            self.assertEqual(row["cwd"], real_project)

    def test_unresolved_project_uses_cursor_slug_label(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "projects", "Users-missing-project",
                                "agent-transcripts", "session.jsonl")
            os.makedirs(os.path.dirname(path))
            with open(path, "w") as f:
                f.write(json.dumps({"role": "user", "message": "hello"}) + "\n")

            row = cursor.parse_file(path, {})

            self.assertEqual(row["project"], "Cursor · Users-missing-project")
            self.assertIsNone(row["cwd"])

    def test_parse_file_skips_malformed_jsonl_line(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "projects", "Users-test-project",
                                "agent-transcripts", "session.jsonl")
            os.makedirs(os.path.dirname(path))
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"role": "user", "message": "before"}) + "\n")
                f.write("{not valid json}\n")
                f.write(json.dumps({"role": "assistant", "message": "after"}) + "\n")

            row = cursor.parse_file(path, {})

            self.assertEqual(row["activity"]["messages"], 2)

    def test_project_path_without_projects_segment_is_safe(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "session.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"role": "user", "message": "hello"}) + "\n")

            row = cursor.parse_file(path, {})

            self.assertEqual(row["project"], "Cursor · unknown")
            self.assertEqual(row["projdir"], "unknown")


if __name__ == "__main__":
    unittest.main()
