"""Dependency-aware, restart-safe scheduling for an approved epic.

Every tick:

0. **Owner actions** submitted while this controller holds the lock (pause,
   resume, cancel, retry) are applied first, in order, under the lock.
1. **Reconcile** before scheduling anything: accept handoffs saved while the
   controller was down, settle owned sessions, expire stale leases, finish
   interrupted cleanups, and re-read GitHub for every task with a PR.
2. **Advance** each task that has work in flight (handoff → PR → review →
   CI → merge → regression).
3. **Schedule** ready tasks: approved, ``queued``, not paused, every
   prerequisite ``verified``. Order is priority (high first) then task
   number. Each reservation claims a worker slot and the attempt lease in the
   same transaction, respecting ``policy.max_parallel`` and serializing tasks
   whose declared ``paths`` overlap.

The repo-keyed controller lock (T04) must be held for the whole run.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

from .errors import Conflict, FactoryError
from .plan import load_revision
from .runner import ENVIRONMENT_REFUSALS
from .store import Store

BUSY_STATES = ("running", "reviewing")


def _overlap(a: list[str], b: list[str]) -> bool:
    def norm(p: str) -> str:
        return p.strip("/").rstrip("/") + "/"

    return any(norm(x).startswith(norm(y)) or norm(y).startswith(norm(x)) for x in a for y in b)


# GitHub failures that a later tick can get past (a network blip, a rate limit, an outage).
TRANSIENT_GITHUB = ("github_error", "github_timeout")
MAX_FAILED_TICKS = 20

class Scheduler:
    def __init__(self, store: Store, gates, *, repo: str, epic_id: str, lock):
        self.store = store
        self.gates = gates
        self.runner = gates.runner
        self.repo = repo
        self.epic_id = epic_id
        self.lock = lock
        epic = store.conn.execute(
            "SELECT e.* FROM epics e JOIN repos r ON r.id = e.repo_id WHERE r.canonical = ? AND e.epic_id = ?",
            (repo, epic_id)).fetchone()
        if epic is None:
            raise Conflict("not_found", f"{epic_id} does not exist in {repo}.")
        if epic["status"] != "approved":
            raise Conflict("plan_not_approved", f"{epic_id} is not approved; nothing can be scheduled.")
        self.epic_pk = int(epic["id"])
        self.doc = load_revision(store, repo, epic_id, int(epic["approved_revision"]))
        self.policy = self.doc["policy"]
        self.specs = {t["id"]: t for t in self.doc["tasks"]}

    # ------------------------------------------------------------ queries

    def tasks(self):
        return self.store.conn.execute(
            "SELECT * FROM tasks WHERE epic_pk = ? AND removed_rev IS NULL ORDER BY number", (self.epic_pk,)).fetchall()

    def busy(self, conn) -> list:
        return conn.execute(
            "SELECT t.task_id FROM tasks t JOIN attempts a ON a.task_pk = t.id AND a.status = 'active'"
            " WHERE t.epic_pk = ? AND t.state IN ('running', 'reviewing')", (self.epic_pk,)).fetchall()

    def ready(self) -> list[str]:
        states = {r["task_id"]: r["state"] for r in self.tasks()}
        ready = []
        for row in self.tasks():
            spec = self.specs.get(row["task_id"])
            if spec is None or row["state"] != "queued" or row["pause_requested_at"]:
                continue
            if all(states.get(dep) == "verified" for dep in spec["depends_on"]):
                ready.append(row)
        ready.sort(key=lambda r: (-int(r["priority"]), int(r["number"])))
        return [r["task_id"] for r in ready]

    def blockers(self) -> dict[str, str]:
        """Why each waiting task is not running (for the dashboard and CLI)."""
        states = {r["task_id"]: r for r in self.tasks()}
        out = {}
        for task_id, row in states.items():
            spec = self.specs.get(task_id)
            if row["state"] != "queued" or spec is None:
                continue
            unmet = [d for d in spec["depends_on"] if states.get(d) is None or states[d]["state"] != "verified"]
            if unmet:
                out[task_id] = "waiting for " + ", ".join(unmet)
            elif row["pause_requested_at"]:
                out[task_id] = "pause requested"
            else:
                out[task_id] = "waiting for a worker slot"
        return out

    # ------------------------------------------------------------ reservation

    def _reserve(self, conn, task) -> None:
        busy = [r["task_id"] for r in self.busy(conn) if r["task_id"] != task["task_id"]]
        if len(busy) >= int(self.policy["max_parallel"]):
            raise Conflict("no_worker_slot", f"All {self.policy['max_parallel']} worker slots are busy.", busy=busy)
        mine = self.specs[task["task_id"]].get("paths") or []
        for other in busy:
            theirs = self.specs.get(other, {}).get("paths") or []
            if mine and theirs and _overlap(mine, theirs):
                raise Conflict("paths_overlap", f"{task['task_id']} overlaps {other}; it waits for that task.",
                               other=other)

    # ------------------------------------------------------------ loop

    def reconcile(self) -> dict:
        self.lock.require()
        report = self.runner.reconcile()
        for row in self.store.conn.execute(
                "SELECT target FROM external_actions WHERE status = 'pending' AND kind = 'issue'").fetchall():
            report.setdefault("pending_actions", []).append(row["target"])
        if report.get("pending_actions"):
            from .plan import reconcile_issues

            reconcile_issues(self.store, self.gates.gh, self.lock, repo=self.repo, epic_id=self.epic_id)
        return report

    def _launch_hold(self) -> str | None:
        """The session-wide refusal that holds launches this tick, if any.

        While held, attempts waiting for a reviewer keep their leases, so an outage does not
        turn into a full worker redo.
        """
        try:
            self.runner.preflight()
            if self.runner.providers.max_rounds:
                self.runner.preflight("reviewer")
        except Conflict as exc:
            if exc.code not in ENVIRONMENT_REFUSALS:
                raise
            for row in self.store.conn.execute(
                    "SELECT a.id, a.lease_token FROM attempts a JOIN tasks t ON t.id = a.task_pk"
                    " WHERE t.epic_pk = ? AND a.status = 'active' AND t.state = 'reviewing'", (self.epic_pk,)).fetchall():
                try:
                    self.runner.renew_lease(int(row["id"]), row["lease_token"])
                except Conflict:
                    pass  # already expired; reconcile settles it
            return exc.code
        return None

    def apply_owner_requests(self) -> list[dict]:
        """Apply owner actions submitted by other processes while this controller holds the lock."""
        from .owner import apply_pending

        return apply_pending(self.store, self.gates, self.lock)

    def tick(self) -> dict:
        self.lock.require()
        owner = self.apply_owner_requests()
        hold = self._launch_hold()
        summary: dict = {"reconcile": self.reconcile(), "advanced": {}, "launched": [], "skipped": {}}
        if owner:
            summary["owner_requests"] = owner
        if hold:
            summary["held"] = hold
        self.runner.enforce_timeouts()
        idle = self.runner.enforce_idle()
        if idle:
            summary["idle"] = idle
        for row in self.tasks():
            if row["state"] in ("running", "reviewing", "waiting_ci", "awaiting_human_merge",
                                "merged_waiting_regression") or row["pause_requested_at"]:
                try:
                    summary["advanced"][row["task_id"]] = self.gates.advance(row["task_id"])["state"]
                except Conflict as exc:
                    summary["skipped"][row["task_id"]] = exc.code
                except FactoryError as exc:
                    if exc.code not in TRANSIENT_GITHUB:
                        raise
                    summary["skipped"][row["task_id"]] = exc.code
        self._merge_pass(summary)
        for task_id in [] if hold else self.ready():
            try:
                attempt = self.runner.start_attempt(task_id, reserve=self._reserve)
            except Conflict as exc:
                summary["skipped"][task_id] = exc.code
                if exc.code == "no_worker_slot" or exc.code in ENVIRONMENT_REFUSALS:
                    break
                continue
            try:
                self.runner.launch(attempt["id"], "worker")
            except Conflict as exc:
                # The runner has already ended the attempt and blocked the task for its owner.
                summary["skipped"][task_id] = exc.code
                continue
            summary["launched"].append(task_id)
        summary["states"] = {r["task_id"]: r["state"] for r in self.tasks()}
        summary["blockers"] = self.blockers()
        return summary

    def _merge_pass(self, summary: dict) -> None:
        """EXEC-03: decide who merges each approved head; Factory merges at most one PR per tick.

        After a merge the target moves, so the other open PRs get a new candidate and rerun CI
        before their own decision.
        """
        merged = False
        for row in self.tasks():
            if row["state"] != "awaiting_human_merge":
                continue
            try:
                result = self.gates.merge_step(row["task_id"], allow_merge=not merged)
            except FactoryError as exc:
                if not isinstance(exc, Conflict) and exc.code not in TRANSIENT_GITHUB:
                    raise
                summary["skipped"][row["task_id"]] = exc.code
                continue
            if not result:
                continue
            if result["outcome"] == "merged":
                merged = True
                summary.setdefault("merged", []).append(f"{row['task_id']} (#{result['pr']})")
            elif result["outcome"] == "human" and result.get("fresh"):
                summary.setdefault("needs_merge", {})[row["task_id"]] = result["reasons"]

    def done(self) -> bool:
        return all(r["state"] in ("verified", "cancelled") for r in self.tasks())

    def run(self, *, interval: float = 30.0, max_ticks: int | None = None, sleep=time.sleep,
            on_tick: Callable[[int, dict], None] | None = None) -> dict:
        """Tick until every task is verified or cancelled (or ``max_ticks``)."""
        ticks = 0
        failed = 0
        last: dict = {}
        while True:
            try:
                last = self.tick()
                failed = 0
            except FactoryError as exc:
                # One unreachable GitHub call must not end the run; a long outage still does.
                failed += 1
                if exc.code not in TRANSIENT_GITHUB or failed >= MAX_FAILED_TICKS:
                    raise
                last = {"error": f"{exc.code}: {exc.message}", "failed_ticks": failed,
                        "states": {r["task_id"]: r["state"] for r in self.tasks()}, "launched": [],
                        "blockers": self.blockers()}
            ticks += 1
            if on_tick is not None:
                on_tick(ticks, last)
            if self.done() or (max_ticks is not None and ticks >= max_ticks):
                break
            sleep(interval)
        last["ticks"] = ticks
        last["done"] = self.done()
        return last
