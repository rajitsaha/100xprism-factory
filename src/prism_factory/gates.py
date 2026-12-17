"""EXEC-01 gates: review, CI repair, merge, regression, pause, cancel.

The controller merges only when the EXEC-03 merge decision allows it (see
``merge.py``); otherwise a human merges. It publishes only a locally checked head, keeps
independent-review evidence (bound to the exact PR head) separate from CI
evidence (bound to the exact merge candidate), schedules at most one fix per
new failed check within the plan's fix budget, and marks a task ``verified``
only after observing the merge of the approved head into the intended
target and passing regression on the resulting merged SHA. Only ``verified``
tasks unlock dependents.

States: queued → running → reviewing ⇄ waiting_ci → awaiting_human_merge →
merged_waiting_regression → verified, plus blocked, paused, cancelled.

A task becomes ``verified`` only when every acceptance check its approved
requirements name has passing evidence: a worker's local check or an owner's
recorded acceptance (``record_acceptance``). A ``human_review`` check counts
only an owner's recorded acceptance, never a worker's self-reported result,
on the approved head or the merged SHA, recorded under a plan revision whose
contract for the task equals the approved one (``plan.contract_floor``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import worktrees
from .errors import Conflict, FactoryError, NotFound
from .github import marker
from .merge import MODES, ChangedFile, Observation, clean_text, decide
from .plan import contract_floor, load_revision, task_acceptance_checks
from .redact import redact_text
from .store import Store, begin_action, finish_action, utcnow


FENCE_RUN = re.compile(r"~{3,}|`{3,}")
FAILED_CONCLUSIONS = ("failure", "timed_out", "startup_failure", "action_required")


def clean_log(text: str) -> str:
    """A CI log made safe for a brief: secrets redacted, control characters and fences removed.

    Every run of three or more tildes or backticks is cut to two, so no line of the log can open
    or close a Markdown fence, however long the run (a plain replace of ``~~~~`` turns ``~~~~~``
    back into ``~~~~``).
    """
    text = "".join(ch for ch in redact_text(text) if ch in "\n\t" or ch.isprintable())
    return FENCE_RUN.sub(lambda m: m.group(0)[:2], text)

ACTIVE_GATES = ("reviewing", "waiting_ci", "awaiting_human_merge", "merged_waiting_regression")
PAUSABLE = ("queued", "running", "reviewing", "waiting_ci", "awaiting_human_merge", "merged_waiting_regression",
            "blocked")
TERMINAL = ("verified", "cancelled")
DEFAULT_CONFLICT_BUDGET = 5  # automatic merge-conflict resolutions per task
# Merge failures worth another try on the next tick rather than a hand-off to the owner.
_RETRYABLE_MERGE = ("timed out", "timeout", "base branch was modified", "tls handshake", "connection reset",
                    "502", "503", "504")


def _retryable_merge_error(exc: FactoryError) -> bool:
    return exc.code == "github_timeout" or any(t in str(exc.message).lower() for t in _RETRYABLE_MERGE)
PASSING = ("success", "neutral")


def _ts(value: str | None):
    """Parse an ISO-8601 timestamp into an aware datetime (None if missing/invalid)."""
    import datetime as _dt

    if not value:
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_dt.timezone.utc)


def _group_status(group) -> str:
    """fail if any completed run failed; pending if none or any incomplete; else pass."""
    if any(r.status == "completed" and r.conclusion not in PASSING for r in group):
        return "fail"
    if not group or any(r.status != "completed" for r in group):
        return "pending"
    return "pass"


def _human_checks(doc: dict) -> set[str]:
    """IDs of the plan's ``human_review`` checks: only an owner's recorded acceptance counts for them."""
    return {c["id"] for c in doc.get("checks", []) if c.get("kind") == "human_review"}


class Gates:
    def __init__(self, store: Store, gh, runner, *, repo: str, root: Path, lock):
        self.store = store
        self.gh = gh
        self.runner = runner
        self.repo = repo
        self.root = Path(root)
        self.lock = lock
        self.repo_id = runner.repo_id
        self.clock = runner.clock

    # ------------------------------------------------------------ helpers

    def task(self, task_id: str):
        row = self.store.conn.execute(
            "SELECT t.*, e.epic_id, e.approved_revision, e.status AS epic_status FROM tasks t"
            " JOIN epics e ON e.id = t.epic_pk WHERE t.repo_id = ? AND t.task_id = ?",
            (self.repo_id, task_id)).fetchone()
        if row is None:
            raise NotFound("not_found", f"{task_id} does not exist in {self.repo}.", item_id=task_id)
        return row

    def doc(self, task):
        return load_revision(self.store, self.repo, task["epic_id"], int(task["approved_revision"]))

    def policy(self, task) -> dict:
        return self.doc(task)["policy"]

    def current_attempt(self, task):
        return self.store.conn.execute(
            "SELECT * FROM attempts WHERE task_pk = ? ORDER BY number DESC LIMIT 1", (task["id"],)).fetchone()

    def _transition(self, conn, task, to: str, reason: str, **fields) -> None:
        sets = ["state = ?", "state_changed_at = ?"]
        args: list = [to, self.clock()]
        for key, value in fields.items():
            sets.append(f"{key} = ?")
            args.append(value)
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", (*args, task["id"]))  # nosec B608
        Store.append_event(conn, "task.state", repo_id=self.repo_id, entity_type="task", entity_id=task["task_id"],
                           payload={"from": task["state"], "to": to, "reason": reason,
                                    **{k: v for k, v in fields.items() if k != "state_changed_at"}})

    def transition(self, task, to: str, reason: str, **fields) -> None:
        with self.store.transaction() as conn:
            self._transition(conn, task, to, reason, **fields)

    def block(self, task, reason: str, *, decision: str, action: str, owner: str | None = None) -> dict:
        owner = owner or self.doc(task)["owner"]
        self.transition(task, "blocked", reason, blocked_reason=reason, blocked_decision=decision,
                        blocked_action=action, blocked_owner=owner)
        return {"task_id": task["task_id"], "state": "blocked", "reason": reason, "action": action}

    def _evidence(self, conn, task, *, kind: str, check_id: str | None, result: str, sha: str | None, sha_kind: str,
                  source: str, url: str | None = None, detail: dict | None = None) -> None:
        attempt = self.current_attempt(task)
        conn.execute(
            "INSERT INTO evidence (task_pk, attempt_id, kind, check_id, result, sha, sha_kind, url, source, revision,"
            " detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task["id"], attempt["id"] if attempt else None, kind, check_id, result, sha, sha_kind, url, source,
             task["approved_revision"], json.dumps(detail or {}, sort_keys=True), self.clock()))

    def _observe_github_checks(self, task, pr_number: int, runs) -> None:
        """Store GitHub's job status independently of gate decisions and model usage."""
        if not runs:
            return
        observed = self.clock()
        with self.store.transaction() as conn:
            changed = 0
            for run in runs:
                if not run.run_id:
                    continue
                changed += conn.execute(
                    "INSERT INTO github_check_runs (task_pk, run_id, pr_number, name, sha, status,"
                    " conclusion, url, started_at, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (task_pk, run_id) DO UPDATE SET status = excluded.status,"
                    " conclusion = excluded.conclusion, started_at = excluded.started_at,"
                    " observed_at = excluded.observed_at"
                    " WHERE github_check_runs.status <> excluded.status"
                    " OR COALESCE(github_check_runs.conclusion, '') <> COALESCE(excluded.conclusion, '')"
                    " OR COALESCE(github_check_runs.started_at, '') <> COALESCE(excluded.started_at, '')",
                    (task["id"], run.run_id, pr_number, run.name, run.head_sha, run.status,
                     run.conclusion, run.url, run.started_at, observed)).rowcount
            if changed:
                Store.append_event(conn, "task.github_checks_updated", repo_id=self.repo_id,
                                   entity_type="task", entity_id=task["task_id"],
                                   payload={"pr": pr_number, "changed": changed})

    def _has_evidence(self, task, *, kind: str, sha: str, result: str = "pass") -> bool:
        return self.store.conn.execute(
            "SELECT 1 FROM evidence WHERE task_pk = ? AND kind = ? AND sha = ? AND result = ?",
            (task["id"], kind, sha, result)).fetchone() is not None

    def _floor(self, task) -> int:
        if "epic_id" not in task.keys():  # a bare tasks row: load the epic's approved revision
            task = self.task(task["task_id"])
        return contract_floor(self.store, self.repo, task["epic_id"], task["task_id"], int(task["approved_revision"]))

    def _review_row(self, task, head: str):
        """The latest live independent review of ``head`` under the task's current contract.

        A review recorded under a revision older than the contract floor judged the
        work against different requirements, so it never counts, even when the PR
        head is unchanged (e.g. a fix attempt that added no commit after a plan revision).
        """
        return self.store.conn.execute(
            "SELECT result, detail FROM evidence WHERE task_pk = ? AND kind = 'review' AND sha = ?"
            " AND result != 'stale' AND revision >= ? ORDER BY id DESC LIMIT 1",
            (task["id"], head, self._floor(task))).fetchone()

    def _task_base(self, attempt) -> str:
        """The commit the task's work started from: its worktree's original base, whatever attempt runs now."""
        row = self.store.conn.execute("SELECT base_sha FROM worktrees WHERE id = ?", (attempt["worktree_id"],)).fetchone()
        return row["base_sha"] if row is not None and row["base_sha"] else attempt["base_sha"]

    def _review_result(self, task, head: str) -> str | None:
        row = self._review_row(task, head)
        return row["result"] if row else None

    def _stale(self, conn, task, *, kind: str, sha: str | None) -> None:
        if sha:
            conn.execute("UPDATE evidence SET result = 'stale' WHERE task_pk = ? AND kind = ? AND sha = ?"
                         " AND result != 'stale'", (task["id"], kind, sha))

    # ------------------------------------------------------------ acceptance

    def acceptance(self, task) -> dict:
        """Which of the task's approved acceptance checks have current passing evidence."""
        doc = self.doc(task)
        catalog = task_acceptance_checks(doc, task["task_id"])
        floor = self._floor(task)
        shas = [s for s in (task["approved_head_sha"], task["merge_sha"]) if s]
        passed, missing = [], []
        for check in catalog:
            row = None
            if shas and self._owner_failed(task, check["id"], floor, shas):
                missing.append(check["id"])  # an owner's latest "fail" stands, whatever a worker claims later
                continue
            # A human_review check is satisfied only by an owner's recorded acceptance; a
            # worker listing its ID in a handoff (local_check evidence) never self-certifies it.
            kinds = ("acceptance",) if check.get("kind") == "human_review" else ("local_check", "acceptance")
            if shas:
                row = self.store.conn.execute(
                    "SELECT result FROM evidence WHERE task_pk = ? AND check_id = ? AND kind IN (%s)"
                    " AND revision >= ? AND sha IN (%s) ORDER BY id DESC LIMIT 1"
                    % (",".join("?" * len(kinds)), ",".join("?" * len(shas))),  # nosec B608
                    (task["id"], check["id"], *kinds, floor, *shas)).fetchone()
            (passed if row is not None and row["result"] == "pass" else missing).append(check["id"])
        return {"required": [c["id"] for c in catalog], "passed": passed, "missing": missing, "floor": floor}

    def _owner_failed(self, task, check_id: str, floor: int, shas: list[str]) -> bool:
        """Whether the owner's latest acceptance result for this check on these SHAs is a fail."""
        row = self.store.conn.execute(
            "SELECT result FROM evidence WHERE task_pk = ? AND check_id = ? AND kind = 'acceptance'"
            " AND result != 'stale' AND revision >= ? AND sha IN (%s) ORDER BY id DESC LIMIT 1"
            % ",".join("?" * len(shas)),  # nosec B608
            (task["id"], check_id, floor, *shas)).fetchone()
        return row is not None and row["result"] == "fail"

    def record_acceptance(self, task_id: str, check_id: str, *, owner: str, result: str = "pass",
                          sha: str | None = None, url: str | None = None, note: str | None = None) -> dict:
        """Record an owner's acceptance result for one approved check (e.g. a ``human_review``)."""
        self.lock.require()
        if result not in ("pass", "fail"):
            raise Conflict("invalid_result", "Acceptance result must be pass or fail.")
        task = self.task(task_id)
        if task["state"] == "cancelled":
            raise Conflict("task_cancelled", f"{task_id} is cancelled.")
        catalog = {c["id"]: c for c in task_acceptance_checks(self.doc(task), task_id)}
        if check_id not in catalog:
            raise Conflict("unknown_acceptance_check", f"{check_id!r} is not an approved acceptance check for "
                           f"{task_id} (expected one of: {', '.join(sorted(catalog)) or 'none'}).",
                           checks=sorted(catalog))
        current = [s for s in (task["merge_sha"], task["approved_head_sha"], task["pr_head_sha"]) if s]
        sha = sha or (current[0] if current else None)
        if not sha:
            raise Conflict("nothing_to_accept", f"{task_id} has no published head to accept yet.")
        if sha not in current:
            raise Conflict("sha_not_current", f"{sha[:12]} is not {task_id}'s merged SHA or current head.")
        with self.store.transaction() as conn:
            self._evidence(conn, task, kind="acceptance", check_id=check_id, result=result, sha=sha,
                           sha_kind="merged" if sha == task["merge_sha"] else "head", source=f"owner:{owner}", url=url,
                           detail={"check_kind": catalog[check_id]["kind"], "note": note})
            Store.append_event(conn, "task.acceptance_recorded", repo_id=self.repo_id, entity_type="task",
                               entity_id=task_id, payload={"check_id": check_id, "result": result, "sha": sha,
                                                           "owner": owner, "revision": task["approved_revision"]})
        return {"task_id": task_id, "state": task["state"], "check_id": check_id, "result": result, "sha": sha,
                "acceptance": self.acceptance(self.task(task_id))}

    # ------------------------------------------------------------ publish

    def publish(self, task_id: str) -> dict:
        """Push the attempt's locally checked head and open (or update) the task PR."""
        self.lock.require()
        task = self.task(task_id)
        attempt = self.current_attempt(task)
        # Compare with the task's original base, not the attempt's: a retry starts from its predecessor's
        # last accepted head, which may never have been published (#108).
        if attempt is None or not attempt["head_sha"] or attempt["head_sha"] == self._task_base(attempt):
            raise Conflict("nothing_to_publish", f"{task_id} has no new commit to publish.")
        head = attempt["head_sha"]
        worker_ok = self.store.conn.execute(
            "SELECT 1 FROM handoffs h JOIN invocations i ON i.id = h.invocation_id WHERE h.attempt_id = ?"
            " AND i.role = 'worker' AND h.result = 'success' AND h.sha = ?", (attempt["id"], head)).fetchone()
        doc = self.doc(task)
        human = _human_checks(doc)  # the owner's to record; a worker's word on them is not a local check (#123)
        checks = [r for r in self.store.conn.execute(
            "SELECT check_id, result FROM evidence WHERE task_pk = ? AND kind = 'local_check' AND sha = ?",
            (task["id"], head)) if r["check_id"] not in human]
        # A task whose acceptance checks are all human_review has nothing a worker can check locally.
        needs_local = any(c["id"] not in human for c in task_acceptance_checks(doc, task_id))
        if not worker_ok or (needs_local and not checks) or any(r["result"] != "pass" for r in checks):
            raise Conflict("head_not_locally_checked", f"{head[:12]} has no passing local checks from a successful "
                           "worker handoff; Factory publishes only locally checked heads.")
        if self.runner.providers.max_rounds and self._review_result(task, head) != "pass":
            raise Conflict("pair_review_required", "Pair-loop requires approval of this head before publication.")
        branch = self.store.conn.execute("SELECT branch FROM worktrees WHERE id = ?",
                                         (attempt["worktree_id"],)).fetchone()["branch"]
        self.gh.push_branch(root=self.root, sha=head, branch=branch)
        if task["pr_number"]:
            pr = self.gh.get_pr(task["pr_number"])
        else:
            op_key = f"{self.repo}#{task_id}:pr"
            action = begin_action(self.store, repo_id=self.repo_id, op_key=op_key, kind="task_pr", target=task_id)
            pr = None
            if action["status"] == "done" and action["remote_id"]:
                pr = self.gh.get_pr(int(action["remote_id"]))
            elif action["prior_attempt"]:
                found = self.gh.find_pr_by_head(branch)
                if found is not None and not found.cross_repository and found.author == self.gh.viewer():
                    pr = found
            if pr is None:
                spec = next(t for t in doc["tasks"] if t["id"] == task_id)
                closes = f"Closes #{task['issue_number']}\n\n" if task["issue_number"] else ""
                body = (f"{closes}Factory task **{task_id}** · {spec['title']}\n\n"
                        f"Epic {task['epic_id']} · plan revision {task['approved_revision']} · "
                        f"requirements {', '.join(spec['requirement_ids'])}\n\n"
                        "Factory merges only after independent review, the local check, and CI pass on this exact "
                        "head and merge candidate, and only when its merge decision allows it. Otherwise a human "
                        "merges.\n\n" + marker(op_key))
                pr = self.gh.create_pr(base=doc["target_branch"], head=branch,
                                       title=f"{task_id}: {spec['title']}"[:250], body=body)
            with self.store.transaction() as conn:
                finish_action(conn, op_key, status="done", remote_id=str(pr.number), remote_url=pr.url)
        previous = task["pr_head_sha"]
        with self.store.transaction() as conn:
            if previous and previous != head:
                self._stale(conn, task, kind="review", sha=previous)
            if task["candidate_sha"]:
                self._stale(conn, task, kind="ci", sha=task["candidate_sha"])
            conn.execute("UPDATE tasks SET pr_number = ?, pr_url = ?, pr_head_sha = ?, candidate_sha = NULL,"
                         " approved_head_sha = NULL WHERE id = ?", (pr.number, pr.url, head, task["id"]))
            Store.append_event(conn, "task.pr_published", repo_id=self.repo_id, entity_type="task", entity_id=task_id,
                               payload={"pr": pr.number, "head": head, "url": pr.url})
        return {"task_id": task_id, "pr": pr.number, "head": head, "url": pr.url}

    # ------------------------------------------------------------ fixes

    def schedule_fix(self, task, *, reason: str, notes: str, authorized_by: str | None = None,
                     local_head: str | None = None, activity: str | None = None) -> dict:
        """End the current attempt and launch a fix attempt on the same worktree.

        A merge conflict comes from other merges into the target, not from the task's own work, so it
        draws on ``conflict_budget`` (resolutions per task) instead of ``fix_budget``.
        """
        policy = self.policy(task)
        conflict = reason == "merge_conflict"
        if authorized_by is None and conflict:
            used = self.store.conn.execute(
                "SELECT COUNT(*) FROM ci_failures WHERE task_pk = ? AND check_name = 'merge_conflict'",
                (task["id"],)).fetchone()[0]
            if used > int(policy.get("conflict_budget", DEFAULT_CONFLICT_BUDGET)):
                return self.block(task, "conflict_budget_exhausted", decision=reason,
                                  action=f"Owner authorizes a retry (`task retry {task['task_id']}`) or cancels "
                                         "the task.")
        elif authorized_by is None and task["fix_attempts"] >= policy["fix_budget"]:
            return self.block(task, "fix_budget_exhausted", decision=reason,
                              action=f"Owner authorizes a retry (`task retry {task['task_id']}`) or cancels the task.")
        # Before anything changes: a refused login must not spend the budget or drop these notes.
        self.runner.preflight()
        attempt = self.current_attempt(task)
        if attempt is not None and attempt["status"] == "active":
            self.runner.end_attempt(attempt["id"], status="superseded", outcome=reason)
        if task["pr_head_sha"] and not local_head:
            self._sync_worktree(task, task["pr_head_sha"])
        with self.store.transaction() as conn:
            conn.execute("UPDATE tasks SET fix_attempts = fix_attempts + ? WHERE id = ?",
                         (0 if authorized_by or conflict else 1, task["id"]))
            Store.append_event(conn, "task.fix_scheduled", repo_id=self.repo_id, entity_type="task",
                               entity_id=task["task_id"], payload={"reason": reason, "authorized_by": authorized_by})
        task = self.task(task["task_id"])
        new = self.runner.start_attempt(task["task_id"], reuse_worktree=True, allow_states=(task["state"],),
                                        base_sha=local_head or task["pr_head_sha"])
        activity = activity or {"review_changes_requested": "review_fix", "ci_failed": "test_fix",
                                "local_checks_failed": "test_fix"}.get(reason)
        self.runner.launch(new["id"], "worker", notes=notes, activity=activity)
        return {"task_id": task["task_id"], "state": "running", "attempt": new["number"], "reason": reason}

    def _sync_worktree(self, task, sha: str) -> None:
        """Make the task branch match the PR head before a fix (e.g. after an outside push)."""
        wt = self.store.conn.execute(
            "SELECT * FROM worktrees WHERE task_pk = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
            (task["id"],)).fetchone()
        if wt is None:
            return
        if wt["head_sha"] == sha:
            return
        if worktrees.git(self.root, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0:
            # An outside push: fetch it into the trusted main repo first.
            worktrees.git(self.root, "fetch", "--quiet", "origin", wt["branch"])
        if worktrees.is_dirty(Path(wt["path"]), main_root=self.root):
            raise Conflict("worktree_dirty", f"{wt['path']} has uncommitted changes; cannot move it to {sha[:12]}.")
        worktrees.reset_to(Path(wt["path"]), sha, main_root=self.root)  # sandboxed; the clone borrows main's objects
        with self.store.transaction() as conn:
            conn.execute("UPDATE worktrees SET head_sha = ? WHERE id = ?", (sha, wt["id"]))

    # ------------------------------------------------------------ observe

    def evaluate(self, task_id: str) -> dict:
        """One idempotent observation step for a task with a PR."""
        task = self.task(task_id)
        if task["state"] not in ACTIVE_GATES or not task["pr_number"] or task["pause_requested_at"]:
            return {"task_id": task_id, "state": task["state"]}
        doc = self.doc(task)
        pr = self.gh.get_pr(task["pr_number"])
        if pr.repo != self.repo:
            return self.block(task, "wrong_repo", decision=f"PR #{pr.number} is in {pr.repo}",
                              action="Close the PR and let Factory publish to the plan's repo.")
        if pr.state == "MERGED" or task["state"] == "merged_waiting_regression":
            return self._after_merge(task, pr, doc)
        if pr.state == "CLOSED":
            return self.block(task, "pr_closed", decision="human_declined",
                              action="Reopen the PR or authorize a retry; closing is a denied approval.")
        if pr.base != doc["target_branch"]:
            return self.block(task, "wrong_base", decision=f"PR targets {pr.base}, plan targets {doc['target_branch']}",
                              action=f"Change the PR base back to {doc['target_branch']}.")
        if pr.review_decision == "CHANGES_REQUESTED":
            return self.block(task, "human_changes_requested", decision="human_declined",
                              action="Address the human review, then authorize a retry.")
        # A changed head invalidates review; CI must run on the new candidate.
        if pr.head_sha != task["pr_head_sha"]:
            with self.store.transaction() as conn:
                self._stale(conn, task, kind="review", sha=task["pr_head_sha"])
                self._stale(conn, task, kind="ci", sha=task["candidate_sha"])
                conn.execute("UPDATE tasks SET pr_head_sha = ?, candidate_sha = NULL, candidate_since = NULL,"
                             " approved_head_sha = NULL WHERE id = ?", (pr.head_sha, task["id"]))
                self._transition(conn, task, "reviewing", "pr_head_changed")
            task = self.task(task_id)
        if pr.mergeable == "CONFLICTING":
            # GitHub builds no merge candidate (and runs no CI) for a conflicted PR.
            return self._conflict(task, pr, doc)
        # Only a candidate built from the head observed above is evidence for it.
        candidate, runs = self.gh.candidate_checks(pr.number, head_sha=pr.head_sha)
        self._observe_github_checks(task, pr.number, runs)
        if candidate != task["candidate_sha"]:
            with self.store.transaction() as conn:
                self._stale(conn, task, kind="ci", sha=task["candidate_sha"])
                # Same head, new candidate (the base moved): only runs that start
                # after Factory saw the new candidate are evidence for it. Only the
                # very first candidate observed for a head accepts earlier runs; a
                # head change is the only thing that clears ``candidate_since``.
                first = task["candidate_sha"] is None and task["candidate_since"] is None
                since = None if first else self.clock()
                conn.execute("UPDATE tasks SET candidate_sha = ?, candidate_since = ?, approved_head_sha = NULL"
                             " WHERE id = ?", (candidate, since, task["id"]))
                if task["candidate_sha"]:
                    Store.append_event(conn, "task.candidate_changed", repo_id=self.repo_id, entity_type="task",
                                       entity_id=task_id, payload={"from": task["candidate_sha"], "to": candidate})
            task = self.task(task_id)
        review = self._review_result(task, pr.head_sha)
        if review == "fail":
            return self.schedule_fix(task, reason="review_changes_requested",
                                     notes=self._review_notes(task, pr.head_sha))
        ci = self._ci(task, candidate, runs, doc["policy"]["required_checks"], app=doc["policy"].get("check_app"),
                      head=pr.head_sha)
        if ci["status"] == "fail":
            new = ci["new_failures"]
            if not new:
                return {"task_id": task_id, "state": task["state"], "ci": "fail", "note": "duplicate failure ignored"}
            return self.schedule_fix(task, reason="ci_failed", notes=self._ci_notes(
                new, candidate=candidate, target=doc["target_branch"]))
        if review is None:
            if task["state"] != "reviewing":
                self.transition(task, "reviewing", "review_required")
            return {"task_id": task_id, "state": "reviewing", "ci": ci["status"], "next_action": "launch_reviewer"}
        if ci["status"] == "pending":
            if task["state"] != "waiting_ci":
                self.transition(task, "waiting_ci", "candidate_ci_pending")
            return {"task_id": task_id, "state": "waiting_ci", "candidate": candidate}
        if task["state"] != "awaiting_human_merge" or task["approved_head_sha"] != pr.head_sha:
            with self.store.transaction() as conn:
                # The approval binds the head and the candidate (``candidate_sha``) its CI passed on.
                conn.execute("UPDATE tasks SET approved_head_sha = ? WHERE id = ?", (pr.head_sha, task["id"]))
                self._transition(conn, task, "awaiting_human_merge", "review_and_ci_passed",
                                 approved_head_sha=pr.head_sha, candidate_sha=candidate)
        return {"task_id": task_id, "state": "awaiting_human_merge", "head": pr.head_sha, "candidate": candidate}

    # ------------------------------------------------------------ EXEC-03 merge decision

    def _merge_key(self, task_id: str, head: str) -> str:
        return f"{self.repo}#{task_id}:merge:{head}"

    def merge_mode(self, task) -> str:
        mode = task["merge_mode"] if "merge_mode" in task.keys() else None
        return mode or self.policy(task).get("merge", "human")

    def set_merge_mode(self, task_id: str, mode: str | None, *, owner: str) -> dict:
        """The owner's per-task merge mode; ``None`` follows the plan policy again."""
        self.lock.require()
        if mode is not None and mode not in MODES:
            raise Conflict("invalid_merge_mode", f"Merge mode must be one of {', '.join(MODES)} or policy.")
        task = self.task(task_id)
        if task["state"] in TERMINAL:
            raise Conflict("task_finished", f"{task_id} is {task['state']}; its merge mode no longer applies.")
        with self.store.transaction() as conn:
            conn.execute("UPDATE tasks SET merge_mode = ? WHERE id = ?", (mode, task["id"]))
            # A new owner decision allows another try at a head GitHub refused to merge.
            conn.execute("DELETE FROM external_actions WHERE kind = 'task_merge' AND target = ? AND status = 'failed'"
                         " AND repo_id = ?", (task_id, self.repo_id))
            Store.append_event(conn, "task.merge_mode", repo_id=self.repo_id, entity_type="task", entity_id=task_id,
                               payload={"from": task["merge_mode"], "to": mode, "owner": owner})
        task = self.task(task_id)
        return {"task_id": task_id, "merge_mode": mode or "policy", "effective": self.merge_mode(task)}

    def observe_merge(self, task, pr) -> Observation:
        doc = self.doc(task)
        head = pr.head_sha
        review = self.store.conn.execute(
            "SELECT detail FROM evidence WHERE task_pk = ? AND kind = 'review' AND sha = ? AND result = 'pass'"
            " ORDER BY id DESC LIMIT 1", (task["id"], head)).fetchone()
        detail = json.loads(review["detail"]) if review and review["detail"] else {}
        spec = next((t for t in doc["tasks"] if t["id"] == task["task_id"]), {})
        kinds = {c["id"]: c.get("kind") for c in doc.get("checks", [])}
        wanted = {c for r in doc.get("requirements", []) if r["id"] in spec.get("requirement_ids", [])
                  for c in r.get("acceptance_check_ids", []) if kinds.get(c) == "human_review"}
        attested = {r["check_id"] for r in self.store.conn.execute(
            "SELECT check_id FROM evidence WHERE task_pk = ? AND kind = 'acceptance' AND result = 'pass' AND sha = ?"
            " AND revision = ?", (task["id"], head, task["approved_revision"])).fetchall()}
        ci = self.store.conn.execute(
            "SELECT COUNT(DISTINCT check_id) AS n FROM evidence WHERE task_pk = ? AND kind = 'ci' AND sha = ?"
            " AND result = 'pass'", (task["id"], task["candidate_sha"])).fetchone()["n"]
        # Conflict resolutions come from other merges, so they are not churn in the task's own work.
        attempts = self.store.conn.execute(
            "SELECT COUNT(*) AS n FROM attempts WHERE task_pk = ? AND COALESCE(outcome, '') != 'merge_conflict'",
            (task["id"],)).fetchone()["n"]
        mode = self.merge_mode(task)
        files = [ChangedFile(*f) for f in self.gh.pr_files(pr.number)] if mode != "human" else []
        return Observation(
            mode=mode, mergeable=pr.mergeable, human_changes_requested=pr.review_decision == "CHANGES_REQUESTED",
            findings=detail.get("findings") or [], merge_risk=detail.get("merge_risk"),
            merge_reason=detail.get("merge_reason"), human_review_checks=sorted(wanted - attested), files=files,
            planned_paths=spec.get("paths") or [], sensitive_extra=doc["policy"].get("merge_sensitive_paths") or [],
            fix_attempts=int(task["fix_attempts"] or 0), attempts=int(attempts), ci_checks=int(ci))

    def merge_step(self, task_id: str, *, allow_merge: bool = True) -> dict | None:
        """Decide who merges an approved head and, when Factory may, merge it.

        Returns None when there is nothing to decide yet.
        """
        task = self.task(task_id)
        if task["state"] != "awaiting_human_merge" or task["pause_requested_at"] or not task["pr_number"] \
                or task["epic_status"] != "approved":
            return None  # a pending plan revision (status draft) holds every merge decision
        head = task["approved_head_sha"]
        if self.merge_mode(task) == "human":
            return {"task_id": task_id, "outcome": "human", "reasons": ["merge mode is human"], "quiet": True}
        doc = self.doc(task)
        pr = self.gh.get_pr(task["pr_number"])
        if pr.state != "OPEN" or pr.head_sha != head or pr.base != doc["target_branch"] or pr.repo != self.repo:
            return None  # evaluate() handles the merge, the close, a new head, or a changed base next tick
        decision = decide(self.observe_merge(task, pr))
        if decision.outcome == "wait":
            return None
        if decision.outcome == "merge" and not allow_merge:
            return {"task_id": task_id, "outcome": "queued", "reasons": ["another PR merged this tick"]}
        if decision.outcome == "merge" and not self.gh.candidate_is_current(
                pr.number, task["candidate_sha"], doc["target_branch"]):
            return None  # the target moved after CI ran; evaluate() picks up the new candidate and reruns CI
        if decision.outcome == "merge":
            key = self._merge_key(task_id, head)
            action = begin_action(self.store, repo_id=self.repo_id, op_key=key, kind="task_merge", target=task_id,
                                  detail={"head": head, "pr": pr.number})
            if action["status"] == "failed":
                refusal = json.loads(action["detail"] or "{}").get("refusal") or "unknown error"
                decision.outcome = "human"
                decision.reasons = [f"GitHub refused the merge: {refusal}"]
            elif action["status"] != "done":
                try:
                    self.gh.merge_pr(pr.number, head_sha=head)
                except FactoryError as exc:
                    if _retryable_merge_error(exc):
                        return None  # the action stays pending; the next tick re-reads the PR and tries again
                    lines = str(exc.message).strip().splitlines()
                    refusal = clean_text(lines[-1] if lines else "unknown error", limit=200)
                    with self.store.transaction() as conn:
                        finish_action(conn, key, status="failed")
                        conn.execute("UPDATE external_actions SET detail = ? WHERE op_key = ?",
                                     (json.dumps({"head": head, "pr": pr.number, "refusal": refusal}), key))
                    decision.outcome = "human"
                    decision.reasons = [f"GitHub refused the merge: {refusal}"]
                else:
                    with self.store.transaction() as conn:
                        finish_action(conn, key, status="done", remote_id=str(pr.number), remote_url=pr.url)
                        self._evidence(conn, task, kind="merge_decision", check_id="merge_decision", result="pass",
                                       sha=head, sha_kind="head", source="factory", url=pr.url,
                                       detail=decision.as_detail())
                        Store.append_event(conn, "task.merged_by_factory", repo_id=self.repo_id, entity_type="task",
                                           entity_id=task_id, payload={"pr": pr.number, "head": head,
                                                                       "mode": decision.mode, "admin": True})
            if decision.outcome == "merge":
                return {"task_id": task_id, "outcome": "merged", "pr": pr.number, "head": head, "reasons": []}
        fresh = self._record_human_decision(task, pr, decision)
        return {"task_id": task_id, "outcome": "human", "pr": pr.number, "reasons": decision.reasons, "fresh": fresh}

    def _record_human_decision(self, task, pr, decision) -> bool:
        """Record a decision to leave the merge to a human; True when it is new for this head."""
        detail = decision.as_detail()
        last = self.store.conn.execute(
            "SELECT detail FROM evidence WHERE task_pk = ? AND kind = 'merge_decision' AND sha = ?"
            " ORDER BY id DESC LIMIT 1", (task["id"], pr.head_sha)).fetchone()
        if last and json.loads(last["detail"]).get("reasons") == detail["reasons"]:
            return False
        with self.store.transaction() as conn:
            self._evidence(conn, task, kind="merge_decision", check_id="merge_decision", result="fail",
                           sha=pr.head_sha, sha_kind="head", source="factory", url=pr.url, detail=detail)
        key = f"{self.repo}#{task['task_id']}:merge-note:{pr.head_sha}"
        action = begin_action(self.store, repo_id=self.repo_id, op_key=key, kind="task_merge_note",
                              target=task["task_id"])
        if action["status"] == "done":
            return True
        tid = task["task_id"]
        if decision.signals.get("hard_gates"):
            hint = ("These hold in every merge mode. Resolve them (for a `human_review` check, record it with "
                    f"`100xprism-factory task accept {tid} --check <id> --owner <you>`), or merge it yourself.")
        else:
            hint = (f"Merge it yourself, or run `100xprism-factory task merge-mode {tid} auto` to let Factory merge "
                    "this head.")
        body = (f"Factory left **{tid}** for a human to merge (merge mode `{decision.mode}`):\n\n"
                + "\n".join(f"- {r}" for r in decision.reasons) + f"\n\n{hint}\n\n" + marker(key))
        try:
            self.gh.comment_pr(pr.number, body)
        except Exception:  # the decision is already recorded; the note is best effort
            return True
        with self.store.transaction() as conn:
            finish_action(conn, key, status="done")
        return True

    def _ci(self, task, candidate: str | None, runs, required: list[str], *, app: str | None = None,
            head: str | None = None) -> dict:
        """Status of the required checks for exactly ``candidate``.

        A run reported on the candidate SHA is bound to it exactly. A run
        reported on the PR head (``pull_request`` workflows) counts only if it
        started after Factory first saw this candidate for an unchanged head
        (``candidate_since``). With ``head`` given, runs on any other SHA are
        ignored.
        """
        since = _ts(task["candidate_since"]) if "candidate_since" in task.keys() else None
        by_name: dict[str, list] = {}
        for run in runs:
            if app and run.app != app:
                continue  # only the pinned producer counts
            on_candidate = bool(candidate) and run.head_sha == candidate
            if head and not on_candidate and run.head_sha != head:
                continue  # reported for some other commit
            started = _ts(run.started_at)
            if since and not on_candidate and (started is None or started < since):
                continue  # ran against an earlier candidate
            by_name.setdefault(run.name, []).append(run)
        names = required or sorted(by_name)
        if not names or not candidate:
            return {"status": "pending", "new_failures": []}
        failed, pending, passed = [], [], {}
        for name in names:
            group = by_name.get(name, [])
            status = _group_status(group)
            if status == "fail":  # any failed run of a required check fails the gate
                failed.extend(r for r in group if r.status == "completed" and r.conclusion not in PASSING)
            elif status == "pending":
                pending.append(name)
            else:
                passed[name] = max(group, key=lambda r: _ts(r.started_at) or _ts("1970-01-01T00:00:00Z"))
        if failed:
            new = []
            with self.store.transaction() as conn:
                for run in failed:
                    cur = conn.execute(
                        "INSERT INTO ci_failures (task_pk, check_name, sha, run_id, kind, action, created_at)"
                        " VALUES (?, ?, ?, ?, 'candidate', 'seen', ?) ON CONFLICT DO NOTHING",
                        (task["id"], run.name, candidate, run.run_id or run.url or "-", self.clock()))
                    if cur.rowcount:
                        new.append(run)
                        self._evidence(conn, task, kind="ci", check_id=run.name, result="fail", sha=candidate,
                                       sha_kind="candidate", source="github_checks", url=run.url,
                                       detail={"conclusion": run.conclusion})
            return {"status": "fail", "new_failures": new}
        if pending:
            return {"status": "pending", "new_failures": []}
        if not self._has_evidence(task, kind="ci", sha=candidate):
            with self.store.transaction() as conn:
                for name in names:
                    run = passed[name]
                    self._evidence(conn, task, kind="ci", check_id=name, result="pass", sha=candidate,
                                   sha_kind="candidate", source="github_checks", url=run.url,
                                   detail={"app": run.app, "started_at": run.started_at})
        return {"status": "pass", "new_failures": []}

    def _local_checks_failed(self, task, attempt) -> dict:
        """A worker handed off a head whose own checks fail: fix it (within budget), never park it."""
        doc = self.doc(task)
        target = doc["target_branch"]
        worktrees.git(self.root, "fetch", "--quiet", "origin", f"refs/heads/{target}")
        tip = worktrees.git(self.root, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.strip()
        human = _human_checks(doc)
        failing = [r["check_id"] for r in self.store.conn.execute(
            "SELECT check_id FROM evidence WHERE task_pk = ? AND kind = 'local_check' AND sha = ? AND result != 'pass'",
            (task["id"], attempt["head_sha"])) if r["check_id"] not in human]
        notes = (f"Your local checks failed on {attempt['head_sha'][:12]} ({', '.join(failing) or 'no passing checks'}). "
                 f"Merge `{tip}` (the current `{target}` tip; it is already in your clone's object store) so your work "
                 "builds on the latest target, fix the failures, run the tests again, and commit.")
        return self.schedule_fix(task, reason="local_checks_failed", notes=notes)

    def _conflict(self, task, pr, doc) -> dict:
        """Schedule one fix per (PR head, target tip) for a PR that conflicts with its target."""
        target = doc["target_branch"]
        tip = self._target_tip(target)
        with self.store.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO ci_failures (task_pk, check_name, sha, run_id, kind, action, created_at)"
                " VALUES (?, 'merge_conflict', ?, ?, 'candidate', 'seen', ?) ON CONFLICT DO NOTHING",
                (task["id"], pr.head_sha, tip, self.clock()))
            new = bool(cur.rowcount)
            if new:
                self._evidence(conn, task, kind="ci", check_id="merge_conflict", result="fail", sha=pr.head_sha,
                               sha_kind="head", source="github", url=pr.url, detail={"target_tip": tip})
        if not new:
            return {"task_id": task["task_id"], "state": task["state"], "note": "conflict already being fixed"}
        return self.schedule_fix(task, reason="merge_conflict", notes=self._conflict_notes(target, tip))

    def _target_tip(self, target: str) -> str:
        """Fetch the target branch into the shared object store and return its tip."""
        worktrees.git(self.root, "fetch", "--quiet", "origin", f"refs/heads/{target}")
        return worktrees.git(self.root, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.strip()

    @staticmethod
    def _conflict_notes(target: str, tip: str) -> str:
        return (f"Your PR conflicts with `{target}`. Merge `{tip}` (the current `{target}` tip; it is already in "
                "your clone's object store) into your branch with `git merge`, not a rebase. Resolve every conflict "
                "so that both your change and the target's change keep working, and leave no conflict markers. "
                "Then run the project's FULL test suite, not only the tests near your change, because the merge "
                "combines code that was never tested together. Fix anything the merge broke, commit the merge, and "
                "report every check you ran in `checks`. Factory publishes the new head only if those checks pass, "
                "and it gets a fresh independent review and CI.")

    def _ci_notes(self, failures, *, candidate: str | None = None, target: str | None = None) -> str:
        lines = ["Required CI failed on the merge candidate. Fix the cause, run the checks locally, commit, and "
                 "hand off again."]
        if candidate and target:
            tip = self._target_tip(target)
            lines.append(f"The candidate `{candidate[:12]}` is your head merged into the current `{target}`, so a "
                         f"failure can come from a change that landed on `{target}` after you started. To reproduce "
                         f"it, merge `{tip}` (the current `{target}` tip; it is already in your clone's object "
                         "store) into your branch. Your session cannot reach GitHub: the log excerpts below are "
                         "what Factory could read for you.")
        fetch = getattr(self.gh, "failed_log", None)
        for run in failures:
            lines.append(f"- `{run.name}`: {run.conclusion} ({run.url})")
            try:
                excerpt = fetch(run) if fetch else None
            except FactoryError:
                excerpt = None  # the log is a help, never a reason to hold the fix
            if excerpt:
                fence = "~~~~"
                lines += ["", f"  End of the `{run.name}` log:", "", fence, clean_log(excerpt), fence, ""]
        return "\n".join(lines)

    def _review_notes(self, task, head: str) -> str:
        row = self._review_row(task, head)
        findings = json.loads(row["detail"]).get("findings", []) if row else []
        lines = ["The independent reviewer requested changes on your last head. Address every finding:"]
        for f in findings:
            if isinstance(f, dict):
                lines.append(f"- [{f.get('severity', '?')}] {f.get('file', '')}: {f.get('message', '')}")
        return "\n".join(lines)

    def _after_merge(self, task, pr, doc) -> dict:
        task_id = task["task_id"]
        if task["state"] != "merged_waiting_regression":
            problems = []
            if pr.base != doc["target_branch"]:
                problems.append(f"merged into {pr.base}, not {doc['target_branch']}")
            if not task["approved_head_sha"] or pr.head_sha != task["approved_head_sha"]:
                problems.append("the merged head was not the reviewed head with passing candidate CI")
            elif self._review_result(task, pr.head_sha) != "pass" or \
                    not (task["candidate_sha"] and self._has_evidence(task, kind="ci", sha=task["candidate_sha"])):
                problems.append("review or candidate CI evidence is missing")
            elif not self._merged_matches_candidate(pr.merge_commit, task["candidate_sha"]):
                problems.append(f"the merged result does not match the approved candidate {task['candidate_sha'][:12]}"
                                " (the target moved after CI passed)")
            if not pr.merge_commit or not self.gh.commit_in_branch(pr.merge_commit, doc["target_branch"]):
                problems.append("the merge commit is not on the target branch")
            if problems:
                return self.block(task, "unverified_merge", decision="; ".join(problems),
                                  action="Investigate the merge; dependents and release stay held.")
            # Factory merged it if it set out to merge this head and GitHub names Factory's identity as the
            # merger, even when a timeout or crash left the action unfinished.
            tried = self.store.conn.execute("SELECT 1 FROM external_actions WHERE op_key = ?",
                                            (self._merge_key(task_id, pr.head_sha),)).fetchone() is not None
            merged_by_factory = tried and pr.merged_by == self.gh.viewer()
            with self.store.transaction() as conn:
                self._evidence(conn, task, kind="merge", check_id="factory_merge" if merged_by_factory else "human_merge",
                               result="pass", sha=pr.merge_commit,
                               sha_kind="merged", source="github", url=pr.url,
                               detail={"merged_by": pr.merged_by, "head": pr.head_sha})
                self._transition(conn, task, "merged_waiting_regression",
                                 "factory_merge_observed" if merged_by_factory else "human_merge_observed",
                                 merge_sha=pr.merge_commit)
            task = self.task(task_id)
        return self.check_regression(task)

    def _merged_matches_candidate(self, merged: str | None, candidate: str) -> bool:
        """The merge produced exactly the tree CI passed on (merge, squash, or rebase alike).

        If the target moved between the approval and the human merge (even
        between two polling ticks), the merged tree differs from the approved
        candidate's and the merge is not verified.
        """
        if not merged:
            return False
        got, want = self.gh.commit(merged), self.gh.commit(candidate)
        return got is not None and want is not None and got.tree == want.tree

    def check_regression(self, task) -> dict:
        merge_sha = task["merge_sha"]
        policy = self.policy(task)
        required = policy["regression_checks"]
        app = policy.get("check_app")
        groups: dict[str, list] = {}
        runs = self.gh.check_runs(merge_sha)
        if task["pr_number"]:
            self._observe_github_checks(task, task["pr_number"], runs)
        for r in runs:
            if not app or r.app == app:
                groups.setdefault(r.name, []).append(r)
        names = required or sorted(groups)
        statuses = {n: _group_status(groups.get(n, [])) for n in names}
        failed_names = [n for n in names if statuses[n] == "fail"]
        if not names or (not failed_names and any(s == "pending" for s in statuses.values())):
            return {"task_id": task["task_id"], "state": "merged_waiting_regression", "merge_sha": merge_sha}
        failed = [r for n in failed_names for r in groups[n]
                  if r.status == "completed" and r.conclusion not in PASSING]
        with self.store.transaction() as conn:
            for n in names:
                if statuses[n] == "pending":
                    continue
                run = (next(r for r in groups[n] if r in failed) if n in failed_names else groups[n][-1])
                self._evidence(conn, task, kind="regression", check_id=n,
                               result="fail" if n in failed_names else "pass", sha=merge_sha, sha_kind="merged",
                               source="github_checks", url=run.url)
        if failed:
            return self.block(task, "regression_failed", decision=", ".join(r.name for r in failed),
                              action=f"Fix forward or revert; re-run regression on {merge_sha[:12]} and authorize "
                                     "a retry. Dependents and release stay held.")
        acceptance = self.acceptance(task)
        if acceptance["missing"]:
            # Every approved acceptance check must pass; regression alone never verifies a task.
            out = self.block(task, "acceptance_incomplete",
                             decision="No passing evidence under the approved contract for: "
                                      + ", ".join(acceptance["missing"]),
                             action=f"Record each result (`task accept {task['task_id']} --check <id> --owner <you>`), then "
                                    f"authorize a retry (`task retry {task['task_id']}`). Dependents and release "
                                    "stay held.")
            return {**out, "acceptance": acceptance}
        attempt = self.current_attempt(task)
        if attempt is not None and attempt["status"] == "active":
            self.runner.end_attempt(attempt["id"], status="succeeded", outcome="verified")
        self._close_sessions(task)
        with self.store.transaction() as conn:
            self._transition(conn, task, "verified", "regression_passed", blocked_reason=None)
        return {"task_id": task["task_id"], "state": "verified", "merge_sha": merge_sha}

    def _close_sessions(self, task) -> None:
        for inv in self.store.conn.execute(
                "SELECT i.id FROM invocations i JOIN attempts a ON a.id = i.attempt_id WHERE a.task_pk = ?"
                " AND (i.status IN ('starting', 'running') OR i.cleanup_status = 'pending')", (task["id"],)).fetchall():
            self.runner.shutdown_invocation(inv["id"])

    # ------------------------------------------------------------ driver

    def advance(self, task_id: str) -> dict:
        """Take the next step this task's evidence allows."""
        self.lock.require()
        task = self.task(task_id)
        if task["pause_requested_at"] and task["state"] != "paused":
            return self.pause(task_id)
        if task["state"] in ("running", "reviewing"):
            for inv in self.store.conn.execute(
                    "SELECT i.id FROM invocations i JOIN attempts a ON a.id = i.attempt_id WHERE a.task_pk = ?"
                    " AND a.status = 'active' AND i.status = 'running'", (task["id"],)).fetchall():
                if self.runner.handoff_path(inv["id"]).is_file():
                    self.runner.accept_handoff(inv["id"])
            task = self.task(task_id)
        attempt = self.current_attempt(task)
        if task["state"] == "reviewing" and task["pr_number"] and (attempt is None or attempt["status"] != "active"):
            # No live attempt owns this review (e.g. after a pause). Observe the PR first, then
            # review whatever head it has now under a new attempt.
            out = self.evaluate(task_id)
            if out.get("next_action") != "launch_reviewer":
                return out
            return self.review_current_head(task_id)
        if task["state"] == "reviewing" and attempt is not None and attempt["status"] == "active":
            head = attempt["head_sha"]
            task_base = self._task_base(attempt)
            if not head or head == task_base:
                # Nothing to publish or review; without this the task would sit in reviewing forever.
                return self.block(task, "worker_made_no_change", decision="The worker reported success without "
                                  "changing the task's base; retry with notes or cancel the task.",
                                  action="retry_or_cancel")
            # Pair-loop: a fix round that answered review findings with no change. A head that merely
            # continues an unpublished, unreviewed predecessor is reviewed instead (#108).
            if (self.runner.providers.max_rounds and head == attempt["base_sha"] and head != task["pr_head_sha"]
                    and self._review_result(task, head) == "fail"):
                return self.block(task, "worker_made_no_change", decision=self._review_notes(task, head),
                                  action="retry_or_cancel")
            if head != task["pr_head_sha"]:  # a new head, or one a predecessor left unpublished (#108)
                try:
                    self.publish(task_id)
                except Conflict as exc:
                    if exc.code == "pair_review_required":
                        return self._pair_review(task, attempt, head)
                    if exc.code != "head_not_locally_checked":
                        raise
                    return self._local_checks_failed(task, attempt)
                task = self.task(task_id)
            if task["pr_head_sha"] == head and self._review_result(task, head) is None:
                return self._launch_review(task_id, attempt, head)
        if task["state"] in ACTIVE_GATES:
            return self.evaluate(task_id)
        return {"task_id": task_id, "state": task["state"]}

    def _pair_review(self, task, attempt, head):
        if self._review_result(task, head) != "fail":
            return self._launch_review(task["task_id"], attempt, head)
        notes = self._review_notes(task, head)
        rounds = self.store.conn.execute(
            "SELECT COUNT(*) FROM evidence WHERE task_pk = ? AND kind = 'review'"
            " AND result = 'fail' AND revision = ?",
            (task["id"], task["approved_revision"])).fetchone()[0]
        if rounds >= self.runner.providers.max_rounds:
            return self.block(task, "pair_round_limit", decision=notes, action="retry_or_cancel")
        return self.schedule_fix(task, reason="review_changes_requested", local_head=head, notes=notes)

    def _launch_review(self, task_id, attempt, head):
        reviewing = self.store.conn.execute(
            "SELECT 1 FROM invocations WHERE attempt_id = ? AND role = 'reviewer' AND status = 'running'",
            (attempt["id"],)).fetchone()
        if not reviewing:
            inv = self.runner.launch(attempt["id"], "reviewer", review_sha=head)
            return {"task_id": task_id, "state": "reviewing", "reviewer": inv["id"]}
        return {"task_id": task_id, "state": "reviewing", "next_action": "await_review"}

    def review_current_head(self, task_id: str) -> dict:
        """Start a new owned attempt that reviews the PR's current head.

        Used when a task needs review but no active attempt owns it (a pause ended the old
        one). The task clone is moved to the observed head first, and the reviewer is pinned
        to exactly that SHA; an old head is never reviewed or republished.
        """
        self.lock.require()
        task = self.task(task_id)
        head = task["pr_head_sha"]
        if task["state"] != "reviewing" or not head:
            raise Conflict("not_reviewing", f"{task_id} is {task['state']}; nothing to review.")
        self.runner.preflight()  # a refused login reserves nothing; a later tick retries
        self._sync_worktree(task, head)
        attempt = self.runner.start_attempt(task_id, reuse_worktree=True, base_sha=head, allow_states=("reviewing",))
        with self.store.transaction() as conn:
            conn.execute("UPDATE attempts SET head_sha = ?, next_action = 'launch_reviewer' WHERE id = ?",
                         (head, attempt["id"]))
            Store.append_event(conn, "task.review_resumed", repo_id=self.repo_id, entity_type="task",
                               entity_id=task_id, payload={"attempt": attempt["number"], "head": head})
        inv = self.runner.launch(attempt["id"], "reviewer", review_sha=head)
        return {"task_id": task_id, "state": "reviewing", "reviewer": inv["id"], "attempt": attempt["number"],
                "head": head}

    # ------------------------------------------------------------ owner actions

    def pause(self, task_id: str, *, owner: str | None = None) -> dict:
        self.lock.require()
        task = self.task(task_id)
        if task["state"] == "paused":
            return {"task_id": task_id, "state": "paused"}
        if task["state"] not in PAUSABLE:
            raise Conflict("not_pausable", f"{task_id} is {task['state']} and cannot be paused.")
        if not task["pause_requested_at"]:
            with self.store.transaction() as conn:
                conn.execute("UPDATE tasks SET pause_requested_at = ? WHERE id = ?", (self.clock(), task["id"]))
                Store.append_event(conn, "task.pause_requested", repo_id=self.repo_id, entity_type="task",
                                   entity_id=task_id, payload={"owner": owner, "state": task["state"]})
        for inv in self.store.conn.execute(
                "SELECT i.id FROM invocations i JOIN attempts a ON a.id = i.attempt_id WHERE a.task_pk = ?"
                " AND i.status = 'running'", (task["id"],)).fetchall():
            self.runner.read_checkpoint(inv["id"])  # save the latest checkpoint first
        attempt = self.current_attempt(task)
        if attempt is not None and attempt["status"] == "active":
            self.runner.end_attempt(attempt["id"], status="abandoned", outcome="paused")
        self._close_sessions(task)
        pending = self.store.conn.execute(
            "SELECT COUNT(*) FROM invocations i JOIN attempts a ON a.id = i.attempt_id WHERE a.task_pk = ?"
            " AND (i.status IN ('starting', 'running') OR i.cleanup_status = 'pending')", (task["id"],)).fetchone()[0]
        if pending:
            return {"task_id": task_id, "state": task["state"], "pause": "pending_session_exit"}
        task = self.task(task_id)
        self.transition(task, "paused", "owner_pause", paused_from=task["state"])
        return {"task_id": task_id, "state": "paused", "paused_from": task["state"]}

    def resume(self, task_id: str) -> dict:
        """Take a paused task back to where it was.

        Once the task has left ``paused`` the resume has happened. A follow-up step that then
        fails (a GitHub timeout, a refused login, a dirty clone, a reviewer that did not start)
        does not undo it: the result reports the failure as ``held`` and the controller's next
        advance retries that step, so a retried resume is never refused as ``not_paused``.
        """
        self.lock.require()
        task = self.task(task_id)
        if task["state"] != "paused":
            raise Conflict("not_paused", f"{task_id} is {task['state']}, not paused.")
        with self.store.transaction() as conn:
            conn.execute("UPDATE tasks SET pause_requested_at = NULL WHERE id = ?", (task["id"],))
        task = self.task(task_id)
        origin = task["paused_from"]
        if not task["pr_number"]:
            self.transition(task, "queued", "resumed_without_pr", paused_from=None)
            return {"task_id": task_id, "state": "queued"}
        doc = self.doc(task)
        pr = self.gh.get_pr(task["pr_number"])
        if pr.state == "MERGED":
            self.transition(task, "awaiting_human_merge" if task["approved_head_sha"] else "reviewing",
                            "resumed_after_merge", paused_from=None)
            return self._resumed_then(task_id, lambda: self._after_merge(self.task(task_id), pr, doc))
        if pr.state == "CLOSED":
            return self.block(task, "pr_closed", decision="human_declined", action="Reopen the PR or cancel the task.")
        if origin == "blocked":
            self.transition(task, "blocked", "resumed", paused_from=None)
            return {"task_id": task_id, "state": "blocked"}
        if origin in ("queued", "running") and pr.head_sha == task["pr_head_sha"] and not task["approved_head_sha"]:
            # Work was in flight with no gate passed: queue a fresh attempt on the current head.
            self.transition(task, "queued", "resumed", paused_from=None)
            return {"task_id": task_id, "state": "queued", "head": pr.head_sha}
        target = origin if origin in ACTIVE_GATES and origin != "merged_waiting_regression" else "reviewing"
        self.transition(task, target, "resumed", paused_from=None)

        def follow_up() -> dict:
            out = self.evaluate(task_id)
            if out.get("next_action") != "launch_reviewer":
                return out
            # The pause ended the attempt that owned the review: review the current head anew.
            try:
                return self.review_current_head(task_id)
            except FactoryError as exc:
                return {**out, **self._held(task_id, exc)}

        return self._resumed_then(task_id, follow_up)

    def _held(self, task_id: str, exc: FactoryError) -> dict:
        with self.store.transaction() as conn:
            Store.append_event(conn, "task.resume_follow_up_held", repo_id=self.repo_id, entity_type="task",
                               entity_id=task_id, payload={"code": exc.code, "message": exc.message})
        return {"task_id": task_id, "state": self.task(task_id)["state"], "resumed": True, "held": exc.code,
                "held_message": exc.message}

    def _resumed_then(self, task_id: str, step) -> dict:
        """Run a follow-up step after a committed resume; its failure is held, not raised."""
        try:
            return step()
        except FactoryError as exc:
            return self._held(task_id, exc)

    def cancel(self, task_id: str, *, reason: str, successor: str | None = None, owner: str | None = None) -> dict:
        self.lock.require()
        task = self.task(task_id)
        if task["state"] in TERMINAL:
            raise Conflict("not_cancellable", f"{task_id} is {task['state']}.")
        if successor:
            succ = self.store.conn.execute("SELECT * FROM tasks WHERE repo_id = ? AND task_id = ?",
                                           (self.repo_id, successor)).fetchone()
            if succ is None or succ["epic_pk"] != task["epic_pk"] or succ["task_id"] == task_id:
                raise Conflict("invalid_successor", f"{successor} is not a new task in {task['epic_id']}.")
            if task["removed_rev"] is None or succ["created_rev"] < task["removed_rev"]:
                raise Conflict("successor_not_in_revision", f"Save a plan revision that replaces {task_id} with "
                               f"{successor} (and its dependency edges) before cancelling with a successor.")
        attempt = self.current_attempt(task)
        if attempt is not None and attempt["status"] == "active":
            self.runner.end_attempt(attempt["id"], status="cancelled", outcome=reason)
        self._close_sessions(task)
        self.transition(task, "cancelled", "owner_cancel", cancel_reason=reason, successor_task_id=successor)
        return {"task_id": task_id, "state": "cancelled", "successor": successor}

    def authorize_retry(self, task_id: str, *, owner: str) -> dict:
        """Owner authorizes one more attempt for a blocked task."""
        self.lock.require()
        task = self.task(task_id)
        if task["state"] == "cancelled":
            raise Conflict("task_cancelled", f"{task_id} is cancelled; continue in a successor task.")
        if task["state"] != "blocked":
            raise Conflict("not_blocked", f"{task_id} is {task['state']}; only blocked tasks need authorization.")
        pr = None
        if not task["merge_sha"]:
            # Check what can refuse or time out before recording anything, so a deferred retry that is
            # tried again on a later tick does not write a second authorization or stale the review.
            self.runner.preflight()
            if task["pr_number"]:
                pr = self.gh.get_pr(task["pr_number"])
        with self.store.transaction() as conn:
            Store.append_event(conn, "task.retry_authorized", repo_id=self.repo_id, entity_type="task",
                               entity_id=task_id, payload={"owner": owner, "reason": task["blocked_reason"]})
        if task["merge_sha"]:
            # Post-merge: retry regression on the observed merged SHA.
            self.transition(task, "merged_waiting_regression", "regression_retry", blocked_reason=None)
            return self.check_regression(self.task(task_id))
        if pr is not None:
            if pr.head_sha != task["pr_head_sha"]:
                with self.store.transaction() as conn:
                    self._stale(conn, task, kind="review", sha=task["pr_head_sha"])
                    conn.execute("UPDATE tasks SET pr_head_sha = ?, candidate_sha = NULL, approved_head_sha = NULL"
                                 " WHERE id = ?", (pr.head_sha, task["id"]))
                task = self.task(task_id)
        notes = (f"The owner ({owner}) authorized this retry after: {task['blocked_reason']} — "
                 f"{task['blocked_decision']}. Start from the current PR head.")
        if pr is not None and (pr.mergeable == "CONFLICTING" or task["blocked_decision"] == "merge_conflict"):
            # A task blocked on a conflict needs the resolution brief, not only the block reason.
            target = self.doc(task)["target_branch"]
            notes += "\n\n" + self._conflict_notes(target, self._target_tip(target))
        activity = None
        if task["blocked_reason"] in ("human_changes_requested", "pair_round_limit"):
            activity = "review_fix"
        elif task["blocked_decision"] in ("ci_failed", "local_checks_failed"):
            activity = "test_fix"
        if pr is not None:
            if self._review_result(task, pr.head_sha) == "fail":
                # Blocked on a review (for example, out of fix budget): the retry needs the findings.
                notes += "\n\n" + self._review_notes(task, pr.head_sha)
                activity = "review_fix"
            notes += self._retry_ci_notes(task, pr)
        result = self.schedule_fix(task, reason="owner_retry", notes=notes, authorized_by=owner, activity=activity)
        self._clear_block(task)
        return result

    def _retry_ci_notes(self, task, pr) -> str:
        """What CI says about the PR head now, for a retried worker that cannot reach GitHub."""
        try:
            candidate, runs = self.gh.candidate_checks(pr.number, pr.head_sha)
        except FactoryError:
            return ""  # the retry still starts; it only has less to go on
        failed = {}
        for run in runs:
            if run.status == "completed" and run.conclusion in FAILED_CONCLUSIONS:
                failed.setdefault(run.name, run)
        if not candidate or not failed:
            return ""
        return "\n\n" + self._ci_notes(list(failed.values()), candidate=candidate,
                                        target=self.doc(task)["target_branch"])

    def _clear_block(self, task) -> None:
        """A task that left ``blocked`` no longer shows the reason it was blocked."""
        with self.store.transaction() as conn:
            conn.execute("UPDATE tasks SET blocked_reason = NULL, blocked_decision = NULL, blocked_action = NULL,"
                         " blocked_owner = NULL WHERE id = ? AND state != 'blocked'", (task["id"],))

    def accept_merge(self, task_id: str, *, owner: str) -> dict:
        """Owner accepts a merge Factory could not verify, so regression runs on the merged commit.

        Factory refuses to verify a merge whose tree differs from the candidate CI passed on (for
        example, the target moved in the seconds before the merge). The owner may vouch for it; the
        post-merge regression checks on the merged commit still decide whether the task is verified.
        """
        self.lock.require()
        task = self.task(task_id)
        if task["state"] != "blocked" or task["blocked_reason"] != "unverified_merge":
            raise Conflict("not_unverified_merge", f"{task_id} is {task['state']}; only a task blocked on "
                                                   "unverified_merge has a merge to accept.")
        target = self.doc(task)["target_branch"]
        pr = self.gh.get_pr(task["pr_number"]) if task["pr_number"] else None
        if pr is None or pr.state != "MERGED" or not pr.merge_commit:
            raise Conflict("pr_not_merged", f"{task_id}'s PR is not merged on GitHub.")
        if pr.base != target or pr.repo != self.repo:
            raise Conflict("merged_elsewhere", f"{task_id}'s PR merged into {pr.base}, not {target}; it cannot "
                                               "be accepted.")
        if not self.gh.commit_in_branch(pr.merge_commit, target):
            raise Conflict("merge_not_on_target", f"The merge commit {pr.merge_commit[:12]} is not on {target}.")
        with self.store.transaction() as conn:
            self._evidence(conn, task, kind="merge", check_id="owner_accepted_merge", result="pass",
                           sha=pr.merge_commit, sha_kind="merged", source="owner", url=pr.url,
                           detail={"merged_by": pr.merged_by, "head": pr.head_sha, "accepted_by": owner,
                                   "unverified": task["blocked_decision"]})
            self._transition(conn, task, "merged_waiting_regression", "owner_accepted_merge",
                             merge_sha=pr.merge_commit, blocked_reason=None, blocked_decision=None,
                             blocked_action=None, blocked_owner=None)
        return self.check_regression(self.task(task_id))
