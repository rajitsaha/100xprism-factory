"""``100xprism-factory`` command line.

Machine-readable commands emit exactly one JSON object on stdout. Errors use
the same envelope with a stable code. Human diagnostics go to stderr.
Exit codes: 0 ok, 2 invalid input, 3 project/install conflict, 4 missing item,
1 unexpected failure.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from typing import Callable

from . import __version__
from .context import DEPLOY, DEV, GITHUB_WRITE, LOCAL_DRAFT, WORKER_LAUNCH, Context, installed_context
from .errors import EXIT_OK, EXIT_UNEXPECTED, Conflict, FactoryError, InvalidInput

SCHEMA_VERSION = 1


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # pragma: no cover - exercised through main
        raise InvalidInput("invalid_arguments", message)


def envelope(ctx: Context, status: str, code: str, **fields) -> dict:
    out = {"schema_version": SCHEMA_VERSION, "status": status, "code": code}
    out.update(ctx.envelope_extras())
    out.update(fields)
    return out


def emit(payload: dict, stream=None) -> None:
    stream = stream or sys.stdout
    stream.write(json.dumps(payload, sort_keys=False, default=str) + "\n")
    stream.flush()


def diag(message: str) -> None:
    sys.stderr.write(message.rstrip() + "\n")


Handler = Callable[[Context, argparse.Namespace], dict]
_HANDLERS: dict[str, Handler] = {}


def command(name: str, capability: str | None = None):
    def wrap(fn: Handler) -> Handler:
        def guarded(ctx: Context, args: argparse.Namespace) -> dict:
            if capability:
                ctx.require(capability)
            return fn(ctx, args)

        _HANDLERS[name] = guarded
        return fn

    return wrap


# ---------------------------------------------------------------- commands


@command("version")
def _version(ctx: Context, args) -> dict:
    return envelope(ctx, "ok", "version", version=__version__)


@command("install")
def _install(ctx: Context, args) -> dict:
    if ctx.mode == DEV:
        raise Conflict("capability_denied", "install is not available in development mode.", mode=ctx.mode)
    from . import companions as comp
    from .install import install

    portal, decided = args.portal, False
    if not args.no_companions and comp.enabled():
        interactive = bool(sys.stdin and sys.stdin.isatty() and sys.stderr.isatty())
        portal, decided = comp.choose_history(args.portal, args.local, interactive)
    result = install(database=args.database, companions=not args.no_companions, portal=portal,
                     device_code=args.device_code)
    if decided:
        comp.save_choice(portal)
    diag(f"Factory skill {result.outcome}: {result.skill_path} (v{result.version})")
    for row in result.companions or []:
        state = f"ready (v{row['version']})" if row["ok"] and row["version"] else "ready" if row["ok"] else "not ready"
        sent = f". Connected to {portal}; this machine's usage is uploaded" if row.get("upload") == "done" else ""
        diag(f"{row['name']}: {state}{sent}" + (f". {row['hint']}" if row.get("hint") else ""))
    return envelope(ctx, "ok", f"skill_{result.outcome}", **result.as_dict())


def _read_stdin() -> str:
    data = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else sys.stdin.read().encode("utf-8")
    try:
        return data.decode("utf-8") if isinstance(data, bytes) else data
    except UnicodeDecodeError as exc:
        raise InvalidInput("invalid_input", f"Input must be UTF-8: {exc}") from exc


def _lookup(ctx: Context):
    """Repo-scoped lookup; requires a ready database unless one was injected."""
    if ctx.lookup is not None:
        return ctx.lookup
    from .store import SqliteLookup

    return SqliteLookup(_open_store(ctx))


def _open_store(ctx: Context):
    from .store import Store

    status = _database_status(ctx)
    if not status.get("ready"):
        raise Conflict(status.get("code", "database_not_ready"), status.get("message", "Database is not ready."),
                       database=status)
    return Store(_database_target(ctx))


def _github_identity() -> dict:
    import os
    import shutil
    import subprocess

    binary = os.environ.get("FACTORY_GH_BIN", "gh")
    if not (shutil.which(binary) if os.sep not in binary else os.access(binary, os.X_OK)):
        return {"available": False, "login": None, "message": "GitHub CLI (gh) not found; needed for later GitHub steps."}
    try:
        proc = subprocess.run(
            [binary, "api", "user", "--jq", ".login"], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": True, "login": None, "message": f"gh did not respond: {exc}"}
    login = proc.stdout.strip()
    if proc.returncode != 0 or not login:
        return {"available": True, "login": None, "message": "gh is not authenticated; run `gh auth login` before GitHub steps."}
    return {"available": True, "login": login, "message": "authenticated"}


@command("doctor")
def _doctor(ctx: Context, args) -> dict:
    from . import __version__ as cli_version
    from .install import installed_skill_version
    from .prereq import check_docker
    from .repo import discover_repo

    repo = discover_repo(args.repo)
    docker = check_docker()
    database = _database_status(ctx)
    known = _lookup(ctx).repo_known(repo.canonical) if (database.get("ready") or ctx.lookup) else False
    if not docker.ready:
        status, code, action = "error", docker.code, docker.message
    elif not database.get("ready"):
        status, code, action = "error", database.get("code", "database_not_ready"), database.get("message")
    elif not known:
        status, code, action = "ok", "repo_confirmation_required", "Confirm the repo on first use, then run intake."
    else:
        status, code, action = "ok", "ready", "Run intake."
    return envelope(
        ctx, status, code,
        repo=repo.canonical,
        repo_detail=repo.as_dict(),
        repo_confirmation_required=not known,
        cli_version=cli_version,
        skill_version=installed_skill_version(),
        github=_github_identity(),
        docker=docker.as_dict(),
        database=database,
        suggested_action=action,
    )


def _database_target(ctx: Context):
    """The configured backend for this state root: a PostgreSQL URL or the SQLite path."""
    from . import pg

    return pg.database_url(ctx.state_dir) or ctx.database_path


def _database_status(ctx: Context) -> dict:
    from . import pg
    from .store import readiness

    target = _database_target(ctx)
    status = pg.readiness(target) if pg.is_url(target) else readiness(target)
    if not status["ready"] and status.get("code") == "database_missing" and ctx.mode == DEV:
        status["message"] = "No development database yet; rerun through scripts/dev_factory.py to create it."
    return status


@command("plan.draft", capability=LOCAL_DRAFT)
def _plan_draft(ctx: Context, args) -> dict:
    from .plan import save_draft
    from .repo import discover_repo, redact_url

    if not args.stdin:
        raise InvalidInput("invalid_arguments", "plan draft reads one JSON document from stdin; pass --stdin.")
    raw = _read_stdin()
    repo = discover_repo(args.repo)
    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise InvalidInput("invalid_json", f"The draft is not valid JSON: {exc}") from exc
    store = _open_store(ctx)
    try:
        result = save_draft(store, repo=repo.canonical, origin_url=redact_url(repo.origin_url), document=document,
                            epic_id=args.epic, confirm_repo=args.confirm_repo)
    finally:
        store.close()
    diag(f"Saved {result['epic_id']} revision {result['revision']} ({len(result['task_ids'])} tasks) for {repo.canonical}")
    return envelope(ctx, "ok", "draft_saved", repo=repo.canonical, **result)


@command("intake")
def _intake(ctx: Context, args) -> dict:
    from .intake import classify_input, resolve
    from .repo import discover_repo

    if not args.stdin:
        raise InvalidInput("invalid_arguments", "intake reads its input from stdin; pass --stdin.")
    text = _read_stdin()
    repo = discover_repo(args.repo)
    classification = classify_input(text)
    result = resolve(classification, repo.canonical, _lookup(ctx))
    code = result.pop("code")
    return envelope(ctx, "ok", code, repo=repo.canonical, **result)


def _not_yet(ctx: Context, what: str) -> dict:
    raise Conflict("not_available", f"{what} is not available in this build.")


def _task_id(value: str) -> str:
    import re

    if not re.fullmatch(r"(?i)TASK-[1-9][0-9]*", value, flags=re.ASCII):
        raise InvalidInput("invalid_input", f"{value!r} is not a valid task ID.")
    return value.upper()


LAUNCHER_HELP = ("where sessions run: auto (default) opens an iTerm2 window per session on a Mac with iTerm2 and "
                 "closes it when the session ends, else headless; FACTORY_LAUNCHER overrides auto")


def _open_controller(ctx: Context, args):
    from .controller import open_controller

    idle = getattr(args, "idle_minutes", None)
    session = getattr(args, "session_minutes", None)
    return open_controller(ctx, args.repo, launcher=getattr(args, "launcher", "auto"), open_store=_open_store,
                           provider=getattr(args, "provider", None), pair_loop=getattr(args, "pair_loop", False),
                           idle_timeout=None if idle is None else round(idle * 60),
                           session_timeout=None if session is None else round(session * 60))


@command("task.start", capability=WORKER_LAUNCH)
def _task_start(ctx: Context, args) -> dict:
    ctx.require(GITHUB_WRITE)
    with _open_controller(ctx, args) as c:
        attempt = c.runner.start_attempt(args.task_id)
        inv = c.runner.launch(attempt["id"], "worker", model=args.model)
        return envelope(ctx, "ok", "worker_launched", repo=c.repo.canonical, task_id=args.task_id,
                        attempt=attempt["number"], invocation_id=inv["id"], inbox=inv["inbox"])


@command("task.advance", capability=WORKER_LAUNCH)
def _task_advance(ctx: Context, args) -> dict:
    ctx.require(GITHUB_WRITE)
    with _open_controller(ctx, args) as c:
        out = c.gates.advance(args.task_id)
        return envelope(ctx, "ok", "task_advanced", repo=c.repo.canonical, **out)


def _owner_action(ctx: Context, args, action: str, code: str, apply, *, owner: str | None = None,
                  fields: dict | None = None) -> dict:
    """Apply an owner action now, or hand it to the controller that holds the lock.

    A running ``run`` keeps the repo-keyed controller lock for its whole life. Rather than
    refuse, the action is saved as an owner request; that controller applies it under its
    lock at the start of its next tick.
    """
    try:
        with _open_controller(ctx, args) as c:
            return envelope(ctx, "ok", code, repo=c.repo.canonical, **apply(c))
    except Conflict as exc:
        if exc.code != "controller_locked":
            raise
    from . import owner as owner_mod
    from .repo import discover_repo

    repo = discover_repo(args.repo)
    store = _open_store(ctx)
    try:
        request = owner_mod.submit(store, repo.canonical, args.task_id, action, owner=owner, args=fields)
    finally:
        store.close()
    diag(f"factory: a controller is running for {repo.canonical}; it applies this {action} on its next tick.")
    request["request_status"] = request.pop("status")
    return envelope(ctx, "ok", "owner_action_submitted", repo=repo.canonical, **request)


@command("task.pause", capability=WORKER_LAUNCH)
def _task_pause(ctx: Context, args) -> dict:
    return _owner_action(ctx, args, "pause", "task_paused", lambda c: c.gates.pause(args.task_id, owner=args.owner),
                         owner=args.owner)


@command("task.resume", capability=WORKER_LAUNCH)
def _task_resume(ctx: Context, args) -> dict:
    ctx.require(GITHUB_WRITE)
    return _owner_action(ctx, args, "resume", "task_resumed", lambda c: c.gates.resume(args.task_id),
                         owner=args.owner)


@command("task.cancel", capability=WORKER_LAUNCH)
def _task_cancel(ctx: Context, args) -> dict:
    return _owner_action(ctx, args, "cancel", "task_cancelled",
                         lambda c: c.gates.cancel(args.task_id, reason=args.reason, successor=args.successor,
                                                  owner=args.owner),
                         owner=args.owner, fields={"reason": args.reason, "successor": args.successor})


@command("task.retry", capability=WORKER_LAUNCH)
def _task_retry(ctx: Context, args) -> dict:
    import getpass

    ctx.require(GITHUB_WRITE)
    owner = args.owner or getpass.getuser()
    return _owner_action(ctx, args, "retry", "retry_authorized",
                         lambda c: c.gates.authorize_retry(args.task_id, owner=owner), owner=owner)


@command("task.merge-mode", capability=WORKER_LAUNCH)
def _task_merge_mode(ctx: Context, args) -> dict:
    import getpass

    owner = args.owner or getpass.getuser()
    mode = None if args.mode == "policy" else args.mode
    return _owner_action(ctx, args, "merge_mode", "merge_mode_set",
                         lambda c: c.gates.set_merge_mode(args.task_id, mode, owner=owner), owner=owner,
                         fields={"mode": mode})


@command("task.accept", capability=WORKER_LAUNCH)
def _task_accept(ctx: Context, args) -> dict:
    # An attestation is the only evidence for human_review checks: it names its owner explicitly,
    # never falls back to the OS user.
    owner = (args.owner or "").strip()
    if not owner:
        raise InvalidInput("invalid_arguments", "task accept records an owner attestation; pass --owner <name>.")
    fields = {"check": args.check, "result": "fail" if args.fail else "pass", "sha": args.sha, "url": args.url,
              "note": args.note}
    return _owner_action(ctx, args, "accept", "acceptance_recorded",
                         lambda c: c.gates.record_acceptance(args.task_id, args.check, owner=owner,
                                                             result=fields["result"], sha=args.sha, url=args.url,
                                                             note=args.note),
                         owner=owner, fields=fields)


@command("task.accept-merge", capability=WORKER_LAUNCH)
def _task_accept_merge(ctx: Context, args) -> dict:
    import getpass

    ctx.require(GITHUB_WRITE)
    owner = args.owner or getpass.getuser()
    return _owner_action(ctx, args, "accept_merge", "merge_accepted",
                         lambda c: c.gates.accept_merge(args.task_id, owner=owner), owner=owner)


@command("run", capability=WORKER_LAUNCH)
def _run(ctx: Context, args) -> dict:
    """Drive an approved epic: reconcile, advance, and schedule until done."""
    ctx.require(GITHUB_WRITE)
    with _open_controller(ctx, args) as c:
        scheduler = c.scheduler(args.epic_id)
        try:
            out = scheduler.run(interval=args.interval, max_ticks=args.max_ticks,
                                sleep=_sleeper(args.interval), on_tick=_tick_reporter())
        except KeyboardInterrupt:
            # Ctrl-C is the documented way to stop: say what happens next instead of a traceback.
            diag("factory: stopped. Running sessions keep going; the next `run` picks them up.")
            return envelope(ctx, "ok", "run_stopped", repo=c.repo.canonical, epic_id=args.epic_id,
                            states={r["task_id"]: r["state"] for r in scheduler.tasks()},
                            blockers=scheduler.blockers())
        code = "epic_verified" if out["done"] else "epic_in_progress"
        return envelope(ctx, "ok", code, repo=c.repo.canonical, epic_id=args.epic_id, ticks=out["ticks"],
                        states=out["states"], blockers=out["blockers"], launched=out["launched"])


@command("status")
def _status(ctx: Context, args) -> dict:
    from .dashboard import snapshot
    from .repo import discover_repo

    repo = discover_repo(args.repo)
    store = _open_store(ctx)
    try:
        snap = snapshot(store, repo.canonical, args.epic_id)
    finally:
        store.close()
    return envelope(ctx, "ok", "status", **snap)


@command("usage.record", capability=LOCAL_DRAFT)
def _usage_record(ctx: Context, args) -> dict:
    import hashlib

    from . import usage
    from .repo import discover_repo, redact_url
    from .store import Store

    if not args.stdin or not args.session_id.strip():
        raise InvalidInput("invalid_arguments", "Provide a session ID and pass a usage receipt with --stdin.")
    if args.pr is not None and args.pr < 1:
        raise InvalidInput("invalid_arguments", "The PR number must be positive.")
    try:
        document = json.loads(_read_stdin())
    except ValueError as exc:
        raise InvalidInput("invalid_json", f"The usage receipt is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise InvalidInput("invalid_usage", "The usage receipt must be an object.")
    fields = usage.normalize(document.get("usage"))
    if not fields:
        raise InvalidInput("invalid_usage", "The receipt must contain measured tokens, cost or active time.")
    cost_source = (args.cost_source or "provider") if "cost_usd" in fields else "unknown"
    estimate_model = None
    if cost_source == "unknown":
        estimate = usage.estimate_usage(fields, args.model)
        if estimate is not None:
            fields["cost_usd"] = estimate
            cost_source = "estimated"
            estimate_model = args.model
    breakdown = usage.receipt_breakdown(fields, document.get("activities", {}), estimate_model=estimate_model)
    repo = discover_repo(args.repo)
    key = json.dumps([repo.canonical, args.provider, args.session_id.strip()])
    invocation_id = "EXT-" + hashlib.sha256(key.encode()).hexdigest()[:32]
    with _open_store(ctx) as store:
        with store.transaction() as conn:
            repo_id = Store.ensure_repo(conn, repo.canonical, redact_url(repo.origin_url))
            if args.epic and not conn.execute("SELECT 1 FROM epics WHERE repo_id = ? AND epic_id = ?",
                                             (repo_id, args.epic)).fetchone():
                raise InvalidInput("invalid_usage", f"{args.epic} does not exist in this repo.")
        scope = "pr" if args.pr else "epic" if args.epic else "product"
        result = usage.report(store, invocation_id, kind="exit", seq=1, fields=fields,
                              cost_source=cost_source, model=args.model, repo_id=repo_id,
                              scope=scope, scope_ref=args.epic,
                              receipt={"provider": args.provider, "activity": args.activity,
                                       "pr_number": args.pr, "breakdown": breakdown})
    return envelope(ctx, "ok", "usage_recorded", repo=repo.canonical, usage=result)


@command("usage.breakdown", capability=LOCAL_DRAFT)
def _usage_breakdown(ctx: Context, args) -> dict:
    from . import usage
    from .repo import discover_repo

    if not args.stdin:
        raise InvalidInput("invalid_arguments", "Provide the measured activity buckets with --stdin.")
    try:
        breakdown = json.loads(_read_stdin())
    except ValueError as exc:
        raise InvalidInput("invalid_json", f"The activity breakdown is not valid JSON: {exc}") from exc
    repo = discover_repo(args.repo)
    with _open_store(ctx) as store:
        result = usage.set_activity_breakdown(store, args.invocation_id, repo_id=store.repo_pk(repo.canonical),
                                              breakdown=breakdown)
    return envelope(ctx, "ok", "usage_activities_updated", repo=repo.canonical, usage=result)


@command("usage.orchestration", capability=LOCAL_DRAFT)
def _usage_orchestration(ctx: Context, args) -> dict:
    """Fill in past orchestration from this machine's Claude Code and Codex transcripts."""
    from pathlib import Path

    from . import orchestrator_history as history

    claude, codex = history.default_roots()
    claude = Path(args.claude_dir).expanduser() if args.claude_dir else claude
    codex = Path(args.codex_dir).expanduser() if args.codex_dir else codex
    found = history.commands([*history.claude_calls(claude), *history.codex_calls(codex)])
    with _open_store(ctx) as store:
        result = history.backfill(store, found, since=args.since, dry_run=args.dry_run)
    return envelope(ctx, "ok", "orchestration_previewed" if args.dry_run else "orchestration_backfilled",
                    orchestration=result)


def _day(value: str) -> str:
    import datetime as dt

    try:
        return dt.date.fromisoformat(value).isoformat()
    except ValueError:
        raise InvalidInput("invalid_input", f"{value!r} is not a day (YYYY-MM-DD).") from None


@command("dashboard")
def _dashboard(ctx: Context, args) -> dict:
    from .dashboard import DashboardServer
    from .repo import discover_repo

    if args.fixture:
        import tempfile
        from pathlib import Path

        from .demo import build_graph_fixture

        database = Path(tempfile.mkdtemp(prefix="factory-fixture-")) / "fixture.sqlite3"
        fixture = build_graph_fixture(database)
        repo_name, epic_id = fixture["repo"], fixture["epic_id"]
    else:
        if not args.epic_id:
            return _overview(ctx, args)
        repo_name, epic_id, database = discover_repo(args.repo).canonical, args.epic_id, ctx.database_path
        _open_store(ctx).close()  # readiness check
    if not args.fixture:
        database = _database_target(ctx)
    server = DashboardServer(database, repo=repo_name, epic_id=epic_id, port=args.port)
    diag(f"Factory dashboard for {epic_id}: {server.url}")
    diag("The token in the URL fragment authorizes this browser; keep it private. Ctrl-C stops the server.")
    if args.max_seconds is not None:  # for tests and scripted runs
        server.start()
        import time

        time.sleep(args.max_seconds)
        server.stop()
    else:  # pragma: no cover - interactive
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.stop()
    return envelope(ctx, "ok", "dashboard_stopped", url=server.url.split("#")[0], port=server.port)


def _overview(ctx: Context, args) -> dict:
    """``dashboard`` with no epic: the integrated prism-ledger dashboard (work, spend, session tokens)."""
    import shutil
    import subprocess

    from . import pg

    binary = shutil.which(os.environ.get("FACTORY_LEDGER_BIN", "prism-ledger"))
    if not binary:
        raise Conflict("ledger_missing", "The integrated dashboard is provided by prism-ledger, which is not "
                       "installed. Run `100xprism-factory install` (or `uv tool install prism-ledger`), or pass "
                       "an EPIC-<n> ID for one epic's live graph.")
    argv = [binary, "dashboard", "--port", str(args.port or 8766)]
    if args.open:
        argv.append("--open")
    env = dict(os.environ)
    env.pop("PRISM_LEDGER_FACTORY_DATABASE_URL", None)
    target = _database_target(ctx)
    if pg.is_url(target):
        env["PRISM_LEDGER_FACTORY_DATABASE_URL"] = target
    else:
        env["FACTORY_SQLITE_PATH"] = str(target)
    diag(f"Integrated dashboard: http://127.0.0.1:{args.port or 8766}/ (Ctrl-C stops it)")
    try:
        proc = subprocess.run(argv, env=env, timeout=args.max_seconds, check=False)
        status = proc.returncode
    except subprocess.TimeoutExpired:  # --max-seconds, for tests and scripted runs
        status = 0
    except KeyboardInterrupt:  # pragma: no cover - interactive
        status = 0
    if status:
        raise Conflict("dashboard_failed", f"prism-ledger dashboard exited with status {status}.")
    return envelope(ctx, "ok", "dashboard_stopped", url=f"http://127.0.0.1:{args.port or 8766}/", port=args.port or 8766)


@command("cleanup", capability=WORKER_LAUNCH)
def _cleanup(ctx: Context, args) -> dict:
    """REL-02: remove an epic's worktrees after its verified release, or a task's on owner request."""
    import getpass
    from pathlib import Path

    from . import cleanup

    with _open_controller(ctx, args) as c:
        root = Path(c.repo.root)
        if args.task:
            out = cleanup.owner_cleanup(c.store, repo=c.repo.canonical, task_id=args.task, main_root=root,
                                        owner=args.owner or getpass.getuser())
            return envelope(ctx, "ok", "task_cleanup", repo=c.repo.canonical, **out)
        if not args.epic_id:
            raise InvalidInput("invalid_arguments", "Pass EPIC-<n> (after a verified release) or --task TASK-<n>.")
        out = cleanup.cleanup_after_release(c.store, repo=c.repo.canonical, epic_id=args.epic_id, main_root=root,
                                            target=args.target)
        return envelope(ctx, "ok", "release_cleanup", repo=c.repo.canonical, **out)


MIN_IDLE_MINUTES = 2  # below this, ordinary model thinking time would look idle


def _idle_minutes(value: str) -> float:
    import math

    try:
        minutes = float(value)
    except ValueError:
        minutes = math.nan
    if not math.isfinite(minutes) or (minutes != 0 and minutes < MIN_IDLE_MINUTES):
        raise argparse.ArgumentTypeError(f"--idle-minutes must be 0 (off) or at least {MIN_IDLE_MINUTES} minutes")
    return minutes


MIN_SESSION_MINUTES, MAX_SESSION_MINUTES = 5, 480


def _session_minutes(value: str) -> float:
    import math

    try:
        minutes = float(value)
    except ValueError:
        minutes = math.nan
    if not math.isfinite(minutes) or not MIN_SESSION_MINUTES <= minutes <= MAX_SESSION_MINUTES:
        raise argparse.ArgumentTypeError(
            f"--session-minutes must be between {MIN_SESSION_MINUTES} and {MAX_SESSION_MINUTES} minutes")
    return minutes


def tick_line(number: int, summary: dict, previous: dict[str, str]) -> str:
    """One human line per controller tick: state counts, then what changed."""
    states: dict[str, str] = summary.get("states") or {}
    counts: dict[str, int] = {}
    for state in states.values():
        counts[state] = counts.get(state, 0) + 1
    parts = [f"tick {number}", ", ".join(f"{n} {state}" for state, n in sorted(counts.items())) or "no tasks"]
    for req in summary.get("owner_requests") or []:
        parts.append(f"owner {req['action']} {req['task_id']} {req['status']}")
    if summary.get("error"):
        parts.append(f"tick failed ({summary['failed_ticks']} in a row), retrying next tick: {summary['error']}")
    if summary.get("held"):
        parts.append(f"launches held: {summary['held']} (fix the session login; the run resumes by itself)")
    reconcile = summary.get("reconcile") or {}
    for key, label in (("accepted", "handoff accepted"), ("exited", "session exited")):
        if reconcile.get(key):
            parts.append(f"{label} {', '.join(reconcile[key])}")
    if summary.get("idle"):
        parts.append("stopped idle " + ", ".join(summary["idle"]))
    if summary.get("launched"):
        parts.append("launched " + ", ".join(summary["launched"]))
    if summary.get("merged"):
        parts.append("merged " + ", ".join(summary["merged"]))
    for task, reasons in (summary.get("needs_merge") or {}).items():
        parts.append(f"needs your merge: {task} · " + "; ".join(reasons))
    changes = [f"{task} {previous[task]}→{state}" for task, state in states.items()
               if task in previous and previous[task] != state]
    if changes:
        parts.append(", ".join(changes))
    skipped = [f"{task} {code}" for task, code in (summary.get("skipped") or {}).items()
               if code not in ("no_worker_slot", "task_not_ready")]
    if skipped:
        parts.append("held " + ", ".join(skipped))
    return "factory: " + " · ".join(parts)


def _tick_reporter():
    previous: dict[str, str] = {}

    def report(number: int, summary: dict) -> None:
        diag(tick_line(number, summary, previous))
        previous.clear()
        previous.update(summary.get("states") or {})

    return report


def _sleeper(interval: float):
    import time

    def sleep(seconds: float) -> None:
        diag(f"factory: next tick in {seconds:.0f}s")
        time.sleep(seconds)

    return sleep


def _github(ctx: Context, repo):
    if ctx.github is not None:
        return ctx.github
    from .github import GhCli

    return GhCli(repo.slug)


def _controller(ctx: Context, args):
    """Resolve the repo, open the store, and take the repo-keyed controller lock."""
    from .repo import discover_repo
    from .store import ControllerLock

    repo = discover_repo(args.repo)
    store = _open_store(ctx)
    lock = ControllerLock(repo.canonical)
    try:
        lock.acquire()
    except BaseException:
        store.close()
        raise
    return repo, store, lock


@command("plan.publish", capability=GITHUB_WRITE)
def _plan_publish(ctx: Context, args) -> dict:
    from .plan import publish_plan

    repo, store, lock = _controller(ctx, args)
    try:
        result = publish_plan(store, _github(ctx, repo), lock, repo=repo.canonical, root=repo.root,
                              epic_id=args.epic_id)
    finally:
        lock.release()
        store.close()
    diag(f"Plan PR #{result['plan_pr']} for {result['epic_id']} r{result['revision']}: {result['url']}")
    return envelope(ctx, "ok", "plan_published", repo=repo.canonical, **result)


@command("plan.sync", capability=GITHUB_WRITE)
def _plan_sync(ctx: Context, args) -> dict:
    from .plan import sync_plan

    # The runner stops sessions of attempts a revision supersedes. The iTerm2 launcher also
    # closes a viewer window, and is a no-op for headless sessions.
    with _sync_controller(ctx, args) as c:
        result = sync_plan(c.store, c.gh, c.lock, repo=c.repo.canonical, epic_id=args.epic_id,
                           pr_number=args.pr, runner=c.runner)
        return envelope(ctx, "ok", "plan_approved", repo=c.repo.canonical, **result)


def _sync_controller(ctx: Context, args):
    from .controller import open_controller

    return open_controller(ctx, args.repo, launcher="iterm", open_store=_open_store)


def _release(ctx: Context, args, action: str) -> dict:
    import json as _json
    from pathlib import Path

    from .release import DockerProvider, ReleaseController, ReleasePolicy, release_summary

    with _open_controller(ctx, args) as c:
        if action == "status":
            epic = c.store.conn.execute("SELECT id FROM epics WHERE repo_id = ? AND epic_id = ?",
                                        (c.runner.repo_id, args.epic_id)).fetchone()
            if epic is None:
                from .errors import NotFound

                raise NotFound("not_found", f"{args.epic_id} does not exist.")
            return envelope(ctx, "ok", "release_status", epic_id=args.epic_id,
                            release=release_summary(c.store, int(epic["id"])))
        try:
            doc = _json.loads(Path(args.policy).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise InvalidInput("invalid_release_policy", f"Cannot read the release policy: {exc}") from exc
        policy = ReleasePolicy.parse(doc)
        provider = getattr(ctx, "provider", None) or DockerProvider(
            repo_root=Path(c.repo.root), base_image=policy.extra.get("base_image", "postgres:16-alpine"),
            port=int(policy.extra.get("port", 18080)))
        controller = ReleaseController(c.store, provider, repo=c.repo.canonical, lock=c.lock, gh=c.gh)
        if action == "baseline":
            if not args.sha:
                raise InvalidInput("invalid_arguments", "release baseline needs --sha (the prior eligible commit).")
            rel = controller.establish_baseline(args.epic_id, policy, sha=args.sha)
        else:
            rel = controller.stage(args.epic_id, policy, sha=args.sha, drill=(action == "drill"))
        out = {"release": release_summary(c.store, int(rel["epic_pk"])) if action != "baseline" else
               {"release_id": rel["id"], "status": rel["status"], "artifact_digest": rel["artifact_digest"]}}
        if rel["status"] == "verified" and action == "stage":
            from . import cleanup

            out["cleanup"] = cleanup.cleanup_after_release(c.store, repo=c.repo.canonical, epic_id=args.epic_id,
                                                           main_root=Path(c.repo.root), target=policy.target)
        return envelope(ctx, "ok", f"release_{rel['status']}", epic_id=args.epic_id, **out)


@command("release.stage", capability=DEPLOY)
def _release_stage(ctx: Context, args) -> dict:
    return _release(ctx, args, "stage")


@command("release.drill", capability=DEPLOY)
def _release_drill(ctx: Context, args) -> dict:
    return _release(ctx, args, "drill")


@command("release.baseline", capability=DEPLOY)
def _release_baseline(ctx: Context, args) -> dict:
    return _release(ctx, args, "baseline")


@command("release.status")
def _release_status(ctx: Context, args) -> dict:
    return _release(ctx, args, "status")


# ------------------------------------------------------------------ parser


def _epic_arg(value: str) -> str:
    import re

    if not re.fullmatch(r"(?i)EPIC-[1-9][0-9]*", value, flags=re.ASCII):
        raise InvalidInput("invalid_input", f"{value!r} is not a valid epic ID.")
    return value.upper()


def _provider_options(parser):
    parser.add_argument("--provider", choices=("claude", "codex"), help="Session provider or pair-loop coder")
    parser.add_argument("--pair-loop", action="store_true", help="Review locally with the other provider before publishing")


def build_parser() -> argparse.ArgumentParser:
    from .usage import ACTIVITIES

    parser = _Parser(prog="100xprism-factory", description="100xPrism Factory")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    sub.add_parser("version", help="Print the Factory version").set_defaults(handler="version")

    p = sub.add_parser("install", help="Install the /factory skill and provision the database")
    p.add_argument("--database", choices=["sqlite", "postgres"], default="sqlite")
    p.add_argument("--no-companions", action="store_true",
                   help="Do not install or update 100xprism and prism-ledger")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--portal", metavar="URL",
                       help="Keep usage history in a hosted prism-ledger portal too: collect it here, sign in, upload it")
    where.add_argument("--local", action="store_true",
                       help="Keep usage history on this machine only, without asking")
    p.add_argument("--device-code", action="store_true",
                   help="With --portal, on a machine without a browser: type the printed code at the portal's /connect page")
    p.set_defaults(handler="install")

    p = sub.add_parser("doctor", help="Report repo, Docker, database, and skill readiness")
    p.add_argument("--repo", default=".")
    p.add_argument("--json", action="store_true", help="JSON output (always on)")
    p.set_defaults(handler="doctor")

    usage_parser = sub.add_parser("usage", help="Record measured session usage")
    usage_commands = usage_parser.add_subparsers(dest="usage_action", required=True, parser_class=_Parser)
    p = usage_commands.add_parser("record", help="Import one completed external session receipt")
    p.add_argument("--session-id", required=True)
    p.add_argument("--provider", required=True)
    p.add_argument("--model")
    p.add_argument("--activity", choices=ACTIVITIES, required=True)
    p.add_argument("--cost-source", choices=("provider", "estimated"))
    p.add_argument("--repo", default=".")
    p.add_argument("--pr", type=int)
    p.add_argument("--epic", type=_epic_arg)
    p.add_argument("--stdin", action="store_true")
    p.set_defaults(handler="usage.record")
    p = usage_commands.add_parser("breakdown", help="Attach measured activity buckets to a completed session")
    p.add_argument("invocation_id")
    p.add_argument("--repo", default=".")
    p.add_argument("--stdin", action="store_true")
    p.set_defaults(handler="usage.breakdown")
    p = usage_commands.add_parser(
        "orchestration", help="Fill in past orchestration from this machine's Claude Code and Codex transcripts")
    p.add_argument("--since", type=_day, default=None, help="Only days from this one (YYYY-MM-DD)")
    p.add_argument("--dry-run", action="store_true", help="Show what would be recorded; write nothing")
    p.add_argument("--claude-dir", default=None, help=argparse.SUPPRESS)
    p.add_argument("--codex-dir", default=None, help=argparse.SUPPRESS)
    p.set_defaults(handler="usage.orchestration")

    p = sub.add_parser("intake", help="Classify /factory input read from stdin")
    p.add_argument("--repo", default=".")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--json", action="store_true", help="JSON output (always on)")
    p.set_defaults(handler="intake")

    task = sub.add_parser("task", help="Task execution").add_subparsers(dest="task_cmd", required=True, parser_class=_Parser)
    for name, helptext in (("start", "Start an attempt and launch a sandboxed worker"),
                           ("run", "Alias of start"),
                           ("advance", "Take the next gate step for a task"),
                           ("pause", "Pause a task after its sessions exit"),
                           ("resume", "Resume a paused task after reconciling GitHub"),
                           ("cancel", "Cancel a task (terminal)"),
                           ("retry", "Owner-authorize a retry of a blocked task"),
                           ("accept", "Record an owner's result for one approved acceptance check"),
                           ("merge-mode", "Choose who merges a task: auto, human, decide, or policy"),
                           ("accept-merge", "Accept a merge Factory could not verify; regression still runs")):
        p = task.add_parser(name, help=helptext)
        p.add_argument("task_id", type=_task_id)
        p.add_argument("--repo", default=".")
        p.add_argument("--json", action="store_true", help="JSON output (always on)")
        p.add_argument("--launcher", choices=["auto", "headless", "iterm"], default="auto", help=LAUNCHER_HELP)
        _provider_options(p)
        p.add_argument("--owner", default=None)
        if name in ("start", "run"):
            p.add_argument("--model", default=None)
        if name == "cancel":
            p.add_argument("--reason", required=True)
            p.add_argument("--successor", type=_task_id, default=None)
        if name in ("retry", "accept-merge"):
            p.set_defaults(owner_required=True)
        if name == "accept":
            p.add_argument("--check", required=True, help="Approved acceptance check ID")
            p.add_argument("--fail", action="store_true", help="Record a failing result")
            p.add_argument("--sha", default=None, help="Merged SHA or current head (default: the newest)")
            p.add_argument("--url", default=None, help="Link to the evidence")
            p.add_argument("--note", default=None)
        if name == "merge-mode":
            p.add_argument("mode", choices=["auto", "human", "decide", "policy"])
        p.set_defaults(handler="task.start" if name == "run" else f"task.{name}")

    p = sub.add_parser("status", help="Print the dashboard snapshot for an epic")
    p.add_argument("epic_id", type=_epic_arg)
    p.add_argument("--repo", default=".")
    p.add_argument("--json", action="store_true", help="JSON output (always on)")
    p.set_defaults(handler="status")

    p = sub.add_parser("dashboard", help="Integrated dashboard (no epic), or one epic's live graph on 127.0.0.1")
    p.add_argument("epic_id", type=_epic_arg, nargs="?", default=None)
    p.add_argument("--fixture", action="store_true", help="Serve the built-in demo graph instead of a real epic")
    p.add_argument("--repo", default=".")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--open", action="store_true", help="Open the integrated dashboard in the browser (no epic)")
    p.add_argument("--max-seconds", type=float, default=None, help=argparse.SUPPRESS)
    p.set_defaults(handler="dashboard")

    p = sub.add_parser("cleanup", help="Remove worktrees after a verified release (REL-02) or on owner request")
    p.add_argument("epic_id", type=_epic_arg, nargs="?", default=None)
    p.add_argument("--task", type=_task_id, default=None, help="Owner cleanup of a cancelled or abandoned task")
    p.add_argument("--target", default="staging")
    p.add_argument("--owner", default=None)
    p.add_argument("--repo", default=".")
    p.add_argument("--json", action="store_true", help="JSON output (always on)")
    p.set_defaults(handler="cleanup")

    p = sub.add_parser("run", help="Drive an approved epic until every task is verified")
    p.add_argument("epic_id", type=_epic_arg)
    p.add_argument("--repo", default=".")
    p.add_argument("--interval", type=float, default=30.0)
    p.add_argument("--max-ticks", type=int, default=None)
    p.add_argument("--launcher", choices=["auto", "headless", "iterm"], default="auto", help=LAUNCHER_HELP)
    _provider_options(p)
    p.add_argument("--idle-minutes", type=_idle_minutes, default=None,
                   help="stop a session whose log has not grown for this many minutes (default 20, minimum 2; "
                        "0 disables)")
    p.add_argument("--session-minutes", type=_session_minutes, default=None,
                   help="hard limit for one worker or reviewer session, in minutes (default 60; 5 to 480). Your "
                        "Claude login must stay valid that long, plus five minutes")
    p.add_argument("--json", action="store_true", help="JSON output (always on)")
    p.set_defaults(handler="run")

    plan = sub.add_parser("plan", help="Plans").add_subparsers(dest="plan_cmd", required=True, parser_class=_Parser)
    p = plan.add_parser("draft", help="Validate and save a draft plan read from stdin")
    p.add_argument("--repo", default=".")
    p.add_argument("--stdin", action="store_true")
    p.add_argument("--json", action="store_true", help="JSON output (always on)")
    p.add_argument("--epic", type=_epic_arg, help="Save a new revision of this epic")
    p.add_argument("--confirm-repo", help="Confirm the canonical repo on first use")
    p.set_defaults(handler="plan.draft")
    p = plan.add_parser("publish", help="Publish a draft as a plan PR")
    p.add_argument("epic_id", type=_epic_arg)
    p.add_argument("--repo", default=".")
    p.add_argument("--json", action="store_true", help="JSON output (always on)")
    p.set_defaults(handler="plan.publish")

    p = plan.add_parser("sync", help="Verify the merged plan PR and reconcile implementation issues")
    p.add_argument("epic_id", type=_epic_arg)
    p.add_argument("--repo", default=".")
    p.add_argument("--pr", type=int, help="Plan PR number when it was opened outside Factory")
    p.add_argument("--json", action="store_true", help="JSON output (always on)")
    p.set_defaults(handler="plan.sync")

    release = sub.add_parser("release", help="Release").add_subparsers(dest="release_cmd", required=True, parser_class=_Parser)
    for name, helptext in (("stage", "Deploy the pinned artifact to staging and observe it"),
                           ("drill", "Stage, inject a fault, and prove alerting and recovery"),
                           ("baseline", "Deploy and verify the prior eligible baseline"),
                           ("status", "Show the latest release for an epic")):
        p = release.add_parser(name, help=helptext)
        p.add_argument("epic_id", type=_epic_arg)
        p.add_argument("--repo", default=".")
        p.add_argument("--json", action="store_true", help="JSON output (always on)")
        if name != "status":
            p.add_argument("--policy", required=True, help="Approved release policy (JSON)")
            p.add_argument("--sha", default=None, help="Pinned SHA (baseline: required)")
        p.set_defaults(handler=f"release.{name}")

    return parser


def _record_orchestrator(ctx: Context, args, payload: dict) -> None:
    """Note the agent session that ran a state-changing command (see orchestrator.py). Never fails the command."""
    from . import orchestrator

    if args.handler not in orchestrator.ORCHESTRATING or not isinstance(payload, dict):
        return
    session = orchestrator.calling_session()
    if session is None:
        return
    try:
        repo = payload.get("repo")
        if not repo:  # release commands report the epic, not the repo
            from .repo import discover_repo

            repo = discover_repo(getattr(args, "repo", ".")).canonical
        with _open_store(ctx) as store:
            orchestrator.record(store, repo=repo, session=session,
                                epic_id=payload.get("epic_id") or getattr(args, "epic_id", None),
                                task_id=payload.get("task_id") or getattr(args, "task_id", None))
    except FactoryError:
        return  # no ready database (tests, a first install): nothing to record into
    except Exception as exc:  # noqa: BLE001 - recording is best effort
        diag(f"factory: could not record the orchestrating session ({type(exc).__name__}).")


def run(argv: list[str] | None = None, ctx: Context | None = None) -> int:
    ctx = ctx or installed_context()
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv == ["--version"]:  # conventional spelling of the `version` command
        argv = ["version"]
    try:
        args = build_parser().parse_args(argv)
        payload = _HANDLERS[args.handler](ctx, args)
        _record_orchestrator(ctx, args, payload)
        emit(payload)
        return EXIT_OK
    except FactoryError as exc:
        diag(f"error [{exc.code}]: {exc.message}")
        emit(envelope(ctx, "error", exc.code, message=exc.message, **exc.details))
        return exc.exit_code
    except Exception as exc:  # noqa: BLE001 - contract: unexpected failures exit 1
        diag(traceback.format_exc())
        emit(envelope(ctx, "error", "unexpected_error", message=str(exc)))
        return EXIT_UNEXPECTED


def main(argv: list[str] | None = None) -> None:
    sys.exit(run(argv))


if __name__ == "__main__":  # pragma: no cover
    main()
