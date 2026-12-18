"""One data model for the dashboard, fed by Postgres or by the local SQLite files.

Both sources yield the same raw material: factory rows as ``(scope, table, data)``
and token sessions as day x model rows. ``scope`` is the host, or
``host#lineage`` for a later Factory database on that host, with ``@owner``
when the rows come from the shared ledger (see :func:`scope_of`), so joins on
Factory's integer ids never cross from one database history into another. Everything the dashboard shows is
computed here in Python, so the two sources can never disagree.

Unknown costs stay ``None`` (never zero), matching ``ledger.factory_usage``.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

PROVIDER_NAMES = {"codex": "Codex", "claude": "Claude"}
TOOL_NAMES = {"codex": "Codex", "claude": "Claude Code"}  # the tool that ran a Factory session


def tool_of(provider: str | None, model: str | None) -> str:
    """Claude Code or Codex. Sessions from before Factory recorded the provider are known by their model."""
    if provider:
        return TOOL_NAMES.get(provider, provider)
    m = (model or "").lower()
    if m.startswith("claude"):
        return "Claude Code"
    if m.startswith(("gpt", "codex", "o1", "o3", "o4")):
        return "Codex"
    return "Unknown"
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
TASK_DONE = {"verified", "merged", "released", "closed"}
TASK_STOPPED = {"cancelled", "abandoned", "superseded"}


def _num(value, cast=float):
    if value in (None, ""):
        return None
    try:
        return cast(value)
    except (TypeError, ValueError):
        return None


def _at(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def scope_of(owner: str | None, host: str, lineage: str = "") -> str:
    """``host``, ``host#lineage``, and ``…@owner`` when rows carry their member."""
    scope = f"{host}#{lineage}" if lineage else host
    return f"{scope}@{owner}" if owner else scope


def host_of(scope: str) -> str:
    return str(scope).split("@", 1)[0].split("#", 1)[0]


def owner_of(scope: str) -> str | None:
    return str(scope).split("@", 1)[1] if "@" in str(scope) else None


def _lineage_of(scope: str) -> str:
    base = str(scope).split("@", 1)[0]
    return base.split("#", 1)[1] if "#" in base else ""


def _index(factory, table):
    """``{(host, str(id)): data}`` for one factory table."""
    return {(h, str(d.get("id"))): d for h, t, d in factory if t == table}


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def usage_rows(factory) -> list[dict]:
    """Factory invocations joined to repo / epic / task: the ``factory_usage`` view in Python."""
    fields = defaultdict(dict)
    for h, t, d in factory:
        if t == "usage_fields":
            fields[(h, str(d.get("invocation_id")))][d.get("field")] = d.get("value")
    invocations, attempts = _index(factory, "invocations"), _index(factory, "attempts")
    tasks, epics, repos = _index(factory, "tasks"), _index(factory, "epics"), _index(factory, "repos")
    best = {}
    receipts = {(h, str(u["invocation_id"])): u for h, table, u in factory if table == "usage"}
    for key, invocation in invocations.items():
        if invocation.get("started_at"):
            receipts.setdefault(key, {"invocation_id": invocation["id"], "cost_source": "unknown"})
    for (h, _), u in receipts.items():
        inv = str(u.get("invocation_id"))
        f = fields.get((h, inv), {})
        i = invocations.get((h, inv), {})
        context = _object(i.get("context"))
        a = attempts.get((h, str(i.get("attempt_id"))), {})
        task = tasks.get((h, str(a.get("task_pk"))), {})
        epic = epics.get((h, str(task.get("epic_pk"))), {})
        repo = repos.get((h, str(u.get("repo_id") or task.get("repo_id"))), {})
        role = u.get("role") or i.get("role")
        activity = u.get("activity") or context.get("activity")
        activity = activity or {"worker": "coding", "reviewer": "review"}.get(role, "other")
        row = {
            "host": host_of(h), "invocation_id": inv, "repo": repo.get("canonical"), "epic": epic.get("epic_id") or u.get("scope_ref"),
            "task": task.get("task_id"), "issue": _num(task.get("issue_number"), int),
            "pr": _num(u.get("pr_number") or task.get("pr_number"), int),
            "provider": u.get("provider") or context.get("provider"), "role": role,
            "model": u.get("model") or i.get("model"), "at": _at(u.get("first_at") or i.get("started_at")),
            "activity": activity, "activity_breakdown": _object(u.get("activity_breakdown")),
            "status": u.get("status", "unavailable"),
            "cost_source": u.get("cost_source"),
            "cost_usd": None if u.get("cost_source") == "unknown" else _num(f.get("cost_usd")),
            "active_seconds": _num(f.get("active_seconds")),
        }
        for k in TOKEN_FIELDS:
            row[k] = _num(f.get(k), int)
        # Invocation ids are random and unique: a copy in another lineage or on another
        # host is the same invocation. Count it once, from its newest copy.
        rank = (str(u.get("updated_at") or ""), _lineage_of(h))
        if inv not in best or rank > best[inv][0]:
            best[inv] = (rank, row)
    return [row for _, row in best.values()]


def test_runs(factory, days: int | None, repo: str | None) -> dict:
    tasks, epics, repos = (_index(factory, table) for table in ("tasks", "epics", "repos"))
    since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
    result = {"local": [], "github": []}
    for host, table, row in factory:
        if table == "evidence" and row.get("kind") == "local_check":
            kind, at = "local", _at(row.get("created_at"))
            name, status = row.get("check_id"), row.get("result")
        elif table == "github_check_runs":
            kind, at = "github", _at(row.get("started_at") or row.get("observed_at"))
            name, status = row.get("name"), row.get("conclusion") or row.get("status")
        else:
            continue
        task = tasks.get((host, str(row.get("task_pk"))), {})
        epic = epics.get((host, str(task.get("epic_pk"))), {})
        canonical = repos.get((host, str(epic.get("repo_id"))), {}).get("canonical")
        if (repo and canonical != repo) or (since and (not at or at < since)):
            continue
        result[kind].append({"host": host_of(host), "repo": canonical, "epic": epic.get("epic_id"),
                             "task": task.get("task_id"), "pr": row.get("pr_number") or task.get("pr_number"),
                             "name": name, "status": status, "at": at, "sha": row.get("sha"),
                             "url": row.get("url")})
    for kind, rows in result.items():  # the same check copied into two lineages is one check
        unique = {(r["host"], r["repo"], r["task"], r["name"], r["status"], r["at"], r["sha"]): r for r in rows}
        rows[:] = unique.values()
        rows.sort(key=lambda row: row["at"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return result


# Factory's epic-page labels (prism_factory.dashboard.label_for), so both pages agree.
TASK_WAITING = {
    "queued": "waiting for prerequisites or a worker slot", "running": "between sessions",
    "reviewing": "waiting for independent review", "waiting_ci": "waiting for required CI on the merge candidate",
    "awaiting_human_merge": "review and CI passed; waiting for the merge decision",
    "merged_waiting_regression": "merged; waiting for regression on the merged commit",
}
EVIDENCE_KINDS = ("local_check", "review", "ci", "merge", "regression")


def task_label(task: dict, live_role: str | None) -> tuple[str, str]:
    state = task.get("state")
    if state in ("running", "reviewing") and live_role:
        label, reason = "Running", f"{live_role} session active"
    elif state == "paused":
        label, reason = "Stopped", f"paused by owner (was {task.get('paused_from')}); resume to continue"
    elif state == "verified":
        label, reason = "Passed", "regression passed on the merged commit"
    elif state == "blocked":
        label, reason = "Failed", f"{task.get('blocked_reason')}: {task.get('blocked_action') or ''}".strip()
    elif state == "cancelled":
        succ = f"; successor {task['successor_task_id']}" if task.get("successor_task_id") else ""
        label, reason = "Retired", f"cancelled: {task.get('cancel_reason')}{succ}"
    elif state == "draft":
        label, reason = "Draft", "waiting for plan approval"
    else:
        label, reason = "Waiting", TASK_WAITING.get(state, state or "unknown")
    if task.get("pause_requested_at") and state != "paused":
        reason = f"{reason} (shutting down for owner pause)"
    return label, reason


SESSION_RESULTS = {"handed_off": "finished", "running": "running"}


def task_steps(task: dict, attempts, invocations, evidence, checks) -> list[dict]:
    """What happened to one task, oldest first: sessions, local checks, reviews, CI runs, waits and merges.

    Every step has ``name``, ``result``, ``start`` and ``end``. ``end`` is ``None`` while a step
    is still going, and equals ``start`` for something recorded at one moment.
    """
    attempts = sorted(attempts, key=lambda a: _num(a.get("number"), int) or 0)
    numbers = {str(a.get("id")): _num(a.get("number"), int) for a in attempts}
    out, last_end = [], {}

    def add(kind, name, result, start, end, attempt=None):
        step = {"kind": kind, "name": name, "result": result, "start": start, "end": end, "attempt": attempt}
        if start and step not in out:  # several checks recorded together are one step
            out.append(step)

    for i in invocations:
        n, end = numbers.get(str(i.get("attempt_id"))), i.get("ended_at")
        status = i.get("status")
        add("session", f"{str(i.get('role') or 'session').capitalize()} session", SESSION_RESULTS.get(status, status),
            i.get("started_at"), end, n)
        if end:
            last_end[n] = max(last_end.get(n, ""), str(end))
    groups = defaultdict(list)
    for e in evidence:
        if e.get("kind") == "local_check":
            groups[e.get("created_at")].append(e)
        elif e.get("kind") in ("review", "ci", "merge", "regression"):
            names = {"review": "Review result", "ci": "Required CI result", "merge": "Merged", "regression": "Check after merge"}
            add(e["kind"], names[e["kind"]], e.get("result"), e.get("created_at"), e.get("created_at"))
    for at, group in groups.items():
        failed = sorted(str(e.get("check_id")) for e in group if e.get("result") != "pass")
        add("checks", f"Local checks ({len(group)})", f"failed: {', '.join(failed)}" if failed else "pass", at, at)
    for c in checks:
        start, end, result = c.get("started_at"), None, c.get("conclusion") or c.get("status")
        if c.get("status") == "completed":
            end = c.get("observed_at")
        else:  # Factory stops watching a commit's CI when a newer attempt replaces it
            later = [a["created_at"] for a in attempts if a.get("created_at") and start and str(a["created_at"]) > str(start)]
            if later:
                end, result = min(later), "replaced by a newer attempt"
        add("ci_run", f"CI: {c.get('name')}", str(result or "").replace("_", " "), start, end)
    for a in attempts:  # an owner retry ends a stretch in which the task could not move by itself
        n = _num(a.get("number"), int)
        if a.get("outcome") == "owner_retry" and last_end.get(n) and a.get("ended_at"):
            add("wait", "Blocked until retried", "retried", last_end[n], a["ended_at"], n)
    ready = None
    for step in sorted(out, key=lambda s: str(s["start"])):
        if step["kind"] in ("review", "ci") and step["result"] == "pass":
            ready = step["start"]
        elif step["kind"] == "merge" and ready:
            add("wait", "Waiting for merge", "merged", ready, step["start"])
            ready = None
    waits = {"awaiting_human_merge": "Waiting for merge", "blocked": "Blocked", "paused": "Paused",
             "merged_waiting_regression": "Checking the merged code"}
    if task.get("state") in waits:
        add("wait", waits[task["state"]], "now", task.get("state_changed_at"), None)
    return sorted(out, key=lambda s: (str(s["start"]), s["end"] is None, str(s["end"])))


def epic_graphs(factory, usage=None) -> dict:
    """``{(scope, epic_pk): graph}``: each epic's tasks and dependency edges from its approved plan.

    The same picture as Factory's live epic page, built from ledger rows, so it is
    available from Postgres on any machine without the page's per-run token.
    """
    plans = {}
    for h, t, d in factory:
        if t == "plan_revisions":
            plans[(h, str(d.get("epic_pk")), _num(d.get("revision"), int))] = d
    by_task = defaultdict(lambda: {"attempts": 0, "attempt": None, "live": None})
    attempts = _index(factory, "attempts")
    for (h, _), a in attempts.items():
        entry = by_task[(h, str(a.get("task_pk")))]
        entry["attempts"] += 1
        if (_num(a.get("number"), int) or 0) >= (entry["attempt"] or 0):
            entry["attempt"], entry["next_action"] = _num(a.get("number"), int), a.get("next_action")
    for h, t, i in factory:
        if t == "invocations" and i.get("status") == "running":
            a = attempts.get((h, str(i.get("attempt_id"))), {})
            entry = by_task[(h, str(a.get("task_pk")))]
            if not entry["live"] or str(i.get("started_at")) > str(entry["live"]["since"]):
                entry["live"] = {"role": i.get("role"), "model": i.get("model"), "since": i.get("started_at"),
                                 "provider": _object(i.get("context")).get("provider")}
    evidence = {}
    for h, t, e in sorted((r for r in factory if r[1] == "evidence"), key=lambda r: _num(r[2].get("id"), int) or 0):
        if e.get("kind") in EVIDENCE_KINDS:
            evidence.setdefault((h, str(e.get("task_pk"))), {})[e["kind"]] = {
                "check": e.get("check_id"), "result": e.get("result"), "url": e.get("url"), "at": e.get("created_at")}
    records = defaultdict(lambda: {"attempts": [], "invocations": [], "evidence": [], "github_check_runs": []})
    for h, t, d in factory:
        if t in ("attempts", "evidence", "github_check_runs"):
            records[(h, str(d.get("task_pk")))][t].append(d)
        elif t == "invocations":
            records[(h, str(attempts.get((h, str(d.get("attempt_id"))), {}).get("task_pk")))][t].append(d)
    spend = defaultdict(lambda: {"cost_usd": 0.0, "tokens": 0, "unknown": 0})
    tools = defaultdict(lambda: defaultdict(lambda: {"sessions": 0, "cost_usd": 0.0, "tokens": 0}))
    for r in usage or []:
        key = (r["host"], r["repo"], r["task"])
        s = spend[key]
        s["tokens"] += _tokens(r)
        if r["cost_usd"] is None:
            s["unknown"] += 1
        else:
            s["cost_usd"] += r["cost_usd"]
        # Which tool did the work: Claude Code or Codex sessions, per task.
        t = tools[key][tool_of(r.get("provider"), r.get("model"))]
        t["sessions"] += 1
        t["tokens"] += _tokens(r)
        t["cost_usd"] += r["cost_usd"] or 0.0
    repos = _index(factory, "repos")
    tasks_of = defaultdict(list)
    for h, t, d in factory:
        if t == "tasks":
            tasks_of[(h, str(d.get("epic_pk")))].append(d)

    graphs = {}
    for h, t, e in factory:
        if t != "epics":
            continue
        key = (h, str(e.get("id")))
        revision = _num(e.get("approved_revision"), int) or _num(e.get("current_revision"), int)
        plan = plans.get((key[0], key[1], revision))
        doc = _object(plan.get("document")) if plan else {}
        specs = {s.get("id"): s for s in doc.get("tasks") or [] if isinstance(s, dict)}
        repo = repos.get((h, str(e.get("repo_id"))), {}).get("canonical")
        rows = sorted(tasks_of.get(key, []), key=lambda d: _num(d.get("number"), int) or 0)
        states = {d.get("task_id"): d.get("state") for d in rows}
        nodes, edges = [], []
        for d in rows:
            info = by_task[(h, str(d.get("id")))]
            live = info["live"] if d.get("state") in ("running", "reviewing") else None
            if live:
                live = {**live, "provider": tool_of(live.get("provider"), live.get("model"))}
            label, reason = task_label(d, live and live["role"])
            deps = [x for x in (specs.get(d.get("task_id"), {}).get("depends_on") or []) if isinstance(x, str)]
            unmet = [x for x in deps if states.get(x) != "verified"]
            if label == "Waiting" and d.get("state") == "queued" and unmet:
                reason = "waiting for " + ", ".join(unmet)
            nodes.append({
                "task": d.get("task_id"), "title": d.get("title"), "state": d.get("state"), "label": label,
                "reason": reason, "removed": d.get("removed_rev") is not None, "depends_on": deps,
                "pr": _num(d.get("pr_number"), int), "pr_url": d.get("pr_url"), "issue": _num(d.get("issue_number"), int),
                "attempt": info["attempt"], "attempts": info["attempts"],
                "fix_attempts": _num(d.get("fix_attempts"), int) or 0, "session": live,
                "evidence": evidence.get((h, str(d.get("id"))), {}),
                "spend": spend.get((host_of(h), repo, d.get("task_id")), {"cost_usd": 0.0, "tokens": 0, "unknown": 0}),
                "tools": {k: dict(v) for k, v in sorted(tools.get((host_of(h), repo, d.get("task_id")), {}).items())},
                "state_changed_at": d.get("state_changed_at"),
                "steps": task_steps(d, *records[(h, str(d.get("id")))].values()),
            })
            edges += [{"from": x, "to": d.get("task_id"), "satisfied": states.get(x) == "verified"} for x in deps]
        graphs[key] = {"revision": revision, "plan": bool(plan), "digest": plan.get("digest") if plan else None,
                       "target_branch": doc.get("target_branch"), "max_parallel": (doc.get("policy") or {}).get("max_parallel"),
                       "nodes": nodes, "edges": edges}
    return graphs


def _active_at(epic: dict, graph: dict | None) -> str | None:
    """When anything last happened in an epic. Its own ``updated_at`` moves only when the plan does."""
    times = [epic.get("updated_at")]
    for n in (graph or {}).get("nodes", []):
        times += [n["state_changed_at"]] + [t for s in n["steps"] for t in (s["start"], s["end"])]
    return max((str(t) for t in times if t), default=None)


def work_rows(factory, usage=None) -> list[dict]:
    """Epics with their tasks counted by state and their task graphs, newest first."""
    graphs = epic_graphs(factory, usage)
    repos = _index(factory, "repos")
    counts = defaultdict(lambda: defaultdict(int))
    for h, t, d in factory:
        if t == "tasks" and not d.get("removed_rev"):
            counts[(h, str(d.get("epic_pk")))][d.get("state") or "unknown"] += 1
    out = []
    for h, t, e in factory:
        if t != "epics":
            continue
        states = dict(counts.get((h, str(e.get("id"))), {}))
        total = sum(states.values())
        done = sum(n for s, n in states.items() if s in TASK_DONE)
        stopped = sum(n for s, n in states.items() if s in TASK_STOPPED)
        out.append({
            "host": host_of(h), "repo": repos.get((h, str(e.get("repo_id"))), {}).get("canonical"),
            "epic": e.get("epic_id"), "title": e.get("title"), "status": e.get("status"),
            "tasks": total, "done": done, "stopped": stopped, "open": total - done - stopped,
            "states": states, "updated_at": e.get("updated_at"),
            "active_at": _active_at(e, graphs.get((h, str(e.get("id"))))),
            "graph": graphs.get((h, str(e.get("id")))),
        })
    latest = {}  # an epic copied into a later lineage: keep its newest state
    for row in sorted(out, key=lambda r: r["updated_at"] or ""):
        latest[(row["host"], row["repo"], row["epic"])] = row
    return sorted(latest.values(), key=lambda r: r["active_at"] or "", reverse=True)


def _sum(values):
    """SQL ``sum``: ``None`` when every value is unknown."""
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _tokens(r) -> int:
    return sum(r[k] or 0 for k in TOKEN_FIELDS)


def _estimated_cost(rows):
    return sum(row["cost_usd"] or 0 for row in rows if row.get("cost_source") == "estimated")


def _usage_totals(rows):
    return {**{field: sum(row[field] or 0 for row in rows) for field in TOKEN_FIELDS},
            "cost_usd": _sum(row["cost_usd"] for row in rows), "estimated_usd": _estimated_cost(rows),
            "unknown": sum(row["cost_usd"] is None for row in rows)}


ORCHESTRATOR_TOOLS = {"claude-code": "claude", "codex": "codex"}  # Factory's tool name -> provider


def orchestrator_rows(factory, sessions) -> tuple[list[dict], set]:
    """Usage rows for the agent sessions that drove Factory, and the session-days they take from AI sessions.

    Factory records the Claude Code or Codex session that ran each state-changing command, per day and
    epic (``orchestrator_sessions``). That session's usage on that day is the epic's orchestration; a
    session that drove several epics on one day is split between them by their share of its commands.
    The whole session-day moves out of "AI sessions", so nothing is counted twice.
    """
    repos, epics = _index(factory, "repos"), _index(factory, "epics")
    driven = {}  # (host, session key, day, repo, epic) -> commands; the newest copy of each row wins
    for h, t, d in factory:
        tool = ORCHESTRATOR_TOOLS.get(d.get("tool")) and d.get("tool")
        if t != "orchestrator_sessions" or not tool or not d.get("session_id") or not d.get("day"):
            continue
        repo = repos.get((h, str(d.get("repo_id"))), {}).get("canonical")
        epic = epics.get((h, str(d.get("epic_pk"))), {}).get("epic_id")
        # The owner is part of the match: on a shared ledger, one member's rows never claim another's session.
        key = (owner_of(h) or "", host_of(h), f"{tool}:{d['session_id']}", str(d["day"])[:10], repo, epic)
        driven[key] = max(driven.get(key, 1), _num(d.get("commands"), int) or 1)  # at least one command
    shares = defaultdict(list)
    for (owner, host, key, day, repo, epic), commands in driven.items():
        shares[(owner, host, key, day)].append((repo, epic, commands))
    rows, claimed = [], set()
    for s in sessions:
        day = str(s["day"])[:10]
        claim = (s.get("owner") or "", s.get("host"), s["session_key"], day)
        targets = shares.get(claim)
        if not targets:
            continue
        claimed.add(claim)
        total = sum(c for _, _, c in targets)
        tool = s["session_key"].split(":", 1)[0]
        for repo, epic, commands in targets:
            share = commands / total
            price = s.get("estimated_usd")
            row = {
                "host": s.get("host"), "invocation_id": f"orchestrator:{s['session_key']}:{day}:{epic}:{s['model']}",
                "repo": repo, "epic": epic, "task": None, "issue": None, "pr": None,
                "provider": ORCHESTRATOR_TOOLS[tool], "role": "orchestrator", "model": s["model"],
                "at": datetime.fromisoformat(day).replace(tzinfo=timezone.utc), "activity": "orchestration",
                "activity_breakdown": {}, "status": "final", "cost_source": "estimated",
                "cost_usd": None if price is None else price * share, "active_seconds": None,
                "session_key": s["session_key"],
            }
            for k in TOKEN_FIELDS:
                row[k] = round((s.get(k) or 0) * share)
            rows.append(row)
    return rows, claimed


def summarize(usage, sessions, work, runs, days: int | None, repo: str | None, now: datetime | None = None,
              source: str = "postgres", claimed: set | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days) if days else None
    def in_range(r):  # orchestration is per day, like the AI sessions it comes from
        if not since:
            return True
        return bool(r["at"]) and (r["at"].date() >= since.date() if r["role"] == "orchestrator" else r["at"] >= since)

    rows = [r for r in usage if in_range(r) and (not repo or r["repo"] == repo)]
    agents = [r for r in rows if r["role"] != "orchestrator"]  # Factory's own worker and reviewer runs
    orchestration = [r for r in rows if r["role"] == "orchestrator"]
    claimed = claimed or set()

    factory_tokens = defaultdict(int)
    by_day = defaultdict(list)
    for r in rows:
        if r["at"]:
            role = r["role"] if r["role"] in ("worker", "reviewer", "orchestrator") else "other"
            by_day[(r["at"].date(), role)].append(r)
            provider = PROVIDER_NAMES.get(r.get("provider"))
            label = " · ".join(filter(None, (provider, r["model"], r["role"]))) or "Unknown"
            factory_tokens[(r["at"].date(), label)] += _tokens(r)
    by_task = defaultdict(list)
    for r in rows:
        by_task[(r["repo"], r["epic"], r["task"], r["issue"], r["pr"], r["role"] == "orchestrator")].append(r)
    by_model = defaultdict(list)
    for r in rows:
        provider = PROVIDER_NAMES.get(r.get("provider"))
        by_model[r["model"] or provider or "unknown"].append(r)

    by_pr = defaultdict(list)
    by_activity = defaultdict(list)
    for row in rows:
        if row["pr"]:
            by_pr[(row["repo"], row["pr"])].append(row)
        for activity, counters in (row["activity_breakdown"] or {row["activity"]: row}).items():
            by_activity[activity].append({
                **{field: _num(counters.get(field), int) or 0 for field in TOKEN_FIELDS},
                "cost_usd": _num(counters.get("cost_usd")),
                "cost_source": row["cost_source"],
            })

    day_floor = (now - timedelta(days=days)).date() if days else None
    sess = defaultdict(lambda: {"tokens": 0, "output_tokens": 0, "keys": set()})
    external = defaultdict(list)
    for s in sessions:
        d = s["day"] if isinstance(s["day"], date) else date.fromisoformat(str(s["day"])[:10])
        if day_floor and d < day_floor:
            continue
        if (s.get("owner") or "", s.get("host"), s["session_key"], d.isoformat()) in claimed:
            continue  # this session drove Factory that day: counted as the epic's orchestration
        external[(s.get("host"), s["session_key"], s.get("tool"))].append({
            **s, "cost_usd": s.get("estimated_usd"), "cost_source": "estimated",
        })
        g = sess[(d, s["model"])]
        g["tokens"] += _tokens(s)
        g["output_tokens"] += s["output_tokens"]
        g["keys"].add((s.get("host"), s["session_key"]))

    models_out = []
    for model, group in by_model.items():
        known = [r["cost_usd"] for r in group if r["cost_usd"] is not None]
        models_out.append({"model": model, "cost_usd": sum(known) if known else None,
                           "estimated_usd": _estimated_cost(group), "invocations": len(group), "unknown": len(group) - len(known)})

    tasks_out = []
    for (rp, ep, tk, iss, pr, orchestrating), g in by_task.items():
        ats = [r["at"] for r in g if r["at"]]
        tasks_out.append({
            "repo": rp, "epic": ep, "task": tk, "issue": iss, "pr": pr, "orchestration": orchestrating,
            "invocations": len({r.get("session_key") for r in g}) if orchestrating else len(g),
            "cost_usd": _sum(r["cost_usd"] for r in g), "estimated_usd": _estimated_cost(g),
            "unknown": sum(r["cost_usd"] is None for r in g),
            "tokens": sum(_tokens(r) for r in g), "active_seconds": _sum(r["active_seconds"] for r in g),
            "last_at": max(ats) if ats else None,
        })
    tasks_out.sort(key=lambda r: (r["cost_usd"] is None, -(r["cost_usd"] or 0)))

    return {
        "source": source,
        "repos": sorted({r["repo"] for r in usage if r["repo"]} | {w["repo"] for w in work if w["repo"]}),
        "kpi": {
            "known_cost_usd": sum(r["cost_usd"] or 0 for r in rows),
            "estimated_cost_usd": _estimated_cost(rows),
            "provider_cost_usd": sum(r["cost_usd"] or 0 for r in rows if r.get("cost_source") == "provider"),
            "unknown_cost_invocations": sum(r["cost_usd"] is None for r in agents),
            "invocations": len(agents), "tasks": len({r["task"] for r in rows if r["task"]}),
            "orchestrator_cost_usd": sum(r["cost_usd"] or 0 for r in orchestration),
            "orchestrator_sessions": len({(r["host"], r.get("session_key")) for r in orchestration}),
            "orchestrator_unpriced_tokens": sum(_tokens(r) for r in orchestration if r["cost_usd"] is None),
            "tokens": sum(_tokens(r) for r in rows), "active_seconds": sum(r["active_seconds"] or 0 for r in rows),
        },
        "by_day": [{"day": d, "role": role, "cost_usd": sum(r["cost_usd"] or 0 for r in g),
                    "invocations": len({r.get("session_key") for r in g}) if role == "orchestrator" else len(g),
                    "unknown": sum(r["cost_usd"] is None for r in g)} for (d, role), g in sorted(by_day.items(), key=lambda kv: (kv[0][0], kv[0][1] or ""))],
        "by_pr": [{"repo": repo_name, "pr": pr, "sessions": len(group), **_usage_totals(group)}
                  for (repo_name, pr), group in sorted(by_pr.items(), key=lambda pair: (pair[0][0] or "", pair[0][1]))],
        "by_activity": [{"activity": activity, **_usage_totals(group)} for activity, group in sorted(by_activity.items())],
        "invocation_usage": sorted(agents, key=lambda row: row["at"] or datetime.min.replace(tzinfo=timezone.utc),
                                   reverse=True),
        "token_totals": _usage_totals(rows),
        "by_task": tasks_out,
        "by_model": sorted(models_out, key=lambda r: -(r["cost_usd"] or 0)),
        "factory_sessions": [{"day": d, "model": label, "tokens": tokens}
                             for (d, label), tokens in sorted(factory_tokens.items())],
        "external_token_totals": _usage_totals([row for group in external.values() for row in group]),
        "external_sessions": [{
            "session_key": key, "host": host, "provider": tool, "project": group[0].get("project"),
            "model": ", ".join(sorted({row["model"] for row in group})),
            **_usage_totals(group),
        } for (host, key, tool), group in external.items()],
        "sessions": [{"day": d, "model": m, "tokens": g["tokens"], "output_tokens": g["output_tokens"],
                      "sessions": len(g["keys"])} for (d, m), g in sorted(sess.items())],
        "work": [w for w in work if not repo or w["repo"] == repo],
        "runs": runs,
    }
