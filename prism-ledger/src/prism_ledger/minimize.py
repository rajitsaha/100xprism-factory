"""What leaves a machine: only the columns the ledger's pages read.

Every row passes through :func:`row` before it is hashed or uploaded, and the
portal passes every uploaded row through it again, so an old or modified client
cannot store more. Tables and columns not listed here are never uploaded:
credentials such as ``attempts.lease_token``, local paths such as
``invocations.inbox``, process ids, raw event payloads, git remote URLs,
plan text, and transcript content.
"""

from __future__ import annotations

import hashlib
import json
import posixpath

# Factory table -> columns kept. Keys, birth and version fields are always included.
FACTORY_COLUMNS = {
    "repos": ("id", "canonical", "created_at"),
    "epics": ("id", "repo_id", "number", "epic_id", "title", "status", "current_revision", "approved_revision",
              "created_at", "updated_at"),
    "plan_revisions": ("id", "epic_pk", "revision", "document", "digest", "created_at"),
    "tasks": ("id", "repo_id", "number", "task_id", "epic_pk", "title", "state", "created_rev", "removed_rev",
              "issue_number", "pr_number", "pr_url", "fix_attempts", "blocked_reason", "blocked_action",
              "pause_requested_at", "paused_from", "cancel_reason", "successor_task_id", "state_changed_at"),
    "attempts": ("id", "task_pk", "number", "status", "next_action", "outcome", "created_at", "ended_at"),
    "invocations": ("id", "attempt_id", "role", "model", "context", "status", "exit_code", "started_at", "ended_at",
                    "active_seconds"),
    "usage": ("invocation_id", "repo_id", "role", "model", "scope", "scope_ref", "cost_source", "status", "revision",
              "first_at", "updated_at", "activity", "provider", "pr_number", "activity_breakdown"),
    "usage_fields": ("invocation_id", "field", "value", "rank_exit", "rank_seq"),
    "infra_costs": ("id", "repo_id", "kind", "scope", "scope_ref", "amount_usd", "source", "at"),
    "evidence": ("id", "task_pk", "attempt_id", "kind", "check_id", "result", "sha", "created_at"),
    "github_check_runs": ("task_pk", "run_id", "pr_number", "name", "sha", "status", "conclusion", "url",
                          "started_at", "observed_at"),
    "orchestrator_sessions": ("repo_id", "epic_pk", "tool", "session_id", "day", "commands", "first_at", "last_at"),
}
TOKEN_COLUMNS = {"session_summaries": ("session_key", "tool", "project", "summary_json", "updated_at")}
# Keys of a scanner session summary that identify files or processes on the machine.
SUMMARY_DROP = ("agent_id", "cwd", "mtime", "projdir", "session_id", "size")
CONTEXT_KEEP = ("activity", "provider")  # of an invocation's brief, only what the pages show


def _context(value):
    """An invocation's context reduced to its provider and activity (the brief stays local)."""
    if value in (None, ""):
        return value
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    kept = {k: parsed[k] for k in CONTEXT_KEEP if isinstance(parsed.get(k), (str, int, float, bool))}
    return json.dumps(kept, sort_keys=True)


def project_label(project):
    """Keep ``~/…`` labels; an absolute path outside the home folder becomes its last part."""
    if not isinstance(project, str) or not project.startswith("/"):
        return project
    return posixpath.basename(project.rstrip("/")) or None


def session_key(key):
    """A session key that is a file path (the scanner's fallback) becomes a stable hash."""
    if isinstance(key, str) and ("/" in key or "\\" in key):
        return "path:" + hashlib.sha256(key.encode()).hexdigest()[:24]
    return key


def _summary(text):
    try:
        summary = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(summary, dict):
        return None
    for key in SUMMARY_DROP:
        summary.pop(key, None)
    if "project" in summary:
        summary["project"] = project_label(summary["project"])
    return json.dumps(summary, sort_keys=True)


def factory_row(table: str, data: dict) -> dict | None:
    columns = FACTORY_COLUMNS.get(table)
    if columns is None:
        return None
    out = {k: data[k] for k in columns if k in data}
    if table == "invocations" and "context" in out:
        out["context"] = _context(out["context"])
    if table == "plan_revisions" and "document" in out:
        from .collect import plan_graph  # one definition of the uploaded graph
        out = plan_graph(out)
    return out


def token_row(table: str, data: dict) -> dict | None:
    columns = TOKEN_COLUMNS.get(table)
    if columns is None:
        return None
    out = {k: data[k] for k in columns if k in data}
    out["session_key"] = session_key(out.get("session_key"))
    out["project"] = project_label(out.get("project"))
    if "summary_json" in out:
        out["summary_json"] = _summary(out["summary_json"])
    return out


def row(source: str, table: str, data: dict) -> dict | None:
    """The uploadable copy of one source row, or ``None`` when its table is never uploaded."""
    if not isinstance(data, dict):
        return None
    if source == "factory":
        return factory_row(table, data)
    if source == "tokens":
        return token_row(table, data)
    return None


def rows(source: str, items) -> list[tuple[str, str, dict]]:
    """:func:`row` over ``(table, pk, data)``; a session's key is recomputed after minimizing."""
    out = []
    for table, pk, data in items:
        kept = row(source, table, data)
        if kept is None:
            continue
        if source == "tokens" and table == "session_summaries":
            pk = str(kept.get("session_key"))
        out.append((table, pk, kept))
    return out
