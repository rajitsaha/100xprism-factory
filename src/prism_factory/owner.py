"""Owner actions (pause, resume, cancel, retry, merge mode, accept) submitted while a controller is running.

A ``run`` holds the repo-keyed controller lock for its whole life, so an owner
command cannot take the lock and act itself. Instead it records a request in
the store. The running controller applies pending requests in submission order,
under its lock, at the start of each tick. A request that hits a transient failure
stays pending, and every later request for the same task waits behind it. Each request is applied at most once,
and its outcome (the gate result or the refusal) is saved on the row.
"""

from __future__ import annotations

import json

from .errors import Conflict, FactoryError, NotFound
from .store import Store, utcnow

ACTIONS = ("pause", "resume", "cancel", "retry", "merge_mode", "accept", "accept_merge")


def submit(store: Store, repo: str, task_id: str, action: str, *, owner: str | None = None,
           args: dict | None = None) -> dict:
    """Queue an owner action for the controller that holds ``repo``'s lock."""
    if action not in ACTIONS:
        raise Conflict("invalid_owner_action", f"Unknown owner action {action!r}.")
    repo_id = store.repo_pk(repo)
    if repo_id is None or store.conn.execute("SELECT 1 FROM tasks WHERE repo_id = ? AND task_id = ?",
                                             (repo_id, task_id)).fetchone() is None:
        raise NotFound("not_found", f"{task_id} does not exist in {repo}.", item_id=task_id)
    now = utcnow()
    with store.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO owner_requests (repo_id, task_id, action, owner, args, status, submitted_at)"
            " VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (repo_id, task_id, action, owner, json.dumps(args or {}, sort_keys=True), now))
        request_id = int(cur.lastrowid)
        Store.append_event(conn, "owner.request_submitted", repo_id=repo_id, entity_type="task", entity_id=task_id,
                           payload={"request_id": request_id, "action": action, "owner": owner})
    return {"request_id": request_id, "task_id": task_id, "action": action, "status": "pending"}


def get(store: Store, request_id: int) -> dict | None:
    row = store.conn.execute("SELECT * FROM owner_requests WHERE id = ?", (request_id,)).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["args"] = json.loads(out["args"] or "{}")
    out["result"] = json.loads(out["result"]) if out["result"] else None
    return out


def _apply_one(gates, row) -> dict:
    args = json.loads(row["args"] or "{}")
    task_id, owner = row["task_id"], row["owner"]
    if row["action"] == "pause":
        return gates.pause(task_id, owner=owner)
    if row["action"] == "resume":
        return gates.resume(task_id)
    if row["action"] == "cancel":
        return gates.cancel(task_id, reason=args.get("reason") or "owner cancel", successor=args.get("successor"),
                            owner=owner)
    if row["action"] == "retry":
        return gates.authorize_retry(task_id, owner=owner or "owner")
    if row["action"] == "merge_mode":
        return gates.set_merge_mode(task_id, args.get("mode"), owner=owner or "owner")
    if row["action"] == "accept":
        if not owner:
            raise Conflict("invalid_arguments", "An acceptance request must name its owner.")
        return gates.record_acceptance(task_id, args.get("check") or "", owner=owner,
                                       result=args.get("result") or "pass", sha=args.get("sha"), url=args.get("url"),
                                       note=args.get("note"))
    if row["action"] == "accept_merge":
        return gates.accept_merge(task_id, owner=owner or "owner")
    raise Conflict("invalid_owner_action", f"Unknown owner action {row['action']!r}.")


def apply_pending(store: Store, gates, lock) -> list[dict]:
    """Apply every pending request for this controller's repo, in order, under its lock."""
    from .github import GitHubTimeout
    from .runner import ENVIRONMENT_REFUSALS

    lock.require()
    applied = []
    held_tasks: set[str] = set()  # tasks with a deferred request; later requests for them wait behind it
    for row in store.conn.execute("SELECT * FROM owner_requests WHERE repo_id = ? AND status = 'pending' ORDER BY id",
                                  (gates.repo_id,)).fetchall():
        if row["task_id"] in held_tasks:
            # Keep submission order per task: never apply a later request ahead of a deferred one.
            applied.append({"request_id": int(row["id"]), "task_id": row["task_id"], "action": row["action"],
                            "status": "deferred",
                            "result": {"code": "behind_deferred_request",
                                       "message": f"An earlier request for {row['task_id']} is still pending."}})
            continue
        try:
            result, status = _apply_one(gates, row), "applied"
        except FactoryError as exc:
            result = {"code": exc.code, "message": exc.message}
            if isinstance(exc, GitHubTimeout) or exc.code in ENVIRONMENT_REFUSALS:
                # Transient: the request stays pending and the next tick tries again.
                applied.append({"request_id": int(row["id"]), "task_id": row["task_id"], "action": row["action"],
                                "status": "deferred", "result": result})
                held_tasks.add(row["task_id"])
                continue
            status = "refused"
        with store.transaction() as conn:
            done = conn.execute("UPDATE owner_requests SET status = ?, result = ?, applied_at = ? WHERE id = ?"
                                " AND status = 'pending'",
                                (status, json.dumps(result, sort_keys=True, default=str), utcnow(), row["id"]))
            if done.rowcount:
                Store.append_event(conn, "owner.request_" + status, repo_id=gates.repo_id, entity_type="task",
                                   entity_id=row["task_id"],
                                   payload={"request_id": row["id"], "action": row["action"], "owner": row["owner"],
                                            "result": result})
        applied.append({"request_id": int(row["id"]), "task_id": row["task_id"], "action": row["action"],
                        "status": status, "result": result})
    return applied
