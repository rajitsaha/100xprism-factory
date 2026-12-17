"""What leaves a machine, and the scrub of what earlier releases uploaded."""

import json
import uuid

import pytest

from prism_ledger import collect as c
from prism_ledger import migrate, minimize
from test_lineage import OWNER, ledger, server  # noqa: F401  (fixtures)

PATH_KEY = "/Users/someone/.codex/sessions/2026/12/rollout.jsonl"


def test_factory_columns_are_an_allowlist():
    attempt = {"id": 1, "task_pk": 2, "lease_token": "secret", "worktree_id": "w", "created_at": "t"}
    assert minimize.row("factory", "attempts", attempt) == {"id": 1, "task_pk": 2, "created_at": "t"}
    inv = {"id": "INV-1", "inbox": "/Users/someone/inbox", "pid": 7, "pgid": 7, "terminal_id": "x",
           "context": json.dumps({"provider": "codex", "activity": "review", "brief": "private", "nested": {}})}
    assert minimize.row("factory", "invocations", inv) == {
        "id": "INV-1", "context": json.dumps({"activity": "review", "provider": "codex"}, sort_keys=True)}
    assert minimize.row("factory", "repos", {"id": 1, "canonical": "github.com/o/r", "origin_url": "git@corp:x"}) == {
        "id": 1, "canonical": "github.com/o/r"}
    for table in ("events", "usage_reports", "external_actions", "releases", "nope"):
        assert minimize.row("factory", table, {"id": 1}) is None
    assert minimize.row("other", "repos", {"id": 1}) is None
    assert minimize.row("factory", "repos", "not a row") is None


@pytest.mark.parametrize("context,kept", [
    ({"provider": "claude"}, json.dumps({"provider": "claude"})),
    ("not json", None), (json.dumps([1]), None), (None, None), ("", ""),
])
def test_invocation_context(context, kept):
    assert minimize.row("factory", "invocations", {"id": "I", "context": context})["context"] == kept


def test_plan_revisions_keep_only_the_graph():
    doc = json.dumps({"goal": "secret", "tasks": [{"id": "T-1", "depends_on": [], "title": "secret"}]})
    out = minimize.row("factory", "plan_revisions", {"id": 1, "document": doc, "digest": "d"})
    assert "secret" not in out["document"] and out["digest"] == "d"


def test_session_summaries_lose_paths_and_process_ids():
    summary = {"cwd": "/Users/someone/p", "projdir": "x", "session_id": "s", "agent_id": "a", "mtime": 1, "size": 2,
               "project": "/srv/work/app", "by_day_model": {"2026-12-01": {}}}
    row = {"session_key": PATH_KEY, "tool": "codex", "project": "/srv/work/app", "summary_json": json.dumps(summary),
           "updated_at": "t", "extra": "dropped"}
    (table, pk, out), = minimize.rows("tokens", [("session_summaries", PATH_KEY, row)])
    assert out["session_key"].startswith("path:") and pk == out["session_key"] and PATH_KEY not in json.dumps(out)
    assert out["project"] == "app" and "extra" not in out
    assert json.loads(out["summary_json"]) == {"project": "app", "by_day_model": {"2026-12-01": {}}}
    assert minimize.row("tokens", "session_summaries", {"session_key": "k", "project": "~/p"})["project"] == "~/p"
    assert minimize.row("tokens", "session_summaries", {"session_key": "k", "summary_json": "{"})["summary_json"] is None
    assert minimize.row("tokens", "session_summaries", {"session_key": "k", "summary_json": "[1]"})["summary_json"] is None
    assert minimize.project_label("/") is None and minimize.project_label(None) is None
    assert minimize.session_key("abc-123") == "abc-123"
    assert minimize.rows("tokens", [("session_contributions", "k", {"contribution_key": "k"})]) == []
    assert minimize.row("tokens", "session_summaries", {"session_key": "k", "summary_json": json.dumps({"a": 1})}) == {
        "session_key": "k", "project": None, "summary_json": json.dumps({"a": 1})}


def test_migration_scrubs_rows_uploaded_by_earlier_releases(ledger):
    import psycopg
    from psycopg.types.json import Jsonb

    secret_attempt = {"id": 1, "task_pk": 1, "lease_token": "secret", "created_at": "t"}
    summary = {"session_key": PATH_KEY, "tool": "codex", "project": "/srv/app",
               "summary_json": json.dumps({"cwd": "/Users/someone/x", "by_day_model": {}})}
    dup = {**summary, "session_key": "/dup"}  # stored twice: under its path and, already clean, under its hash
    rows = [("factory", "attempts", "1", secret_attempt), ("factory", "events", "9", {"id": 9, "payload": "x"}),
            ("factory", "repos", "1", {"id": 1, "canonical": "github.com/o/r"}),
            ("tokens", "session_summaries", PATH_KEY, summary), ("tokens", "session_summaries", "/dup", dup),
            ("tokens", "session_summaries", minimize.session_key("/dup"), minimize.row("tokens", "session_summaries", dup))]
    with psycopg.connect(ledger) as pg:
        for source, tbl, pk, data in rows:
            for table in ("raw_rows", "raw_history"):
                pg.execute(f"INSERT INTO ledger.{table} (owner_id, source, host, tbl, pk, data, row_hash)"
                           " VALUES (%s, %s, 'mac', %s, %s, %s, 'old')", (OWNER, source, tbl, pk, Jsonb(data)))
        pg.execute("INSERT INTO ledger.session_usage (owner_id, host, session_key, tool, project, day, model)"
                   " VALUES (%s, 'mac', %s, 'codex', '/srv/app', '2026-12-01', 'm')", (OWNER, PATH_KEY))
        pg.execute("INSERT INTO ledger.runs (owner_id, host, status, detail) VALUES (%s, 'mac', 'ok',"
                   " 'factory: sqlite /Users/someone/f.db; lineage: first'), (%s, 'mac', 'failed', 'boom /Users/x')",
                   (OWNER, OWNER))
        pg.execute("DELETE FROM ledger.schema_migrations WHERE version = %s", (migrate.LATEST,))
    out = migrate.apply(ledger)
    assert out["applied"][0]["scrubbed"]["deleted"] == 2
    with psycopg.connect(ledger) as pg:
        text = json.dumps([r[0] for r in pg.execute("SELECT data FROM ledger.raw_rows")]) + json.dumps(
            [r[0] for r in pg.execute("SELECT data FROM ledger.raw_history")])
        assert not any(s in text for s in ("secret", "/Users/someone", PATH_KEY, '"/dup"'))
        assert pg.execute("SELECT count(*) FROM ledger.raw_rows WHERE tbl = 'events'").fetchone()[0] == 0
        assert pg.execute("SELECT count(*) FROM ledger.raw_rows WHERE row_hash = 'old'").fetchone()[0] == 2  # already clean: untouched
        assert pg.execute("SELECT session_key, project FROM ledger.session_usage").fetchone() == (
            minimize.session_key(PATH_KEY), "app")
        assert [r[0] for r in pg.execute("SELECT detail FROM ledger.runs ORDER BY id")] == [
            "factory: sqlite; lineage: first", "failed"]


def test_migrate_guards(server):
    import psycopg

    url = f"{server}/l_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
        pg.execute(f"CREATE DATABASE {url.rsplit('/', 1)[1]}")
    with psycopg.connect(url) as pg:
        assert migrate.current(pg) == 0
        with pytest.raises(migrate.MigrationError, match="version 0"):
            migrate.require(pg)
    with pytest.raises(migrate.MigrationError, match="32 characters"):
        migrate.set_portal_password(url, "short")
    first = migrate.apply(url)
    assert first["version"] == 2 and "set --admin-email" in first["waiting"]
    with pytest.raises(c.SourceError, match="no owner"), psycopg.connect(url) as pg:
        c.direct_owner(pg)
    assert migrate.apply(url, bootstrap_owner=OWNER)["version"] == migrate.LATEST
    assert migrate.apply(url)["applied"] == []


def test_cli_migrate(server, monkeypatch, capsys):
    import io

    import psycopg

    from prism_ledger import cli
    url = f"{server}/l_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
        pg.execute(f"CREATE DATABASE {url.rsplit('/', 1)[1]}")
    monkeypatch.setenv("PRISM_LEDGER_DATABASE_URL", url)
    monkeypatch.setattr("sys.stdin", io.StringIO("x" * 40 + "\n"))
    assert cli.main(["migrate", "--admin-email", "a@example.com", "--portal-password-stdin"]) == 3
    assert json.loads(capsys.readouterr().out)["version"] == 2
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    with pytest.raises(SystemExit, match="32 characters"):
        cli.main(["migrate", "--portal-password-stdin"])
    monkeypatch.setenv("PRISM_LEDGER_OWNER_ID", OWNER)
    with pytest.raises(SystemExit, match="schema is at version 2"):
        cli.main(["collect"])
