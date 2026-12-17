"""Local scanner for AI tool logs (Claude Code, Codex, Cursor, Pi, Antigravity).

Independent of the rest of prism-ledger: it writes only its private SQLite
database, which ``prism_ledger.collect`` then reads like any other source.
"""
