"""The agent session that drove Factory is priced as the epic's orchestration, never twice."""

from datetime import date, datetime, timedelta, timezone

import pytest

from prism_ledger import dashboard, model

TODAY = datetime.now(timezone.utc).date()
DAY = TODAY.isoformat()
YESTERDAY = (TODAY - timedelta(days=1)).isoformat()
CLAUDE = "claude-code:9b470ce6-e87d-44bb-81ed-f1bad462363f"
CODEX = "codex:01a27eed-ffab-72a3-9c1e-2b0c4d5e6f70"


def factory_rows(*orchestrator):
    rows = [
        ("", "mac", "", "repos", "1", {"id": 1, "canonical": "github.com/acme/shop", "created_at": "2026-01-01"}),
        ("", "mac", "", "epics", "1", {"id": 1, "repo_id": 1, "epic_id": "EPIC-1", "title": "Checkout",
                                        "status": "approved", "updated_at": f"{DAY}T10:00:00Z"}),
        ("", "mac", "", "epics", "2", {"id": 2, "repo_id": 1, "epic_id": "EPIC-2", "title": "Search",
                                        "status": "approved", "updated_at": f"{DAY}T10:00:00Z"}),
    ]
    for i, d in enumerate(orchestrator):
        rows.append(("", "mac", "", "orchestrator_sessions", str(i), {"repo_id": 1, "commands": 1, **d}))
    return rows


def session(key, day, model_id="claude-opus-5-5", output=1_000_000, host="mac"):
    return {"owner": "", "host": host, "session_key": key, "tool": key.split(":")[0], "project": "~/shop",
            "day": day, "model": model_id, "input_tokens": 0, "output_tokens": output,
            "cache_read_tokens": 0, "cache_creation_tokens": 0}


def summary(factory, sessions, days=30):
    return dashboard.from_rows(factory, sessions, [], days, None, "postgres")


def test_a_session_that_drove_an_epic_is_its_orchestration_not_an_ai_session():
    tool, sid = CLAUDE.split(":")
    d = summary(factory_rows({"epic_pk": 1, "tool": tool, "session_id": sid, "day": DAY, "commands": 3}),
                [session(CLAUDE, DAY), session(CODEX, DAY, "gpt-5.6-sol")])
    k = d["kpi"]
    assert k["orchestrator_sessions"] == 1 and k["invocations"] == 0  # no Factory agent ran
    assert k["orchestrator_cost_usd"] == pytest.approx(20.0)  # 1M output tokens of opus-5-5 at $20/M
    assert k["known_cost_usd"] == pytest.approx(20.0)
    assert [s["session_key"] for s in d["external_sessions"]] == [CODEX]  # moved out of AI sessions
    assert d["external_token_totals"]["output_tokens"] == 1_000_000
    orchestration = [t for t in d["by_task"] if t["orchestration"]]
    assert [(t["epic"], t["task"], t["invocations"]) for t in orchestration] == [("EPIC-1", None, 1)]
    assert [(r["role"], r["invocations"]) for r in d["by_day"]] == [("orchestrator", 1)]
    assert d["invocation_usage"] == []  # agent runs only


def test_a_day_split_between_two_epics_by_commands_and_other_days_stay_ai_sessions():
    tool, sid = CODEX.split(":")
    d = summary(factory_rows({"epic_pk": 1, "tool": tool, "session_id": sid, "day": DAY, "commands": 3},
                             {"epic_pk": 2, "tool": tool, "session_id": sid, "day": DAY, "commands": 1}),
                [session(CODEX, DAY, "gpt-5.6-sol", output=4_000_000), session(CODEX, YESTERDAY, "gpt-5.6-sol")])
    by_epic = {t["epic"]: t for t in d["by_task"] if t["orchestration"]}
    assert by_epic["EPIC-1"]["cost_usd"] == pytest.approx(60.0) and by_epic["EPIC-2"]["cost_usd"] == pytest.approx(20.0)
    assert by_epic["EPIC-1"]["tokens"] == 3_000_000
    assert d["external_token_totals"]["output_tokens"] == 1_000_000  # yesterday was not orchestration
    assert d["kpi"]["orchestrator_sessions"] == 1


def test_no_epic_unknown_tools_other_hosts_and_unpriced_models():
    tool, sid = CLAUDE.split(":")
    factory = factory_rows({"epic_pk": 0, "tool": tool, "session_id": sid, "day": DAY},
                           {"epic_pk": 1, "tool": "cursor", "session_id": "x", "day": DAY},
                           {"epic_pk": 1, "tool": tool, "session_id": "", "day": DAY})
    d = summary(factory, [session(CLAUDE, DAY, "mystery-model"), session(CLAUDE, DAY, host="other-mac")])
    orchestration = [t for t in d["by_task"] if t["orchestration"]]
    assert [(t["epic"], t["cost_usd"]) for t in orchestration] == [(None, None)]  # priced only at real rates
    assert d["kpi"]["orchestrator_unpriced_tokens"] == 1_000_000
    assert [s["host"] for s in d["external_sessions"]] == ["other-mac"]  # same id elsewhere: not this session


def test_the_newest_copy_counts_once_and_the_range_is_by_day():
    tool, sid = CLAUDE.split(":")
    row = {"epic_pk": 1, "tool": tool, "session_id": sid, "day": DAY}
    factory = factory_rows({**row, "commands": 1}, {**row, "commands": 4})  # e.g. two collected copies
    rows, claimed = model.orchestrator_rows(dashboard.scoped(factory), [session(CLAUDE, DAY)])
    assert len(rows) == 1 and claimed == {("", "mac", CLAUDE, DAY)}
    start = (TODAY - timedelta(days=7)).isoformat()
    d = summary(factory_rows({**row, "day": start}), [session(CLAUDE, start)], days=7)
    assert d["kpi"]["orchestrator_sessions"] == 1 and d["external_sessions"] == []  # the range's first day counts
    assert model.orchestrator_rows([], [session(CLAUDE, DAY)]) == ([], set())
    summarize = model.summarize(rows, [], [], [], 7, None, now=datetime.combine(date.fromisoformat(DAY),
                                                                                    datetime.min.time(), timezone.utc))
    assert summarize["kpi"]["orchestrator_sessions"] == 1


def test_a_negative_or_zero_command_count_cannot_break_the_page():
    tool, sid = CODEX.split(":")
    d = summary(factory_rows({"epic_pk": 1, "tool": tool, "session_id": sid, "day": DAY, "commands": -1},
                             {"epic_pk": 2, "tool": tool, "session_id": sid, "day": DAY, "commands": 0}),
                [session(CODEX, DAY, "gpt-5.6-sol", output=2_000_000)])
    by_epic = {t["epic"]: t["cost_usd"] for t in d["by_task"] if t["orchestration"]}
    assert by_epic == {"EPIC-1": pytest.approx(20.0), "EPIC-2": pytest.approx(20.0)}  # each counts as one command


def test_one_members_rows_never_claim_another_members_session():
    tool, sid = CLAUDE.split(":")
    row = ("member-a", "mac", "", "orchestrator_sessions", "9",
           {"repo_id": 1, "epic_pk": 1, "tool": tool, "session_id": sid, "day": DAY, "commands": 1})
    factory = [("member-a", *r[1:]) for r in factory_rows()] + [row]
    mine, theirs = {**session(CLAUDE, DAY), "owner": "member-a"}, {**session(CLAUDE, DAY), "owner": "member-b"}
    d = summary(factory, [mine, theirs])
    assert d["kpi"]["orchestrator_sessions"] == 1
    assert d["external_token_totals"]["output_tokens"] == 1_000_000  # member B's session stays theirs


def test_live_sessions_take_the_owner_of_this_machines_stored_rows():
    stored = {**session(CLAUDE, YESTERDAY), "owner": "member-a"}
    live = [session(CLAUDE, DAY), session(CODEX, DAY, host="laptop")]
    merged = dashboard.merge_sessions([stored], live)
    assert [(r["host"], r["owner"]) for r in merged] == [("mac", "member-a"), ("laptop", None)]
