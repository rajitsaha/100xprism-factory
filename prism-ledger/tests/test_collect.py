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
