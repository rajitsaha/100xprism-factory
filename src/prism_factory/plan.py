"""PLAN-01: validate, persist, and describe reviewable draft plans.

A draft is validated completely before anything is written. Saving assigns
repo-unique ``EPIC-<n>`` / ``TASK-<n>`` IDs, remaps dependency references, and
stores the confirmed repo, epic, immutable revision, tasks, and the
``plan.draft_saved`` event in one transaction.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable

from .errors import Conflict, InvalidInput, NotFound
from .merge import MODES as MERGE_MODES
from .store import Store, utcnow

CHECK_KINDS = ("test", "human_review")
PLAN_ARTIFACT_DIR = ".factory/plans"
DEFAULT_POLICY = {
    "max_parallel": 2,          # worker slots for this epic
    "fix_budget": 2,            # automatic fix attempts per task before `blocked`
    "conflict_budget": 5,       # automatic merge-conflict resolutions per task (not counted in fix_budget)
    "required_checks": [],      # CI check names required on the merge candidate (empty: every reported check)
    "regression_checks": [],    # CI check names required on the merged SHA (empty: every reported check)
    "check_app": None,          # GitHub App slug whose check runs count (None: any app)
    "merge": "decide",          # human | auto | decide (EXEC-03: Factory merges low-risk heads, else a human)
    "merge_sensitive_paths": [],  # extra glob patterns that always leave the merge to a human under `decide`
}
_BRANCH = re.compile(r"^(?!/)(?!.*//)(?!.*\.\.)(?!.*@\{)[A-Za-z0-9._/-]+(?<![/.])$")
_ITEM_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_EXISTING_TASK = re.compile(r"^TASK-([1-9][0-9]*)$")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


class _Errors:
    def __init__(self) -> None:
        self.items: list[dict] = []

    def add(self, path: str, code: str, message: str) -> None:
        self.items.append({"path": path, "code": code, "message": message})


def _text(doc: dict, key: str, errors: _Errors, path: str = "") -> str | None:
    value = doc.get(key)
    if not isinstance(value, str) or not value.strip():
        errors.add(f"{path}{key}", "required", f"{path}{key} must be a non-empty string.")
        return None
    return value


def _str_list(doc: dict, key: str, errors: _Errors, path: str = "", *, required: bool = True,
              non_empty: bool = False) -> list[str]:
    if key not in doc:
        if required:
            errors.add(f"{path}{key}", "required", f"{path}{key} is required.")
        return []
    value = doc[key]
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        errors.add(f"{path}{key}", "invalid_type", f"{path}{key} must be a list of non-empty strings.")
        return []
    if non_empty and not value:
        errors.add(f"{path}{key}", "required", f"{path}{key} must not be empty.")
    return value


def validate_draft(doc: Any) -> dict:
    """Return a normalized draft or raise ``InvalidInput('draft_invalid')`` listing every error."""
    errors = _Errors()
    if not isinstance(doc, dict):
        raise InvalidInput("draft_invalid", "The draft must be a JSON object.",
                           errors=[{"path": "", "code": "invalid_type", "message": "Expected an object."}])

    goal = _text(doc, "goal", errors)
    owner = _text(doc, "owner", errors)
    target = _text(doc, "target_branch", errors)
    if target and not _BRANCH.match(target):
        errors.add("target_branch", "invalid_branch", f"{target!r} is not a valid branch name.")
    scope = _str_list(doc, "scope", errors, non_empty=True)
    non_goals = _str_list(doc, "non_goals", errors)
    open_questions = _str_list(doc, "open_questions", errors, required=False)

    checks = doc.get("checks")
    check_ids: list[str] = []
    norm_checks: list[dict] = []
    if not isinstance(checks, list) or not checks:
        errors.add("checks", "required", "checks must be a non-empty list.")
        checks = []
    for i, check in enumerate(checks):
        p = f"checks[{i}]."
        if not isinstance(check, dict):
            errors.add(f"checks[{i}]", "invalid_type", "Each check must be an object.")
            continue
        cid = _text(check, "id", errors, p)
        kind = check.get("kind")
        if kind not in CHECK_KINDS:
            errors.add(f"{p}kind", "invalid_kind", f"{p}kind must be one of {', '.join(CHECK_KINDS)}.")
        desc = _text(check, "description", errors, p)
        if cid:
            if not _ITEM_ID.match(cid):
                errors.add(f"{p}id", "invalid_id", f"Check ID {cid!r} has unsupported characters.")
            if cid in check_ids:
                errors.add(f"{p}id", "duplicate_id", f"Duplicate check ID {cid!r}.")
            check_ids.append(cid)
        norm_checks.append({"id": cid, "kind": kind, "description": desc})

    requirements = doc.get("requirements")
    req_ids: list[str] = []
    norm_reqs: list[dict] = []
    if not isinstance(requirements, list) or not requirements:
        errors.add("requirements", "required", "requirements must be a non-empty list.")
        requirements = []
    for i, req in enumerate(requirements):
        p = f"requirements[{i}]."
        if not isinstance(req, dict):
            errors.add(f"requirements[{i}]", "invalid_type", "Each requirement must be an object.")
            continue
        rid = _text(req, "id", errors, p)
        text = _text(req, "text", errors, p)
        if not req.get("acceptance_check_ids"):
            errors.add(f"{p}acceptance_check_ids", "missing_acceptance_checks",
                       f"Requirement {rid or i} must list at least one acceptance check ID.")
            accept = []
        else:
            accept = _str_list(req, "acceptance_check_ids", errors, p)
        for cid in accept:
            if cid not in check_ids:
                errors.add(f"{p}acceptance_check_ids", "unknown_check", f"Unknown acceptance check ID {cid!r}.")
        if len(set(accept)) != len(accept):
            errors.add(f"{p}acceptance_check_ids", "duplicate_id", "Duplicate acceptance check IDs.")
        if rid:
            if not _ITEM_ID.match(rid):
                errors.add(f"{p}id", "invalid_id", f"Requirement ID {rid!r} has unsupported characters.")
            if rid in req_ids:
                errors.add(f"{p}id", "duplicate_id", f"Duplicate requirement ID {rid!r}.")
            req_ids.append(rid)
        norm_reqs.append({"id": rid, "text": text, "acceptance_check_ids": accept})

    tasks = doc.get("tasks")
    task_ids: list[str] = []
    norm_tasks: list[dict] = []
    if not isinstance(tasks, list) or not tasks:
        errors.add("tasks", "required", "tasks must be a non-empty list.")
        tasks = []
    for i, task in enumerate(tasks):
        p = f"tasks[{i}]."
        if not isinstance(task, dict):
            errors.add(f"tasks[{i}]", "invalid_type", "Each task must be an object.")
            continue
        tid = _text(task, "id", errors, p)
        title = _text(task, "title", errors, p)
        deps = _str_list(task, "depends_on", errors, p, required=False)
        reqs = _str_list(task, "requirement_ids", errors, p, non_empty=True)
        priority = task.get("priority", 0)
        if not isinstance(priority, int) or isinstance(priority, bool):
            errors.add(f"{p}priority", "invalid_type", "priority must be an integer.")
            priority = 0
        paths = _str_list(task, "paths", errors, p, required=False)
        activity = task.get("activity")
        if activity is not None:
            from .usage import PLAN_ACTIVITIES

            if activity not in PLAN_ACTIVITIES:
                errors.add(f"{p}activity", "invalid_value", "Choose one of " + ", ".join(PLAN_ACTIVITIES) + ".")
        for rid in reqs:
            if rid not in req_ids:
                errors.add(f"{p}requirement_ids", "unknown_requirement", f"Unknown requirement ID {rid!r}.")
        if len(set(deps)) != len(deps):
            errors.add(f"{p}depends_on", "duplicate_dependency", "A dependency is listed more than once.")
        if tid:
            if not _ITEM_ID.match(tid):
                errors.add(f"{p}id", "invalid_id", f"Task ID {tid!r} has unsupported characters.")
            if tid in task_ids:
                errors.add(f"{p}id", "duplicate_id", f"Duplicate task ID {tid!r}.")
            if tid in deps:
                errors.add(f"{p}depends_on", "cyclic_dependency", f"{tid} depends on itself.")
            task_ids.append(tid)
        norm_tasks.append({"id": tid, "title": title, "depends_on": deps, "requirement_ids": reqs,
                           "priority": priority, "paths": paths})
        if activity is not None:
            norm_tasks[-1]["activity"] = activity

    known = set(task_ids)
    for i, task in enumerate(norm_tasks):
        for dep in task["depends_on"]:
            if dep not in known:
                errors.add(f"tasks[{i}].depends_on", "unknown_task", f"Unknown task reference {dep!r}.")
    if not errors.items:
        cycle = find_cycle({t["id"]: t["depends_on"] for t in norm_tasks})
        if cycle:
            errors.add("tasks", "cyclic_dependency", "Dependency cycle: " + " -> ".join(cycle))

    policy = normalize_policy(doc.get("policy"), errors)

    covered = {r for t in norm_tasks for r in t["requirement_ids"]}
    for rid in req_ids:
        if rid not in covered:
            errors.add("requirements", "uncovered_requirement", f"No task implements requirement {rid!r}.")

    if errors.items:
        raise InvalidInput("draft_invalid", f"The draft has {len(errors.items)} validation error(s).",
                           errors=errors.items)
    return {
        "goal": goal, "owner": owner, "target_branch": target, "open_questions": open_questions,
        "scope": scope, "non_goals": non_goals, "checks": norm_checks,
        "requirements": norm_reqs, "tasks": norm_tasks, "policy": policy,
    }


def normalize_policy(value: Any, errors: _Errors) -> dict:
    policy = dict(DEFAULT_POLICY)
    if value is None:
        return policy
    if not isinstance(value, dict):
        errors.add("policy", "invalid_type", "policy must be an object.")
        return policy
    for key in value:
        if key not in DEFAULT_POLICY:
            errors.add(f"policy.{key}", "unknown_field", f"Unknown policy field {key!r}.")
    for key, low, high in (("max_parallel", 1, 16), ("fix_budget", 0, 10), ("conflict_budget", 0, 20)):
        if key in value:
            v = value[key]
            if not isinstance(v, int) or isinstance(v, bool) or not low <= v <= high:
                errors.add(f"policy.{key}", "out_of_range", f"policy.{key} must be an integer in [{low}, {high}].")
            else:
                policy[key] = v
    for key in ("required_checks", "regression_checks"):
        if key in value:
            policy[key] = _str_list(value, key, errors, "policy.")
    if "check_app" in value:
        app = value["check_app"]
        if app is not None and not (isinstance(app, str) and app.strip()):
            errors.add("policy.check_app", "invalid_type", "policy.check_app must be an app slug or null.")
        else:
            policy["check_app"] = app
    if "merge" in value:
        if value["merge"] not in MERGE_MODES:
            errors.add("policy.merge", "unsupported", f"policy.merge must be one of {', '.join(MERGE_MODES)}.")
        else:
            policy["merge"] = value["merge"]
    if "merge_sensitive_paths" in value:
        policy["merge_sensitive_paths"] = _str_list(value, "merge_sensitive_paths", errors, "policy.")
    return policy


def find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    WHITE, GREY, BLACK = 0, 1, 2
    color = {node: WHITE for node in graph}
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        color[node] = GREY
        stack.append(node)
        for dep in graph.get(node, []):
            if color.get(dep) == GREY:
                return stack[stack.index(dep):] + [dep]
            if color.get(dep) == WHITE:
                found = visit(dep)
                if found:
                    return found
        stack.pop()
        color[node] = BLACK
        return None

    for node in sorted(graph):
        if color[node] == WHITE:
            found = visit(node)
            if found:
                return found
    return None


def save_draft(store: Store, *, repo: str, origin_url: str, document: Any, epic_id: str | None = None,
               confirm_repo: str | None = None, _fail_after: Callable[[str], None] | None = None) -> dict:
    """Validate and persist a draft. Returns IDs, revision, and the task ID map."""
    draft = validate_draft(document)
    if store.repo_pk(repo) is None and confirm_repo != repo:
        raise Conflict(
            "repo_confirmation_required",
            f"Confirm that drafts belong to {repo} by passing --confirm-repo {repo}.",
            repo=repo,
        )
    fail = _fail_after or (lambda step: None)
    with store.transaction() as conn:
        repo_id = Store.ensure_repo(conn, repo, origin_url)
        fail("repo")
        now = utcnow()
        if epic_id is None:
            number = Store.next_number(conn, "epics", repo_id)
            final_epic = f"EPIC-{number}"
            revision = 1
            cur = conn.execute(
                "INSERT INTO epics (repo_id, number, epic_id, title, owner, status, current_revision, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?)",
                (repo_id, number, final_epic, draft["goal"], draft["owner"], revision, now, now),
            )
            epic_pk = int(cur.lastrowid)
            existing: dict[str, int] = {}
        else:
            row = conn.execute("SELECT * FROM epics WHERE repo_id = ? AND epic_id = ?", (repo_id, epic_id)).fetchone()
            if row is None:
                raise NotFound("not_found", f"{epic_id} does not exist in {repo}.", item_id=epic_id)
            epic_pk, final_epic, revision = int(row["id"]), epic_id, int(row["current_revision"]) + 1
            existing = {r["task_id"]: int(r["id"]) for r in conn.execute(
                "SELECT id, task_id FROM tasks WHERE epic_pk = ? AND removed_rev IS NULL", (epic_pk,))}
        fail("epic")

        id_map: dict[str, str] = {}
        for task in draft["tasks"]:
            if task["id"] in existing:
                id_map[task["id"]] = task["id"]
                conn.execute("UPDATE tasks SET title = ?, priority = ? WHERE id = ?",
                             (task["title"], task["priority"], existing[task["id"]]))
            else:
                number = Store.next_number(conn, "tasks", repo_id)
                final = f"TASK-{number}"
                id_map[task["id"]] = final
                conn.execute(
                    "INSERT INTO tasks (repo_id, number, task_id, epic_pk, title, state, priority, created_rev)"
                    " VALUES (?, ?, ?, ?, ?, 'draft', ?, ?)",
                    (repo_id, number, final, epic_pk, task["title"], task["priority"], revision),
                )
        dropped = set(existing) - set(id_map.values())
        for task_id in sorted(dropped):
            conn.execute("UPDATE tasks SET removed_rev = ? WHERE id = ?", (revision, existing[task_id]))
        fail("tasks")

        final_doc = dict(draft)
        final_doc["epic_id"] = final_epic
        final_doc["revision"] = revision
        final_doc["tasks"] = [
            {**t, "id": id_map[t["id"]], "proposed_id": t["id"], "depends_on": [id_map[d] for d in t["depends_on"]]}
            for t in draft["tasks"]
        ]
        doc_digest = digest(final_doc)
        conn.execute(
            "INSERT INTO plan_revisions (epic_pk, revision, document, digest, created_at) VALUES (?, ?, ?, ?, ?)",
            (epic_pk, revision, canonical_json(final_doc), doc_digest, now),
        )
        conn.execute("UPDATE epics SET current_revision = ?, title = ?, owner = ?, status = 'draft', updated_at = ?"
                     " WHERE id = ?", (revision, draft["goal"], draft["owner"], now, epic_pk))
        fail("revision")
        Store.append_event(conn, "plan.draft_saved", repo_id=repo_id, entity_type="epic", entity_id=final_epic,
                           payload={"revision": revision, "digest": doc_digest, "task_ids": id_map})
        fail("event")
    return {
        "epic_id": final_epic,
        "revision": revision,
        "plan_status": "draft",
        "digest": doc_digest,
        "task_ids": id_map,
        "validation": {"valid": True, "errors": []},
    }


def load_revision(store: Store, repo: str, epic_id: str, revision: int | None = None) -> dict | None:
    row = store.conn.execute(
        "SELECT e.id AS epic_pk, e.current_revision FROM epics e JOIN repos r ON r.id = e.repo_id"
        " WHERE r.canonical = ? AND e.epic_id = ?", (repo, epic_id)).fetchone()
    if row is None:
        return None
    rev = revision or int(row["current_revision"])
    doc = store.conn.execute("SELECT document, digest FROM plan_revisions WHERE epic_pk = ? AND revision = ?",
                             (row["epic_pk"], rev)).fetchone()
    if doc is None:
        return None
    return {**json.loads(doc["document"]), "digest": doc["digest"]}


# ------------------------------------------------------------------ acceptance contract


def task_acceptance_checks(doc: dict, task_id: str) -> list[dict]:
    """Every acceptance check the task's requirements name in ``doc``, sorted by ID."""
    spec = next((t for t in doc["tasks"] if t["id"] == task_id), None)
    if spec is None:
        return []
    checks = {c["id"]: c for c in doc["checks"]}
    ids = {cid for r in doc["requirements"] if r["id"] in spec["requirement_ids"] for cid in r["acceptance_check_ids"]}
    return [dict(checks[cid]) for cid in sorted(ids)]


def task_contract(doc: dict | None, task_id: str) -> dict | None:
    """What a task must satisfy in a revision: its requirements and their acceptance checks.

    Two revisions with an equal contract for a task leave its verification valid;
    anything else (requirement text, check IDs, a check's kind or description,
    requirement membership) invalidates it.
    """
    if doc is None:
        return None
    spec = next((t for t in doc["tasks"] if t["id"] == task_id), None)
    if spec is None:
        return None
    reqs = sorted(({"id": r["id"], "text": r["text"], "acceptance_check_ids": sorted(r["acceptance_check_ids"])}
                   for r in doc["requirements"] if r["id"] in spec["requirement_ids"]), key=lambda r: r["id"])
    return {"requirements": reqs, "checks": task_acceptance_checks(doc, task_id)}


def approved_revisions(store: Store, repo: str, epic_id: str) -> set[int]:
    """Every revision of ``epic_id`` that was ever approved (from ``plan.approved`` events)."""
    rows = store.conn.execute(
        "SELECT ev.payload FROM events ev JOIN repos r ON r.id = ev.repo_id WHERE r.canonical = ?"
        " AND ev.type = 'plan.approved' AND ev.entity_type = 'epic' AND ev.entity_id = ?", (repo, epic_id)).fetchall()
    out = {int(json.loads(r["payload"])["revision"]) for r in rows}
    epic = store.conn.execute(
        "SELECT e.approved_revision FROM epics e JOIN repos r ON r.id = e.repo_id WHERE r.canonical = ?"
        " AND e.epic_id = ?", (repo, epic_id)).fetchone()
    if epic is not None and epic["approved_revision"]:
        out.add(int(epic["approved_revision"]))
    return out


def contract_floor(store: Store, repo: str, epic_id: str, task_id: str, revision: int) -> int:
    """The earliest revision from which ``task_id``'s contract is unchanged up to ``revision``.

    Evidence recorded under an older revision was produced against different
    requirements and never counts toward acceptance. Derived from the immutable
    plan revisions and the append-only ``plan.approved`` events, so it survives
    controller restarts without extra state. Only approved revisions are walked:
    a draft that was saved or published but never approved never governed any
    evidence, so it neither lowers nor raises the floor (matching
    ``changed_contracts``, which compares approved revisions only).
    """
    current = task_contract(load_revision(store, repo, epic_id, revision), task_id)
    floor = revision
    for rev in sorted((r for r in approved_revisions(store, repo, epic_id) if r < revision), reverse=True):
        if task_contract(load_revision(store, repo, epic_id, rev), task_id) != current:
            break
        floor = rev
    return floor


def changed_contracts(old: dict, new: dict) -> dict[str, list[str]]:
    """Tasks of ``new`` whose contract differs from ``old``, with the requirement IDs involved."""
    out: dict[str, list[str]] = {}
    for task in new["tasks"]:
        before, after = task_contract(old, task["id"]), task_contract(new, task["id"])
        if before is None or before == after:
            continue
        old_reqs = {r["id"]: r for r in before["requirements"]}
        new_reqs = {r["id"]: r for r in after["requirements"]}
        old_checks = {c["id"]: c for c in before["checks"]}
        new_checks = {c["id"]: c for c in after["checks"]}
        changed = {rid for rid in set(old_reqs) | set(new_reqs) if old_reqs.get(rid) != new_reqs.get(rid)}
        changed |= {rid for rid, r in new_reqs.items()
                    if any(old_checks.get(c) != new_checks.get(c) for c in r["acceptance_check_ids"])}
        out[task["id"]] = sorted(changed)
    return out


REVISION_HOLD = "plan_revision_changed"
_UNSTARTED = ("draft", "queued", "cancelled")


def _invalidate_changed(conn, epic, old: dict, new: dict, now: str) -> dict[str, dict]:
    """Hold every started task whose contract changed between approved revisions.

    Historical evidence is kept as it was; it simply stops counting because it was
    recorded under an older revision than the task's contract floor. A verified
    task stops being verified, so its dependents and staging (which require every
    task verified) are held until it is verified again under the new contract.
    """
    affected: dict[str, dict] = {}
    changes = changed_contracts(old, new)
    if not changes:
        return affected
    rows = {r["task_id"]: r for r in conn.execute(
        "SELECT * FROM tasks WHERE epic_pk = ? AND removed_rev IS NULL", (epic["id"],)).fetchall()}
    for task_id, reqs in sorted(changes.items()):
        row = rows.get(task_id)
        if row is None:
            continue
        entry = {"from_state": row["state"], "requirements": reqs, "held": row["state"] not in _UNSTARTED}
        affected[task_id] = entry
        if not entry["held"]:
            continue  # a fresh attempt is briefed with the new revision anyway
        decision = (f"Plan revision {new['revision']} changed {', '.join(reqs) or 'the acceptance contract'} for "
                    f"{task_id}; verification under revision {old['revision']} no longer counts.")
        action = (f"Record passing acceptance evidence for the new contract (`task accept {task_id} --check <id> --owner <you>`) "
                  f"and authorize a retry (`task retry {task_id}`), or cancel {task_id} with a successor.")
        for attempt in conn.execute("SELECT id FROM attempts WHERE task_pk = ? AND status = 'active'",
                                    (row["id"],)).fetchall():
            # Its lease ends here: a late handoff from the old brief is stale and never applied.
            conn.execute("UPDATE attempts SET status = 'superseded', outcome = ?, ended_at = ? WHERE id = ?",
                         (REVISION_HOLD, now, attempt["id"]))
        sets = ("blocked_reason = ?, blocked_decision = ?, blocked_action = ?, blocked_owner = ?,"
                " approved_head_sha = CASE WHEN merge_sha IS NULL THEN NULL ELSE approved_head_sha END")
        args = [REVISION_HOLD, decision, action, new["owner"]]
        if row["state"] == "paused":
            conn.execute(f"UPDATE tasks SET {sets}, paused_from = 'blocked' WHERE id = ?",  # nosec B608
                         (*args, row["id"]))
        else:
            conn.execute(f"UPDATE tasks SET state = 'blocked', state_changed_at = ?, {sets} WHERE id = ?",  # nosec B608
                         (now, *args, row["id"]))
            Store.append_event(conn, "task.state", repo_id=epic["repo_id"], entity_type="task", entity_id=task_id,
                               payload={"from": row["state"], "to": "blocked", "reason": REVISION_HOLD,
                                        "blocked_reason": REVISION_HOLD, "blocked_decision": decision,
                                        "blocked_action": action})
        Store.append_event(conn, "task.verification_invalidated", repo_id=epic["repo_id"], entity_type="task",
                           entity_id=task_id, payload={"from_revision": old["revision"],
                                                       "to_revision": new["revision"], "requirements": reqs,
                                                       "was": row["state"]})
    return affected


def describe_epic(store: Store, repo: str, epic_id: str) -> dict | None:
    row = store.conn.execute(
        "SELECT e.* FROM epics e JOIN repos r ON r.id = e.repo_id WHERE r.canonical = ? AND e.epic_id = ?",
        (repo, epic_id)).fetchone()
    if row is None:
        return None
    doc = load_revision(store, repo, epic_id)
    states = {r["task_id"]: r["state"] for r in store.conn.execute(
        "SELECT task_id, state FROM tasks WHERE epic_pk = ?", (row["id"],))}
    status = row["status"]
    return {
        "epic_id": epic_id,
        "title": row["title"],
        "owner": row["owner"],
        "status": status,
        "approval_state": "approved" if status == "approved" else "pending",
        "revision": int(row["current_revision"]),
        "digest": doc["digest"],
        "target_branch": doc["target_branch"],
        "open_questions": doc["open_questions"],
        "tasks": [{"task_id": t["id"], "title": t["title"], "depends_on": t["depends_on"],
                   "state": states.get(t["id"], "draft")} for t in doc["tasks"]],
        "next_action": _epic_next_action(status, doc),
    }


def _epic_next_action(status: str, doc: dict) -> str:
    if status == "draft":
        return "resolve_open_questions" if doc["open_questions"] else "publish_plan_for_review"
    if status == "awaiting_approval":
        return "await_plan_approval"
    return "run_ready_tasks"


def describe_task(store: Store, repo: str, task_id: str) -> dict | None:
    row = store.conn.execute(
        "SELECT t.*, e.epic_id, e.status AS epic_status FROM tasks t JOIN epics e ON e.id = t.epic_pk"
        " JOIN repos r ON r.id = t.repo_id WHERE r.canonical = ? AND t.task_id = ?", (repo, task_id)).fetchone()
    if row is None:
        return None
    doc = load_revision(store, repo, row["epic_id"])
    spec = next((t for t in doc["tasks"] if t["id"] == task_id), None)
    deps = spec["depends_on"] if spec else []
    dep_states = {r["task_id"]: r["state"] for r in store.conn.execute(
        "SELECT task_id, state FROM tasks WHERE repo_id = ? AND task_id IN (%s)" % ",".join("?" * len(deps)),  # nosec B608
        (row["repo_id"], *deps))} if deps else {}
    unmet = [d for d in deps if dep_states.get(d) != "verified"]
    if row["removed_rev"] is not None:
        next_action = "removed_from_plan"
    elif row["epic_status"] != "approved":
        next_action = "await_plan_approval"
    elif unmet:
        next_action = "await_prerequisites"
    else:
        next_action = "run_when_scheduled"
    return {
        "task_id": task_id,
        "epic_id": row["epic_id"],
        "title": row["title"],
        "state": row["state"],
        "revision": doc["revision"],
        "depends_on": deps,
        "unmet_prerequisites": unmet,
        "requirement_ids": spec["requirement_ids"] if spec else [],
        "next_action": next_action,
    }


# ------------------------------------------------------------------ approval


def plan_artifact_path(epic_id: str) -> str:
    return f"{PLAN_ARTIFACT_DIR}/{epic_id}.json"


def _plan_body(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k != "digest"}


def plan_artifact(doc: dict) -> str:
    """The reviewable plan file committed in the plan PR."""
    plan = _plan_body(doc)
    body = {"factory_plan": 1, "epic_id": plan["epic_id"], "revision": plan["revision"],
            "digest": digest(plan), "plan": plan}
    return json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _epic_row(store: Store, repo: str, epic_id: str):
    row = store.conn.execute(
        "SELECT e.*, r.canonical FROM epics e JOIN repos r ON r.id = e.repo_id WHERE r.canonical = ? AND e.epic_id = ?",
        (repo, epic_id)).fetchone()
    if row is None:
        raise NotFound("not_found", f"{epic_id} does not exist in {repo}.", item_id=epic_id)
    return row


def publish_plan(store: Store, gh, lock, *, repo: str, root, epic_id: str) -> dict:
    """Open (or adopt) the plan PR for the epic's current revision."""
    from .github import marker
    from .store import begin_action, finish_action

    lock.require()
    epic = _epic_row(store, repo, epic_id)
    if epic["status"] == "approved":
        raise Conflict("plan_already_approved", f"{epic_id} is already approved at revision "
                       f"{epic['approved_revision']}. Save a new revision to change it.")
    doc = load_revision(store, repo, epic_id)
    if doc["open_questions"]:
        raise Conflict("open_questions", f"{epic_id} has open questions; resolve them before publishing.",
                       open_questions=doc["open_questions"])
    revision = doc["revision"]
    op_key = f"{repo}#{epic_id}:r{revision}:plan_pr"
    action = begin_action(store, repo_id=epic["repo_id"], op_key=op_key, kind="plan_pr", target=epic_id,
                          detail={"revision": revision})
    branch = f"factory/plan/{epic_id.lower()}-r{revision}"
    pr = None
    if action["status"] == "done" and action["remote_id"]:
        pr = gh.get_pr(int(action["remote_id"]))
    elif action["prior_attempt"]:
        # An earlier attempt may have opened the PR before failing. Adopt it
        # only if Factory's own identity opened it from this repository.
        found = gh.find_pr_by_head(branch)
        if found is not None and _owned_pr(gh, found, repo, branch):
            pr = found
    if pr is None:
        artifact = plan_artifact(doc)
        gh.publish_file(root=root, base=doc["target_branch"], branch=branch, path=plan_artifact_path(epic_id),
                        content=artifact, message=f"plan: {epic_id} revision {revision}")
        body = (f"Factory plan for **{epic_id}** revision {revision}: {doc['goal']}\n\n"
                f"Owner: {doc['owner']} · Target: `{doc['target_branch']}` · Digest: `{digest(_plan_body(doc))}`\n\n"
                "Merging this PR approves the plan. Factory creates implementation issues only after it verifies "
                "the merged plan artifact.\n\n" + marker(op_key))
        pr = gh.create_pr(base=doc["target_branch"], head=branch, title=f"plan: {epic_id} · {doc['goal']}"[:250],
                          body=body)
    with store.transaction() as conn:
        finish_action(conn, op_key, status="done", remote_id=str(pr.number), remote_url=pr.url)
        conn.execute("UPDATE epics SET status = 'awaiting_approval', plan_pr = ?, updated_at = ? WHERE id = ?",
                     (pr.number, utcnow(), epic["id"]))
        Store.append_event(conn, "plan.published", repo_id=epic["repo_id"], entity_type="epic", entity_id=epic_id,
                           payload={"revision": revision, "pr": pr.number, "url": pr.url})
    return {"epic_id": epic_id, "revision": revision, "plan_pr": pr.number, "url": pr.url,
            "plan_status": "awaiting_approval"}


def _owned_pr(gh, pr, repo: str, branch: str) -> bool:
    if pr.cross_repository or pr.repo != repo or pr.head_ref != branch:
        return False
    if pr.author != gh.viewer():
        raise Conflict("untrusted_pr", f"PR #{pr.number} on {branch} was not opened by Factory "
                       f"({pr.author!r}); close it or delete the branch, then retry.", pr=pr.number)
    return True


def _owned_issue(gh, issue, op_key: str) -> bool:
    if issue.author != gh.viewer():
        raise Conflict("untrusted_issue", f"Issue #{issue.number} carries Factory's marker for {op_key} but was not "
                       f"created by Factory ({issue.author!r}). Remove the marker or close it, then retry.",
                       issue=issue.number)
    return True


def verify_approval(store: Store, gh, *, repo: str, epic_id: str, pr_number: int | None = None) -> dict:
    """Check that the expected merged PR carries this epic's current revision. No writes."""
    epic = _epic_row(store, repo, epic_id)
    number = pr_number or epic["plan_pr"]
    if not number:
        raise Conflict("plan_not_published", f"{epic_id} has no plan PR. Run `plan publish {epic_id}` first.")
    if epic["plan_pr"] and pr_number and int(pr_number) != int(epic["plan_pr"]):
        raise Conflict("wrong_plan_pr", f"PR #{pr_number} is not the plan PR #{epic['plan_pr']} for {epic_id}.")
    doc = load_revision(store, repo, epic_id)
    pr = gh.get_pr(int(number))
    if pr.repo != repo:
        raise Conflict("wrong_repo", f"PR #{number} belongs to {pr.repo}, not {repo}.", pr_repo=pr.repo)
    if pr.base != doc["target_branch"]:
        raise Conflict("wrong_target", f"PR #{number} targets {pr.base}, but the plan targets {doc['target_branch']}.")
    if not pr.merged:
        raise Conflict("plan_not_merged", f"Plan PR #{number} is {pr.state.lower()}; a human must merge it to approve.",
                       pr_state=pr.state)
    raw = gh.read_file(plan_artifact_path(epic_id), pr.merge_commit)
    if raw is None:
        raise Conflict("artifact_missing", f"The merged commit {pr.merge_commit[:12]} has no {plan_artifact_path(epic_id)}.")
    try:
        artifact = json.loads(raw)
        plan = artifact["plan"]
        if not isinstance(plan, dict):
            raise TypeError("plan must be an object")
    except (ValueError, KeyError, TypeError) as exc:
        raise Conflict("artifact_mismatch", f"The merged plan artifact is not valid: {exc}") from exc
    if artifact.get("epic_id") != epic_id or plan.get("epic_id") != epic_id:
        raise Conflict("artifact_mismatch", f"The merged plan artifact is not for {epic_id}.")
    if artifact.get("revision") != doc["revision"]:
        raise Conflict("revision_changed", f"The merged plan is revision {artifact.get('revision')}, but {epic_id} "
                       f"is at revision {doc['revision']}. Publish the current revision for approval.",
                       merged_revision=artifact.get("revision"), current_revision=doc["revision"])
    expected = digest(_plan_body(doc))
    if digest(plan) != expected or artifact.get("digest") != expected:
        raise Conflict("artifact_mismatch", "The merged plan artifact differs from the saved revision.")
    return {"pr": pr, "doc": doc, "epic": epic}


def sync_plan(store: Store, gh, lock, *, repo: str, epic_id: str, pr_number: int | None = None,
              runner=None) -> dict:
    """Verify approval (once) and reconcile one implementation issue per task.

    With a ``runner``, sessions of attempts the revision superseded are stopped right
    after the approval commits; without one, the next controller tick stops them.
    """
    lock.require()
    epic = _epic_row(store, repo, epic_id)
    invalidated: dict = {}
    stopped: list[str] = []
    if epic["status"] != "approved":
        verified = verify_approval(store, gh, repo=repo, epic_id=epic_id, pr_number=pr_number)
        pr, doc = verified["pr"], verified["doc"]
        policy_digest = digest(doc["policy"])
        task_ids = [t["id"] for t in doc["tasks"]]
        prior = int(epic["approved_revision"]) if epic["approved_revision"] else None
        old = load_revision(store, repo, epic_id, prior) if prior and prior != doc["revision"] else None
        with store.transaction() as conn:
            now = utcnow()
            conn.execute(
                "UPDATE epics SET status = 'approved', plan_pr = ?, approved_revision = ?, approved_commit = ?,"
                " approved_digest = ?, policy_digest = ?, updated_at = ? WHERE id = ?",
                (pr.number, doc["revision"], pr.merge_commit, doc["digest"], policy_digest, now, epic["id"]))
            # Same transaction as the approval: no reader ever sees the new revision
            # approved while a task verified under the old contract still counts.
            invalidated = _invalidate_changed(conn, epic, old, doc, now) if old else {}
            conn.execute("UPDATE tasks SET state = 'queued' WHERE epic_pk = ? AND state = 'draft' AND task_id IN (%s)"
                         % ",".join("?" * len(task_ids)), (epic["id"], *task_ids))  # nosec B608
            Store.append_event(conn, "plan.approved", repo_id=epic["repo_id"], entity_type="epic", entity_id=epic_id,
                               payload={"revision": doc["revision"], "pr": pr.number, "merge_commit": pr.merge_commit,
                                        "digest": doc["digest"], "policy_digest": policy_digest,
                                        "previous_revision": prior, "invalidated": invalidated})
        epic = _epic_row(store, repo, epic_id)
    if runner is not None:
        stopped = runner.shutdown_stale_sessions()
    issues = reconcile_issues(store, gh, lock, repo=repo, epic_id=epic_id)
    return {"epic_id": epic_id, "plan_status": "approved", "approved_revision": epic["approved_revision"],
            "approved_commit": epic["approved_commit"], "plan_pr": epic["plan_pr"], "issues": issues,
            "invalidated": invalidated, "sessions_stopped": stopped}


def reconcile_issues(store: Store, gh, lock, *, repo: str, epic_id: str) -> dict:
    """Create or adopt one implementation issue per approved task, idempotently."""
    from .github import marker
    from .store import begin_action, finish_action

    lock.require()
    epic = _epic_row(store, repo, epic_id)
    if epic["status"] != "approved":
        raise Conflict("plan_not_approved", f"{epic_id} is not approved; implementation issues wait for approval.")
    doc = load_revision(store, repo, epic_id, int(epic["approved_revision"]))
    reqs = {r["id"]: r for r in doc["requirements"]}
    result: dict[str, int] = {}
    for task in doc["tasks"]:
        row = store.conn.execute("SELECT * FROM tasks WHERE repo_id = ? AND task_id = ?",
                                 (epic["repo_id"], task["id"])).fetchone()
        if row["issue_number"]:
            result[task["id"]] = int(row["issue_number"])
            continue
        op_key = f"{repo}#{task['id']}:issue"
        action = begin_action(store, repo_id=epic["repo_id"], op_key=op_key, kind="issue", target=task["id"])
        issue = None
        if action["status"] == "done" and action["remote_id"]:
            number = int(action["remote_id"])
        else:
            issue = None
            if action["prior_attempt"]:
                # An earlier attempt may have created it before timing out.
                found = gh.find_issue_by_marker(op_key)
                if found is not None and _owned_issue(gh, found, op_key):
                    issue = found
            if issue is None:
                checks = sorted({c for rid in task["requirement_ids"] for c in reqs[rid]["acceptance_check_ids"]})
                deps = ", ".join(task["depends_on"]) or "none"
                body = (f"Factory task **{task['id']}** in {epic_id} (plan revision {doc['revision']}, "
                        f"PR #{epic['plan_pr']}).\n\n"
                        f"**Requirements:** {', '.join(task['requirement_ids'])}\n\n"
                        f"**Depends on:** {deps}\n\n**Acceptance checks:** {', '.join(checks)}\n\n" + marker(op_key))
                issue = gh.create_issue(f"{task['id']} · {task['title']}"[:250], body)
            number = issue.number
        with store.transaction() as conn:
            finish_action(conn, op_key, status="done", remote_id=str(number), remote_url=issue.url if issue else None)
            conn.execute("UPDATE tasks SET issue_number = ? WHERE id = ?", (number, row["id"]))
            Store.append_event(conn, "task.issue_linked", repo_id=epic["repo_id"], entity_type="task",
                               entity_id=task["id"], payload={"issue": number})
        result[task["id"]] = number
    return result
