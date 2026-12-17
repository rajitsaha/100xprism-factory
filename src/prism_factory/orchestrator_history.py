"""Past orchestration, found in the Claude Code and Codex transcripts on this machine.

Factory records the session that drives it from the moment a release with that recording is
installed (see orchestrator.py). Earlier days can be filled in from the agents' own transcripts:
every shell command a session ran is there, with its output. A command counts when it named a
state-changing Factory command (the same set the live recorder uses) and Factory answered it with
``"status": "ok"`` for a repo Factory knows. The answer names the repo and the epic or task, so
nothing is guessed from the command line beyond which command it was.

Factory's own workers and reviewers keep their transcripts in private config folders, so the
default folders hold only the person's own sessions. A backfill never lowers a recorded count and
never moves a row's ``first_at``: the ledger uses that field to recognise a database's history.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from . import paths
from .orchestrator import ORCHESTRATING, _SESSION_ID, _epic_pk

# `100xprism-factory <command> [<subcommand>]`, also through a path such as ~/.local/bin/.
_CALL = re.compile(r"(?:^|[\s;&|(`'\"])(?:[^\s;&|(`'\"]*/)?100xprism-factory\s+([a-z][a-z-]*)(?:\s+([a-z][a-z-]*))?")
_GROUPS = frozenset({"task", "plan", "release"})
_HELP = re.compile(r"(?:^|\s)(?:--help|-h)(?:\s|$)")
_FIELD = re.compile(r'"(status|code|repo|epic_id|task_id)":\s*"([^"\\\n]*)"')
_REPO = re.compile(r"[A-Za-z0-9.-]+(?:/[A-Za-z0-9._-]+)+")  # canonical, e.g. github.com/owner/name
# Answers from read-only commands that a shell line may run next to a state-changing one.
_READ_ONLY_CODES = frozenset({"status", "version", "ready", "repo_confirmation_required", "intake_required",
                              "epic_found", "dashboard_started", "dashboard_stopped", "skill_unchanged", "skill_installed"})


@dataclass(frozen=True)
class Call:
    """One shell command an agent session ran, with what it printed."""
    tool: str
    session_id: str
    at: str
    command: str
    output: str


@dataclass(frozen=True)
class Command:
    """One state-changing Factory command that succeeded."""
    tool: str
    session_id: str
    at: str
    repo: str
    epic_id: str | None
    task_id: str | None


def orchestrates(command: str) -> bool:
    """Whether a shell line runs a state-changing Factory command (not just its --help)."""
    for match in _CALL.finditer(command):
        first, second = match.group(1), match.group(2)
        handler = f"{first}.{second}" if first in _GROUPS and second else first
        rest = re.split(r"[;&|\n]", command[match.end():], maxsplit=1)[0]
        if handler in ORCHESTRATING and not _HELP.search(rest):
            return True
    return False


def answers(output: str) -> Iterator[dict]:
    """Factory's successful, state-changing answers in ``output``, even when cut short by the shell.

    Each answer starts at ``"schema_version"``; its first ``status``, ``code``, ``repo``,
    ``epic_id`` and ``task_id`` are its own (the envelope puts them before nested objects).
    """
    chunks = output.split('"schema_version"')[1:]
    for chunk in chunks:
        fields: dict = {}
        for key, value in _FIELD.findall(chunk):
            fields.setdefault(key, value)
        if (fields.get("status") == "ok" and _REPO.fullmatch(fields.get("repo", ""))
                and fields.get("code") not in _READ_ONLY_CODES):
            yield fields


def commands(calls: Iterable[Call]) -> Iterator[Command]:
    for call in calls:
        if not _SESSION_ID.fullmatch(call.session_id or "") or not orchestrates(call.command):
            continue
        for found in answers(call.output):
            yield Command(call.tool, call.session_id, call.at, found["repo"],
                          found.get("epic_id") or None, found.get("task_id") or None)


def _iso(value) -> str | None:
    """A transcript timestamp in Factory's own format (UTC, microseconds, ``Z``)."""
    try:
        at = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=_dt.timezone.utc)
    return at.astimezone(_dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _lines(path: Path) -> Iterator[dict]:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.strip():
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict):
                        yield record
    except OSError:
        return


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def claude_calls(root: Path) -> Iterator[Call]:
    """Bash calls in Claude Code transcripts (sub-agents carry their parent's session id)."""
    for path in sorted(root.rglob("*.jsonl")):
        pending: dict[str, tuple[str, str, str]] = {}
        for record in _lines(path):
            content = (record.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            session = record.get("sessionId") or record.get("session_id") or ""
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use" and part.get("name") == "Bash":
                    command = (part.get("input") or {}).get("command")
                    at = _iso(record.get("timestamp"))
                    if isinstance(command, str) and at and "100xprism-factory" in command:
                        pending[part.get("id")] = (session, at, command)
                elif part.get("type") == "tool_result" and part.get("tool_use_id") in pending:
                    session_id, at, command = pending.pop(part["tool_use_id"])
                    yield Call("claude-code", session_id, at, command, _text(part.get("content")))


def codex_calls(root: Path) -> Iterator[Call]:
    """Shell commands in Codex rollouts; a sub-agent thread carries its root session's id."""
    for path in sorted(root.rglob("rollout-*.jsonl")):
        session = None
        pending: dict[str, tuple[str, str]] = {}
        done: set[str] = set()
        for record in _lines(path):
            kind, payload = record.get("type"), record.get("payload") or {}
            if not isinstance(payload, dict):
                continue
            if kind == "session_meta":
                session = session or payload.get("session_id") or payload.get("id")
                continue
            at = _iso(record.get("timestamp"))
            item = payload.get("item") if payload.get("type") == "item_completed" else None
            if isinstance(item, dict) and item.get("type") == "CommandExecution":
                command = item.get("command")
                command = command[-1] if isinstance(command, list) and command else command
                if isinstance(command, str) and at and session and item.get("id") not in done:
                    done.add(item.get("id"))
                    yield Call("codex", session, at, command, str(item.get("aggregated_output") or ""))
            elif payload.get("type") == "function_call" and payload.get("name") in ("shell", "exec_command", "local_shell"):
                try:
                    arguments = json.loads(payload.get("arguments") or "{}")
                except ValueError:
                    continue
                command = arguments.get("command") or arguments.get("cmd")
                command = command[-1] if isinstance(command, list) and command else command
                if isinstance(command, str) and at:
                    pending[payload.get("call_id")] = (at, command)
            elif payload.get("type") == "function_call_output" and payload.get("call_id") in pending and session:
                at, command = pending.pop(payload["call_id"])
                output = payload.get("output")
                if isinstance(output, dict):
                    output = output.get("output") or output.get("content") or ""
                yield Call("codex", session, at, command, str(output or ""))


def default_roots() -> tuple[Path, Path]:
    """Where this machine's own agent sessions keep their transcripts."""
    codex = Path(os.getenv("CODEX_HOME") or paths.home() / ".codex")
    return paths.claude_config_dir() / "projects", codex / "sessions"


def backfill(store, found: Iterable[Command], *, since: str | None = None, dry_run: bool = False) -> dict:
    """Write past orchestration into ``orchestrator_sessions``; returns what was (or would be) written.

    Rows are per repo, epic, session and UTC day, like the live recorder's. An existing row keeps
    its ``first_at`` and never loses commands; re-running gives the same table.
    """
    rows: dict[tuple, dict] = {}
    skipped = {"unknown_repo": 0, "before_since": 0}
    repos: dict[str, int | None] = {}
    for command in found:
        day = command.at[:10]
        if since and day < since:
            skipped["before_since"] += 1
            continue
        if command.repo not in repos:
            repos[command.repo] = store.repo_pk(command.repo)
        repo_id = repos[command.repo]
        if repo_id is None:
            skipped["unknown_repo"] += 1
            continue
        epic_pk = _epic_pk(store.conn, repo_id, epic_id=command.epic_id, task_id=command.task_id)
        key = (repo_id, epic_pk, command.tool, command.session_id, day)
        row = rows.setdefault(key, {"commands": 0, "first_at": command.at, "last_at": command.at})
        row["commands"] += 1
        row["first_at"] = min(row["first_at"], command.at)
        row["last_at"] = max(row["last_at"], command.at)
    if not dry_run and rows:
        with store.transaction() as conn:
            for (repo_id, epic_pk, tool, session_id, day), row in rows.items():
                conn.execute(
                    "INSERT INTO orchestrator_sessions (repo_id, epic_pk, tool, session_id, day, commands, first_at, last_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (repo_id, epic_pk, tool, session_id, day) DO UPDATE SET"
                    " commands = CASE WHEN excluded.commands > orchestrator_sessions.commands"
                    " THEN excluded.commands ELSE orchestrator_sessions.commands END,"
                    " last_at = CASE WHEN excluded.last_at > orchestrator_sessions.last_at"
                    " THEN excluded.last_at ELSE orchestrator_sessions.last_at END",
                    (repo_id, epic_pk, tool, session_id, day, row["commands"], row["first_at"], row["last_at"]))
    sessions = sorted({(tool, session_id) for (_, _, tool, session_id, _) in rows})
    return {
        "rows": len(rows),
        "commands": sum(r["commands"] for r in rows.values()),
        "sessions": [{"tool": tool, "session_id": session_id} for tool, session_id in sessions],
        "days": sorted({key[4] for key in rows}),
        "unattributed_commands": sum(r["commands"] for key, r in rows.items() if key[1] == 0),
        "skipped": skipped,
        "written": not dry_run,
    }
