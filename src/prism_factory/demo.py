"""The dashboard graph fixture from DASHBOARD-DESIGN, built as real controller state.

Checkout API passed; Checkout UI failed required CI on attempt 2 and exhausted
its fix budget (blocked until the owner authorizes a retry); end-to-end
checkout waits on Checkout UI; a separate task runs in the remaining branch;
stopped and retired tasks stay visible with their reasons.
"""

from __future__ import annotations

import json
from pathlib import Path

from .plan import save_draft
from .store import Store, provision_sqlite

REPO = "github.com/example/checkout"
ORIGIN = "https://github.com/example/checkout.git"

PLAN = {
    "goal": "Show when card payments are available at checkout",
    "owner": "checkout-team",
    "target_branch": "main",
    "open_questions": [],
    "scope": ["Payment status on the checkout page"],
    "non_goals": ["Changing payment authorization"],
    "policy": {"max_parallel": 2, "fix_budget": 2, "required_checks": ["test"], "regression_checks": ["test"]},
    "checks": [
        {"id": "checkout-e2e", "kind": "test", "description": "Checkout shows card availability"},
        {"id": "checkout-a11y", "kind": "human_review", "description": "Verify screen-reader status"},
    ],
    "requirements": [
        {"id": "REQ-01", "text": "Show card availability and expose it to a screen reader",
         "acceptance_check_ids": ["checkout-e2e", "checkout-a11y"]},
    ],
    "tasks": [
        {"id": "api", "title": "Checkout API", "depends_on": [], "requirement_ids": ["REQ-01"]},
        {"id": "ui", "title": "Checkout UI", "depends_on": [], "requirement_ids": ["REQ-01"]},
        {"id": "e2e", "title": "End-to-end checkout", "depends_on": ["api", "ui"], "requirement_ids": ["REQ-01"]},
        {"id": "metrics", "title": "Payment status metrics", "depends_on": [], "requirement_ids": ["REQ-01"]},
        {"id": "copy", "title": "Status copy review", "depends_on": [], "requirement_ids": ["REQ-01"]},
        {"id": "legacy", "title": "Legacy banner", "depends_on": [], "requirement_ids": ["REQ-01"]},
    ],
}

T = "2026-11-30T10:{:02d}:00.000000Z"


def build_graph_fixture(db: Path) -> dict:
    provision_sqlite(db)
    with Store(db) as store:
        saved = save_draft(store, repo=REPO, origin_url=ORIGIN, document=PLAN, confirm_repo=REPO)
        ids = saved["task_ids"]
        conn = store.conn
        conn.execute("UPDATE epics SET status = 'approved', approved_revision = 1, plan_pr = 7, approved_commit = ?,"
                     " approved_digest = ?, policy_digest = 'fixture'", ("a" * 40, saved["digest"]))
        repo_id = store.repo_pk(REPO)

        def task_pk(key):
            return conn.execute("SELECT id FROM tasks WHERE task_id = ?", (ids[key],)).fetchone()[0]

        def attempt(key, number, status, head, minute):
            pk = task_pk(key)
            row = conn.execute("SELECT id FROM worktrees WHERE task_pk = ?", (pk,)).fetchone()
            if row is None:
                conn.execute("INSERT INTO worktrees (repo_id, task_pk, name, path, branch, base_sha, head_sha, status,"
                             " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                             (repo_id, pk, key, f"/fixture/{key}", f"factory/{ids[key].lower()}/work", "b" * 40, head,
                              T.format(minute)))
                row = conn.execute("SELECT last_insert_rowid() AS id").fetchone()
            wt = row["id"] if hasattr(row, "keys") else row[0]
            conn.execute("INSERT INTO attempts (task_pk, number, worktree_id, lease_token, lease_expires_at, status,"
                         " base_sha, head_sha, plan_revision, next_action, outcome, created_at, ended_at)"
                         " VALUES (?, ?, ?, 'x', ?, ?, ?, ?, 1, ?, ?, ?, ?)",
                         (pk, number, wt, T.format(59), status, "b" * 40, head,
                          "await_worker_handoff" if status == "active" else None,
                          None if status == "active" else "ci_failed", T.format(minute), None))
            return conn.execute("SELECT last_insert_rowid()").fetchone()[0], wt

        def evidence(key, kind, check, result, sha, sha_kind, minute, url=None):
            conn.execute("INSERT INTO evidence (task_pk, kind, check_id, result, sha, sha_kind, url, source, revision,"
                         " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'fixture', 1, ?)",
                         (task_pk(key), kind, check, result, sha, sha_kind, url, T.format(minute)))

        # Checkout API — Passed.
        attempt("api", 1, "succeeded", "1" * 40, 1)
        for kind, sha, sk in (("local_check", "1" * 40, "head"), ("review", "1" * 40, "head"), ("ci", "c1" * 20, "candidate"),
                              ("merge", "m1" * 20, "merged"), ("regression", "m1" * 20, "merged")):
            evidence("api", kind, "test", "pass", sha, sk, 10, "https://github.com/example/checkout/actions/runs/1")
        conn.execute("UPDATE tasks SET state = 'verified', pr_number = 11, pr_url = ?, pr_head_sha = ?, merge_sha = ?,"
                     " approved_head_sha = ? WHERE id = ?", ("https://github.com/example/checkout/pull/11", "1" * 40,
                                                            "m1" * 20, "1" * 40, task_pk("api")))
        # Checkout UI — Failed: required CI failed on attempt 2, fix budget exhausted.
        attempt("ui", 1, "superseded", "2" * 40, 2)
        attempt("ui", 2, "superseded", "3" * 40, 20)
        evidence("ui", "local_check", "checkout-e2e", "pass", "3" * 40, "head", 21)
        evidence("ui", "review", "independent_review", "pass", "3" * 40, "head", 22)
        evidence("ui", "ci", "test", "fail", "c3" * 20, "candidate", 25, "https://github.com/example/checkout/actions/runs/3")
        conn.execute("UPDATE tasks SET state = 'blocked', pr_number = 12, pr_url = ?, pr_head_sha = ?, candidate_sha = ?,"
                     " fix_attempts = 2, blocked_reason = 'fix_budget_exhausted', blocked_decision = 'ci_failed',"
                     " blocked_action = 'Owner authorizes a retry (`task retry`) or cancels the task.',"
                     " blocked_owner = 'checkout-team' WHERE id = ?",
                     ("https://github.com/example/checkout/pull/12", "3" * 40, "c3" * 20, task_pk("ui")))
        # End-to-end — Waiting on Checkout UI.
        conn.execute("UPDATE tasks SET state = 'queued' WHERE id = ?", (task_pk("e2e"),))
        # Metrics — Running with a live worker session.
        attempt_id, wt = attempt("metrics", 1, "active", "b" * 40, 30)
        conn.execute("INSERT INTO invocations (id, attempt_id, worktree_id, role, model, inbox, context, status,"
                     " started_at) VALUES ('INV-fixture', ?, ?, 'worker', 'claude-opus-5-5', '/fixture', ?, 'running', ?)",
                     (attempt_id, wt, json.dumps({"role": "worker"}), T.format(31)))
        conn.execute("UPDATE tasks SET state = 'running' WHERE id = ?", (task_pk("metrics"),))
        # Copy review — Stopped by the owner.
        conn.execute("UPDATE tasks SET state = 'paused', paused_from = 'waiting_ci', pause_requested_at = ?"
                     " WHERE id = ?", (T.format(33), task_pk("copy")))
        # Legacy banner — Retired with a successor.
        conn.execute("UPDATE tasks SET state = 'cancelled', cancel_reason = 'superseded by the new banner',"
                     " successor_task_id = 'TASK-9' WHERE id = ?", (task_pk("legacy"),))
        with store.transaction() as tx:
            Store.append_event(tx, "task.state", repo_id=repo_id, entity_type="task", entity_id=ids["ui"],
                               payload={"from": "waiting_ci", "to": "blocked", "reason": "fix_budget_exhausted"})
        return {"repo": REPO, "epic_id": saved["epic_id"], "task_ids": ids}
