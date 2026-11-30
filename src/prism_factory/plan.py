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
from .store import Store, utcnow

CHECK_KINDS = ("test", "human_review")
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

    known = set(task_ids)
    for i, task in enumerate(norm_tasks):
        for dep in task["depends_on"]:
            if dep not in known:
                errors.add(f"tasks[{i}].depends_on", "unknown_task", f"Unknown task reference {dep!r}.")
    if not errors.items:
        cycle = find_cycle({t["id"]: t["depends_on"] for t in norm_tasks})
        if cycle:
            errors.add("tasks", "cyclic_dependency", "Dependency cycle: " + " -> ".join(cycle))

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
        "requirements": norm_reqs, "tasks": norm_tasks,
    }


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
