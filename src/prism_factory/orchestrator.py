"""Which interactive agent session drives Factory.

Factory's own orchestration is code: it spends no tokens. What costs money is the Claude Code
or Codex session a person drives Factory from. When such a session runs a command that changes
Factory's state, Factory records the session, the day and the epic, so the ledger can show that
session's usage on those days as the epic's orchestration instead of as unrelated AI use.

Read-only commands (status, dashboard, doctor) are not recorded: looking at Factory from a
session is not orchestrating it. Factory's own workers and reviewers are never recorded.
Recording is best effort and never makes a command fail.
"""

from __future__ import annotations

import os
import re

from .store import utcnow

# Commands that change what Factory does next. Read-only ones are left out on purpose.
ORCHESTRATING = frozenset({
    "run", "plan.draft", "plan.publish", "plan.sync",
    "task.start", "task.advance", "task.pause", "task.resume", "task.cancel", "task.retry",
    "task.accept", "task.merge-mode", "task.accept-merge",
    "release.stage", "release.drill", "release.baseline", "cleanup",
})

# The variable each agent CLI sets for the commands it runs, naming its own session.
SESSION_VARIABLES = (("claude-code", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_THREAD_ID"))
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_TASK_ID = re.compile(r"TASK-\d+")
_EPIC_ID = re.compile(r"EPIC-\d+")


def calling_session(env=None) -> tuple[str, str] | None:
    """``(tool, session id)`` of the agent session running this command, or None.

    None inside a Factory worker or reviewer (they carry ``FACTORY_INVOCATION_ID``) and
    outside any agent session.
    """
    env = os.environ if env is None else env
    if env.get("FACTORY_INVOCATION_ID"):
        return None
    for tool, variable in SESSION_VARIABLES:
        value = (env.get(variable) or "").strip()
        if value and _SESSION_ID.fullmatch(value):
            return tool, value
    return None


def _epic_pk(conn, repo_id: int, *, epic_id: str | None, task_id: str | None) -> int:
    if epic_id and _EPIC_ID.fullmatch(epic_id):
        row = conn.execute("SELECT id FROM epics WHERE repo_id = ? AND epic_id = ?", (repo_id, epic_id)).fetchone()
        if row:
            return int(row[0])
    if task_id and _TASK_ID.fullmatch(task_id):
        row = conn.execute("SELECT epic_pk FROM tasks WHERE repo_id = ? AND task_id = ?", (repo_id, task_id)).fetchone()
        if row and row[0] is not None:
            return int(row[0])
    return 0


def record(store, *, repo: str, epic_id: str | None = None, task_id: str | None = None,
           session: tuple[str, str] | None = None, now: str | None = None) -> bool:
    """Count one orchestrating command for ``session`` on ``repo``; True when a row was written."""
    if session is None:
        return False
    tool, session_id = session
    repo_id = store.repo_pk(repo)
    if repo_id is None:
        return False
    at = now or utcnow()
    with store.transaction() as conn:
        epic_pk = _epic_pk(conn, repo_id, epic_id=epic_id, task_id=task_id)
        conn.execute(
            "INSERT INTO orchestrator_sessions (repo_id, epic_pk, tool, session_id, day, commands, first_at, last_at)"
            " VALUES (?, ?, ?, ?, ?, 1, ?, ?)"
            " ON CONFLICT (repo_id, epic_pk, tool, session_id, day)"
            " DO UPDATE SET commands = orchestrator_sessions.commands + 1, last_at = excluded.last_at",
            (repo_id, epic_pk, tool, session_id, at[:10], at, at))
    return True
