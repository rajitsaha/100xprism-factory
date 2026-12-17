"""Google Antigravity activity adapter.

Antigravity persists protobuf conversations plus timestamped task artifacts.
The protobuf schema and provider token counters are not exposed locally, so the
scanner records session/date/artifact coverage only. Token
buckets remain zero and are never priced.
"""
import glob
import json
import os
import sys


TOOL = "antigravity"
HOME = os.path.expanduser("~")
SOURCE_DIR = os.path.join(HOME, ".gemini", "antigravity")


def _empty():
    return {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}


def _artifact_info(session_id):
    paths = glob.glob(os.path.join(SOURCE_DIR, "brain", session_id, "*.metadata.json"))
    dates = []
    for path in paths:
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            value = raw.get("updatedAt") if isinstance(raw, dict) else None
            if value:
                dates.append(value[:10])
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            print(f"antigravity: skipped unreadable artifact {path}: {exc}",
                  file=sys.stderr)
            continue
    return len(paths), max(dates) if dates else None


