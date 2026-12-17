"""AI sessions report (the former 8787 dashboard) and its read-only search."""

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal

from prism_ledger import insights
from prism_ledger.scanner import pricing
from prism_ledger.scanner.store import TokenStore

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
OPUS = {"input": 1000, "output": 2000, "cache_read": 1_000_000, "cache_write": 10_000}
SOL = {"input": 5000, "output": 500, "cache_read": 20_000, "cache_write": 0}
UNPRICED = {"input": 300, "output": 100, "cache_read": 0, "cache_write": 0}


def price(tokens, model):
    return pricing.cost_of_decimal(tokens, model, allow_fallback=False)


def summaries():
    claude = {
        "session_key": "claude-code:a", "tool": "claude-code", "project": "~/a", "msgs": 3,
        "by_day_model": {"2026-12-15": {"claude-opus-5-5": OPUS}, "2026-11-01": {"claude-opus-5-5": OPUS},
                         "unknown": {"claude-opus-5-5": OPUS}},
        "first_activity": "2026-11-01T10:00:00Z", "last_activity": "2026-12-15T10:00:00Z",
        "context_growth": {"first_context_tokens": 10, "max_context_tokens": 90},
        "first_fixed": 20000, "first_fixed_day": "2026-12-15",
        "comp_by_day": {"2026-12-15": {"files_read": 4000, "prompts": 400}, "2026-11-01": {"logs": 4}},
        "main_subagent_by_day": {"2026-12-15": {"main": {"input": 3}, "subagent": {"input": 1}}, "2026-11-01": {"main": {}}},
        "by_skill_day_model": {"2026-12-15": {"/gate": {"claude-opus-5-5": {"output": 1000}}},
                               "2026-11-01": {"/old": {"claude-opus-5-5": {"output": 1}}}},
        "skill_invocations_by_day": {"2026-12-15": {"/gate": 2}, "2026-11-01": {"/old": 1}},
        "skill_exact": ["/gate"],
    }
    codex = {  # an older summary: no per-day skills or content, so they count on its last day
        "session_key": "codex:b", "tool": "codex", "project": "~/b", "msgs": 1, "historical": True,
        "by_day_model": {"2026-12-16": {"gpt-6.2-sol": SOL, "no-such-model": UNPRICED}},
        "last_activity": "2026-12-16T09:00:00Z", "first_activity": "2026-12-16T08:00:00Z",
        "by_skill_model": {"/review": {"gpt-6.2-sol": {"input": 5000}}}, "skill_invocations": {"/review": 1},
        "comp": {"model_output": 400}, "first_fixed": 30000,
    }
    cursor = {"session_key": "cursor:c", "tool": "cursor", "project": "~/a", "activity_only": True,
              "activity": {"day": "2026-12-16", "messages": 7}}
    old_cursor = {**cursor, "session_key": "cursor:d", "activity": {"day": "2026-10-01", "messages": 1}}
    empty = {"session_key": "claude-code:e", "tool": "claude-code", "by_day_model": {"unknown": {"x": OPUS}}}
    return [claude, codex, cursor, old_cursor, empty]


def test_report_prices_known_models_and_keeps_the_rest_unpriced():
    r = insights.report(summaries(), days=30, now=NOW)
    t = r["totals"]
    assert t["sessions"] == 2 and t["messages"] == 4
    assert Decimal(str(t["cost_usd"])) == round(price(OPUS, "claude-opus-5-5") + price(SOL, "gpt-6.2-sol"), 4)
    assert t["unpriced_tokens"] == sum(UNPRICED.values())
    assert t["tokens"] == sum(OPUS.values()) + sum(SOL.values()) + sum(UNPRICED.values())
    assert r["coverage"]["priced_pct"] == round(100 * (1 - t["unpriced_tokens"] / t["tokens"]), 1)
    assert r["coverage"]["first_day"] == "2026-12-15"
    assert insights.report([], now=NOW)["coverage"]["priced_pct"] == 100.0
    assert r["coverage"]["usage_sources"] == {"claude-code": 1, "codex": 1}
    assert r["coverage"]["activity_only"] == {"cursor": {"sessions": 1, "messages": 7}}
    assert r["model_order"] == ["claude-opus-5-5", "gpt-6.2-sol"]  # priced models only, by lifetime spend
    unpriced = next(m for m in r["by_model"] if m["model"] == "no-such-model")
    assert unpriced["cost_usd"] is None and unpriced["cache"]["saving_usd"] == 0
    assert {d["day"] for d in r["by_day"]} == {"2026-12-15", "2026-12-16"}
    assert sum(r["purpose"].values()) == t["cost_usd"]


def test_period_cost_ignores_the_range_and_all_time_includes_older_days():
    r = insights.report(summaries(), days=7, now=NOW)
    lifetime = price(OPUS, "claude-opus-5-5") * 2 + price(SOL, "gpt-6.2-sol")
    assert r["period_cost"]["lifetime"] == round(float(lifetime), 2)
    assert r["period_cost"]["today"] == 0
    assert r["period_cost"]["week"] == r["period_cost"]["month"] == round(float(lifetime - price(OPUS, "claude-opus-5-5")), 2)
    everything = insights.report(summaries(), days=None, now=NOW)
    assert everything["totals"]["cost_usd"] == round(float(lifetime), 4)
    assert everything["skills"][0]["skill"] in ("/gate", "/review", "/old")


def test_sessions_skills_agents_context_and_projects():
    r = insights.report(summaries(), days=30, now=NOW)
    first = r["sessions"][0]
    assert first["session_key"] == "claude-code:a" and first["context_growth"]["max_context_tokens"] == 90
    assert r["sessions"][1]["historical"] is True
    assert r["sessions"][1]["model_costs"]["no-such-model"] is None
    skills = {s["skill"]: s for s in r["skills"]}
    assert set(skills) == {"/gate", "/review"}
    assert skills["/gate"]["invocations"] == 2 and skills["/gate"]["exact"] is True
    opus_day = price(OPUS, "claude-opus-5-5")
    assert Decimal(str(skills["/gate"]["cost_usd"])) == round(opus_day * 1000 / sum(OPUS.values()), 4)
    assert skills["/review"]["invocations"] == 1 and skills["/review"]["tools"] == ["codex"]
    assert r["agents"]["main"] == round(float(opus_day) * 3 / 4, 4)
    assert r["bloat"] == {"median": 30000, "average": 25000, "samples": 2}
    comp = {c["category"]: c["tokens"] for c in r["composition"]}
    assert comp == {"code / files read": 1000, "your prompts": 100, "model output (prose)": 100}
    assert [p["project"] for p in r["by_project"]] == ["~/a", "~/b"]
    assert r["by_project"][0]["first_day"] == r["by_project"][0]["last_day"] == "2026-12-15"
    assert r["projects"] == ["?", "~/a", "~/b"]


def test_project_filter_keeps_model_colours_stable():
    everyone = insights.report(summaries(), days=30, now=NOW)
    only_b = insights.report(summaries(), days=30, project="~/b", now=NOW)
    assert only_b["totals"]["sessions"] == 1 and only_b["model_order"] == everyone["model_order"]


def test_suggestions_rank_by_impact():
    base = {"totals": {"tokens": 1000, "unpriced_tokens": 0, "cost_usd": 10.0, "input": 900, "cache_read": 100},
            "bloat": {"median": 40000, "samples": 10},
            "sessions": [{"msgs": 2, "model_costs": {"claude-opus-5-5": 3.0, "gpt-x": None}}],
            "composition": [{"category": "code / files read", "tokens": 900_000}, {"category": "your prompts", "tokens": 100}],
            "skills": [{"skill": "/big", "cost_usd": 100.0, "invocations": 2}, {"skill": "/a", "cost_usd": 1.0, "invocations": 1},
                       {"skill": "/b", "cost_usd": 1.0, "invocations": 1}],
            "purpose": {"input": 1.0, "output": 9.0, "cache_read": 0.0, "cache_write": 0.0}}
    titles = [s["title"] for s in insights.suggestions(base, limit=10)]
    assert set(titles) == {"Shrink fixed context", "Route short tasks by difficulty", "Stabilize reusable context",
                           "Narrow file retrieval", "Right-size an expensive skill", "Compress narration, not reasoning"}
    impacts = [s["impact_usd"] for s in insights.suggestions(base, limit=10)]
    assert impacts == sorted(impacts, reverse=True)
    quiet = {"totals": {"tokens": 0, "unpriced_tokens": 0, "cost_usd": 0, "input": 0, "cache_read": 0},
             "bloat": {"median": 0, "samples": 0}, "sessions": [{"msgs": 9, "model_costs": {"claude-opus-5-5": 9}}],
             "composition": [], "skills": [{"skill": "/a", "cost_usd": 1, "invocations": 1}],
             "purpose": dict.fromkeys(("input", "output", "cache_read", "cache_write"), 0.0)}
    assert insights.suggestions(quiet) == []
    even = {**quiet, "skills": [{"skill": "/a", "cost_usd": 1, "invocations": 1}, {"skill": "/b", "cost_usd": 1, "invocations": 1}],
            "totals": {**quiet["totals"], "input": 1, "cache_read": 9}}
    assert insights.suggestions(even) == []


def write_scanner_db(path, rows):
    store = TokenStore(str(path))
    try:
        with store.transaction():
            for s in rows:
                store.conn.execute("INSERT INTO session_summaries VALUES (?,?,?,?,0)",
                                   (s["session_key"], s["tool"], s.get("project"), json.dumps(s)))
    finally:
        store.close()


def test_load_reads_the_scanner_database_read_only(tmp_path, monkeypatch):
    db = tmp_path / "scanner" / "tokens.sqlite3"
    db.parent.mkdir()
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(db))
    assert insights.load() == []
    write_scanner_db(db, summaries()[:2])
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO session_summaries VALUES ('bad','x',NULL,'not json',0)")
    conn.execute("INSERT INTO session_summaries VALUES ('list','x',NULL,'[1]',0)")
    conn.commit()
    conn.close()
    before = db.stat().st_mtime_ns
    loaded = insights.load()
    assert sorted(s["session_key"] for s in loaded) == ["claude-code:a", "codex:b"]
    assert db.stat().st_mtime_ns == before


def test_search_only_when_enabled_and_never_writes(tmp_path, monkeypatch):
    db = tmp_path / "scanner" / "tokens.sqlite3"
    db.parent.mkdir()
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(db))
    assert insights.search("x") == {"enabled": False, "results": []}
    write_scanner_db(db, [])
    assert insights.search("x") == {"enabled": False, "results": []}
    store = TokenStore(str(db))
    store.enable_search()
    store.put_content("claude-code:a", "claude-code", "~/a", [
        {"role": "user", "text": "please fix the dashboard <script>", "timestamp": "2026-12-16T10:00:00Z", "sequence": 1},
        {"role": "assistant", "text": "older dashboard note", "timestamp": "2026-10-01T10:00:00Z", "sequence": 2}])
    store.close()
    found = insights.search("dashboard", now=NOW)
    assert found["enabled"] and len(found["results"]) == 2
    recent = insights.search("dashboard", days=30, project="~/a", now=NOW)["results"]
    assert len(recent) == 1 and any(seg["matched"] for seg in recent[0]["segments"])
    (db.parent / "content-search-disabled").write_text("")
    assert insights.search("dashboard")["enabled"] is False


def test_sessions_and_search_routes(tmp_path, monkeypatch):
    import http.client
    import socket
    import threading
    import time

    from prism_ledger import dashboard

    db = tmp_path / "scanner" / "tokens.sqlite3"
    db.parent.mkdir()
    write_scanner_db(db, summaries()[:2])
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(db))
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    threading.Thread(target=dashboard.serve, args=(None, port), daemon=True).start()
    for _ in range(50):
        if dashboard._dashboard_running(port):
            break
        time.sleep(0.05)

    def get(path):
        conn = http.client.HTTPConnection("127.0.0.1", port)
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    status, body = get("/api/sessions?days=all&project=~/b")
    assert status == 200 and body["totals"]["sessions"] == 1
    assert get("/api/search?q=x&days=all") == (200, {"enabled": False, "results": []})
    assert get("/api/sessions?days=nope") == (500, {"error": "ValueError"})
