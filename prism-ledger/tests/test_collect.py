import os, sqlite3, subprocess, time, uuid, json
from pathlib import Path
import pytest
from prism_ledger import collect as c

def _factory(path: Path):
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE repos (id INTEGER PRIMARY KEY, canonical TEXT);
    CREATE TABLE epics (id INTEGER PRIMARY KEY, repo_id INT, epic_id TEXT);
    CREATE TABLE tasks (id INTEGER PRIMARY KEY, repo_id INT, task_id TEXT, epic_pk INT, issue_number INT, pr_number INT);
    CREATE TABLE attempts (id INTEGER PRIMARY KEY, task_pk INT);
    CREATE TABLE invocations (id TEXT PRIMARY KEY, attempt_id INT);
    CREATE TABLE usage (invocation_id TEXT PRIMARY KEY, repo_id INT, role TEXT, model TEXT, cost_source TEXT, status TEXT, first_at TEXT);
    CREATE TABLE usage_fields (invocation_id TEXT, field TEXT, value TEXT, PRIMARY KEY (invocation_id, field));
    CREATE TABLE events (id INTEGER PRIMARY KEY, kind TEXT);
    INSERT INTO repos VALUES (1,'github.com/o/r'); INSERT INTO epics VALUES (1,1,'EPIC-1');
    INSERT INTO tasks VALUES (1,1,'TASK-5',1,431,NULL); INSERT INTO attempts VALUES (1,1);
    INSERT INTO invocations VALUES ('INV-a',1),('INV-b',1);
    INSERT INTO usage VALUES ('INV-a',1,'worker','m','provider','final','2026-12-13T21:00:00Z'),
                             ('INV-b',1,'reviewer','m','unknown','final','2026-12-13T22:00:00Z');
    INSERT INTO usage_fields VALUES ('INV-a','cost_usd','1.5'),('INV-a','output_tokens','100'),('INV-b','cost_usd','9');
    """)
    db.commit(); db.close()

def test_read_and_flatten(tmp_path):
    _factory(tmp_path / "f.db")
    rows = c.read_rows(c.open_ro(tmp_path / "f.db"), c.FACTORY_TABLES)
    assert ("usage_fields", "INV-a|cost_usd") in {(t, pk) for t, pk, _ in rows}
    flat = c.flatten_sessions([("session_summaries", "k", {"session_key": "k", "tool": "claude-code", "project": "p",
        "summary_json": json.dumps({"by_day_model": {"2026-12-10": {"m": {"input": 1, "output": 2}}, "unknown": {"m": {}}}})})])
    assert flat == [{"session_key": "k", "tool": "claude-code", "project": "p", "day": "2026-12-10", "model": "m",
                     "input_tokens": 1, "output_tokens": 2, "cache_read_tokens": 0, "cache_creation_tokens": 0}]

@pytest.fixture(scope="module")
def pg_url():
    if os.environ.get("PRISM_LEDGER_TEST_URL"):
        yield os.environ["PRISM_LEDGER_TEST_URL"]; return
    name = f"prism-ledger-test-{uuid.uuid4().hex[:6]}"
    try:
        subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD=t", "-p", "127.0.0.1::5432",
                        "postgres:16-alpine"], check=True, capture_output=True)
    except Exception:
        pytest.skip("docker unavailable")
    port = subprocess.run(["docker", "port", name, "5432"], capture_output=True, text=True).stdout.split(":")[-1].strip()
    url = f"postgresql://postgres:t@127.0.0.1:{port}/postgres"
    import psycopg
    for _ in range(60):
        try:
            psycopg.connect(url).close(); break
        except Exception:
            time.sleep(0.5)
    from prism_ledger import migrate
    migrate.apply(url, bootstrap_owner="00000000-0000-4000-8000-000000000001")
    yield url
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)

def test_collect_idempotent_and_audited(tmp_path, monkeypatch, pg_url):
    import psycopg
    _factory(tmp_path / "f.db")
    monkeypatch.setenv("FACTORY_SQLITE_PATH", str(tmp_path / "f.db"))
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(tmp_path / "missing.db"))
    monkeypatch.setenv("PRISM_LEDGER_HOST", "test")
    first = c.collect(pg_url); second = c.collect(pg_url)
    assert first["rows_changed"] == first["rows_seen"] and second["rows_changed"] == 0
    db = sqlite3.connect(tmp_path / "f.db"); db.execute("UPDATE usage_fields SET value='2' WHERE field='cost_usd' AND invocation_id='INV-a'"); db.commit(); db.close()
    assert c.collect(pg_url)["rows_changed"] == 1
    with psycopg.connect(pg_url) as pg:
        rows = dict(pg.execute("SELECT invocation_id, cost_usd FROM ledger.factory_usage WHERE host='test'").fetchall())
        task = pg.execute("SELECT epic, task, issue, known_cost_usd, unknown_cost_invocations FROM ledger.spend_by_task").fetchone()
        hist = pg.execute("SELECT count(*) FROM ledger.raw_history WHERE pk='INV-a|cost_usd'").fetchone()[0]
    assert rows == {"INV-a": 2, "INV-b": None}   # unknown cost stays NULL, never 0
    assert task == ("EPIC-1", "TASK-5", 431, 2, 1)
    assert hist == 2

def test_dashboard_summary(tmp_path, monkeypatch, pg_url):
    from prism_ledger.dashboard import summary
    _factory(tmp_path / "f.db")
    monkeypatch.setenv("FACTORY_SQLITE_PATH", str(tmp_path / "f.db"))
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(tmp_path / "missing.db"))
    monkeypatch.setenv("PRISM_LEDGER_HOST", "dash")
    c.collect(pg_url)
    s = summary(pg_url, None, "github.com/o/r")
    assert s["repos"] == ["github.com/o/r"]
    assert s["kpi"]["unknown_cost_invocations"] >= 1
    assert {r["role"] for r in s["by_day"]} >= {"worker", "reviewer"}
    assert any(r["task"] == "TASK-5" and r["issue"] == 431 for r in s["by_task"])

def test_dashboard_rejects_foreign_host():
    import threading, http.client, socket
    from prism_ledger import dashboard
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    threading.Thread(target=dashboard.serve, args=("postgresql://unused", port), daemon=True).start()
    import time; time.sleep(0.3)
    def get(host):
        conn = http.client.HTTPConnection("127.0.0.1", port); conn.request("GET", "/", headers={"Host": host})
        return conn.getresponse().status
    assert get(f"127.0.0.1:{port}") == 200
    assert get(f"evil.example:{port}") == 403


OLD_PAGE = (b'<!doctype html><title>100xPrism dashboard</title><div id="work"></div>'
            b'<div id="usage-detail"></div>')  # what releases before /healthz served on "/"


@pytest.mark.parametrize("existing", ["current", "older", "other"])
def test_dashboard_port_collision(existing, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    import webbrowser
    from prism_ledger import dashboard

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if existing == "current" and self.path == "/healthz":
                body, kind = b'{"service": "prism-ledger-dashboard", "ok": true}', "application/json"
            else:
                body, kind = (OLD_PAGE if existing == "older" else b"other app"), "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    opened = []
    monkeypatch.setattr(webbrowser, "open", opened.append)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as holder:
        thread = Thread(target=holder.serve_forever)
        thread.start()
        try:
            port = holder.server_port
            if existing != "other":
                dashboard.serve(None, port, fallback_local=True, open_browser=True)
                assert opened == [f"http://127.0.0.1:{port}/"]
                with pytest.raises(SystemExit, match="already in use"):
                    dashboard.serve("postgresql://unused", port, open_browser=True)
                assert len(opened) == 1
            else:
                with pytest.raises(SystemExit, match="already in use. Choose another with --port"):
                    dashboard.serve(None, port, fallback_local=True, open_browser=True)
                assert opened == []
        finally:
            holder.shutdown()
            thread.join()


def test_collect_retries_connection_failures_then_succeeds(monkeypatch, capsys):
    psycopg = pytest.importorskip("psycopg")
    calls, slept = [], []
    def flaky(url):
        calls.append(url)
        if len(calls) < 3:
            raise psycopg.OperationalError("connection failed: No route to host")
        return {"ok": True}
    monkeypatch.setattr(c, "collect", flaky)
    assert c.collect_with_retry("postgresql://x", delays=(1, 2, 3), sleep=slept.append) == {"ok": True}
    assert slept == [1, 2]
    assert "Session pooler" in capsys.readouterr().err


def test_collect_gives_up_after_last_retry(monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    def down(url):
        raise psycopg.OperationalError("timeout expired")
    monkeypatch.setattr(c, "collect", down)
    slept = []
    with pytest.raises(psycopg.OperationalError):
        c.collect_with_retry("postgresql://x", delays=(1, 2), sleep=slept.append)
    assert slept == [1, 2]


def test_collect_does_not_retry_data_errors(monkeypatch):
    pytest.importorskip("psycopg")
    def bad(url):
        raise ValueError("bad row")
    monkeypatch.setattr(c, "collect", bad)
    with pytest.raises(ValueError):
        c.collect_with_retry("postgresql://x", delays=(1,), sleep=lambda s: pytest.fail("slept"))


def _local_env(tmp_path, monkeypatch, host):
    _factory(tmp_path / "f.db")
    monkeypatch.setenv("FACTORY_SQLITE_PATH", str(tmp_path / "f.db"))
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(tmp_path / "missing.db"))
    monkeypatch.setenv("PRISM_LEDGER_HOST", host)


def test_local_summary_needs_no_postgres(tmp_path, monkeypatch):
    from prism_ledger.dashboard import summary
    _local_env(tmp_path, monkeypatch, "local")
    s = summary(None, None, None)
    assert s["source"] == "local" and s["runs"] == []
    assert s["kpi"]["known_cost_usd"] == 1.5
    assert s["kpi"]["unknown_cost_invocations"] == 1          # unknown cost is never counted as 0
    task = next(r for r in s["by_task"] if r["task"] == "TASK-5")
    assert (task["epic"], task["issue"], task["cost_usd"], task["unknown"]) == ("EPIC-1", 431, 1.5, 1)
    assert s["work"][0]["epic"] == "EPIC-1" and s["work"][0]["tasks"] == 1


def test_local_and_postgres_summaries_agree(tmp_path, monkeypatch, pg_url):
    from prism_ledger.dashboard import summary
    import psycopg
    _local_env(tmp_path, monkeypatch, "parity")
    with sqlite3.connect(c.factory_db()) as db:
        db.executescript("""
        CREATE TABLE evidence (id INTEGER PRIMARY KEY, task_pk INT, kind TEXT, check_id TEXT,
                               result TEXT, sha TEXT, created_at TEXT);
        INSERT INTO evidence VALUES (1,1,'local_check','unit','pass','head','2026-12-13T21:00:00Z'),
                                    (2,1,'review','review','pass','head','2026-12-13T21:00:00Z');
        CREATE TABLE github_check_runs (task_pk INT, run_id TEXT, pr_number INT, name TEXT, sha TEXT,
            status TEXT, conclusion TEXT, url TEXT, started_at TEXT, observed_at TEXT,
            PRIMARY KEY (task_pk, run_id));
        INSERT INTO github_check_runs VALUES (1,'job-1',107,'ci unit','head','queued',NULL,
            'https://github.com/o/r/actions/runs/1',NULL,'2026-12-13T22:00:00Z');
        """)
    c.collect(pg_url)  # creates the schema
    with psycopg.connect(pg_url) as pg:  # the dashboard sums every host; keep only this one
        pg.execute("DELETE FROM ledger.raw_rows WHERE host <> 'parity'")
        pg.execute("DELETE FROM ledger.session_usage WHERE host <> 'parity'")
    local, pg = summary(None, None, "github.com/o/r"), summary(pg_url, None, "github.com/o/r")
    assert [r["name"] for r in local["test_runs"]["local"]] == ["unit"]
    assert [(r["pr"], r["status"]) for r in local["test_runs"]["github"]] == [(107, "queued")]
    for key in ("kpi", "by_day", "by_task", "by_model", "work", "test_runs"):
        assert local[key] == pg[key], key


def test_unknown_cost_task_stays_unknown():
    from prism_ledger import model
    factory = [("h", "usage", {"invocation_id": "I", "repo_id": 1, "cost_source": "unknown", "first_at": "2026-12-01T00:00:00Z"}),
               ("h", "usage_fields", {"invocation_id": "I", "field": "cost_usd", "value": "9"})]
    s = model.summarize(model.usage_rows(factory), [], [], [], None, None)
    assert s["by_task"][0]["cost_usd"] is None and s["kpi"]["known_cost_usd"] == 0


def test_days_filter_and_work_progress():
    from datetime import datetime, timezone
    from prism_ledger import model
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    factory = [("h", "repos", {"id": 1, "canonical": "github.com/o/r"}),
               ("h", "epics", {"id": 1, "repo_id": 1, "epic_id": "EPIC-1", "title": "t", "status": "approved", "updated_at": "x"}),
               ("h", "tasks", {"id": 1, "epic_pk": 1, "state": "verified"}),
               ("h", "tasks", {"id": 2, "epic_pk": 1, "state": "running"}),
               ("h", "tasks", {"id": 3, "epic_pk": 1, "state": "cancelled"}),
               ("h", "tasks", {"id": 4, "epic_pk": 1, "state": "verified", "removed_rev": 2}),
               ("h", "usage", {"invocation_id": "old", "repo_id": 1, "first_at": "2026-10-01T00:00:00Z"}),
               ("h", "usage", {"invocation_id": "new", "repo_id": 1, "first_at": "2026-12-15T00:00:00Z"})]
    sessions = [{"host": "h", "session_key": "s", "day": "2026-12-15", "model": "m", "input_tokens": 1, "output_tokens": 2,
                 "cache_read_tokens": 0, "cache_creation_tokens": 0},
                {"host": "h", "session_key": "s", "day": "2026-01-01", "model": "m", "input_tokens": 5, "output_tokens": 0,
                 "cache_read_tokens": 0, "cache_creation_tokens": 0}]
    s = model.summarize(model.usage_rows(factory), sessions, model.work_rows(factory), [], 30, None, now=now)
    assert s["kpi"]["invocations"] == 1
    assert [r["tokens"] for r in s["sessions"]] == [3]
    w = s["work"][0]
    assert (w["tasks"], w["done"], w["open"], w["stopped"]) == (3, 1, 1, 1)


def test_auto_mode_falls_back_to_local_when_postgres_is_down(tmp_path, monkeypatch):
    from prism_ledger import dashboard
    _local_env(tmp_path, monkeypatch, "fb")
    def down(url):
        raise OSError("unreachable")
    monkeypatch.setattr(dashboard, "load_postgres", down)
    s = dashboard.summary_or_local("postgresql://x", None, None, fallback_local=True)
    assert s["source"] == "local" and "Postgres unavailable" in s["fallback"]
    with pytest.raises(OSError):
        dashboard.summary_or_local("postgresql://x", None, None, fallback_local=False)


def test_factory_codex_tokens_are_separate_from_external_sessions():
    from prism_ledger import model
    factory = [
        ("h", "invocations", {"id": "i", "context": '{"provider":"codex"}'}),
        ("h", "usage", {"invocation_id": "i", "first_at": "2026-12-15T00:00:00Z",
                        "role": "reviewer", "cost_source": "unknown"}),
        ("h", "usage_fields", {"invocation_id": "i", "field": "input_tokens", "value": "12"}),
        ("h", "usage_fields", {"invocation_id": "i", "field": "cache_read_tokens", "value": "8"}),
    ]
    data = model.summarize(model.usage_rows(factory), [], [], [], None, None)
    assert data["sessions"] == []
    assert data["factory_sessions"][0]["model"] == "Codex · reviewer"
    assert data["factory_sessions"][0]["tokens"] == 20
    assert data["kpi"]["unknown_cost_invocations"] == 1
    assert data["by_model"][0]["cost_usd"] is None
    assert data["by_model"][0]["unknown"] == 1


def test_activity_and_pr_rollups_do_not_add_usage_to_session_total():
    from prism_ledger import model
    factory = [
        ("h", "usage", {"invocation_id": "external", "pr_number": 12, "provider": "codex",
                        "activity": "design", "first_at": "2026-12-15T00:00:00Z", "cost_source": "estimated",
                        "activity_breakdown": '{"document_reading":{"input_tokens":"80"},'
                                              '"unallocated":{"input_tokens":"20","cost_usd":"0.02"}}'}),
        ("h", "usage_fields", {"invocation_id": "external", "field": "input_tokens", "value": "100"}),
        ("h", "usage_fields", {"invocation_id": "external", "field": "cost_usd", "value": "0.02"}),
    ]
    external = [{"session_key": "independent", "tool": "codex", "day": "2026-12-15", "model": "gpt-6.2-sol",
                 "input_tokens": 15, "output_tokens": 10, "cache_read_tokens": 0, "cache_creation_tokens": 0,
                 "estimated_usd": 0.00013}]
    data = model.summarize(model.usage_rows(factory), external, [], [], None, None)
    assert data["by_pr"][0]["input_tokens"] == data["token_totals"]["input_tokens"] == 100
    assert sum(row["input_tokens"] for row in data["by_activity"]) == 100
    assert data["by_pr"][0]["estimated_usd"] == data["kpi"]["estimated_cost_usd"] == 0.02
    assert data["external_token_totals"]["estimated_usd"] == 0.00013
    assert data["external_sessions"][0]["output_tokens"] == 10
