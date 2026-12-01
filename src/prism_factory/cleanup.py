"""REL-02: clean up an epic's worktrees after a verified release.

Cleanup is driven from a persisted release outcome, so it can run (and be
retried after a restart) without the release itself. Only Factory-owned
worktrees recorded for the epic are considered; each must be clean, have no
live lease or running session, not be reserved for reuse, and be backed by a
durable handoff (or an explicit closeout). A breach, rollback, or blocked
release keeps every worktree for remediation. History stays in SQLite.

Only a verified **candidate** release authorizes cleanup: one that staged the
epic's own pinned artifact (not a baseline), under the epic's currently
approved plan revision, to the requested target, with its digest verified and
its health observed without a breach. While any release for the target is
still staging or recovering, every worktree stays.

An owner can also request cleanup of a cancelled task or of an abandoned
attempt without a verified release; an attempt that died without a handoff
first gets a durable closeout with its outcome, last known SHA, and evidence.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import worktrees
from .errors import Conflict, NotFound
from .store import Store, utcnow


def latest_release(store: Store, epic_pk: int, target: str | None = None):
    sql = "SELECT * FROM releases WHERE epic_pk = ?"
    args: list = [epic_pk]
    if target:
        sql += " AND target = ?"
        args.append(target)
    return store.conn.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()


def verified_candidate(store: Store, epic, target: str):
    """Return the release that authorizes cleanup of ``epic`` for ``target``, or raise ``Conflict``.

    Fails closed: anything short of a completed, verified candidate release for
    the epic's approved revision and this target keeps the worktrees.
    """
    epic_id = epic["epic_id"]
    rows = [(r, json.loads(r["evidence"] or "{}")) for r in store.conn.execute(
        "SELECT * FROM releases WHERE epic_pk = ? AND target = ? ORDER BY id DESC", (epic["id"], target)).fetchall()]
    open_rows = [(r, ev) for r, ev in rows if r["status"] == "in_progress"]
    if open_rows:
        row, ev = open_rows[0]
        recovering = "breach" in ev and ev.get("recovery_phase") != "done"
        code = "recovery_incomplete" if recovering else "staging_incomplete"
        what = (f"is recovering (phase: {ev.get('recovery_phase') or 'alerting'})" if recovering
                else "is still staging")
        raise Conflict(code, f"{epic_id} release {row['id']} to {target} {what}; worktrees stay until it completes.",
                       release_id=row["id"], release_status=row["status"])
    candidates = [(r, ev) for r, ev in rows if ev.get("kind") == "release"]
    if not candidates:
        status = "baseline_only" if rows else "none"
        raise Conflict("release_not_verified", f"{epic_id} has no verified {target} candidate release (latest: "
                       f"{status}); a baseline release cannot authorize cleanup, so worktrees stay available.",
                       release_status=status)
    row, ev = candidates[0]
    if row["status"] != "verified":
        raise Conflict("release_not_verified", f"{epic_id} has no verified {target} candidate release (latest: "
                       f"{row['status']}); worktrees stay available for remediation.",
                       release_id=row["id"], release_status=row["status"])
    approved = epic["approved_revision"]
    if approved is None or ev.get("revision") != approved:
        raise Conflict("release_revision_mismatch", f"{epic_id} release {row['id']} was staged for plan revision "
                       f"{ev.get('revision')}, but revision {approved} is approved; stage the approved revision "
                       "before cleanup.", release_id=row["id"], release_status=row["status"],
                       release_revision=ev.get("revision"), approved_revision=approved)
    if not ev.get("digest_verified") or not ev.get("observed") or "breach" in ev:
        raise Conflict("release_not_verified", f"{epic_id} release {row['id']} has no complete verification "
                       "evidence (digest and healthy observation); worktrees stay available.",
                       release_id=row["id"], release_status=row["status"])
    return row


def _epic(store: Store, repo: str, epic_id: str):
    row = store.conn.execute(
        "SELECT e.* FROM epics e JOIN repos r ON r.id = e.repo_id WHERE r.canonical = ? AND e.epic_id = ?",
        (repo, epic_id)).fetchone()
    if row is None:
        raise NotFound("not_found", f"{epic_id} does not exist in {repo}.")
    return row


def _has_durable_record(store: Store, worktree_id: int) -> bool:
    handoff = store.conn.execute("SELECT 1 FROM handoffs WHERE worktree_id = ? AND kind = 'handoff'",
                                 (worktree_id,)).fetchone()
    closeout = store.conn.execute("SELECT 1 FROM closeouts c JOIN attempts a ON a.id = c.attempt_id"
                                  " WHERE a.worktree_id = ?", (worktree_id,)).fetchone()
    return bool(handoff or closeout)


def _scheduled_for_reuse(store: Store, wt) -> bool:
    task = store.conn.execute("SELECT state FROM tasks WHERE id = ?", (wt["task_pk"],)).fetchone()
    # A queued, running, or in-gate task will continue in this clone.
    return wt["reserved_for"] is not None or task["state"] not in ("verified", "cancelled", "blocked", "paused")


def cleanup_after_release(store: Store, *, repo: str, epic_id: str, main_root: Path,
                          target: str = "staging") -> dict:
    """Remove the epic's eligible worktrees once its release to ``target`` is verified."""
    epic = _epic(store, repo, epic_id)
    release = verified_candidate(store, epic, target)
    removed, skipped = [], []
    rows = store.conn.execute(
        "SELECT w.* FROM worktrees w JOIN tasks t ON t.id = w.task_pk WHERE t.epic_pk = ?"
        " AND w.status IN ('active', 'retained', 'removal_pending') ORDER BY w.id", (epic["id"],)).fetchall()
    for wt in rows:
        reasons = []
        if not _has_durable_record(store, wt["id"]):
            reasons.append("no_durable_handoff")
        if _scheduled_for_reuse(store, wt) and wt["status"] != "removal_pending":
            reasons.append("scheduled_for_reuse")
        if reasons:
            skipped.append({"worktree_id": wt["id"], "path": wt["path"], "reasons": reasons})
            continue
        result = worktrees.remove_worktree(store, int(wt["id"]), main_root=main_root,
                                           reason=f"release {release['id']} verified")
        (removed if result["removed"] else skipped).append(result)
    with store.transaction() as conn:
        Store.append_event(conn, "cleanup.after_release", repo_id=epic["repo_id"], entity_type="epic",
                           entity_id=epic_id, payload={"release_id": release["id"],
                                                       "removed": [r["worktree_id"] for r in removed],
                                                       "skipped": skipped})
    return {"epic_id": epic_id, "release_id": release["id"], "removed": removed, "skipped": skipped}


def closeout_attempt(store: Store, attempt_id: int, *, outcome: str, requested_by: str) -> dict:
    """Save a durable closeout for an attempt (idempotent)."""
    attempt = store.conn.execute("SELECT * FROM attempts WHERE id = ?", (attempt_id,)).fetchone()
    if attempt is None:
        raise NotFound("not_found", f"Attempt {attempt_id} does not exist.")
    existing = store.conn.execute("SELECT * FROM closeouts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    if existing:
        return dict(existing)
    handoff = store.conn.execute("SELECT 1 FROM handoffs WHERE attempt_id = ?", (attempt_id,)).fetchone()
    evidence = [dict(r) for r in store.conn.execute(
        "SELECT kind, check_id, result, sha FROM evidence WHERE attempt_id = ? ORDER BY id", (attempt_id,))]
    with store.transaction() as conn:
        conn.execute("INSERT INTO closeouts (attempt_id, outcome, last_sha, evidence, handoff_status, requested_by,"
                     " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (attempt_id, outcome, attempt["head_sha"], json.dumps(evidence),
                      "accepted" if handoff else "none", requested_by, utcnow()))
        repo_id = conn.execute("SELECT repo_id FROM tasks WHERE id = ?", (attempt["task_pk"],)).fetchone()[0]
        Store.append_event(conn, "attempt.closeout", repo_id=repo_id, entity_type="attempt",
                           entity_id=str(attempt_id), payload={"outcome": outcome, "handoff": bool(handoff)})
    return dict(store.conn.execute("SELECT * FROM closeouts WHERE attempt_id = ?", (attempt_id,)).fetchone())


def owner_cleanup(store: Store, *, repo: str, task_id: str, main_root: Path, owner: str) -> dict:
    """Owner-requested cleanup of a cancelled task or an abandoned attempt."""
    task = store.conn.execute(
        "SELECT t.* FROM tasks t JOIN repos r ON r.id = t.repo_id WHERE r.canonical = ? AND t.task_id = ?",
        (repo, task_id)).fetchone()
    if task is None:
        raise NotFound("not_found", f"{task_id} does not exist in {repo}.")
    rows = store.conn.execute("SELECT * FROM worktrees WHERE task_pk = ? AND status IN ('active', 'retained',"
                              " 'removal_pending') ORDER BY id", (task["id"],)).fetchall()
    if not rows:
        return {"task_id": task_id, "removed": [], "skipped": []}
    removed, skipped = [], []
    for wt in rows:
        live = store.conn.execute("SELECT 1 FROM attempts WHERE worktree_id = ? AND status = 'active'",
                                  (wt["id"],)).fetchone()
        if task["state"] != "cancelled" and (live or _scheduled_for_reuse(store, wt)):
            skipped.append({"worktree_id": wt["id"], "path": wt["path"],
                            "reasons": ["live_lease" if live else "scheduled_for_reuse"]})
            continue
        for attempt in store.conn.execute("SELECT * FROM attempts WHERE worktree_id = ? AND status != 'active'",
                                          (wt["id"],)).fetchall():
            if not store.conn.execute("SELECT 1 FROM handoffs WHERE attempt_id = ?", (attempt["id"],)).fetchone():
                closeout_attempt(store, int(attempt["id"]), outcome=attempt["outcome"] or attempt["status"],
                                 requested_by=owner)
        result = worktrees.remove_worktree(store, int(wt["id"]), main_root=main_root, reason=f"owner cleanup by {owner}")
        (removed if result["removed"] else skipped).append(result)
    return {"task_id": task_id, "removed": removed, "skipped": skipped}
