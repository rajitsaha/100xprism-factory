"""Per-tool log parsers used by the scanner.

Claude Code, Codex and Pi expose exact local token counters. Cursor and
Antigravity expose local activity/session evidence without token counters; their
adapters record that coverage but intentionally emit no billable usage.
"""
from . import antigravity, claude_code, codex, cursor, pi

ADAPTERS = [claude_code, codex, cursor, antigravity, pi]
