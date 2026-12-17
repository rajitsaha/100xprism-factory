"""Run sandboxed workers and reviewers and accept durable handoffs.

Lifecycle of one invocation:

1. ``start_attempt`` reserves a new attempt with a lease and a worktree
   (new, or the task's existing one for a retry).
2. ``launch`` gives the invocation its own inbox, writes the brief, proves the
   sandbox policy with a self-test, and starts the session in its own process
   group (headless or a Factory-owned iTerm2 window).
3. ``accept_handoff`` validates the handoff against the assigned path,
   worktree, invocation, attempt, and live lease; commits the handoff, state
   transition, and event in one transaction; *then* notifies the supervisor;
   *then* exits the session and closes its terminal, recording cleanup as
   pending until exit is confirmed.

``reconcile`` repeats whatever a crash interrupted.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import secrets
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import prism_factory

from . import handoff as handoff_mod
from . import paths, providers, sessions, worktrees
from .errors import Conflict, InvalidInput, NotFound
from .plan import load_revision
from .redact import redact, redact_text
from .sandbox import Sandbox, build_policy, default_sandbox, session_env
from .store import Store, utcnow

WORKER_TOOLS = "Read,Edit,Write,Glob,Grep,Bash"
REVIEWER_TOOLS = "Read,Glob,Grep,Bash"
# Session-wide refusals: the operator's Claude login is missing or about to expire. Every
# launch path checks this first (Runner.preflight), before it changes anything, so a refusal
# leaves attempts, fix budgets, and notes untouched and the next tick simply tries again.
ENVIRONMENT_REFUSALS = frozenset({"codex_login_missing", "claude_login_expiring", "claude_login_missing", "claude_login_unreadable"})
# A running session whose stream-json log has not grown for this long is stopped. Long tool
# calls (a full test run) are silent until they finish, so this stays well above them.
DEFAULT_IDLE_TIMEOUT = 20 * 60
# A session that has handed off is given this long to finish its last turn and exit by itself,
# so Claude Code prints its final `result` line with the exact token usage and cost. Stopping
# it sooner loses that line. The wait never blocks: reconcile checks again on later ticks.
DEFAULT_EXIT_GRACE = 90


def _parse_ts(value: str) -> _dt.datetime:
    return _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def _iso(moment: _dt.datetime) -> str:
    return moment.astimezone(_dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass
class LaunchSpec:
    role: str
    task_id: str
    attempt_id: int
    invocation_id: str
    plan_revision: int
    base_sha: str
    worktree: Path
    worktree_name: str
    inbox: Path
    brief_path: Path
    model: str | None = None
    extra: dict = field(default_factory=dict)
    reasoning_effort: str | None = None


def codex_command(spec: LaunchSpec) -> list[str]:
    # Factory already applies the role-specific OS sandbox to the whole process group.
    argv = [os.getenv("FACTORY_CODEX_BIN", "codex"), "exec", "--json", "--ephemeral",
            "--sandbox", "danger-full-access"]
    if spec.model:
        argv.extend(["--model", spec.model])
    if spec.reasoning_effort:
        argv.extend(["--config", f"model_reasoning_effort={json.dumps(spec.reasoning_effort)}"])
    return [*argv, f"Read {spec.brief_path} and follow it exactly."]


def claude_command(spec: LaunchSpec, *, claude_bin: str | None = None) -> list[str]:
    """Headless Claude Code invocation for a worker or reviewer."""
    binary = claude_bin or os.environ.get("FACTORY_CLAUDE_BIN", "claude")
    tools = WORKER_TOOLS if spec.role == "worker" else REVIEWER_TOOLS
    # stream-json writes one event per line as the session works, so session.log (and the
    # iTerm2 view that follows it) shows progress live; the final line is the same `result`.
    argv = [binary, "-p", f"Read {spec.brief_path} and follow it exactly.", "--output-format", "stream-json",
            "--verbose",
            "--permission-mode", "acceptEdits", "--allowedTools", tools,
            "--disallowedTools", "WebFetch,WebSearch", "--add-dir", str(spec.inbox)]
    if spec.model:
        argv += ["--model", spec.model]
    return argv


# Package managers keep their caches under $HOME by default, which the sandbox protects, so
# `npm ci` or `uv sync` would fail in a session. Each variable gets its own directory under
# the session's cache root.
CACHE_ENV = {"XDG_CACHE_HOME": "xdg", "npm_config_cache": "npm", "YARN_CACHE_FOLDER": "yarn", "UV_CACHE_DIR": "uv",
             "PIP_CACHE_DIR": "pip", "GOCACHE": "go-build", "GOMODCACHE": "go-mod"}


def _plain_dir(path: Path) -> bool:
    """A real directory (not a symlink), or a path that does not exist yet."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISDIR(mode)


def session_cache_root(role: str, workdir: Path, session_tmp: Path) -> Path:
    """Where a session's package-manager caches live.

    A worker's caches sit inside its task clone's ``.git`` directory: untracked, kept across
    the task's attempts, and removed with the clone. A reviewer's checkout is read-only, so
    its caches live in the session temp dir and go when the session exits.

    The controller creates these directories outside the sandbox, and an earlier session of
    the task could have left a symlink in the clone. So the clone's cache is used only when
    every existing entry on the way is a real directory inside the clone's ``.git``;
    otherwise the session falls back to its own fresh temp dir.
    """
    fallback = Path(session_tmp) / "cache"
    git_dir = Path(workdir) / ".git"
    if role != "worker" or git_dir.is_symlink() or not git_dir.is_dir():
        return fallback
    root = git_dir / "factory-cache"
    entries = [root, *(root / sub for sub in CACHE_ENV.values())]
    if not all(_plain_dir(entry) for entry in entries):
        return fallback
    real_git = os.path.realpath(git_dir)
    if any(not os.path.realpath(entry).startswith(real_git + os.sep) for entry in entries):
        return fallback
    return root


def session_cache_env(root: Path) -> dict:
    env = {}
    for name, sub in CACHE_ENV.items():
        path = Path(root) / sub
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        env[name] = str(path)
    return env


def session_tmpdir(invocation_id: str) -> Path:
    """The private temp dir a session uses for TMPDIR and CLAUDE_CODE_TMPDIR."""
    return Path(tempfile.gettempdir()) / f"factory-{invocation_id}"


def _remove_session_tmpdir(inv) -> None:
    try:
        recorded = json.loads(inv["context"] or "{}").get("tmpdir")
    except ValueError:
        recorded = None
    path = Path(recorded) if isinstance(recorded, str) else session_tmpdir(inv["id"])
    if path.name != f"factory-{inv['id']}":
        return  # only ever delete the directory Factory created for this invocation
    if path.is_symlink():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _log_tail(log_path: Path, size: int) -> str:
    """The last ``size`` bytes of a session log; stream-json logs can be large, so never read it all."""
    try:
        with open(log_path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - size))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _session_result(log_path: Path, limit: int = 600) -> str | None:
    """The final ``result`` text of a headless Claude session, redacted and truncated."""
    tail = _log_tail(log_path, 65536)
    for line in reversed(tail.splitlines()):
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("type", "result") == "result" and isinstance(doc.get("result"), str):
            return redact_text(doc["result"])[:limit]
    return None


def session_command_override():
    """``FACTORY_SESSION_COMMAND`` replaces Claude with another session program.

    For demos and tests: the program runs in the same sandbox, gets the same
    FACTORY_* environment (role, inbox, invocation, worktree name), reads
    ``$FACTORY_INBOX/brief.md``, and must publish a handoff the same way.
    """
    import shlex

    template = os.environ.get("FACTORY_SESSION_COMMAND")
    if not template:
        return None
    argv = shlex.split(template)
    return lambda spec: list(argv)


class Runner:
    def __init__(self, store: Store, *, repo: str, root: Path, lock, sandbox: Sandbox | None = None,
                 launcher=None, command: Callable[[LaunchSpec], list[str]] | None = None,
                 lease_seconds: int = 3600, session_timeout: int = 3600, grace: float = 10.0,
                 notifier: Callable[[dict], None] | None = None, clock: Callable[[], str] | None = None,
                 carry_login: bool = True, idle_timeout: int = DEFAULT_IDLE_TIMEOUT,
                 monotonic: Callable[[], float] | None = None, exit_grace: float = DEFAULT_EXIT_GRACE):
        self.store = store
        self.repo = repo
        self.root = Path(root)
        self.lock = lock
        self.sandbox = sandbox
        if sandbox is not None:
            worktrees.use_sandbox(sandbox)  # Git inside task clones runs confined too
        self.launcher = launcher or sessions.HeadlessLauncher()
        self.providers = providers.Providers()
        self.command = command or session_command_override() or self._provider_command
        self.lease_seconds = lease_seconds
        self.session_timeout = session_timeout
        self.idle_timeout = idle_timeout  # seconds without new session.log output; 0 disables
        # Idle time is measured from this controller's own observations on a monotonic clock,
        # which does not advance while macOS sleeps: a closed lid never makes sessions look idle.
        self.monotonic = monotonic or time.monotonic
        self._log_seen: dict[str, tuple[int, float]] = {}  # invocation -> (log size, monotonic time it changed)
        self.grace = grace
        self.exit_grace = exit_grace  # seconds a handed-off session may run on to report its usage; 0 stops it at once
        self.notifier = notifier or (lambda event: None)
        self.carry_login = carry_login  # sessions use the operator's Claude Code subscription login
        self.clock = clock or utcnow
        row = store.conn.execute("SELECT id FROM repos WHERE canonical = ?", (repo,)).fetchone()
        if row is None:
            raise NotFound("not_found", f"{repo} has no Factory records.")
        self.repo_id = int(row["id"])

    # ----------------------------------------------------------- helpers

    def _now(self) -> _dt.datetime:
        return _parse_ts(self.clock())

    def _task(self, task_id: str):
        row = self.store.conn.execute(
            "SELECT t.*, e.epic_id, e.status AS epic_status, e.approved_revision, e.policy_digest"
            " FROM tasks t JOIN epics e ON e.id = t.epic_pk WHERE t.repo_id = ? AND t.task_id = ?",
            (self.repo_id, task_id)).fetchone()
        if row is None:
            raise NotFound("not_found", f"{task_id} does not exist in {self.repo}.", item_id=task_id)
        return row

    def _attempt(self, attempt_id: int):
        row = self.store.conn.execute("SELECT a.*, t.task_id FROM attempts a JOIN tasks t ON t.id = a.task_pk"
                                      " WHERE a.id = ?", (attempt_id,)).fetchone()
        if row is None:
            raise NotFound("not_found", f"Attempt {attempt_id} does not exist.")
        return row

    def _invocation(self, invocation_id: str):
        row = self.store.conn.execute(
            "SELECT i.*, w.name AS worktree_name, w.path AS worktree_path FROM invocations i"
            " LEFT JOIN worktrees w ON w.id = i.worktree_id WHERE i.id = ?", (invocation_id,)).fetchone()
        if row is None:
            raise NotFound("not_found", f"Invocation {invocation_id} does not exist.")
        return row

    def _lease_live(self, attempt) -> bool:
        return attempt["status"] == "active" and _parse_ts(attempt["lease_expires_at"]) > self._now()

    def _event(self, conn, type_: str, entity_type: str, entity_id: str, payload: dict) -> dict:
        seq = Store.append_event(conn, type_, repo_id=self.repo_id, entity_type=entity_type, entity_id=entity_id,
                                 payload=payload)
        return {"seq": seq, "type": type_, "entity_type": entity_type, "entity_id": entity_id, "payload": payload}

    def _base_sha(self, target: str) -> str:
        # Start from the target as it is now, not a stale remote-tracking ref:
        # a dependent task must see the merges that released it.
        worktrees.git(self.root, "fetch", "--quiet", "origin", f"+refs/heads/{target}:refs/remotes/origin/{target}",
                      check=False)
        for ref in (f"refs/remotes/origin/{target}", f"refs/heads/{target}"):
            proc = worktrees.git(self.root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
            if proc.returncode == 0:
                return proc.stdout.strip()
        raise Conflict("target_missing", f"Cannot resolve target branch {target!r} in {self.root}.")

    # ----------------------------------------------------------- attempts

    def start_attempt(self, task_id: str, *, reuse_worktree: bool = False, base_sha: str | None = None,
                      allow_states: tuple[str, ...] = ("queued",),
                      reserve: Callable[[object, object], None] | None = None) -> dict:
        """Reserve a new attempt (lease + worktree). ``reserve(conn, task)`` runs inside
        the same transaction so a scheduler can claim the worker slot atomically."""
        self.lock.require()
        task = self._task(task_id)
        if task["pause_requested_at"]:
            raise Conflict("task_paused", f"{task_id} has a pause request; it is not scheduled.")
        if task["epic_status"] != "approved":
            raise Conflict("plan_not_approved", f"{task['epic_id']} is not approved; {task_id} cannot run.")
        if task["state"] not in allow_states:
            raise Conflict("task_not_ready", f"{task_id} is {task['state']}; it must be {'/'.join(allow_states)}.",
                           state=task["state"])
        self.preflight()  # no attempt is reserved while the login is refused
        doc = load_revision(self.store, self.repo, task["epic_id"], int(task["approved_revision"]))
        spec = next((t for t in doc["tasks"] if t["id"] == task_id), None)
        if spec is None:
            raise Conflict("task_not_in_plan", f"{task_id} is not in the approved revision.")
        if spec["depends_on"]:
            unmet = [r["task_id"] for r in self.store.conn.execute(
                "SELECT task_id, state FROM tasks WHERE repo_id = ? AND task_id IN (%s)"  # nosec B608
                % ",".join("?" * len(spec["depends_on"])), (self.repo_id, *spec["depends_on"])) if r["state"] != "verified"]
            if unmet:
                raise Conflict("prerequisites_unmet", f"{task_id} waits for {', '.join(unmet)} to be verified.",
                               unmet=unmet)
        wt = None
        if reuse_worktree:
            wt = self.store.conn.execute(
                "SELECT * FROM worktrees WHERE task_pk = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
                (task["id"],)).fetchone()
            if wt is None:
                raise Conflict("no_worktree_to_reuse", f"{task_id} has no active worktree to reuse.")
            wt = dict(wt)
            base = base_sha or wt["head_sha"] or wt["base_sha"]  # continue from the last accepted head
        else:
            base = base_sha or self._base_sha(doc["target_branch"])
            existing = self.store.conn.execute(
                "SELECT * FROM worktrees WHERE task_pk = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
                (task["id"],)).fetchone()
            if existing is not None:  # a requeued task (or a lost reservation) continues in its clone
                wt = dict(existing)
                used = self.store.conn.execute("SELECT 1 FROM attempts WHERE worktree_id = ?", (wt["id"],)).fetchone()
                if used:
                    base = base_sha or wt["head_sha"] or wt["base_sha"]
                if reserve is not None:
                    reserve(self.store.conn, task)
            else:
                if reserve is not None:  # cheap pre-check before creating a clone
                    reserve(self.store.conn, task)
                wt = worktrees.create_worktree(self.store, repo=self.repo, repo_id=self.repo_id, task_pk=task["id"],
                                               task_id=task_id, main_root=self.root, base_sha=base)
        lease = secrets.token_hex(16)
        expires = _iso(self._now() + _dt.timedelta(seconds=self.lease_seconds))
        with self.store.transaction() as conn:
            if conn.execute("SELECT 1 FROM attempts WHERE task_pk = ? AND status = 'active'", (task["id"],)).fetchone():
                raise Conflict("attempt_active", f"{task_id} already has an active attempt.")
            if reserve is not None:
                reserve(conn, task)  # slot + overlap check, atomic with the lease
            number = int(conn.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM attempts WHERE task_pk = ?",
                                      (task["id"],)).fetchone()[0])
            cur = conn.execute(
                "INSERT INTO attempts (task_pk, number, worktree_id, lease_token, lease_expires_at, status, base_sha,"
                " head_sha, plan_revision, policy_digest, next_action, created_at) VALUES (?, ?, ?, ?, ?, 'active', ?,"
                " ?, ?, ?, 'launch_worker', ?)",
                (task["id"], number, wt["id"], lease, expires, base, wt.get("head_sha") or base,
                 int(task["approved_revision"]), task["policy_digest"], self.clock()))
            attempt_id = int(cur.lastrowid)
            conn.execute("UPDATE worktrees SET reserved_for = NULL WHERE id = ?", (wt["id"],))
            self._event(conn, "attempt.started", "task", task_id,
                        {"attempt": number, "attempt_id": attempt_id, "worktree_id": wt["id"], "base_sha": base,
                         "reused_worktree": reuse_worktree})
        return dict(self._attempt(attempt_id))

    def renew_lease(self, attempt_id: int, token: str) -> str:
        attempt = self._attempt(attempt_id)
        if attempt["lease_token"] != token or not self._lease_live(attempt):
            raise Conflict("stale_lease", f"Attempt {attempt_id} no longer holds a live lease.")
        expires = _iso(self._now() + _dt.timedelta(seconds=self.lease_seconds))
        with self.store.transaction() as conn:
            conn.execute("UPDATE attempts SET lease_expires_at = ? WHERE id = ? AND lease_token = ?",
                         (expires, attempt_id, token))
        return expires

    def _provider_command(self, spec):
        if getattr(self.providers, spec.role) == "codex":
            return codex_command(spec)
        return claude_command(spec)

    def preflight(self, role="worker") -> dict | None:
        """The login a session would carry, or a Conflict in ENVIRONMENT_REFUSALS. No side effects."""
        if not self.carry_login:
            return None
        from . import credentials

        if getattr(self.providers, role) == "codex":
            return credentials.codex_login()
        return credentials.session_login(min_valid_seconds=self.session_timeout + 300)

    # ----------------------------------------------------------- launch

    def _brief(self, role: str, task, attempt, wt, inv_id: str, inbox: Path, review_sha: str | None,
               notes: str | None = None) -> tuple[str, dict]:
        doc = load_revision(self.store, self.repo, task["epic_id"], int(attempt["plan_revision"]))
        spec = next(t for t in doc["tasks"] if t["id"] == task["task_id"])
        reqs = [r for r in doc["requirements"] if r["id"] in spec["requirement_ids"]]
        checks = {c["id"]: c for c in doc["checks"]}
        lines = [f"# Factory {role} brief · {task['task_id']} · attempt {attempt['number']}", "",
                 f"- Epic: {task['epic_id']} (approved plan revision {attempt['plan_revision']})",
                 f"- Task: {spec['title']}",
                 (f"- Worktree: `{wt['path']}` (your own clone; PR branch `{wt['branch']}`)" if role == "worker"
                  else f"- Review checkout: your working directory, read-only, exactly `{review_sha}`"),
                 f"- Base SHA: `{attempt['base_sha']}`", f"- Invocation: `{inv_id}` · Attempt ID: {attempt['id']}", "",
                 "## Requirements"]
        for req in reqs:
            lines.append(f"- **{req['id']}** {req['text']}")
            for cid in req["acceptance_check_ids"]:
                lines.append(f"  - check `{cid}` ({checks[cid]['kind']}): {checks[cid]['description']}")
        identity = (f"`invocation_id` `{inv_id}`, `attempt_id` `{attempt['id']}`, `worktree` `{wt['name']}` "
                    "(copy these exactly)")
        handoff_cmd = f"python3 -m prism_factory.handoff publish <<'FACTORY_HANDOFF'\n{{...}}\nFACTORY_HANDOFF"
        if role == "worker":
            lines += ["", "## Your job",
                      "Implement the task in the worktree only. Run the relevant tests. Commit your work on the "
                      "worktree branch (do not push; Factory publishes branches).",
                      "Do not write outside the worktree and your inbox; the sandbox blocks it. Your home directory is "
                      "read-only, so Factory points the npm, yarn, uv, pip, and Go caches (and XDG_CACHE_HOME) at a "
                      "writable directory; set any other tool's cache or state path under $TMPDIR yourself.", "",
                      "## Hand off",
                      f"When done, publish exactly one handoff JSON (create-only) to your inbox `{inbox}`:", "",
                      "```bash", handoff_cmd, "```", "",
                      f"Fields: {identity}, `result` (success|failed|blocked), `sha` (HEAD after your commit), "
                      "`summary`, `checks` ([{id, result}]), `blockers` ([]), `next_action`, and `usage` if known. "
                      "Then stop."]
        else:
            # Always the whole change since the task's original target base, so a
            # fix attempt's reviewer also sees earlier and outside-pushed commits.
            review_base = wt["base_sha"]
            diff = worktrees.git(self.root, "diff", f"{review_base}..{review_sha}").stdout
            lines += ["", f"## Review the exact diff `{review_base[:12]}..{review_sha[:12]}`",
                      "You are an independent reviewer. The worktree is read-only to you.", "",
                      "```diff", redact_text(diff)[:200_000], "```", "",
                      "## Hand off",
                      f"Publish one handoff JSON to `{inbox}` with {identity}, `result` approve|changes_requested, "
                      f"`sha` `{review_sha}`, `findings` ([{{severity, file, message}}]), `summary`, "
                      "`merge_risk` (low|medium|high: how risky merging this head without a human would be), "
                      "`merge_reason` (one line), and "
                      f"`next_action`. Use the same command:", "", "```bash", handoff_cmd, "```"]
        if notes:
            lines += ["", "## Why this attempt exists", redact_text(notes)]
        activity = spec.get("activity", "coding")
        if role == "reviewer":
            activity = {"design": "design_review", "docs": "docs_review"}.get(activity, "review")
        context = {"role": role, "task_id": task["task_id"], "epic_id": task["epic_id"], "activity": activity,
                   "plan_revision": attempt["plan_revision"], "requirements": [r["id"] for r in reqs],
                   "checks": sorted({c for r in reqs for c in r["acceptance_check_ids"]}),
                   "tools": WORKER_TOOLS if role == "worker" else REVIEWER_TOOLS,
                   "base_sha": attempt["base_sha"], "review_sha": review_sha,
                   "review_base": wt["base_sha"] if role == "reviewer" else None,
                   "factory_version": prism_factory.__version__, "brief_chars": sum(len(l) for l in lines)}
        return "\n".join(lines) + "\n", context

    def launch(self, attempt_id: int, role: str = "worker", *, model: str | None = None,
               review_sha: str | None = None, notes: str | None = None, activity: str | None = None) -> dict:
        self.lock.require()
        if role not in ("worker", "reviewer"):
            raise InvalidInput("invalid_role", f"Unknown role {role!r}.")
        attempt = self._attempt(attempt_id)
        if not self._lease_live(attempt):
            raise Conflict("stale_lease", f"Attempt {attempt_id} has no live lease.")
        task = self._task(attempt["task_id"])
        wt = dict(self.store.conn.execute("SELECT * FROM worktrees WHERE id = ?", (attempt["worktree_id"],)).fetchone())
        if role == "reviewer":
            review_sha = review_sha or attempt["head_sha"]
            # Against the task's original base, like the review diff: a retry that starts
            # from the unreviewed PR head legitimately adds no commit of its own.
            if not review_sha or review_sha == wt["base_sha"]:
                raise Conflict("nothing_to_review", f"Attempt {attempt_id} has no change to review.")
        running = self.store.conn.execute(
            "SELECT id FROM invocations WHERE attempt_id = ? AND status IN ('starting', 'running')", (attempt_id,)).fetchone()
        if running:
            raise Conflict("session_running", f"Invocation {running['id']} is still running for this attempt.")
        login = self.preflight(role)  # a refused login changes nothing; the caller retries on a later tick
        inv_id = f"INV-{secrets.token_hex(6)}"
        inbox = worktrees.inboxes_root(self.repo) / task["task_id"] / f"attempt-{attempt['number']}" / role / inv_id
        inbox.mkdir(parents=True, mode=0o700)
        brief, context = self._brief(role, task, attempt, wt, inv_id, inbox, review_sha, notes)
        if activity:
            context["activity"] = activity
        context["provider"] = getattr(self.providers, role)
        if context["provider"] == "codex":
            context["reasoning_effort"] = getattr(self.providers, role + "_reasoning_effort")
        model = model or getattr(self.providers, role + "_model")
        context["notes"] = bool(notes)
        brief_path = inbox / "brief.md"
        brief_path.write_text(brief, encoding="utf-8")
        claude_home = inbox / "claude-config"  # private per-session Claude config; ~/.claude stays read-only
        claude_home.mkdir(mode=0o700)
        setup: dict = {"tmpdir": None, "inserted": False, "handle": None}
        try:
            handle, env, log_path = self._launch_session(task, attempt, wt, role, inv_id, inbox, brief_path, context,
                                                         claude_home, model, review_sha, setup, login)
        except BaseException as exc:
            self._clean_failed_launch(role, inbox, claude_home, setup)
            if not isinstance(exc, Exception):
                raise  # interrupted: cleaned up; reconcile settles any recorded invocation
            error = redact_text(getattr(exc, "message", None) or str(exc) or type(exc).__name__)[:300]
            message = f"The {role} session for {task['task_id']} did not start: {error}"
            reason = exc.code if isinstance(exc, Conflict) else "session_failed_to_start"
            with self.store.transaction() as conn:
                if setup["inserted"]:
                    conn.execute("UPDATE invocations SET status = 'failed', ended_at = ?, cleanup_status = 'confirmed'"
                                 " WHERE id = ?", (self.clock(), inv_id))
                self._event(conn, "session.failed_to_start", "task", task["task_id"],
                            {"invocation_id": inv_id if setup["inserted"] else None, "role": role, "error": error,
                             "reason": reason})
            if role == "worker":
                self.end_attempt(int(attempt["id"]), status="failed", outcome="failed_to_start")
            self.block_task(task["task_id"], reason, decision=f"{message} Fix the cause, then retry or cancel the task.")
            if isinstance(exc, Conflict):
                raise
            raise Conflict("session_failed_to_start", message, invocation_id=inv_id) from exc
        # The session is recorded and owned by reconcile/shutdown from here on. Opening its
        # window is best effort and can never mark it failed or remove what it is using.
        self._attach_view(inv_id, handle, env, log_path)
        return dict(self._invocation(inv_id))

    def _attach_view(self, inv_id: str, handle, env: dict, log_path: Path) -> None:
        attach_view = getattr(self.launcher, "attach_view", None)
        if attach_view is None:
            return
        try:
            terminal = attach_view(handle, env=env, log_path=log_path)
            if terminal:
                with self.store.transaction() as conn:
                    conn.execute("UPDATE invocations SET terminal_id = ? WHERE id = ?", (terminal, inv_id))
        except Exception as exc:  # noqa: BLE001 - a view must never fail a recorded session
            import sys

            print(f"factory: could not attach a view to {inv_id}: {redact_text(str(exc))[:200]}", file=sys.stderr)

    def _clean_failed_launch(self, role: str, inbox: Path, claude_home: Path, setup: dict) -> None:
        """Undo a launch that failed: stop a session that did start, then remove the carried login and temp dirs."""
        from . import credentials

        try:
            if setup["handle"] is not None:  # started, then failed while being recorded: never leave it untracked
                sessions.shutdown(setup["handle"], launcher=self.launcher, grace=self.grace)
        finally:
            credentials.remove(claude_home)  # even if stopping the session failed
            if setup["tmpdir"] is not None:
                shutil.rmtree(setup["tmpdir"], ignore_errors=True)
            if role == "reviewer":
                shutil.rmtree(inbox / "review", ignore_errors=True)  # a plain clone, not a registered worktree

    def block_task(self, task_id: str, reason: str, *, decision: str, action: str = "retry_or_cancel") -> bool:
        """Block a task for its owner. Returns whether it newly became blocked.

        A task that is already blocked keeps its state but shows the newest reason (for example a
        `task retry` whose launch failed). Cancelled and verified tasks are left alone.
        """
        task = self._task(task_id)
        if task["state"] in ("cancelled", "verified"):
            return False
        doc = load_revision(self.store, self.repo, task["epic_id"], int(task["approved_revision"]))
        with self.store.transaction() as conn:
            if task["state"] == "blocked":
                conn.execute("UPDATE tasks SET blocked_reason = ?, blocked_decision = ?, blocked_action = ?"
                             " WHERE id = ?", (reason, decision, action, task["id"]))
                self._event(conn, "task.blocked_reason", "task", task_id,
                            {"blocked_reason": reason, "blocked_decision": decision, "blocked_action": action})
                return False
            conn.execute("UPDATE tasks SET state = 'blocked', state_changed_at = ?, blocked_reason = ?,"
                         " blocked_decision = ?, blocked_action = ?, blocked_owner = ? WHERE id = ?",
                         (self.clock(), reason, decision, action, doc.get("owner"), task["id"]))
            self._event(conn, "task.state", "task", task_id,
                        {"from": task["state"], "to": "blocked", "reason": reason, "blocked_reason": reason,
                         "blocked_decision": decision, "blocked_action": action})
        return True

    def _launch_session(self, task, attempt, wt, role: str, inv_id: str, inbox: Path, brief_path: Path, context: dict,
                        claude_home: Path, model: str | None, review_sha: str | None, setup: dict,
                        login: dict | None) -> tuple:
        attempt_id = attempt["id"]
        sandbox = self.sandbox or default_sandbox()
        worktrees.use_sandbox(sandbox)
        if login is not None:
            from . import credentials

            if context["provider"] == "codex":
                credentials.install(claude_home, login, codex=True)
            else:
                credentials.install(claude_home, login)
        workdir = Path(wt["path"])
        if role == "reviewer":
            # Never the worker's clone: a fresh checkout of exactly the pinned head.
            workdir = worktrees.make_review_checkout(self.root, inbox / "review", review_sha)
        policy = build_policy(role=role, worktree=workdir, inbox=inbox, state_root=paths.state_root(),
                              main_checkout=self.root, home=paths.home())
        sandbox.self_test(policy)  # refuse to launch unless the policy is enforced
        # Claude Code's Bash tool needs a private per-uid temp dir. Its default
        # (/tmp/claude-<uid>) is outside the policy, so every command would fail.
        # A short path under the (writable) system temp dir keeps socket paths valid.
        session_tmp = session_tmpdir(inv_id)
        session_tmp.mkdir(mode=0o700)
        setup["tmpdir"] = session_tmp
        context["tmpdir"] = str(session_tmp)
        spec = LaunchSpec(role, task["task_id"], attempt_id, inv_id, int(attempt["plan_revision"]), attempt["base_sha"],
                          workdir, wt["name"], inbox, brief_path, model,
                          reasoning_effort=context.get("reasoning_effort"))
        argv = sandbox.wrap(self.command(spec), policy)
        env = session_env({
            "FACTORY_INBOX": str(inbox), "FACTORY_INVOCATION_ID": inv_id, "FACTORY_ATTEMPT_ID": str(attempt_id),
            "FACTORY_WORKTREE_NAME": wt["name"], "FACTORY_ROLE": role, "CLAUDE_CONFIG_DIR": str(claude_home),
            "TMPDIR": str(session_tmp), "CLAUDE_CODE_TMPDIR": str(session_tmp),
            "PYTHONPATH": str(Path(prism_factory.__file__).resolve().parent.parent),
            **session_cache_env(session_cache_root(role, workdir, session_tmp)),
        })
        if context["provider"] == "codex":
            env = {k: v for k, v in env.items() if not k.startswith(("ANTHROPIC_", "CLAUDE_"))}
            env["CODEX_HOME"] = str(claude_home)
            key = os.getenv("CODEX_API_KEY") or os.getenv("OPENAI_API_KEY")
            if key and self.carry_login:
                env["CODEX_API_KEY"] = key
        context["sandbox"] = sandbox.name
        context["login"] = ("operator_subscription" if login is not None else
                            ("environment" if self.carry_login else "none"))
        context["launcher"] = getattr(self.launcher, "kind", "custom")
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT INTO invocations (id, attempt_id, worktree_id, role, model, inbox, context, status, started_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'starting', ?)",
                (inv_id, attempt_id, wt["id"], role, model, str(inbox), json.dumps(redact(context), sort_keys=True),
                 self.clock()))
            conn.execute("UPDATE tasks SET state = ? WHERE id = ?",
                         ("running" if role == "worker" else "reviewing", task["id"]))
            conn.execute("UPDATE attempts SET next_action = ? WHERE id = ?",
                         ("await_worker_handoff" if role == "worker" else "await_review", attempt_id))
            self._event(conn, "session.starting", "task", task["task_id"],
                        {"invocation_id": inv_id, "role": role, "attempt_id": attempt_id, "worktree_id": wt["id"]})
        setup["inserted"] = True
        log_path = inbox / "session.log"
        handle = self.launcher.start(argv, cwd=workdir, env=env, log_path=log_path)
        setup["handle"] = handle
        with self.store.transaction() as conn:
            conn.execute("UPDATE invocations SET status = 'running', pid = ?, pgid = ?, proc_start = ?, terminal_id = ?"
                         " WHERE id = ?", (handle.pid, handle.pgid, handle.proc_start, handle.terminal_id, inv_id))
            self._event(conn, "session.started", "task", task["task_id"],
                        {"invocation_id": inv_id, "role": role, "pid": handle.pid, "terminal": handle.terminal_id})
        setup["handle"] = None  # recorded: from here on reconcile and shutdown own the session
        return handle, env, log_path

    # ----------------------------------------------------------- handoff

    def handoff_path(self, invocation_id: str) -> Path:
        inv = self._invocation(invocation_id)
        return Path(inv["inbox"]) / f"{inv['worktree_name']}{worktrees.HANDOFF_SUFFIX}"

    def accept_handoff(self, invocation_id: str, *, shutdown: bool = True) -> dict:
        inv = self._invocation(invocation_id)
        path = Path(inv["inbox"]) / f"{inv['worktree_name']}{worktrees.HANDOFF_SUFFIX}"
        if path.is_symlink() or not path.is_file():
            raise Conflict("handoff_missing", f"No handoff at {path}.")
        data = path.read_bytes()
        digest = handoff_mod.content_hash(data)
        prior = self.store.conn.execute("SELECT * FROM handoffs WHERE invocation_id = ?", (invocation_id,)).fetchone()
        if prior is not None:
            if prior["content_hash"] == digest:
                result = {"accepted": True, "replay": True, "invocation_id": invocation_id, "result": prior["result"]}
                if shutdown:
                    result["cleanup"] = self.shutdown_invocation(invocation_id, let_finish=True)
                return result
            with self.store.transaction() as conn:
                self._event(conn, "handoff.conflict", "invocation", invocation_id,
                            {"kept": prior["content_hash"], "rejected": digest})
            raise Conflict("handoff_conflict", f"{invocation_id} already handed off different content; the first stands.")
        doc = handoff_mod.parse(data, role=inv["role"])
        expected = {"invocation_id": invocation_id, "attempt_id": inv["attempt_id"], "worktree": inv["worktree_name"]}
        mismatched = [k for k, v in expected.items() if doc.get(k) != v]
        if mismatched:
            raise Conflict("handoff_identity_mismatch", f"Handoff fields do not match the assignment: {', '.join(mismatched)}.",
                           fields=mismatched)
        attempt = self._attempt(inv["attempt_id"])
        if not self._lease_live(attempt):
            with self.store.transaction() as conn:
                self._event(conn, "handoff.stale", "invocation", invocation_id,
                            {"attempt_id": attempt["id"], "attempt_status": attempt["status"]})
            raise Conflict("stale_handoff", f"Attempt {attempt['id']} is {attempt['status']} or its lease expired; "
                           "the result was not applied.", attempt_status=attempt["status"])
        sha = doc.get("sha")
        if inv["role"] == "worker" and sha and sha != attempt["base_sha"]:
            # Import the reported commit from the task clone, verified object by
            # object; a commit that is missing, forged, or not built on the base
            # is rejected.
            worktrees.import_objects(self.root, sha, base_sha=attempt["base_sha"],
                                     objects=Path(inv["worktree_path"]) / ".git" / "objects")
        if inv["role"] == "reviewer":
            review_sha = json.loads(inv["context"]).get("review_sha")
            if sha != review_sha:
                raise Conflict("handoff_sha_mismatch", "The review does not cover the pinned head.")
        now = self.clock()
        started = _parse_ts(inv["started_at"])
        active = max(0.0, (_parse_ts(now) - started).total_seconds())
        task = self._task(attempt["task_id"])
        with self.store.transaction() as conn:
            conn.execute(
                "INSERT INTO handoffs (invocation_id, attempt_id, worktree_id, kind, path, content_hash, document, sha,"
                " result, next_action, accepted_at) VALUES (?, ?, ?, 'handoff', ?, ?, ?, ?, ?, ?, ?)",
                (invocation_id, attempt["id"], inv["worktree_id"], str(path), digest,
                 json.dumps(redact(doc), sort_keys=True), sha, doc["result"], doc["next_action"], now))
            conn.execute("UPDATE invocations SET status = 'handed_off', ended_at = ?, active_seconds = ?,"
                         " cleanup_status = 'pending' WHERE id = ?", (now, active, invocation_id))
            if inv["role"] == "worker":
                state = {"success": "reviewing", "failed": "blocked", "blocked": "blocked"}[doc["result"]]
                next_action = "launch_reviewer" if doc["result"] == "success" else "owner_decision"
                conn.execute("UPDATE attempts SET head_sha = COALESCE(?, head_sha), next_action = ? WHERE id = ?",
                             (sha, next_action, attempt["id"]))
                conn.execute("UPDATE worktrees SET head_sha = COALESCE(?, head_sha) WHERE id = ?", (sha, inv["worktree_id"]))
                conn.execute("UPDATE tasks SET state = ? WHERE id = ?", (state, task["id"]))
                if state == "blocked":
                    # Say why on the task itself, so the dashboard and an owner retry carry the worker's reason.
                    said = [b for b in doc.get("blockers") or [] if isinstance(b, str) and b.strip()]
                    decision = redact_text(" ".join(said) or str(doc.get("next_action") or doc.get("summary") or ""))
                    plan = load_revision(self.store, self.repo, task["epic_id"], int(task["approved_revision"]))
                    conn.execute("UPDATE tasks SET state_changed_at = ?, blocked_reason = ?, blocked_decision = ?,"
                                 " blocked_action = 'retry_or_cancel', blocked_owner = ? WHERE id = ?",
                                 (now, f"worker_{doc['result']}", decision[:1000], plan.get("owner"), task["id"]))
                # A human_review check is the owner's to record (``task accept``): a worker listing one, as
                # "pending" or anything else, is not local evidence and must never block publishing (#123).
                human = set()
                if doc.get("checks"):
                    approved = load_revision(self.store, self.repo, task["epic_id"], int(attempt["plan_revision"]))
                    human = {c["id"] for c in approved.get("checks", []) if c.get("kind") == "human_review"}
                for check in doc.get("checks", []):
                    if isinstance(check, dict) and isinstance(check.get("id"), str) and check["id"] not in human:
                        conn.execute(
                            "INSERT INTO evidence (task_pk, attempt_id, kind, check_id, result, sha, sha_kind, source,"
                            " revision, detail, created_at) VALUES (?, ?, 'local_check', ?, ?, ?, 'head', ?, ?, '{}', ?)",
                            (task["id"], attempt["id"], check["id"],
                             "pass" if check.get("result") in ("pass", "passed", "success") else "fail",
                             sha, f"worker:{invocation_id}", attempt["plan_revision"], now))
            else:
                verdict = "pass" if doc["result"] == "approve" else "fail"
                conn.execute(
                    "INSERT INTO evidence (task_pk, attempt_id, kind, check_id, result, sha, sha_kind, source, revision,"
                    " detail, created_at) VALUES (?, ?, 'review', 'independent_review', ?, ?, 'head', ?, ?, ?, ?)",
                    (task["id"], attempt["id"], verdict, sha, f"reviewer:{invocation_id}", attempt["plan_revision"],
                     json.dumps(redact({"findings": doc.get("findings", []), "merge_risk": doc.get("merge_risk"),
                                        "merge_reason": doc.get("merge_reason")})), now))
                conn.execute("UPDATE attempts SET next_action = ? WHERE id = ?",
                             ("publish_or_await_ci" if verdict == "pass" else "fix_review_findings", attempt["id"]))
            event = self._event(conn, "handoff.accepted", "task", task["task_id"],
                                {"invocation_id": invocation_id, "role": inv["role"], "result": doc["result"],
                                 "sha": sha, "next_action": doc["next_action"], "attempt_id": attempt["id"]})
        self._meter(invocation_id, "handoff", doc)  # telemetry is recorded before acknowledging
        self.notifier(event)  # supervisor learns from the committed event
        result = {"accepted": True, "replay": False, "invocation_id": invocation_id, "result": doc["result"],
                  "sha": sha, "event_seq": event["seq"], "document": doc}
        if shutdown:
            result["cleanup"] = self.shutdown_invocation(invocation_id, let_finish=True)
        return result

    def read_checkpoint(self, invocation_id: str) -> dict | None:
        """Accept the session's latest checkpoint snapshot and renew its lease."""
        inv = self._invocation(invocation_id)
        path = Path(inv["inbox"]) / f"{inv['worktree_name']}{worktrees.CHECKPOINT_SUFFIX}"
        if path.is_symlink() or not path.is_file():
            return None
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return None
        if doc.get("invocation_id") != invocation_id:
            raise Conflict("handoff_identity_mismatch", "Checkpoint belongs to another invocation.")
        attempt = self._attempt(inv["attempt_id"])
        if not self._lease_live(attempt):
            return None
        self.renew_lease(attempt["id"], attempt["lease_token"])
        with self.store.transaction() as conn:
            conn.execute("UPDATE attempts SET next_action = COALESCE(?, next_action) WHERE id = ?",
                         (doc.get("next_action"), attempt["id"]))
            self._event(conn, "attempt.checkpoint", "task", attempt["task_id"],
                        redact({"invocation_id": invocation_id, "step": doc.get("step"), "sha": doc.get("sha"),
                                "seq": doc.get("seq")}))
        self._meter(invocation_id, "checkpoint", doc)
        return doc

    def _meter(self, invocation_id: str, kind: str, doc: dict) -> None:
        """Record a session's cumulative usage report, if it included one."""
        from . import usage

        fields = doc.get("usage") if isinstance(doc.get("usage"), dict) else None
        if not fields:
            return
        raw_seq = doc.get("usage_seq")
        seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and 0 < raw_seq < 2 ** 62 else None
        try:
            usage.report(self.store, invocation_id, kind=kind, fields=fields, seq=seq,
                         cost_source=doc.get("cost_source") if doc.get("cost_source") in usage.COST_SOURCES else None)
        except Exception:  # untrusted telemetry must never break a handoff  # noqa: BLE001
            with self.store.transaction() as conn:
                self._event(conn, "usage.rejected", "invocation", invocation_id, {"kind": kind})

    def _meter_exit(self, invocation_id: str) -> None:
        """Read the provider's final result (usage and cost) from the session log, if present."""
        from . import usage

        inv = self._invocation(invocation_id)
        log_path = Path(inv["inbox"]) / "session.log"
        text = _log_tail(log_path, 200_000)
        try:
            if json.loads(inv["context"]).get("provider") == "codex":
                result = usage.parse_codex_result(text, inv["model"])
                if result:
                    fields = result["fields"]
                    cost = result["estimated_usd"]
                    reported = self.store.conn.execute(
                        "SELECT 1 FROM usage WHERE invocation_id = ? AND cost_source = 'provider'",
                        (invocation_id,)).fetchone()
                    if cost is not None and not reported:
                        fields["cost_usd"] = cost
                    usage.report(self.store, invocation_id, kind="exit", fields=fields, model=inv["model"],
                                 cost_source="estimated" if "cost_usd" in fields else None)
                return
            result = usage.parse_claude_result(text)
            if result is None:
                # Stopped before its final line: keep the exact input and cache tokens the log
                # recorded per message. The record stays partial (output and cost are not known).
                streamed = usage.parse_claude_stream(log_path)
                if streamed is not None:
                    usage.report(self.store, invocation_id, kind="checkpoint", fields=streamed["fields"],
                                 model=streamed["model"])
                    with self.store.transaction() as conn:
                        self._event(conn, "usage.partial", "invocation", invocation_id,
                                    {"source": "session_log", "messages": streamed["messages"]})
                return
            usage.report(self.store, invocation_id, kind="exit", fields=result["fields"], cost_source="provider",
                         model=result["model"] if isinstance(result["model"], str) else None)
        except Exception:  # noqa: BLE001 - a malformed result leaves the record partial
            with self.store.transaction() as conn:
                self._event(conn, "usage.rejected", "invocation", invocation_id, {"kind": "exit"})

    # ----------------------------------------------------------- shutdown

    def _handle(self, inv) -> sessions.SessionHandle | None:
        if not inv["pid"]:
            return None
        return sessions.SessionHandle(int(inv["pid"]), int(inv["pgid"] or inv["pid"]), inv["proc_start"],
                                      inv["terminal_id"])

    def shutdown_invocation(self, invocation_id: str, *, let_finish: bool = False) -> dict:
        """Stop a session and confirm its exit.

        With ``let_finish``, a session that has already handed off and is still running is left
        alone for up to ``exit_grace`` seconds after its handoff, so it can end its last turn and
        print its usage. Its cleanup stays pending; a later call (reconcile) stops it if needed.
        """
        from . import credentials

        inv = self._invocation(invocation_id)
        claude_home = Path(inv["inbox"]) / "claude-config"
        if inv["cleanup_status"] == "confirmed":
            credentials.remove(claude_home)  # idempotent; heals a copy an older controller left behind
            return {"confirmed": True, "steps": ["already_confirmed"]}
        handle = self._handle(inv)
        if let_finish and handle is not None and self._finishing(inv, handle):
            return {"confirmed": False, "steps": ["awaiting_exit"]}
        outcome = {"confirmed": True, "steps": ["never_started"]} if handle is None else \
            sessions.shutdown(handle, launcher=self.launcher, grace=self.grace)
        if outcome["confirmed"]:
            # Before the exit is recorded: a restart in between finds the invocation still
            # unconfirmed and runs this again, so the carried login is never left behind.
            credentials.remove(claude_home)
        with self.store.transaction() as conn:
            if outcome["confirmed"]:
                exit_code = None
                if handle is not None and hasattr(self.launcher, "_procs") and handle.pid in self.launcher._procs:
                    exit_code = self.launcher._procs.pop(handle.pid).poll()
                conn.execute(
                    "UPDATE invocations SET cleanup_status = 'confirmed', exit_code = COALESCE(?, exit_code),"
                    " status = CASE WHEN status IN ('starting', 'running') THEN 'exited' ELSE status END,"
                    " ended_at = COALESCE(ended_at, ?) WHERE id = ?", (exit_code, self.clock(), invocation_id))
                self._event(conn, "session.exited", "invocation", invocation_id, {"steps": outcome["steps"]})
                exited = True
            else:
                exited = False
                conn.execute("UPDATE invocations SET cleanup_status = 'pending' WHERE id = ?", (invocation_id,))
                self._event(conn, "session.cleanup_pending", "invocation", invocation_id, {"steps": outcome["steps"]})
        if exited:
            _remove_session_tmpdir(inv)
            self._meter_exit(invocation_id)
        return outcome

    def _finishing(self, inv, handle) -> bool:
        """A handed-off session still inside its exit grace, and still running."""
        if inv["status"] != "handed_off" or not self.exit_grace or not inv["ended_at"]:
            return False
        if (self._now() - _parse_ts(inv["ended_at"])).total_seconds() >= self.exit_grace:
            return False
        if not sessions.session_alive(handle, self.launcher):
            return False
        if self.store.conn.execute("SELECT 1 FROM events WHERE type = 'session.awaiting_exit' AND entity_id = ?",
                                   (inv["id"],)).fetchone() is None:
            with self.store.transaction() as conn:
                self._event(conn, "session.awaiting_exit", "invocation", inv["id"],
                            {"grace_seconds": self.exit_grace})
        return True

    # ----------------------------------------------------------- timeouts and recovery

    def end_attempt(self, attempt_id: int, *, status: str, outcome: str, task_state: str | None = None) -> None:
        attempt = self._attempt(attempt_id)
        for inv in self.store.conn.execute(
                "SELECT id FROM invocations WHERE attempt_id = ? AND (status IN ('starting', 'running')"
                " OR cleanup_status = 'pending')", (attempt_id,)).fetchall():
            self.shutdown_invocation(inv["id"])
        with self.store.transaction() as conn:
            ended = conn.execute(
                "UPDATE attempts SET status = ?, outcome = ?, ended_at = ? WHERE id = ? AND status = 'active'",
                (status, outcome, self.clock(), attempt_id)).rowcount
            # Only the attempt that holds the task's lease may move the task. An attempt that was
            # already ended (e.g. superseded by a plan revision hold) must not requeue a held task.
            if task_state and ended:
                conn.execute("UPDATE tasks SET state = ? WHERE id = ?", (task_state, attempt["task_pk"]))
            self._event(conn, f"attempt.{status}", "task", attempt["task_id"],
                        {"attempt_id": attempt_id, "outcome": outcome, "task_state": task_state})

    def _settle_without_handoff(self, inv) -> None:
        """Settle a session that exited without a handoff now, not when the lease expires.

        A worker's attempt ends and the task is requeued; a reviewer is relaunched
        on the same attempt by the next ``advance``. A second exit without a handoff
        in a row (consecutive worker attempts, or two reviewers of one attempt)
        blocks the task for the owner, so a broken setup cannot relaunch paid sessions forever.
        """
        if self.store.conn.execute("SELECT 1 FROM events WHERE type = 'session.no_handoff' AND entity_id = ?",
                                   (inv["id"],)).fetchone():
            return  # settled once already
        attempt = self._attempt(int(inv["attempt_id"]))
        if attempt["status"] != "active":
            return
        task = self._task(attempt["task_id"])
        if inv["role"] == "worker":
            prior = self.store.conn.execute(
                "SELECT outcome FROM attempts WHERE task_pk = ? AND id != ? AND status != 'active'"
                " ORDER BY id DESC LIMIT 1", (attempt["task_pk"], attempt["id"])).fetchone()
            repeated = prior is not None and prior["outcome"] in ("exited_without_handoff", "session_timeout")
        else:
            repeated = self.store.conn.execute(
                "SELECT 1 FROM events e JOIN invocations i ON i.id = e.entity_id WHERE e.type = 'session.no_handoff'"
                " AND i.attempt_id = ? AND i.role = 'reviewer'", (attempt["id"],)).fetchone() is not None
        detail = _session_result(Path(inv["inbox"]) / "session.log")
        rejected = self.store.conn.execute(
            "SELECT payload FROM events WHERE type = 'handoff.rejected' AND entity_id = ? ORDER BY seq DESC LIMIT 1",
            (inv["id"],)).fetchone()
        if inv["role"] == "worker":
            self.end_attempt(int(attempt["id"]), status="failed", outcome="exited_without_handoff",
                             task_state=None if repeated else "queued")
        with self.store.transaction() as conn:
            if repeated:
                doc = load_revision(self.store, self.repo, task["epic_id"], int(task["approved_revision"]))
                reason = "session_exited_without_handoff"
                decision = (f"Two {inv['role']} sessions in a row exited without a handoff; "
                            "read session.log in their inboxes.")
                conn.execute("UPDATE tasks SET state = 'blocked', state_changed_at = ?, blocked_reason = ?,"
                             " blocked_decision = ?, blocked_action = ?, blocked_owner = ? WHERE id = ?",
                             (self.clock(), reason, decision, "retry_or_cancel", doc.get("owner"), task["id"]))
                self._event(conn, "task.state", "task", task["task_id"],
                            {"from": task["state"], "to": "blocked", "reason": reason, "blocked_reason": reason,
                             "blocked_decision": decision, "blocked_action": "retry_or_cancel"})
            self._event(conn, "session.no_handoff", "invocation", inv["id"],
                        {"task_id": task["task_id"], "role": inv["role"], "attempt_id": attempt["id"],
                         "blocked": repeated, "result": detail,
                         "handoff_rejected": json.loads(rejected["payload"]) if rejected else None})

    def enforce_timeouts(self) -> list[str]:
        cutoff = _iso(self._now() - _dt.timedelta(seconds=self.session_timeout))
        timed_out = []
        self.shutdown_stale_sessions()  # an ended attempt's session is stopped, never timed out into a requeue
        for inv in self.store.conn.execute(
                "SELECT id, attempt_id FROM invocations WHERE status IN ('starting', 'running') AND started_at < ?",
                (cutoff,)).fetchall():
            self.shutdown_invocation(inv["id"])
            with self.store.transaction() as conn:
                conn.execute("UPDATE invocations SET status = 'timed_out' WHERE id = ?", (inv["id"],))
            self.end_attempt(inv["attempt_id"], status="failed", outcome="session_timeout", task_state="queued")
            timed_out.append(inv["id"])
        return timed_out

    def enforce_idle(self) -> list[str]:
        """Stop this repo's sessions whose log has not grown for ``idle_timeout`` seconds.

        Growth is observed by this controller on a monotonic clock, so sleep and controller
        restarts never count as idle time (a restarted controller starts a fresh baseline).
        An idle session is settled like one that exited without a handoff: a worker's task is
        requeued once and blocked if it happens again, and a reviewer is relaunched on the same
        attempt. A session whose handoff is waiting to be judged is left for reconcile; a
        handoff that appears while the session is being stopped is still accepted.
        """
        if not self.idle_timeout:
            return []
        now = self.monotonic()
        rows = self.store.conn.execute(
            "SELECT i.id FROM invocations i JOIN attempts a ON a.id = i.attempt_id JOIN tasks t ON t.id = a.task_pk"
            " WHERE t.repo_id = ? AND i.status = 'running' AND i.pid IS NOT NULL AND i.cleanup_status != 'pending'",
            (self.repo_id,)).fetchall()
        live = {row["id"] for row in rows}
        for gone in set(self._log_seen) - live:
            del self._log_seen[gone]
        stopped = []
        for inv_id in sorted(live):
            inv = self._invocation(inv_id)
            try:
                size = (Path(inv["inbox"]) / "session.log").stat().st_size
            except OSError:
                size = -1
            seen = self._log_seen.get(inv_id)
            if seen is None or seen[0] != size:
                self._log_seen[inv_id] = (size, now)
                continue
            if now - seen[1] < self.idle_timeout or self._handoff_pending(inv):
                continue
            with self.store.transaction() as conn:
                self._event(conn, "session.idle_timeout", "invocation", inv_id,
                            {"role": inv["role"], "idle_seconds": int(now - seen[1]), "limit_seconds": self.idle_timeout})
            if not self.shutdown_invocation(inv_id)["confirmed"]:
                continue  # cleanup is pending; reconcile retries it and settles the session
            del self._log_seen[inv_id]
            stopped.append(inv_id)
            if self.handoff_path(inv_id).is_file():  # written while it was being stopped
                try:
                    self.accept_handoff(inv_id, shutdown=False)
                    continue
                except (Conflict, InvalidInput):
                    pass
            self._settle_without_handoff(self._invocation(inv_id))
        return stopped

    def _handoff_pending(self, inv) -> bool:
        """A handoff file exists and has not been rejected since it was written."""
        path = Path(inv["inbox"]) / f"{inv['worktree_name']}{worktrees.HANDOFF_SUFFIX}"
        if not path.is_file():
            return False
        return self.store.conn.execute(
            "SELECT 1 FROM events WHERE type = 'handoff.rejected' AND entity_id = ?", (inv["id"],)).fetchone() is None

    def expire_leases(self) -> list[int]:
        expired = []
        now = self.clock()
        for row in self.store.conn.execute(
                "SELECT a.id, t.state FROM attempts a JOIN tasks t ON t.id = a.task_pk"
                " WHERE a.status = 'active' AND a.lease_expires_at <= ?", (now,)).fetchall():
            state = "queued" if row["state"] in ("running", "reviewing") else None
            self.end_attempt(int(row["id"]), status="expired", outcome="lease_expired", task_state=state)
            expired.append(int(row["id"]))
        return expired

    def shutdown_stale_sessions(self) -> list[str]:
        """Stop every session whose attempt has already ended, without touching task state.

        An attempt can end outside the runner (a plan revision supersedes it in the
        approval transaction). Its sessions are no longer counted as busy and their
        handoffs are stale, so they are stopped here rather than left to time out.

        A stop that could not be confirmed is retried on every call, but each
        session is reported (``session.superseded`` event and return value) once.
        """
        stopped = []
        for row in self.store.conn.execute(
                "SELECT i.id FROM invocations i JOIN attempts a ON a.id = i.attempt_id JOIN tasks t ON t.id = a.task_pk"
                " WHERE t.repo_id = ? AND a.status != 'active' AND i.status IN ('starting', 'running')"
                " ORDER BY i.started_at",
                (self.repo_id,)).fetchall():
            outcome = self.shutdown_invocation(row["id"])
            if self.store.conn.execute(
                    "SELECT 1 FROM events WHERE type = 'session.superseded' AND entity_type = 'invocation'"
                    " AND entity_id = ?", (row["id"],)).fetchone() is not None:
                continue  # already reported; this was a retry of an unconfirmed stop
            with self.store.transaction() as conn:
                self._event(conn, "session.superseded", "invocation", row["id"],
                            {"confirmed": outcome["confirmed"], "steps": outcome["steps"]})
            stopped.append(row["id"])
        return stopped

    def reconcile(self) -> dict:
        """Restart recovery: accept saved handoffs, settle sessions, expire leases, finish cleanup."""
        report = {"accepted": [], "exited": [], "still_running": [], "expired": [], "cleanup": [],
                  "superseded": self.shutdown_stale_sessions()}
        for inv in self.store.conn.execute(
                "SELECT id FROM invocations WHERE status IN ('starting', 'running') OR cleanup_status = 'pending'"
                " ORDER BY started_at").fetchall():
            inv = self._invocation(inv["id"])
            accepted = self.store.conn.execute("SELECT 1 FROM handoffs WHERE invocation_id = ?", (inv["id"],)).fetchone()
            if not accepted and (Path(inv["inbox"]) / f"{inv['worktree_name']}{worktrees.HANDOFF_SUFFIX}").is_file():
                try:
                    self.accept_handoff(inv["id"])
                    report["accepted"].append(inv["id"])
                    continue
                except (Conflict, InvalidInput) as exc:
                    report.setdefault("rejected", []).append(inv["id"])
                    rejected = self.store.conn.execute(
                        "SELECT 1 FROM events WHERE type = 'handoff.rejected' AND entity_id = ?", (inv["id"],)).fetchone()
                    if rejected is None:  # once per invocation, not on every tick
                        with self.store.transaction() as conn:
                            self._event(conn, "handoff.rejected", "invocation", inv["id"],
                                        {"code": exc.code, "message": redact_text(exc.message)[:300]})
            handle = self._handle(inv)
            alive = handle is not None and sessions.is_owned_alive(handle)
            if inv["cleanup_status"] == "pending" or not alive:
                outcome = self.shutdown_invocation(inv["id"], let_finish=True)
                report["still_running" if outcome["steps"] == ["awaiting_exit"] else "exited"].append(inv["id"])
            else:
                report["still_running"].append(inv["id"])
        # An active attempt whose latest session has exited without a handoff ends now.
        for row in self.store.conn.execute(
                "SELECT i.id FROM attempts a JOIN tasks t ON t.id = a.task_pk JOIN invocations i ON i.id ="
                " (SELECT id FROM invocations WHERE attempt_id = a.id ORDER BY started_at DESC LIMIT 1)"
                " WHERE t.repo_id = ? AND a.status = 'active' AND i.status = 'exited' AND i.cleanup_status = 'confirmed'"
                " AND NOT EXISTS (SELECT 1 FROM handoffs h WHERE h.invocation_id = i.id)"
                " AND NOT EXISTS (SELECT 1 FROM events e WHERE e.type = 'session.no_handoff' AND e.entity_id = i.id)",
                (self.repo_id,)).fetchall():
            self._settle_without_handoff(self._invocation(row["id"]))
        # A launch that failed but left its attempt active (a reviewer, or a controller older than
        # this check) blocks the task for its owner; it is never silently requeued.
        for row in self.store.conn.execute(
                "SELECT i.id, i.role, a.id AS attempt_id, t.task_id FROM attempts a JOIN tasks t ON t.id = a.task_pk"
                " JOIN invocations i ON i.id ="
                " (SELECT id FROM invocations WHERE attempt_id = a.id ORDER BY started_at DESC LIMIT 1)"
                " WHERE t.repo_id = ? AND a.status = 'active' AND i.status = 'failed'"
                " AND t.state NOT IN ('blocked', 'cancelled', 'verified')", (self.repo_id,)).fetchall():
            if row["role"] == "worker":
                self.end_attempt(int(row["attempt_id"]), status="failed", outcome="failed_to_start")
            if self.block_task(row["task_id"], "session_failed_to_start",
                               decision=f"A {row['role']} session ({row['id']}) failed to start; see its "
                                        "session.failed_to_start event. Fix the cause, then retry or cancel the task."):
                report.setdefault("blocked", []).append(row["task_id"])
        report["expired"] = self.expire_leases()
        report["cleanup"] = worktrees.reconcile_cleanup(self.store, main_root=self.root)
        removed = self._sweep_carried_logins()
        if removed:
            report["credentials_removed"] = removed
        return report

    def _sweep_carried_logins(self) -> list[str]:
        """Remove carried logins no live session owns (left by a crash or restart mid-launch/cleanup).

        A login is kept only while its invocation is recorded and its exit is not yet
        confirmed; one with no invocation row (a crash between install and recording)
        or a confirmed exit is deleted.
        """
        from . import credentials

        removed = []
        for inv_id, claude_home in credentials.carried(worktrees.inboxes_root(self.repo)):
            row = self.store.conn.execute("SELECT cleanup_status FROM invocations WHERE id = ?", (inv_id,)).fetchone()
            if row is not None and row["cleanup_status"] != "confirmed":
                continue
            if credentials.remove(claude_home):
                removed.append(inv_id)
        if removed:
            with self.store.transaction() as conn:
                self._event(conn, "credentials.swept", "repo", self.repo, {"invocation_ids": removed})
        return removed
