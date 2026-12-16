"""Dashboard data API: snapshot + ordered event replay, served on loopback.

``snapshot`` and ``events`` read committed state only. A snapshot and its
event cursor come from the same read transaction, so a client that applies
``events(after=cursor)`` on top of the snapshot never misses or double-applies
a change. The HTTP server binds to 127.0.0.1, requires a per-run bearer token,
and rejects requests whose Host header is not loopback (DNS rebinding).
"""

from __future__ import annotations

import contextlib
import hmac
import json
import secrets
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import usage
from .errors import NotFound
from .plan import load_revision
from .redact import redact
from .store import Store

LABELS = {
    "Running": "blue", "Stopped": "slate", "Passed": "green", "Failed": "red", "Retired": "purple",
    "Waiting": "amber", "Draft": "slate",
}
EVIDENCE_KINDS = ("local_check", "review", "ci", "merge_decision", "merge", "regression")


@contextlib.contextmanager
def read_view(store: Store):
    """One consistent read transaction (a snapshot of committed state)."""
    store.conn.execute("BEGIN")
    try:
        yield store.conn
    finally:
        store.conn.execute("COMMIT")


def label_for(task, *, live_role: str | None) -> tuple[str, str]:
    """Map an EXEC-01 state (and live session) to a dashboard label and reason."""
    state = task["state"]
    pause_pending = bool(task["pause_requested_at"]) and state != "paused"
    if state in ("running", "reviewing") and live_role:
        label, reason = "Running", f"{live_role} session active"
    elif state == "paused":
        label, reason = "Stopped", f"paused by owner (was {task['paused_from']}); resume to continue"
    elif state == "verified":
        label, reason = "Passed", "regression passed on the merged commit"
    elif state == "blocked":
        label, reason = "Failed", f"{task['blocked_reason']}: {task['blocked_action'] or ''}".strip()
    elif state == "cancelled":
        succ = f"; successor {task['successor_task_id']}" if task["successor_task_id"] else ""
        label, reason = "Retired", f"cancelled: {task['cancel_reason']}{succ}"
    elif state == "draft":
        label, reason = "Draft", "waiting for plan approval"
    else:
        label = "Waiting"
        reason = {
            "queued": "waiting for prerequisites or a worker slot",
            "running": "between sessions",
            "reviewing": "waiting for independent review",
            "waiting_ci": "waiting for required CI on the merge candidate",
            "awaiting_human_merge": "review and CI passed; waiting for the merge decision",
            "merged_waiting_regression": "merged; waiting for regression on the merged commit",
        }.get(state, state)
    if pause_pending:
        reason = f"{reason} (shutting down for owner pause)"
    return label, reason


def _epic_row(conn, repo: str, epic_id: str):
    row = conn.execute("SELECT e.*, r.canonical, r.id AS repo_pk FROM epics e JOIN repos r ON r.id = e.repo_id"
                       " WHERE r.canonical = ? AND e.epic_id = ?", (repo, epic_id)).fetchone()
    if row is None:
        raise NotFound("not_found", f"{epic_id} does not exist in {repo}.")
    return row


def _task_usage(conn, task_pk: int) -> dict:
    total = Decimal("0")
    estimated = Decimal("0")
    unknown = 0
    tokens = Decimal("0")
    for row in conn.execute(
            "SELECT u.cost_source, f.field, f.value FROM usage u JOIN invocations i ON i.id = u.invocation_id"
            " JOIN attempts a ON a.id = i.attempt_id LEFT JOIN usage_fields f ON f.invocation_id = u.invocation_id"
            " WHERE a.task_pk = ?", (task_pk,)):
        if row["field"] == "cost_usd" and row["cost_source"] != "unknown":
            total += Decimal(row["value"])
            if row["cost_source"] == "estimated":
                estimated += Decimal(row["value"])
        elif row["field"] in usage.TOKEN_FIELDS:
            tokens += Decimal(row["value"])
    unknown = conn.execute(
        "SELECT COUNT(*) FROM usage u JOIN invocations i ON i.id = u.invocation_id JOIN attempts a"
        " ON a.id = i.attempt_id WHERE a.task_pk = ? AND u.cost_source = 'unknown'", (task_pk,)).fetchone()[0]
    return {"spend_usd": str(total), "estimated_usd": str(estimated), "tokens": str(tokens),
            "unknown_cost_invocations": unknown}


def _test_runs(conn, task_pk: int) -> dict:
    local = conn.execute(
        "SELECT check_id AS name, result AS status, sha, created_at AS at FROM evidence"
        " WHERE task_pk = ? AND kind = 'local_check' ORDER BY id DESC", (task_pk,))
    github = conn.execute(
        "SELECT name, status, conclusion, sha, url, pr_number, COALESCE(started_at, observed_at) AS at"
        " FROM github_check_runs WHERE task_pk = ? ORDER BY at DESC, name, run_id", (task_pk,))
    return {"local": [dict(row) for row in local], "github": [dict(row) for row in github]}


def snapshot(store: Store, repo: str, epic_id: str) -> dict:
    with read_view(store) as conn:
        epic = _epic_row(conn, repo, epic_id)
        cursor = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events WHERE type NOT LIKE 'factory.write_probe.%'"
                              ).fetchone()[0]
        last_event = conn.execute("SELECT MAX(at) FROM events WHERE repo_id = ?", (epic["repo_pk"],)).fetchone()[0]
        revision = int(epic["approved_revision"] or epic["current_revision"])
        doc = load_revision(store, repo, epic_id, revision)
        specs = {t["id"]: t for t in doc["tasks"]}
        rows = conn.execute("SELECT * FROM tasks WHERE epic_pk = ? ORDER BY number", (epic["id"],)).fetchall()
        states = {r["task_id"]: r["state"] for r in rows}
        tasks, edges = [], []
        live_total = 0
        for row in rows:
            spec = specs.get(row["task_id"])
            live = conn.execute(
                "SELECT i.role, i.started_at, i.context, i.model FROM invocations i JOIN attempts a ON a.id = i.attempt_id"
                " WHERE a.task_pk = ? AND i.status = 'running' ORDER BY i.started_at DESC LIMIT 1",
                (row["id"],)).fetchone()
            live_total += 1 if live else 0
            label, reason = label_for(row, live_role=live["role"] if live else None)
            deps = spec["depends_on"] if spec else []
            unmet = [d for d in deps if states.get(d) != "verified"]
            if label == "Waiting" and row["state"] == "queued" and unmet:
                reason = "waiting for " + ", ".join(unmet)
            attempt = conn.execute("SELECT * FROM attempts WHERE task_pk = ? ORDER BY number DESC LIMIT 1",
                                   (row["id"],)).fetchone()
            evidence = {}
            for kind in EVIDENCE_KINDS:
                ev = conn.execute("SELECT * FROM evidence WHERE task_pk = ? AND kind = ? ORDER BY id DESC LIMIT 1",
                                  (row["id"], kind)).fetchone()
                if ev is not None:
                    evidence[kind] = {"check": ev["check_id"], "result": ev["result"], "sha": ev["sha"],
                                      "sha_kind": ev["sha_kind"], "url": ev["url"], "at": ev["created_at"],
                                      "revision": ev["revision"]}
            policy_budget = doc["policy"]["fix_budget"]
            merge_mode = row["merge_mode"] or doc["policy"].get("merge", "human")
            decision = None
            if row["state"] == "awaiting_human_merge" and row["pr_head_sha"]:
                ev = conn.execute("SELECT detail FROM evidence WHERE task_pk = ? AND kind = 'merge_decision' AND sha = ?"
                                  " ORDER BY id DESC LIMIT 1", (row["id"], row["pr_head_sha"])).fetchone()
                decision = json.loads(ev["detail"]) if ev else None
                if decision and decision.get("outcome") == "human" and decision.get("reasons"):
                    reason = "waiting for a human merge: " + "; ".join(decision["reasons"])
            tasks.append({
                "task_id": row["task_id"], "title": row["title"], "state": row["state"], "label": label,
                "color": LABELS[label], "reason": reason, "removed": row["removed_rev"] is not None,
                "attempt": attempt["number"] if attempt else None,
                "next_action": attempt["next_action"] if attempt else None,
                "depends_on": deps, "unmet": unmet, "requirement_ids": spec["requirement_ids"] if spec else [],
                "pr": {"number": row["pr_number"], "url": row["pr_url"]} if row["pr_number"] else None,
                "head_sha": row["pr_head_sha"], "candidate_sha": row["candidate_sha"],
                "merge_sha": row["merge_sha"], "fix_attempts": row["fix_attempts"], "fix_budget": policy_budget,
                "fix_budget_exhausted": row["fix_attempts"] >= policy_budget and row["state"] == "blocked",
                "blocked": {"reason": row["blocked_reason"], "decision": row["blocked_decision"],
                            "action": row["blocked_action"], "owner": row["blocked_owner"]}
                if row["state"] == "blocked" else None,
                "session": {"role": live["role"], "since": live["started_at"], "model": live["model"],
                            "provider": json.loads(live["context"]).get("provider")} if live else None,
                "evidence": evidence, "test_runs": _test_runs(conn, row["id"]), "usage": _task_usage(conn, row["id"]),
                "worktrees": [w["id"] for w in conn.execute(
                    "SELECT id FROM worktrees WHERE task_pk = ? ORDER BY id", (row["id"],))],
                "state_changed_at": row["state_changed_at"],
                "merge": {"mode": merge_mode, "override": row["merge_mode"],
                          "decision": {"outcome": decision.get("outcome"), "reasons": decision.get("reasons", [])}
                          if decision else None},
            })
            for dep in deps:
                edges.append({"from": dep, "to": row["task_id"], "satisfied": states.get(dep) == "verified"})
        verified = sum(1 for t in tasks if t["state"] == "verified")
        blocked = [t["task_id"] for t in tasks if t["label"] == "Failed"]
        approved = epic["status"] == "approved"
        last_decision = conn.execute(
            "SELECT type, entity_id, payload, at FROM events WHERE repo_id = ? AND type IN ('attempt.started',"
            " 'task.state', 'task.fix_scheduled') ORDER BY seq DESC LIMIT 1", (epic["repo_pk"],)).fetchone()
        spend = usage.rollup(store, repo_id=epic["repo_pk"])
        from .release import release_summary

        release = release_summary(store, int(epic["id"]))
        staging_state = {"verified": "done", "rolled_back": "blocked", "failed": "blocked",
                         "in_progress": "active"}.get(release["status"], "waiting") if release else "waiting"
        staging_blocker = None
        if release and release["status"] == "rolled_back":
            staging_blocker = "breach recovered to baseline; epic open for remediation"
        elif release and release["status"] == "failed":
            staging_blocker = release["decision"] or "release failed; human owner required"
        return {
            "cursor": cursor,
            "repo": repo,
            "epic": {"epic_id": epic_id, "title": epic["title"], "owner": epic["owner"], "status": epic["status"],
                     "revision": revision, "target_branch": doc["target_branch"], "plan_pr": epic["plan_pr"],
                     "last_event_at": last_event},
            "progress": [
                {"phase": "Intake", "state": "done"},
                {"phase": "Plan review", "state": "done" if approved else "waiting",
                 "blocker": None if approved else "human approval of the plan PR"},
                {"phase": "Task delivery", "state": "done" if tasks and verified == len(tasks) else
                 ("blocked" if blocked else ("active" if approved else "waiting")),
                 "blocker": f"{', '.join(blocked)} failed" if blocked else None},
                {"phase": "Staging", "state": staging_state, "blocker": staging_blocker},
                {"phase": "Release", "state": "waiting",
                 "blocker": "production promotion follows a successful staging drill" if release else None},
            ],
            "orchestrator": {
                "plan_revision": revision, "approved": approved, "active_workers": live_total,
                "max_parallel": doc["policy"]["max_parallel"],
                "last_decision": {"type": last_decision["type"], "task": last_decision["entity_id"],
                                  "at": last_decision["at"], "detail": redact(json.loads(last_decision["payload"]))}
                if last_decision else None,
                "next_action": ("approve the plan PR" if not approved else
                                (f"owner action on {', '.join(blocked)}" if blocked else
                                 ("release" if tasks and verified == len(tasks) else "run ready tasks"))),
            },
            "tasks": tasks,
            "edges": edges,
            "spend": spend,
            "release": release,
        }


def events(store: Store, *, repo: str, after: int = 0, limit: int = 500) -> dict:
    with read_view(store) as conn:
        repo_row = conn.execute("SELECT id FROM repos WHERE canonical = ?", (repo,)).fetchone()
        if repo_row is None:
            raise NotFound("not_found", f"{repo} has no Factory records.")
        rows = conn.execute(
            "SELECT * FROM events WHERE seq > ? AND repo_id = ? AND type NOT LIKE 'factory.write_probe.%'"
            " ORDER BY seq LIMIT ?", (after, repo_row["id"], limit)).fetchall()
        cursor = rows[-1]["seq"] if rows else after
        head = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
    return {"cursor": cursor, "more": cursor < head and len(rows) == limit,
            "events": [{"seq": r["seq"], "type": r["type"], "at": r["at"], "entity_type": r["entity_type"],
                        "entity_id": r["entity_id"], "payload": redact(json.loads(r["payload"]))} for r in rows]}


def worktree_view(store: Store, worktree_id: int) -> dict:
    """Context, attempts, invocations, tokens, timing, and spend — also after removal."""
    with read_view(store) as conn:
        wt = conn.execute("SELECT w.*, t.task_id FROM worktrees w JOIN tasks t ON t.id = w.task_pk WHERE w.id = ?",
                          (worktree_id,)).fetchone()
        if wt is None:
            raise NotFound("not_found", f"Worktree W{worktree_id} does not exist.")
        attempts = []
        for a in conn.execute("SELECT * FROM attempts WHERE worktree_id = ? ORDER BY number", (worktree_id,)):
            invs = []
            for i in conn.execute("SELECT * FROM invocations WHERE attempt_id = ? ORDER BY started_at", (a["id"],)):
                rec = None
                if conn.execute("SELECT 1 FROM usage WHERE invocation_id = ?", (i["id"],)).fetchone():
                    rec = usage.record(store, i["id"])
                handoff = conn.execute("SELECT result, sha, next_action, accepted_at FROM handoffs"
                                       " WHERE invocation_id = ?", (i["id"],)).fetchone()
                elapsed = None
                if i["ended_at"]:
                    from .runner import _parse_ts

                    elapsed = (_parse_ts(i["ended_at"]) - _parse_ts(i["started_at"])).total_seconds()
                active = i["active_seconds"]
                if rec and rec["fields"].get("active_seconds") is not None:
                    active = float(rec["fields"]["active_seconds"])
                context = redact(json.loads(i["context"]))
                invs.append({
                    "provider": context.get("provider"),
                    "activity": context.get("activity") or ("review" if i["role"] == "reviewer" else "coding"),
                    "activity_breakdown": rec["activity_breakdown"] if rec else {},
                    "invocation_id": i["id"], "role": i["role"], "model": (rec or {}).get("model") or i["model"],
                    "context": context, "status": i["status"],
                    "started_at": i["started_at"], "ended_at": i["ended_at"],
                    "active_seconds": active,  # None = unavailable (distinct from 0)
                    "waiting_seconds": max(0, elapsed - active) if elapsed is not None and active is not None else None,
                    "tokens": {f: (rec["fields"][f] if rec else None) for f in usage.TOKEN_FIELDS},
                    "cost_usd": rec["fields"]["cost_usd"] if rec else None,
                    "cost_source": rec["cost_source"] if rec else "unknown",
                    "usage_status": rec["status"] if rec else "unavailable",
                    "outcome": dict(handoff) if handoff else None,
                })
            attempts.append({"attempt": a["number"], "status": a["status"], "outcome": a["outcome"],
                             "base_sha": a["base_sha"], "head_sha": a["head_sha"], "started_at": a["created_at"],
                             "ended_at": a["ended_at"], "invocations": invs})
        cleanup = [dict(r) for r in conn.execute(
            "SELECT type, at, payload FROM events WHERE entity_type = 'worktree' AND entity_id = ? ORDER BY seq",
            (f"W{worktree_id}",))]
    return {"worktree_id": worktree_id, "name": wt["name"], "task_id": wt["task_id"], "branch": wt["branch"],
            "base_sha": wt["base_sha"], "head_sha": wt["head_sha"],
            "status": "removed" if wt["status"] == "removed" else ("current" if wt["status"] == "active" else wt["status"]),
            "created_at": wt["created_at"], "removed_at": wt["removed_at"], "cleanup_note": wt["cleanup_note"],
            "attempts": attempts,
            "history": [{**c, "payload": redact(json.loads(c["payload"]))} for c in cleanup]}


# ---------------------------------------------------------------- HTTP server


def _asset(name: str) -> bytes:
    return resources.files("prism_factory").joinpath(f"resources/{name}").read_bytes()


class DashboardServer:
    def __init__(self, database: Path, *, repo: str, epic_id: str, port: int = 0, token: str | None = None):
        from . import pg

        self.database = database if pg.is_url(database) else Path(database)
        self.repo = repo
        self.epic_id = epic_id
        self.token = token or secrets.token_urlsafe(32)
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # quiet
                pass

            def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self';"
                                 " connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, code: int, payload) -> None:
                self._send(code, json.dumps(payload, default=str).encode())

            def do_GET(self):  # noqa: N802
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
                if host not in ("127.0.0.1", "localhost", "[::1]"):
                    return self._json(403, {"error": "loopback_only"})
                url = urlparse(self.path)
                query = parse_qs(url.query)
                if url.path == "/":
                    return self._send(200, _asset("dashboard.html"), "text/html; charset=utf-8")
                if url.path == "/dashboard.js":
                    return self._send(200, _asset("dashboard.js"), "text/javascript; charset=utf-8")
                supplied = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
                if not supplied or not hmac.compare_digest(supplied, server.token):
                    return self._json(401, {"error": "unauthorized"})
                store = Store(server.database)
                try:
                    if url.path == "/api/status":
                        return self._json(200, snapshot(store, server.repo, server.epic_id))
                    if url.path == "/api/events":
                        after = int((query.get("after") or ["0"])[0])
                        return self._json(200, events(store, repo=server.repo, after=after))
                    if url.path.startswith("/api/worktrees/"):
                        return self._json(200, worktree_view(store, int(url.path.rsplit("/", 1)[-1])))
                    return self._json(404, {"error": "not_found"})
                except NotFound as exc:
                    return self._json(404, {"error": exc.code, "message": exc.message})
                except ValueError:
                    return self._json(400, {"error": "bad_request"})
                finally:
                    store.close()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.httpd.server_address[1]
        self.thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/#token={self.token}"

    def start(self) -> "DashboardServer":
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def serve_forever(self) -> None:  # pragma: no cover - interactive
        self.httpd.serve_forever()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
