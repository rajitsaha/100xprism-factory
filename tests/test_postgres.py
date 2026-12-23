"""T12 · optional PostgreSQL backend: configure or provision, same draft contract."""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import IsolatedTestCase, write_exe
from test_orchestrator import RecordTests
from test_orchestrator_history import BackfillTests
from test_plan import ORIGIN, REPO, DraftPersistenceTests, sample

from prism_factory import pg, store
from prism_factory.errors import Conflict
from prism_factory.plan import describe_epic, save_draft

try:
    import psycopg  # noqa: F401

    HAVE_PSYCOPG = True
except ImportError:  # pragma: no cover
    HAVE_PSYCOPG = False


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _image_present() -> bool:
    if not (HAVE_PSYCOPG and shutil.which("docker")):
        return False
    return subprocess.run(["docker", "image", "inspect", pg.PG_IMAGE], capture_output=True).returncode == 0


class AdapterTests(unittest.TestCase):
    def test_row_behaves_like_sqlite_row(self):
        row = pg.PgRow(["id", "name"], (7, "x"))
        self.assertEqual((row["id"], row[1], dict(zip(row.keys(), row)), len(row)), (7, "x", {"id": 7, "name": "x"}, 2))
        self.assertEqual(dict((k, row[k]) for k in row.keys()), {"id": 7, "name": "x"})
        with self.assertRaises(IndexError):
            row["missing"]

    def test_sql_translation(self):
        executed = []

        class Cur:
            description = None
            rowcount = 1

            def execute(self, sql, params=None):
                executed.append((sql, params))

            def fetchone(self):
                return (42,)

        conn = pg.PgConnection.__new__(pg.PgConnection)
        conn.raw = mock.Mock(cursor=lambda: Cur())
        with mock.patch.object(pg, "_psycopg", return_value=mock.Mock(errors=mock.Mock(
                IntegrityError=type("IE", (Exception,), {}), InsufficientPrivilege=type("IP", (Exception,), {})),
                Error=type("E", (Exception,), {}))):
            cur = conn.execute("INSERT INTO repos (canonical) VALUES (?)", ("a",))
            conn.execute("SELECT * FROM events WHERE type NOT LIKE 'x.%' AND seq > ?", (1,))
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("BEGIN")
            conn.execute("PRAGMA foreign_keys = ON")
        self.assertEqual(cur.lastrowid, 42)
        self.assertEqual(executed[0], ("INSERT INTO repos (canonical) VALUES (%s) RETURNING id", ("a",)))
        self.assertEqual(executed[1][0], "SELECT * FROM events WHERE type NOT LIKE 'x.%%' AND seq > %s")
        self.assertEqual(len(executed), 2, "PRAGMA is a no-op on PostgreSQL")
        raw_calls = [c.args for c in conn.raw.execute.call_args_list]
        self.assertEqual(raw_calls, [("BEGIN",), ("SELECT pg_advisory_xact_lock(%s)", (pg.WRITER_LOCK_KEY,)), ("BEGIN",)],
                         "writers serialize on an advisory lock; read views do not")

    def test_url_helpers(self):
        self.assertTrue(pg.is_url("postgresql://u:p@h/db"))
        self.assertFalse(pg.is_url("/tmp/x.sqlite3"))
        self.assertEqual(pg.redact_url("postgresql://u:secret@h:5/db"), "postgresql://u:***@h:5/db")
        self.assertIn("pg_isready", pg.compose_yaml("p", 1))
        self.assertIn('"127.0.0.1:1:5432"', pg.compose_yaml("p", 1))
        self.assertIn("    restart: unless-stopped\n", pg.compose_yaml("p", 1))


class ProvisioningErrorTests(IsolatedTestCase):
    def fake_docker(self, body: str):
        os.environ["FACTORY_DOCKER_BIN"] = str(write_exe(self.bin / "docker", "#!/bin/sh\n" + body))

    def test_docker_absent_or_stopped(self):
        for mode, code in (("missing", "docker_cli_missing"), ("down", "docker_engine_unreachable")):
            with self.subTest(mode=mode):
                self.set_docker(mode)
                with self.assertRaises(Conflict) as caught:
                    pg.start_managed(self.tmp / "state")
                self.assertEqual(caught.exception.code, code)
        self.assertFalse((self.tmp / "state" / "postgres").exists())

    def test_compose_missing(self):
        self.fake_docker('if [ "$1" = info ]; then echo 27; exit 0; fi\nexit 1\n')
        with self.assertRaises(Conflict) as caught:
            pg.start_managed(self.tmp / "state")
        self.assertEqual(caught.exception.code, "compose_missing")

    def test_container_name_conflict(self):
        self.fake_docker('case "$1" in info) echo 27;; compose) echo 2.33.1;; ps) echo someone-else;; esac\n')
        with self.assertRaises(Conflict) as caught:
            pg.start_managed(self.tmp / "state")
        self.assertEqual(caught.exception.code, "container_name_conflict")

    def test_failed_start(self):
        self.fake_docker('case "$1" in info) echo 27;; compose) [ "$2" = version ] && echo 2.33.1 && exit 0;'
                         ' echo boom >&2; exit 1;; ps) echo;; esac\n')
        with self.assertRaises(Conflict) as caught:
            pg.start_managed(self.tmp / "state")
        self.assertEqual(caught.exception.code, "postgres_start_failed")
        creds = self.tmp / "state" / "postgres" / "credentials.json"
        self.assertEqual(oct(creds.stat().st_mode & 0o777), "0o600")

    @unittest.skipUnless(HAVE_PSYCOPG, "needs psycopg")
    def test_unavailable_configured_server(self):
        url = f"postgresql://factory:x@127.0.0.1:{_free_port()}/factory"
        with self.assertRaises(Conflict) as caught:
            pg.provision(state_root=self.tmp / "state", url=url)
        self.assertEqual(caught.exception.code, "database_unreachable")
        self.assertNotIn(":x@", caught.exception.message)
        self.assertEqual(pg.readiness(url)["code"], "database_unreachable")

    def test_driver_missing(self):
        with mock.patch.dict("sys.modules", {"psycopg": None}):
            with self.assertRaises(Conflict) as caught:
                pg._psycopg()
        self.assertEqual(caught.exception.code, "postgres_driver_missing")
        self.assertIn(f"uv tool install --force '100xprism-factory[postgres]=={pg.__version__}'",
                      caught.exception.message)

    def test_backend_config_and_switch_guard(self):
        from prism_factory import install

        state = self.state_root
        self.assertEqual(pg.configured_backend(state), {"backend": "sqlite"})
        self.assertIsNone(pg.database_url(state))
        pg._save_backend(state, {"backend": "postgres", "managed": False, "url": "postgresql://u:***@h/db"})
        with mock.patch.dict(os.environ, {"FACTORY_DATABASE_URL": "postgresql://u:p@h/db"}):
            self.assertEqual(pg.database_url(state), "postgresql://u:p@h/db")
        with self.assertRaises(Conflict) as caught:
            install.install(database="sqlite")
        self.assertEqual(caught.exception.code, "backend_switch")
        pg.backend_file(state).write_text("{broken")
        self.assertEqual(pg.configured_backend(state), {"backend": "sqlite"})


# ---------------------------------------------------------------- real server

_STATE: dict = {}


def setUpModule():  # noqa: N802
    if not _image_present():
        return
    root = Path(tempfile.mkdtemp(prefix="factory-pg-")).resolve()
    env = {k: os.environ.get(k) for k in ("FACTORY_DOCKER_BIN", "FACTORY_DATABASE_URL")}
    os.environ.pop("FACTORY_DOCKER_BIN", None)
    os.environ.pop("FACTORY_DATABASE_URL", None)
    try:
        port = _free_port()
        report = pg.provision(state_root=root, port=port)
        _STATE.update(root=root, port=port, report=report, url=pg.database_url(root))
    finally:
        for k, v in env.items():
            if v is not None:
                os.environ[k] = v


def tearDownModule():  # noqa: N802
    if _STATE.get("root"):
        os.environ.pop("FACTORY_DOCKER_BIN", None)
        pg.stop_managed(_STATE["root"], remove_volume=True)
        shutil.rmtree(_STATE["root"], ignore_errors=True)


def _reset_schema(url: str) -> None:
    conn = pg.PgConnection(url)
    try:
        conn.executescript("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        store.migrate(conn, store.bundled_migrations("postgres"))
    finally:
        conn.close()


@unittest.skipUnless(_image_present(), "needs psycopg, Docker, and the local postgres:16-alpine image")
class ManagedPostgresTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        os.environ["FACTORY_DOCKER_BIN"] = shutil.which("docker")
        self.url = _STATE["url"]

    def test_fresh_provisioning_migrates_and_probes(self):
        report = _STATE["report"]
        self.assertEqual((report["managed"], report["write_check"], report["schema_version"]), (True, "passed", store.latest_version(store.bundled_migrations("postgres"))))
        creds = _STATE["root"] / "postgres" / "credentials.json"
        self.assertNotIn(json.loads(creds.read_text())["password"], pg.backend_file(_STATE["root"]).read_text())
        self.assertEqual(oct(creds.stat().st_mode & 0o777), "0o600")
        self.assertEqual(pg.readiness(self.url)["code"], "database_ready")
        conn = pg.PgConnection(self.url)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE type LIKE 'factory.write_probe.%'")
                             .fetchone()[0], 0, "the write probe rolled back")
        finally:
            conn.close()

    def test_repeat_install_reuses_volume_and_keeps_data_across_restart(self):
        _reset_schema(self.url)
        with store.Store(self.url) as s:
            save_draft(s, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)
        again = pg.provision(state_root=_STATE["root"], port=_STATE["port"])
        self.assertEqual(again["applied_migrations"], [])
        pg.stop_managed(_STATE["root"])  # stop and restart the managed service
        pg.start_managed(_STATE["root"], port=_STATE["port"])
        with store.Store(self.url) as s:
            self.assertEqual(describe_epic(s, REPO, "EPIC-1")["revision"], 1)

    def test_reuse_a_configured_server_without_starting_containers(self):
        other = self.tmp / "other-state"
        report = pg.provision(state_root=other, url=self.url)
        # Only the container this state root would own: other tests start and stop theirs meanwhile.
        started = subprocess.run(["docker", "ps", "-aq", "--filter", f"name={pg.project_name(other)}"],
                                 capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual((report["managed"], started), (False, []))
        self.assertFalse((other / "postgres").exists())
        self.assertIn("***", report["url"])

    def test_concurrent_writers_serialize(self):
        import threading

        _reset_schema(self.url)
        with store.Store(self.url) as s:
            save_draft(s, repo=REPO, origin_url=ORIGIN, document=sample(), confirm_repo=REPO)
        errors = []

        def draft():
            try:
                with store.Store(self.url) as s:
                    save_draft(s, repo=REPO, origin_url=ORIGIN, document=sample())
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=draft) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        with store.Store(self.url) as s:
            ids = [r[0] for r in s.conn.execute("SELECT epic_id FROM epics ORDER BY number").fetchall()]
        self.assertEqual(ids, [f"EPIC-{n}" for n in range(1, 8)], "repo-unique IDs without gaps or collisions")

    def test_account_without_write_permission(self):
        _reset_schema(self.url)
        conn = pg.PgConnection(self.url)
        try:
            conn.executescript("DROP ROLE IF EXISTS factory_ro; CREATE ROLE factory_ro LOGIN PASSWORD 'ro';"
                               " GRANT USAGE ON SCHEMA public TO factory_ro;"
                               " GRANT SELECT ON ALL TABLES IN SCHEMA public TO factory_ro;")
        finally:
            conn.close()
        ro = f"postgresql://factory_ro:ro@127.0.0.1:{_STATE['port']}/factory"
        self.assertEqual(pg.readiness(ro)["code"], "database_read_only")
        with self.assertRaises(Conflict) as caught:
            pg.provision(state_root=self.tmp / "ro-state", url=ro)
        self.assertIn(caught.exception.code, ("database_read_only", "migration_failed"))

    def test_cli_install_and_draft_on_postgres(self):
        from support import make_repo

        from prism_factory.context import Context

        _reset_schema(self.url)
        os.environ["FACTORY_DATABASE_URL"] = self.url
        try:
            code, out, _ = self.cli(["install", "--database", "postgres"])
            self.assertEqual((code, out["database"]["backend"], out["database"]["managed"]), (0, "postgres", False))
            repo = make_repo(self.tmp / "checkout")
            code, out, _ = self.cli(["plan", "draft", "--repo", str(repo), "--stdin", "--confirm-repo", REPO],
                                    stdin=json.dumps(sample()), ctx=Context())
            self.assertEqual((code, out["epic_id"]), (0, "EPIC-1"))
            code, out, _ = self.cli(["intake", "--repo", str(repo), "--stdin"], stdin="TASK-3", ctx=Context())
            self.assertEqual((code, out["code"]), (0, "task_found"))
        finally:
            del os.environ["FACTORY_DATABASE_URL"]


@unittest.skipUnless(_image_present(), "needs psycopg, Docker, and the local postgres:16-alpine image")
class PostgresDraftPersistenceTests(DraftPersistenceTests):
    """The SQLite draft tests, unchanged, against PostgreSQL."""

    def setUp(self):
        IsolatedTestCase.setUp(self)
        _reset_schema(_STATE["url"])
        self.store = store.Store(_STATE["url"])



@unittest.skipUnless(_image_present(), "needs psycopg, Docker, and the local postgres:16-alpine image")
class PostgresOrchestratorRecordTests(RecordTests):
    """The orchestrator recording tests, unchanged, against PostgreSQL (ON CONFLICT upsert included)."""

    def open_store(self):
        _reset_schema(_STATE["url"])
        return store.Store(_STATE["url"])


@unittest.skipUnless(_image_present(), "needs psycopg, Docker, and the local postgres:16-alpine image")
class PostgresOrchestrationBackfillTests(BackfillTests):
    """The backfill tests, unchanged, against PostgreSQL (its CASE upsert included)."""

    def open_store(self):
        _reset_schema(_STATE["url"])
        return store.Store(_STATE["url"])


if __name__ == "__main__":
    unittest.main()
