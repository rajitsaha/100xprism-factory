"""The CLI, error paths, scheduling and the HTTP server."""

import json
import sqlite3
import subprocess
import threading
import time
from datetime import date, datetime
from decimal import Decimal

import pytest
from test_lineage import env, factory, ledger, server, write_sqlite  # noqa: F401  (fixtures)

from prism_ledger import cli
from prism_ledger import collect as c
from prism_ledger import dashboard, model

# ----------------------------------------------------------------- CLI


def run(argv, capsys):
    code = cli.main(argv)
    return code, capsys.readouterr()


def test_cli_sources_reports_the_factory_database_or_why_not(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FACTORY_SQLITE_PATH", str(write_sqlite(tmp_path / "f.db", factory())))
    monkeypatch.setenv("PRISM_LEDGER_HOST", "mac")
    out = json.loads(run(["sources"], capsys)[1].out)
    assert out["factory"] == f"sqlite {tmp_path / 'f.db'}" and out["factory_error"] is None and out["host"] == "mac"
    monkeypatch.delenv("FACTORY_SQLITE_PATH")
    root = c.factory_state_root()
    root.mkdir(parents=True)
    (root / "backend.json").write_text(json.dumps({"backend": "postgres", "managed": True}))
    out = json.loads(run(["sources"], capsys)[1].out)
    assert out["factory"] is None and "credentials" in out["factory_error"]


def test_cli_collect_and_its_errors(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_load_env", lambda: None)
    with pytest.raises(SystemExit, match="PRISM_LEDGER_DATABASE_URL is not set"):
        cli.main(["collect"])
    monkeypatch.setenv("PRISM_LEDGER_DATABASE_URL", "postgresql://x/y")
    monkeypatch.setattr(c, "collect_with_retry", lambda url: {"url": url})
    assert json.loads(run(["collect"], capsys)[1].out) == {"url": "postgresql://x/y"}

    def no_source(url):
        raise c.SourceError("Factory uses an external Postgres database")
    monkeypatch.setattr(c, "collect_with_retry", no_source)
    with pytest.raises(SystemExit, match="prism-ledger: Factory uses an external Postgres"):
        cli.main(["collect"])


def test_cli_reads_its_env_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("# comment\n\nPRISM_LEDGER_DATABASE_URL = postgresql://from/file\nNOT_A_PAIR\n")
    monkeypatch.setenv("PRISM_LEDGER_ENV", str(path))
    monkeypatch.delenv("PRISM_LEDGER_DATABASE_URL", raising=False)
    cli._load_env()
    assert cli._url() == "postgresql://from/file"
    assert cli._version()





def test_cli_snapshot_once_a_day_and_keeps_the_newest(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FACTORY_SQLITE_PATH", str(write_sqlite(tmp_path / "f.db", factory())))
    tokens = tmp_path / "t.db"
    sqlite3.connect(tokens).execute("CREATE TABLE session_summaries (session_key TEXT PRIMARY KEY)").connection.close()
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(tokens))
    dest = tmp_path / "backups"
    first = run(["snapshot", "--dest", str(dest)], capsys)[1].out.split()
    assert len(first) == 2 and all(p.endswith(".sqlite3") for p in first)
    assert "already exists" in run(["snapshot", "--dest", str(dest)], capsys)[1].out
    time.sleep(1.1)  # a new stamp
    run(["snapshot", "--dest", str(dest), "--force", "--keep", "1"], capsys)
    assert len(list(dest.glob("factory-*.sqlite3"))) == 1 and len(list(dest.glob("tokens-*.sqlite3"))) == 1


def test_cli_snapshot_is_daily_without_a_factory_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PRISM_LEDGER_FACTORY_DATABASE_URL", "postgresql://x/y")  # nothing to copy for Factory
    tokens = tmp_path / "t.db"
    sqlite3.connect(tokens).execute("CREATE TABLE session_summaries (session_key TEXT PRIMARY KEY)").connection.close()
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(tokens))
    dest = tmp_path / "backups"
    assert len(run(["snapshot", "--dest", str(dest)], capsys)[1].out.split()) == 1
    assert "already exists" in run(["snapshot", "--dest", str(dest)], capsys)[1].out


def test_snapshot_skips_a_postgres_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("PRISM_LEDGER_FACTORY_DATABASE_URL", "postgresql://x/y")
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(tmp_path / "missing.db"))
    assert c.snapshot(tmp_path / "out") == []


def test_cli_report(env, ledger, monkeypatch, capsys):
    env(factory(), "f")
    c.collect(ledger)
    monkeypatch.setattr(cli, "_load_env", lambda: None)
    monkeypatch.setenv("PRISM_LEDGER_DATABASE_URL", ledger)
    out = run(["report", "--limit", "5"], capsys)[1].out.splitlines()
    assert out[0].startswith("repo | epic") and "github.com/o/r | EPIC-1 | TASK-1" in out[1]


@pytest.mark.parametrize(("source", "url", "fallback"), [("auto", "postgresql://set", True),
                                                         ("local", None, False), ("postgres", "postgresql://set", False)])
def test_cli_dashboard_chooses_its_source(source, url, fallback, monkeypatch):
    monkeypatch.setattr(cli, "_load_env", lambda: None)
    monkeypatch.setenv("PRISM_LEDGER_DATABASE_URL", "postgresql://set")
    calls = []
    monkeypatch.setattr(dashboard, "serve", lambda *a, **k: calls.append((a, k)))
    assert cli.main(["dashboard", "--source", source, "--port", "9001", "--open"]) == 0
    assert calls == [((url, 9001), {"fallback_local": fallback, "open_browser": True, "wait_for_port": False})]
    calls.clear()
    # The service waits for a busy port, and auto mode still merges live data and falls back locally.
    assert cli.main(["dashboard", "--source", source, "--port", "9001", "--wait-for-port"]) == 0
    assert calls == [((url, 9001), {"fallback_local": fallback, "open_browser": False, "wait_for_port": True})]


# ----------------------------------------------------------------- collector edges


def test_host_falls_back_to_the_network_name(monkeypatch):
    def no_scutil(*a, **k):
        raise OSError("no scutil")
    monkeypatch.setattr(subprocess, "run", no_scutil)
    monkeypatch.setattr(c.socket, "gethostname", lambda: "box.local")
    assert c._detect_host() == "box"
    monkeypatch.setattr(c.socket, "gethostname", lambda: "10.0.0.5")
    assert c._detect_host() == "10.0.0.5"


def test_host_save_survives_an_unwritable_config(monkeypatch, tmp_path):
    monkeypatch.setattr(c, "_detect_host", lambda: "mac")
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(c, "host_file", lambda: blocker / "host")
    assert c.host(save=True) == "mac"


@pytest.mark.parametrize("url", [
    "postgresql://user:p%40ss:w@db.example.com:5432/ledger?sslmode=require",
    "postgresql://user:raw@pa@ss@db.example.com:5432/ledger",
    "postgresql://user:raw@pa/ss@db.example.com:5432/ledger",
    "postgresql://user:raw@pa:ss@db.example.com:5432/ledger",
    "postgresql://user@db.example.com:5432/ledger?password=sekret&sslmode=require",
    "host=db.example.com port=5432 user=user password=sekret dbname=ledger",
])
def test_described_sources_never_carry_a_password(url):
    text = c.describe_source(("postgres", url))
    assert not any(secret in text for secret in ("p%40ss", "ss:w", "raw", "pa@ss", "sekret", "password", "sslmode"))
    assert text in ("postgres user@db.example.com:5432/ledger", "postgres (unparseable connection string)")
    assert c.describe_source(("postgres", "postgresql://h/db")) == "postgres h/db"


def test_managed_password_is_url_encoded():
    root = c.factory_state_root()
    (root / "postgres").mkdir(parents=True)
    (root / "backend.json").write_text(json.dumps({"backend": "postgres", "managed": True}))
    (root / "postgres" / "credentials.json").write_text(json.dumps({"password": "a@b/c:d"}))
    assert c.factory_source() == ("postgres", "postgresql://factory:a%40b%2Fc%3Ad@127.0.0.1:55432/factory")


def test_unparseable_summaries_are_skipped():
    rows = [("session_summaries", "k", {"session_key": "k", "summary_json": "{not json"}),
            ("session_summaries", "j", {"session_key": "j", "summary_json": None}),
            ("other", "x", {})]
    assert c.session_keys(rows) == set() and c.flatten_sessions(rows) == []
    assert c.read_factory() == []  # no Factory installed in the isolated home
    assert c.describe_source(None) is None


def test_failed_collection_is_recorded_and_rolled_back(env, ledger, monkeypatch):
    import psycopg
    env(factory(), "f")

    def boom(rows):
        raise RuntimeError("bad token data")
    monkeypatch.setattr(c, "flatten_sessions", boom)
    with pytest.raises(RuntimeError):
        c.collect(ledger)
    with psycopg.connect(ledger) as pg:
        assert pg.execute("SELECT status, detail FROM ledger.runs").fetchone() == ("failed", "failed: RuntimeError")  # never the error text
        assert pg.execute("SELECT count(*) FROM ledger.raw_rows").fetchone()[0] == 0


def test_postgres_source_errors_and_primary_key_discovery(server):
    import psycopg
    name = "src_edges"
    with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
        pg.execute(f"DROP DATABASE IF EXISTS {name}")
        pg.execute(f"CREATE DATABASE {name}")
    url = f"{server}/{name}"
    with pytest.raises(c.SourceError, match="no Factory tables"):
        c.read_rows_pg(url, c.FACTORY_TABLES)
    with psycopg.connect(url) as pg:
        pg.execute("""CREATE TABLE repos (id BIGINT PRIMARY KEY, canonical TEXT);
                      CREATE TABLE events (seq BIGINT PRIMARY KEY, type TEXT);
                      CREATE TABLE evidence (id BIGINT PRIMARY KEY, task_pk BIGINT, kind TEXT, check_id TEXT,
                                             result TEXT, sha TEXT, created_at TEXT, detail TEXT);
                      INSERT INTO repos VALUES (1, 'r'); INSERT INTO events VALUES (7, 't');
                      INSERT INTO evidence VALUES (1, 1, 'local_check', 'unit', 'pass', 's', 'x', '{}'),
                                                  (2, 1, 'review', 'r', 'pass', 's', 'x', '{"private": 1}'),
                                                  (3, 1, 'merge_decision', 'm', 'pass', 's', 'x', '{}');""")
    rows = c.read_rows_pg(url, c.FACTORY_TABLES)
    assert ("events", "7") in {(t, pk) for t, pk, _ in rows}
    assert [d for t, _, d in rows if t == "evidence"] == [
        {"id": 1, "task_pk": 1, "kind": "local_check", "check_id": "unit", "result": "pass", "sha": "s", "created_at": "x"},
        {"id": 2, "task_pk": 1, "kind": "review", "check_id": "r", "result": "pass", "sha": "s", "created_at": "x"}]
    with psycopg.connect(url) as pg:
        pg.execute("CREATE TABLE releases (id BIGINT)")
    with pytest.raises(c.SourceError, match="releases has no primary key"):
        c.read_rows_pg(url, c.FACTORY_TABLES)


# ----------------------------------------------------------------- dashboard


def test_json_encoder():
    assert dashboard._json(Decimal("1.5")) == 1.5
    assert dashboard._json(date(2026, 12, 17)) == "2026-12-17"
    assert dashboard._json(datetime(2026, 12, 17, 1, 2)) == "2026-12-17T01:02:00"
    with pytest.raises(TypeError):
        dashboard._json(object())


def test_local_sessions_and_estimated_prices(tmp_path, monkeypatch):
    tokens = tmp_path / "t.db"
    db = sqlite3.connect(tokens)
    db.execute("CREATE TABLE session_summaries (session_key TEXT PRIMARY KEY, tool TEXT, project TEXT, summary_json TEXT)")
    db.execute("INSERT INTO session_summaries VALUES ('s','codex','p',?)",
               (json.dumps({"by_day_model": {"2026-12-17": {"gpt": {"input": 3}}}}),))
    db.commit()
    db.close()
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(tokens))
    sessions = dashboard._local_sessions("mac")
    assert [(s["host"], s["input_tokens"]) for s in sessions] == [("mac", 3)]

    dashboard._price_token_sessions(sessions, None)
    assert sessions[0]["estimated_usd"] is None  # "gpt" matches no listed model: unknown, never a guess
    sessions[0].update(model="claude-opus-5-5", input_tokens=1_000_000)
    dashboard._price_token_sessions(sessions, None)
    assert sessions[0]["estimated_usd"] == 4.0
    sessions[0].update(day="2020-01-01", estimated_usd="untouched")
    dashboard._price_token_sessions(sessions, 7)  # outside the window
    assert sessions[0]["estimated_usd"] == "untouched"


def test_live_data_failure_is_a_note_not_an_error(env, ledger, monkeypatch):
    env(factory(), "f")
    c.collect(ledger)

    def down():
        raise ConnectionError("factory postgres stopped")
    monkeypatch.setattr(dashboard, "_local_factory", down)
    data = dashboard.summary(ledger, None, None, live=True)
    assert data["live_factory"] is False and "ConnectionError" in data["fallback"]
    assert data["kpi"]["invocations"] == 2


def test_server_routes(tmp_path, monkeypatch):
    import http.client
    import socket
    monkeypatch.setenv("FACTORY_SQLITE_PATH", str(write_sqlite(tmp_path / "f.db", factory())))
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(tmp_path / "missing.db"))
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
        return response.status, response.read()
    status, body = get("/api/summary?days=all")
    assert status == 200 and json.loads(body)["kpi"]["invocations"] == 2
    assert get("/api/summary?days=nope")[0] == 500
    assert get("/missing")[0] == 404
    assert dashboard._dashboard_running(port)


def test_dashboard_detection_rejects_other_pages_and_closed_ports():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert dashboard._dashboard_running(port) is False


def test_serve_reports_other_bind_errors(monkeypatch):
    import errno

    def refuse(*a, **k):
        raise OSError(errno.EACCES, "denied")
    monkeypatch.setattr(dashboard, "ThreadingHTTPServer", refuse)
    with pytest.raises(OSError, match="denied"):
        dashboard.serve(None, 1)


def test_serve_opens_the_browser_and_stops_on_ctrl_c(monkeypatch, capsys):
    import webbrowser
    opened = []
    monkeypatch.setattr(webbrowser, "open", opened.append)

    class Server:
        def __init__(self, *a):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def serve_forever(self):
            raise KeyboardInterrupt
    monkeypatch.setattr(dashboard, "ThreadingHTTPServer", Server)
    dashboard.serve("postgresql://x", 9002, open_browser=True)
    assert opened == ["http://127.0.0.1:9002/"] and "from Postgres" in capsys.readouterr().out


# ----------------------------------------------------------------- model


def test_model_tolerates_malformed_values():
    assert model._num("abc") is None and model._num(None) is None
    assert model._at(datetime(2026, 1, 1)).tzinfo is not None
    assert model._at("not a date") is None and model._at(None) is None
    assert model._object("{broken") == {} and model._object("[1]") == {}
    rows = [("h", "evidence", {"kind": "review"}), ("h", "evidence", {"kind": "local_check", "created_at": "x"})]
    assert model.test_runs(rows, 7, None) == {"local": [], "github": []}


