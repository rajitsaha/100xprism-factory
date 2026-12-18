"""Epic task graphs: the same picture as Factory's live epic page, built from ledger rows."""

import json
import sqlite3

import pytest

from prism_ledger import collect, model

H = "mac"
PLAN = {"tasks": [{"id": "TASK-1", "depends_on": [], "title": "secret plan title", "paths": ["src/"]},
                  {"id": "TASK-2", "depends_on": ["TASK-1"]},
                  {"id": "TASK-3", "depends_on": ["TASK-1", "TASK-2", 7]}],
        "goal": "confidential goal", "scope": "s", "requirements": [{"id": "R1", "text": "private"}],
        "checks": [{"id": "C1", "description": "run secret command"}],
        "target_branch": "main", "policy": {"max_parallel": 3, "fix_budget": 2, "merge_sensitive_paths": ["x/"]}}


def rows(plan=True, provider=None, model_name="claude-opus-5-5"):
    tasks = [
        {"id": 1, "repo_id": 1, "epic_pk": 1, "task_id": "TASK-1", "number": 1, "title": "One", "state": "verified",
         "pr_number": 7, "pr_url": "https://github.com/o/r/pull/7"},
        {"id": 2, "repo_id": 1, "epic_pk": 1, "task_id": "TASK-2", "number": 2, "title": "Two", "state": "running"},
        {"id": 3, "repo_id": 1, "epic_pk": 1, "task_id": "TASK-3", "number": 3, "title": "Three", "state": "queued",
         "pause_requested_at": "2026-12-16T00:00:00Z"},
    ]
    out = [(H, "repos", {"id": 1, "canonical": "github.com/o/r"}),
           (H, "epics", {"id": 1, "repo_id": 1, "epic_id": "EPIC-1", "title": "E", "status": "approved",
                         "approved_revision": 2, "current_revision": 3, "updated_at": "2026-12-16"})]
    out += [(H, "tasks", t) for t in tasks]
    if plan:
        out.append((H, "plan_revisions", {"id": 9, "epic_pk": 1, "revision": 2, "digest": "d",
                                          "document": collect.plan_graph({"document": json.dumps(PLAN)})["document"]}))
    out += [(H, "attempts", {"id": 10, "task_pk": 2, "number": 1}), (H, "attempts", {"id": 11, "task_pk": 2, "number": 2,
                                                                                     "next_action": "review"}),
            (H, "invocations", {"id": "INV-old", "attempt_id": 10, "role": "worker", "status": "running",
                                "started_at": "2026-12-15T00:00:00Z", "model": model_name}),
            (H, "invocations", {"id": "INV-1", "attempt_id": 11, "role": "reviewer", "status": "running",
                                "started_at": "2026-12-16T00:00:00Z", "model": model_name,
                                "context": json.dumps({"provider": provider} if provider else {})}),
            (H, "evidence", {"id": 2, "task_pk": 1, "kind": "ci", "result": "pass", "check_id": "build"}),
            (H, "evidence", {"id": 1, "task_pk": 1, "kind": "ci", "result": "fail", "check_id": "build"}),
            (H, "evidence", {"id": 3, "task_pk": 1, "kind": "merge_decision", "result": "x"})]
    return out


def usage(provider=None, model_name="claude-opus-5-5", cost=2.5):
    return [{"host": H, "repo": "github.com/o/r", "task": "TASK-2", "provider": provider, "model": model_name,
             "cost_usd": cost, "input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 0, "cache_creation_tokens": 0},
            {"host": H, "repo": "github.com/o/r", "task": "TASK-2", "provider": None, "model": None,
             "cost_usd": None, "input_tokens": 1, "output_tokens": 0, "cache_read_tokens": 0, "cache_creation_tokens": 0}]


def test_graph_nodes_edges_labels_and_tools():
    g = model.epic_graphs(rows(), usage())[(H, "1")]
    assert (g["revision"], g["plan"], g["digest"], g["target_branch"], g["max_parallel"]) == (2, True, "d", "main", 3)
    nodes = {n["task"]: n for n in g["nodes"]}
    assert nodes["TASK-1"]["label"] == "Passed" and nodes["TASK-1"]["pr"] == 7
    assert nodes["TASK-1"]["evidence"]["ci"]["result"] == "pass"  # newest evidence of each kind
    assert "merge_decision" not in nodes["TASK-1"]["evidence"]
    two = nodes["TASK-2"]
    assert (two["label"], two["reason"]) == ("Running", "reviewer session active")
    assert two["session"]["provider"] == "Claude Code" and two["attempt"] == 2 and two["attempts"] == 2
    assert two["tools"] == {"Claude Code": {"sessions": 1, "cost_usd": 2.5, "tokens": 15},
                            "Unknown": {"sessions": 1, "cost_usd": 0.0, "tokens": 1}}
    assert two["spend"] == {"cost_usd": 2.5, "tokens": 16, "unknown": 1}
    three = nodes["TASK-3"]
    assert three["depends_on"] == ["TASK-1", "TASK-2"]
    assert three["reason"] == "waiting for TASK-2"  # the pause note applies to the plain reason only
    assert sorted((e["from"], e["to"], e["satisfied"]) for e in g["edges"]) == [
        ("TASK-1", "TASK-2", True), ("TASK-1", "TASK-3", True), ("TASK-2", "TASK-3", False)]


def test_codex_provider_and_missing_plan():
    g = model.epic_graphs(rows(plan=False, provider="codex", model_name="gpt-6.2-sol"), usage("codex", "gpt-6.2-sol"))[(H, "1")]
    assert g["plan"] is False and g["edges"] == [] and g["digest"] is None
    two = next(n for n in g["nodes"] if n["task"] == "TASK-2")
    assert two["session"]["provider"] == "Codex" and "Codex" in two["tools"]


def test_work_rows_show_the_last_activity_not_the_last_plan_change():
    data = rows()
    assert model.work_rows(data)[0]["active_at"] == "2026-12-16T00:00:00Z"  # a session started after the plan changed
    next(d for _, t, d in data if t == "tasks" and d["id"] == 2)["state_changed_at"] = "2026-12-17T09:00:00Z"
    w = model.work_rows(data)[0]
    assert (w["active_at"], w["updated_at"]) == ("2026-12-17T09:00:00Z", "2026-12-16")
    bare = [r for r in data if r[1] in ("repos", "epics")]
    assert model.work_rows(bare)[0]["active_at"] == "2026-12-16"


def test_work_rows_carry_the_graph():
    work = model.work_rows(rows(), usage())
    assert work[0]["graph"]["nodes"][0]["task"] == "TASK-1"


@pytest.mark.parametrize("task,label,reason", [
    ({"state": "paused", "paused_from": "running"}, "Stopped", "paused by owner (was running); resume to continue"),
    ({"state": "blocked", "blocked_reason": "ci", "blocked_action": "fix"}, "Failed", "ci: fix"),
    ({"state": "cancelled", "cancel_reason": "dup", "successor_task_id": "TASK-9"}, "Retired", "cancelled: dup; successor TASK-9"),
    ({"state": "cancelled", "cancel_reason": "dup"}, "Retired", "cancelled: dup"),
    ({"state": "draft"}, "Draft", "waiting for plan approval"),
    ({"state": "running"}, "Waiting", "between sessions"),
    ({"state": "odd"}, "Waiting", "odd"),
    ({"state": None}, "Waiting", "unknown"),
    ({"state": "queued", "pause_requested_at": "x"}, "Waiting",
     "waiting for prerequisites or a worker slot (shutting down for owner pause)"),
])
def test_labels_match_factory(task, label, reason):
    assert model.task_label(task, None) == (label, reason)


def test_tool_of():
    assert model.tool_of("claude", None) == "Claude Code"
    assert model.tool_of("other", None) == "other"
    assert model.tool_of(None, "Claude-Opus") == "Claude Code"
    assert model.tool_of(None, "gpt-6.2-sol") == "Codex"
    assert model.tool_of(None, "o3-mini") == "Codex"
    assert model.tool_of(None, None) == "Unknown"


def test_plan_graph_uploads_only_the_graph():
    doc = json.loads(collect.plan_graph({"id": 1, "digest": "d", "document": json.dumps(PLAN)})["document"])
    assert doc == {"tasks": [{"id": "TASK-1", "depends_on": []}, {"id": "TASK-2", "depends_on": ["TASK-1"]},
                             {"id": "TASK-3", "depends_on": ["TASK-1", "TASK-2"]}],
                   "target_branch": "main", "policy": {"max_parallel": 3}}
    text = json.dumps(doc)
    assert not any(secret in text for secret in ("secret", "confidential", "private", "src/", "x/"))
    for broken in ("not json", "[1]", None):
        assert json.loads(collect.plan_graph({"document": broken})["document"])["tasks"] == []
    odd = json.dumps({"tasks": ["x", {"id": 3}, {"id": "T", "depends_on": None}], "policy": None})
    assert json.loads(collect.plan_graph({"document": odd})["document"])["tasks"] == [{"id": "T", "depends_on": []}]


def test_read_factory_minimizes_plans(tmp_path):
    db = tmp_path / "f.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE plan_revisions (id INTEGER PRIMARY KEY, epic_pk INTEGER, revision INTEGER,"
                 " document TEXT, digest TEXT, created_at TEXT)")
    conn.execute("INSERT INTO plan_revisions VALUES (1, 1, 1, ?, 'd', 't')", (json.dumps(PLAN),))
    conn.commit()
    conn.close()
    (table, _, data), = collect.read_factory(("sqlite", db), tables={"plan_revisions": ["id"]})
    assert table == "plan_revisions" and "confidential" not in data["document"] and data["digest"] == "d"
    assert collect.birth("plan_revisions", data) == "d"


def test_task_steps_tell_the_whole_story_with_times():
    day = "2026-12-18T"
    task = {"state": "verified", "state_changed_at": day + "12:00:00Z"}
    attempts = [{"id": 1, "number": 1, "outcome": "owner_retry", "created_at": day + "08:00:00Z", "ended_at": day + "09:30:00Z"},
                {"id": 2, "number": 2, "created_at": day + "09:30:00Z"}]
    invocations = [
        {"attempt_id": 1, "role": "worker", "status": "handed_off", "started_at": day + "08:00:00Z", "ended_at": day + "08:10:00Z"},
        {"attempt_id": 2, "role": "reviewer", "status": "handed_off", "started_at": day + "09:30:00Z", "ended_at": day + "09:35:00Z"}]
    evidence = [
        {"kind": "local_check", "check_id": "T-1", "result": "pass", "created_at": day + "08:10:00Z"},
        {"kind": "local_check", "check_id": "T-2", "result": "fail", "created_at": day + "08:10:00Z"},
        {"kind": "review", "result": "pass", "created_at": day + "09:35:00Z"},
        {"kind": "ci", "result": "pass", "created_at": day + "09:50:00Z"},
        {"kind": "ci", "check_id": "second", "result": "pass", "created_at": day + "09:50:00Z"},
        {"kind": "merge", "result": "pass", "created_at": day + "10:20:00Z"}]
    checks = [
        {"name": "check", "status": "in_progress", "started_at": day + "08:11:00Z", "observed_at": day + "08:12:00Z"},
        {"name": "check", "status": "completed", "conclusion": "success", "started_at": day + "09:36:00Z", "observed_at": day + "09:49:00Z"}]
    got = [(s["name"], s["result"], s["start"][11:16], s["end"] and s["end"][11:16])
           for s in model.task_steps(task, attempts, invocations, evidence, checks)]
    assert got == [
        ("Worker session", "finished", "08:00", "08:10"), ("Local checks (2)", "failed: T-2", "08:10", "08:10"),
        ("Blocked until retried", "retried", "08:10", "09:30"), ("CI: check", "replaced by a newer attempt", "08:11", "09:30"),
        ("Reviewer session", "finished", "09:30", "09:35"), ("Review result", "pass", "09:35", "09:35"),
        ("CI: check", "success", "09:36", "09:49"), ("Required CI result", "pass", "09:50", "09:50"),
        ("Waiting for merge", "merged", "09:50", "10:20"), ("Merged", "pass", "10:20", "10:20")]


def test_task_steps_show_what_is_still_going():
    task = {"state": "awaiting_human_merge", "state_changed_at": "2026-12-18T10:00:00Z"}
    (step,) = model.task_steps(task, [], [], [], [])
    assert (step["name"], step["result"], step["end"]) == ("Waiting for merge", "now", None)
    assert model.task_steps({"state": "queued"}, [], [], [], []) == []
    assert all("steps" in n for n in model.epic_graphs(rows())[(H, "1")]["nodes"])
