"""The ledger holds each Factory record once, under the right repo, whatever the source does.

Scenarios: a backend move that keeps ids, a rebuilt database that reuses them,
a stale copy collected after a newer one, an older ledger without lineages,
and the dashboard's live view, which must equal what the next collection stores.
"""

import json
import sqlite3
import subprocess
import time
import uuid
from decimal import Decimal

import pytest

from prism_ledger import collect as c

OWNER = "00000000-0000-4000-8000-000000000001"  # the test ledger's first admin
PKS = {"repos": ["id"], "epics": ["id"], "tasks": ["id"], "attempts": ["id"], "invocations": ["id"],
       "usage": ["invocation_id"], "usage_fields": ["invocation_id", "field"]}


def factory(repo="github.com/o/r", born="2026-12-01T00:00:00.000001Z", invocations=("INV-a1", "INV-a2"),
            cost="1.5", updated="2026-12-10T00:00:00Z", rank=1, epic_status="approved"):
    """A small Factory history: one repo, epic, task and attempt, and some invocations."""
    tables = {
        "repos": [{"id": 1, "canonical": repo, "created_at": born}],
        "epics": [{"id": 1, "repo_id": 1, "epic_id": "EPIC-1", "title": "t", "status": epic_status,
                   "created_at": born, "updated_at": updated}],
        "tasks": [{"id": 1, "repo_id": 1, "task_id": "TASK-1", "epic_pk": 1, "state": "running",
                   "state_changed_at": updated}],
        "attempts": [{"id": 1, "task_pk": 1, "created_at": born}],
        "invocations": [], "usage": [], "usage_fields": [],
    }
    for n, inv in enumerate(invocations):
        at = f"2026-12-1{n}T00:00:00Z"
        tables["invocations"].append({"id": inv, "attempt_id": 1, "role": "worker", "started_at": at})
        tables["usage"].append({"invocation_id": inv, "repo_id": 1, "role": "worker", "model": "m",
                                "cost_source": "provider", "status": "final", "first_at": at, "updated_at": updated})
        tables["usage_fields"] += [
            {"invocation_id": inv, "field": "cost_usd", "value": cost, "rank_exit": 1, "rank_seq": rank},
            {"invocation_id": inv, "field": "output_tokens", "value": "100", "rank_exit": 1, "rank_seq": rank},
        ]
    return tables


def write_sqlite(path, tables):
    db = sqlite3.connect(path)
    for table, rows in tables.items():
        cols = list(rows[0]) if rows else PKS[table]
        kinds = {k: "INTEGER" if isinstance(rows[0][k], int) else "TEXT" for k in cols} if rows else {}
        db.execute(f"CREATE TABLE {table} ({', '.join(f'{k} {kinds.get(k, chr(32))}' for k in cols)},"
                   f" PRIMARY KEY ({', '.join(PKS[table])}))")
        for row in rows:
            db.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * len(row))})", list(row.values()))
    db.commit()
    db.close()
    return path


@pytest.fixture(scope="module")
def server():
    """A throwaway Postgres server (Docker). Each test gets its own database on it."""
    import os
    if os.environ.get("PRISM_LEDGER_TEST_URL"):
        yield os.environ["PRISM_LEDGER_TEST_URL"].rsplit("/", 1)[0]
        return
    name = f"prism-ledger-lineage-{uuid.uuid4().hex[:6]}"
    try:
        subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_PASSWORD=t",
                        "-p", "127.0.0.1::5432", "postgres:16-alpine"], check=True, capture_output=True)
    except Exception:
        pytest.skip("docker unavailable")
    port = subprocess.run(["docker", "port", name, "5432"], capture_output=True, text=True).stdout.split(":")[-1].strip()
    base = f"postgresql://postgres:t@127.0.0.1:{port}"
    import psycopg
    for _ in range(60):
        try:
            psycopg.connect(f"{base}/postgres").close()
            break
        except Exception:
            time.sleep(0.5)
    yield base
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@pytest.fixture
def ledger(server):
    import psycopg
    name = f"l_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
        pg.execute(f"CREATE DATABASE {name}")
    from prism_ledger import migrate
    migrate.apply(f"{server}/{name}", bootstrap_owner=OWNER)
    return f"{server}/{name}"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(tmp_path / "no-tokens.db"))
    monkeypatch.setenv("PRISM_LEDGER_HOST", "mac")

    def use(tables, name):
        monkeypatch.setenv("FACTORY_SQLITE_PATH", str(write_sqlite(tmp_path / f"{name}.db", tables)))
    return use


def usage(url):
    import psycopg
    with psycopg.connect(url) as pg:
        return {inv: (repo, cost) for inv, repo, cost in pg.execute(
            "SELECT invocation_id, repo, cost_usd FROM ledger.factory_usage")}


def lineages(url):
    import psycopg
    with psycopg.connect(url) as pg:
        return {r[0] for r in pg.execute("SELECT DISTINCT lineage FROM ledger.raw_rows WHERE source='factory'")}


# ----------------------------------------------------------------- pure functions


def test_match_lineage_continues_a_moved_database_and_rejects_a_rebuilt_one():
    stored = {"": {("repos", "1"): "2026-12-01T00:00:00Z", ("usage", "INV-1"): "2026-12-02T00:00:00Z"}}
    moved = [("repos", "1", {"created_at": "2026-12-01T00:00:00Z"}), ("usage", "INV-9", {"first_at": "x"})]
    rebuilt = [("repos", "1", {"created_at": "2026-12-15T00:00:00Z"})]
    assert c.match_lineage(stored, moved) == ""
    assert c.match_lineage(stored, rebuilt) is None
    assert c.choose_lineage(stored, rebuilt) not in ("", None)
    assert c.choose_lineage({}, rebuilt) == ""  # a host's first collection


def test_match_lineage_prefers_most_shared_rows_then_newest():
    a = {("repos", "1"): "t1"}
    b = {("repos", "1"): "t1", ("epics", "1"): "t2"}
    snap = [("repos", "1", {"created_at": "t1"}), ("epics", "1", {"created_at": "t2"})]
    assert c.match_lineage({"": a, "20261201T000000000000Z": b}, snap) == "20261201T000000000000Z"
    assert c.match_lineage({"": {}, "20261201T000000000000Z": {}}, snap) == "20261201T000000000000Z"


def test_factory_source_follows_factory_backend(tmp_path, monkeypatch):
    root = c.factory_state_root()
    (root / "postgres").mkdir(parents=True)
    assert c.factory_source() is None  # nothing installed yet
    (root / "factory.sqlite3").write_bytes(b"")
    assert c.factory_source() == ("sqlite", root / "factory.sqlite3")
    (root / "backend.json").write_text(json.dumps({"backend": "postgres", "managed": True, "port": 55999}))
    (root / "postgres" / "credentials.json").write_text(json.dumps({"password": "pw"}))
    assert c.factory_source() == ("postgres", "postgresql://factory:pw@127.0.0.1:55999/factory")
    assert c.describe_source(c.factory_source()) == "postgres factory@127.0.0.1:55999/factory"
    (root / "backend.json").write_text(json.dumps({"backend": "postgres", "managed": False, "url": "postgresql://u:***@h/db"}))
    with pytest.raises(c.SourceError, match="FACTORY_DATABASE_URL"):
        c.factory_source()  # never falls back to the leftover SQLite file
    monkeypatch.setenv("FACTORY_DATABASE_URL", "postgresql://u:p@h/db")
    assert c.factory_source() == ("postgres", "postgresql://u:p@h/db")
    monkeypatch.setenv("PRISM_LEDGER_FACTORY_DATABASE_URL", "postgresql://x/y")
    assert c.factory_source() == ("postgres", "postgresql://x/y")


def test_host_name_is_saved_on_first_collection(monkeypatch):
    monkeypatch.setattr(c, "_detect_host", lambda: "first-name")
    assert c.host() == "first-name" and not c.host_file().exists()
    assert c.host(save=True) == "first-name"
    monkeypatch.setattr(c, "_detect_host", lambda: "renamed")
    assert c.host() == "first-name"


def test_model_counts_an_invocation_once_and_joins_within_its_lineage():
    from prism_ledger import model
    rows = [
        ("mac", "repos", {"id": 1, "canonical": "github.com/o/old"}),
        ("mac", "usage", {"invocation_id": "INV-x", "repo_id": 1, "updated_at": "1", "cost_source": "provider"}),
        ("mac#20261217T000000000000Z", "repos", {"id": 1, "canonical": "github.com/o/new"}),
        ("mac#20261217T000000000000Z", "usage", {"invocation_id": "INV-x", "repo_id": 1, "updated_at": "2",
                                                 "cost_source": "provider"}),
        ("mac#20261217T000000000000Z", "usage", {"invocation_id": "INV-y", "repo_id": 1, "updated_at": "1",
                                                 "cost_source": "provider"}),
    ]
    got = {r["invocation_id"]: (r["host"], r["repo"]) for r in model.usage_rows(rows)}
    assert got == {"INV-x": ("mac", "github.com/o/new"), "INV-y": ("mac", "github.com/o/new")}


# ----------------------------------------------------------------- against Postgres


def test_backend_move_with_same_ids_is_one_history(env, ledger):
    env(factory(), "sqlite")
    c.collect(ledger)
    # Factory moved to Postgres keeping ids: same rows plus newer ones.
    env(factory(invocations=("INV-a1", "INV-a2", "INV-a3"), updated="2026-12-16T00:00:00Z", rank=2, cost="2"), "moved")
    out = c.collect(ledger)
    assert out["lineage"] == "" and lineages(ledger) == {""}
    assert usage(ledger) == {f"INV-a{i}": ("github.com/o/r", Decimal(2)) for i in (1, 2, 3)}
    assert c.collect(ledger)["rows_changed"] == 0  # idempotent


def test_rebuilt_database_keeps_old_history_under_its_own_repo(env, ledger):
    from prism_ledger.dashboard import summary
    env(factory(repo="github.com/o/old"), "old")
    c.collect(ledger)
    env(factory(repo="github.com/o/new", born="2026-12-16T00:00:00.000001Z", invocations=("INV-b1",), cost="5"), "new")
    out = c.collect(ledger)
    assert out["lineage"] != "" and len(lineages(ledger)) == 2
    assert usage(ledger) == {"INV-a1": ("github.com/o/old", Decimal("1.5")), "INV-a2": ("github.com/o/old", Decimal("1.5")),
                             "INV-b1": ("github.com/o/new", Decimal(5))}
    s = summary(ledger, None, None)
    assert s["kpi"]["invocations"] == 3 and s["kpi"]["known_cost_usd"] == 8.0
    assert {(w["host"], w["repo"]) for w in s["work"]} == {("mac", "github.com/o/old"), ("mac", "github.com/o/new")}


def test_stale_copy_never_rolls_the_ledger_back(env, ledger):
    env(factory(updated="2026-12-16T00:00:00Z", rank=5, cost="2", epic_status="done"), "new")
    c.collect(ledger)
    env(factory(updated="2026-12-10T00:00:00Z", rank=1, cost="1", epic_status="approved"), "stale")
    out = c.collect(ledger)
    assert out["rows_stale"] > 0 and out["rows_changed"] == 0
    assert set(usage(ledger).values()) == {("github.com/o/r", Decimal(2))}


def test_ledger_from_before_lineages_is_migrated_in_place(env, server):
    import psycopg

    from prism_ledger import migrate
    env(factory(), "sqlite")
    ledger = f"{server}/l_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
        pg.execute(f"CREATE DATABASE {ledger.rsplit('/', 1)[1]}")
    with psycopg.connect(ledger) as pg:  # the 0.3 layout, with rows already collected
        pg.execute("""CREATE SCHEMA ledger;
            CREATE TABLE ledger.raw_rows (source TEXT NOT NULL, host TEXT NOT NULL, tbl TEXT NOT NULL, pk TEXT NOT NULL,
              data JSONB NOT NULL, row_hash TEXT NOT NULL, first_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
              last_seen TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (source, host, tbl, pk));
            CREATE TABLE ledger.raw_history (id BIGSERIAL PRIMARY KEY, source TEXT NOT NULL, host TEXT NOT NULL,
              tbl TEXT NOT NULL, pk TEXT NOT NULL, data JSONB NOT NULL, row_hash TEXT NOT NULL,
              observed_at TIMESTAMPTZ NOT NULL DEFAULT now());""")
        from psycopg.types.json import Jsonb
        for table, pk, data in c.read_factory():
            pg.execute("INSERT INTO ledger.raw_rows (source, host, tbl, pk, data, row_hash) VALUES ('factory','mac',%s,%s,%s,%s)",
                       (table, pk, Jsonb(data), c.row_hash(data)))
    with pytest.raises(migrate.MigrationError):
        c.collect(ledger)  # never against a ledger that is behind
    waiting = migrate.apply(ledger, bootstrap_admin_email="Admin@Example.com")
    assert waiting["version"] == 2 and "admin@example.com" in waiting["waiting"]
    done = migrate.apply(ledger, bootstrap_owner=OWNER)
    assert done["version"] == migrate.LATEST and [m["version"] for m in done["applied"]] == [3, 4]
    out = c.collect(ledger)  # the scrubbed rows hash like a minimized upload: nothing to send
    assert out["rows_changed"] == 0 and lineages(ledger) == {""}
    assert len(usage(ledger)) == 2


def test_same_invocation_in_two_lineages_is_counted_once(env, ledger):
    from prism_ledger.dashboard import summary
    env(factory(), "a")
    c.collect(ledger)
    # A restored backup continued with reused ids: a new lineage that also holds INV-a1.
    env(factory(born="2026-12-16T00:00:00.000001Z", invocations=("INV-a1", "INV-c1"), updated="2026-12-17T00:00:00Z"), "b")
    c.collect(ledger)
    assert len(lineages(ledger)) == 2
    assert sorted(usage(ledger)) == ["INV-a1", "INV-a2", "INV-c1"]
    assert summary(ledger, None, None)["kpi"]["invocations"] == 3


def test_token_rows_a_session_no_longer_has_are_removed(tmp_path, monkeypatch, ledger):
    import psycopg
    monkeypatch.setenv("PRISM_LEDGER_HOST", "mac")
    path = tmp_path / "tokens.db"

    def tokens(by_day):
        path.unlink(missing_ok=True)
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE session_summaries (session_key TEXT PRIMARY KEY, tool TEXT, project TEXT, summary_json TEXT)")
        db.execute("INSERT INTO session_summaries VALUES ('s1','claude-code','p',?)", (json.dumps({"by_day_model": by_day}),))
        db.commit()
        db.close()
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(path))
    tokens({"2026-12-10": {"m1": {"input": 5}}, "2026-12-11": {"m2": {"input": 7}}})
    c.collect(ledger)
    tokens({"2026-12-11": {"m2": {"input": 9}}})  # re-parsed: day 10 was misattributed
    c.collect(ledger)
    with psycopg.connect(ledger) as pg:
        rows = pg.execute("SELECT day::text, model, input_tokens FROM ledger.session_usage").fetchall()
    assert rows == [("2026-12-11", "m2", 9)]


def test_postgres_factory_source_matches_sqlite(env, ledger, server, tmp_path, monkeypatch):
    """The same data read from Factory's Postgres and SQLite stores identical rows."""
    import psycopg
    tables = factory()
    env(tables, "sqlite")
    from_sqlite = sorted((t, pk, c.row_hash(d)) for t, pk, d in c.read_factory())
    name = f"f_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
        pg.execute(f"CREATE DATABASE {name}")
    with psycopg.connect(f"{server}/{name}") as pg:
        for table, rows in tables.items():
            cols = list(rows[0])
            types = {k: "BIGINT" if isinstance(rows[0][k], int) else "TEXT" for k in cols}
            pg.execute(f"CREATE TABLE {table} ({', '.join(f'{k} {types[k]}' for k in cols)}, "
                       f"PRIMARY KEY ({', '.join(PKS[table])}))")
            for row in rows:
                pg.execute(f"INSERT INTO {table} VALUES ({', '.join(['%s'] * len(row))})", list(row.values()))
    monkeypatch.delenv("FACTORY_SQLITE_PATH")
    monkeypatch.setenv("PRISM_LEDGER_FACTORY_DATABASE_URL", f"{server}/{name}")
    from_pg = sorted((t, pk, c.row_hash(d)) for t, pk, d in c.read_factory())
    assert from_pg == from_sqlite


@pytest.mark.parametrize("live", ["same", "moved", "rebuilt"])
def test_live_dashboard_equals_the_ledger_after_the_next_collection(env, ledger, live):
    from prism_ledger.dashboard import summary
    env(factory(repo="github.com/o/old"), "archived")
    c.collect(ledger)
    env({"same": factory(repo="github.com/o/old"),
         "moved": factory(repo="github.com/o/old", invocations=("INV-a1", "INV-a2", "INV-a3"), cost="3", rank=2,
                          updated="2026-12-16T00:00:00Z"),
         "rebuilt": factory(repo="github.com/o/new", born="2026-12-16T00:00:00.000001Z", invocations=("INV-b1",)),
         }[live], live)
    before = summary(ledger, None, None, live=True)
    assert before["live_factory"] is True
    c.collect(ledger)
    after = summary(ledger, None, None)
    for key in ("kpi", "by_task", "by_model", "work", "token_totals"):
        assert before[key] == after[key], key
