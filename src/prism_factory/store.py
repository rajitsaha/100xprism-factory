"""Controller-owned SQLite store: migrations, readiness, events, and lookups.

Connections run in autocommit mode and every write goes through
``Store.transaction()`` (``BEGIN IMMEDIATE`` … ``COMMIT``), so a state change
and its event commit together or not at all.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import fcntl
import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Iterator

from . import paths
from .errors import Conflict

MIGRATION_PACKAGE = "prism_factory"
MIGRATION_DIR = "migrations/sqlite"
_MIGRATION_NAME = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")
REQUIRED_TABLES = ("schema_migrations", "repos", "epics", "plan_revisions", "tasks", "events", "external_actions",
                   "worktrees", "attempts", "invocations", "handoffs", "evidence", "ci_failures", "usage",
                   "usage_fields", "usage_reports", "usage_conflicts", "pr_allocations", "infra_costs",
                   "releases", "closeouts", "owner_requests")


def utcnow() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


def _backend(conn) -> str:
    return getattr(conn, "backend", "sqlite")


def bundled_migrations(backend: str = "sqlite") -> list[Migration]:
    root = resources.files(MIGRATION_PACKAGE).joinpath(f"migrations/{backend}")
    found: list[Migration] = []
    try:
        entries = list(root.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        entries = []
    for entry in entries:
        match = _MIGRATION_NAME.match(entry.name)
        if match:
            found.append(Migration(int(match.group(1)), match.group(2), entry.read_text(encoding="utf-8")))
    found.sort(key=lambda m: m.version)
    if not found or found[0].version != 1:
        raise Conflict(
            "migration_missing",
            f"The Factory package is missing its bundled {backend} migrations. Reinstall 100xprism-factory.",
        )
    for expected, migration in enumerate(found, start=1):
        if migration.version != expected:
            raise Conflict("migration_missing", f"Bundled migration {expected:04d} is missing. Reinstall Factory.")
    return found


def latest_version(migrations: list[Migration] | None = None) -> int:
    return (migrations or bundled_migrations())[-1].version


def connect(path, *, read_only: bool = False):
    from . import pg

    if pg.is_url(path):
        return pg.PgConnection(str(path))
    if read_only:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None, timeout=30)
    else:
        conn = sqlite3.connect(str(path), isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def table_names(conn) -> set[str]:
    if _backend(conn) == "postgres":
        sql = "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
    else:
        sql = "SELECT name FROM sqlite_master WHERE type='table'"
    return {r[0] for r in conn.execute(sql).fetchall()}


def current_version(conn) -> int:
    row = "schema_migrations" in table_names(conn) or None
    if row is None:
        return 0
    value = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    return int(value or 0)


def migrate(conn, migrations: list[Migration] | None = None) -> list[int]:
    """Apply pending migrations, each in its own transaction. Returns applied versions."""
    migrations = migrations or bundled_migrations(_backend(conn))
    applied: list[int] = []
    conn.execute("BEGIN IMMEDIATE")  # serialize concurrent migrators
    try:
        version = current_version(conn)
        if version > migrations[-1].version:
            raise Conflict(
                "schema_incompatible",
                f"Database schema v{version} is newer than this Factory (v{migrations[-1].version}). Upgrade Factory.",
                schema_version=version,
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    for migration in migrations:
        if migration.version <= version:
            continue
        try:
            conn.execute("BEGIN IMMEDIATE")
            if current_version(conn) >= migration.version:  # another process won the race
                conn.execute("COMMIT")
                continue
            if _backend(conn) == "postgres":
                conn.executescript(migration.sql)  # function bodies need the script as a whole
            else:
                for statement in split_sql(migration.sql):
                    conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (migration.version, migration.name, utcnow()),
            )
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise Conflict(
                "migration_failed",
                f"Migration {migration.version:04d}_{migration.name} failed: {exc}. The database was left at "
                f"v{current_version(conn)}.",
                schema_version=current_version(conn),
            ) from exc
        applied.append(migration.version)
    return applied


def split_sql(script: str) -> list[str]:
    """Split a migration into statements, keeping trigger bodies intact."""
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(keepends=True):
        stripped = line.strip()
        if not buffer and (not stripped or stripped.startswith("--")):
            continue
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        statements.append(buffer.strip())
    return statements


def verify_schema(conn) -> None:
    names = table_names(conn)
    missing = [t for t in REQUIRED_TABLES if t not in names]
    if missing:
        raise Conflict("schema_incompatible", f"Database is missing tables: {', '.join(missing)}.", missing=missing)
    expected = latest_version(bundled_migrations(_backend(conn)))
    version = current_version(conn)
    if version != expected:
        raise Conflict(
            "schema_incompatible",
            f"Database schema is v{version}; this Factory needs v{expected}. Run `100xprism-factory install`.",
            schema_version=version,
        )


def write_probe(conn: sqlite3.Connection) -> None:
    """Insert and read a representative row, then roll it back."""
    marker = f"factory.write_probe.{os.getpid()}.{utcnow()}"
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO events (type, at, payload) VALUES (?, ?, '{}')", (marker, utcnow()))
        row = conn.execute("SELECT COUNT(*) FROM events WHERE type = ?", (marker,)).fetchone()
        if row[0] != 1:  # pragma: no cover - defensive
            raise sqlite3.OperationalError("write probe could not read its own row")
    except sqlite3.Error as exc:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise Conflict(
            "database_read_only",
            f"The Factory database is not writable: {exc}. Check file permissions and disk space.",
        ) from exc
    conn.execute("ROLLBACK")
    if conn.execute("SELECT COUNT(*) FROM events WHERE type = ?", (marker,)).fetchone()[0]:
        raise Conflict("database_read_only", "The write probe was not rolled back.")  # pragma: no cover


def provision_sqlite(path: Path) -> dict:
    """Create (if missing) and migrate the database, then verify it is writable."""
    if not hasattr(sqlite3, "connect"):  # pragma: no cover - Python built without sqlite
        raise Conflict("sqlite_unavailable", "This Python build lacks sqlite3.")
    migrations = bundled_migrations()  # fail before creating anything if the package is broken
    path = Path(path)
    created = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    conn = connect(path)
    try:
        before = current_version(conn)
        applied = migrate(conn, migrations)
        verify_schema(conn)
        write_probe(conn)
        version = current_version(conn)
    finally:
        conn.close()
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)
    return {
        "backend": "sqlite",
        "path": str(path),
        "created": created,
        "previous_schema_version": before,
        "schema_version": version,
        "applied_migrations": applied,
        "write_check": "passed",
        "ready": True,
    }


def readiness(path: Path) -> dict:
    """Check an existing database without creating or migrating it."""
    base = {"backend": "sqlite", "path": str(path)}
    if not Path(path).exists():
        return {**base, "ready": False, "code": "database_missing",
                "message": f"No Factory database at {path}. Run `100xprism-factory install`."}
    try:
        conn = connect(Path(path))
    except sqlite3.Error as exc:  # pragma: no cover - unreadable file
        return {**base, "ready": False, "code": "database_unreadable", "message": str(exc)}
    try:
        verify_schema(conn)
        write_probe(conn)
        return {**base, "ready": True, "code": "database_ready", "schema_version": current_version(conn),
                "write_check": "passed"}
    except Conflict as exc:
        return {**base, "ready": False, "code": exc.code, "message": exc.message, **exc.details}
    except sqlite3.Error as exc:
        return {**base, "ready": False, "code": "database_unreadable", "message": str(exc)}
    finally:
        conn.close()


class ControllerLock:
    """Per-user, per-repo controller lock keyed by canonical GitHub identity.

    The lock file lives under the fixed ``~/.local/state/100xprism-factory/locks``
    directory, so a second controller for the same repo is refused even when
    it runs from another checkout or uses another store path or
    ``$XDG_STATE_HOME``.
    """

    def __init__(self, canonical: str):
        self.canonical = canonical
        key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
        self.path = paths.lock_dir() / f"controller-{key}.lock"
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> "ControllerLock":
        if self._fd is not None:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = ""
            with contextlib.suppress(OSError):
                holder = os.pread(fd, 512, 0).decode("utf-8", "replace").strip()
            os.close(fd)
            raise Conflict(
                "controller_locked",
                f"Another Factory controller holds {self.canonical}{f' ({holder})' if holder else ''}. "
                "Stop it before running a second controller for this repo.",
                repo=self.canonical,
            ) from None
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"pid={os.getpid()} repo={self.canonical} since={utcnow()}".encode(), 0)
        self._fd = fd
        return self

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

    def require(self) -> None:
        if self._fd is None:
            raise Conflict("controller_lock_required", f"Acquire the controller lock for {self.canonical} first.")

    def __enter__(self) -> "ControllerLock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()


class Store:
    """Repo-scoped access to an already provisioned database."""

    def __init__(self, path):
        from . import pg

        self.path = path if pg.is_url(path) else Path(path)
        self.conn = connect(self.path)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if self.conn.in_transaction:
            raise RuntimeError("nested transaction")  # pragma: no cover - programming error
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    # ----------------------------------------------------------- events

    @staticmethod
    def append_event(conn: sqlite3.Connection, type_: str, *, repo_id: int | None, entity_type: str | None = None,
                     entity_id: str | None = None, payload: dict | None = None) -> int:
        cur = conn.execute(
            "INSERT INTO events (type, at, repo_id, entity_type, entity_id, payload) VALUES (?, ?, ?, ?, ?, ?)",
            (type_, utcnow(), repo_id, entity_type, entity_id, json.dumps(payload or {}, sort_keys=True)),
        )
        return int(cur.lastrowid)

    def events(self, *, after: int = 0, repo_id: int | None = None) -> list[dict]:
        sql = "SELECT * FROM events WHERE seq > ? AND type NOT LIKE 'factory.write_probe.%'"
        args: list = [after]
        if repo_id is not None:
            sql += " AND repo_id = ?"
            args.append(repo_id)
        rows = self.conn.execute(sql + " ORDER BY seq", args).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    # ------------------------------------------------------------ repos

    def repo_pk(self, canonical: str) -> int | None:
        row = self.conn.execute("SELECT id FROM repos WHERE canonical = ?", (canonical,)).fetchone()
        return int(row[0]) if row else None

    @staticmethod
    def ensure_repo(conn: sqlite3.Connection, canonical: str, origin_url: str) -> int:
        row = conn.execute("SELECT id FROM repos WHERE canonical = ?", (canonical,)).fetchone()
        if row:
            return int(row[0])
        now = utcnow()
        cur = conn.execute(
            "INSERT INTO repos (canonical, origin_url, confirmed_at, created_at) VALUES (?, ?, ?, ?)",
            (canonical, origin_url, now, now),
        )
        Store.append_event(conn, "repo.confirmed", repo_id=int(cur.lastrowid), entity_type="repo",
                           entity_id=canonical, payload={"canonical": canonical})
        return int(cur.lastrowid)

    @staticmethod
    def next_number(conn: sqlite3.Connection, table: str, repo_id: int) -> int:
        assert table in {"epics", "tasks"}
        row = conn.execute(f"SELECT COALESCE(MAX(number), 0) + 1 FROM {table} WHERE repo_id = ?", (repo_id,)).fetchone()  # nosec B608
        return int(row[0])


def begin_action(store: "Store", *, repo_id: int, op_key: str, kind: str, target: str,
                 detail: dict | None = None) -> dict:
    """Persist (or load) an external action before performing it.

    The result's ``prior_attempt`` is True when the action already existed,
    i.e. an earlier attempt may have reached GitHub with an unknown outcome.
    Only then may a caller reconcile by searching for a remote marker.
    """
    with store.transaction() as conn:
        row = conn.execute("SELECT * FROM external_actions WHERE op_key = ?", (op_key,)).fetchone()
        prior = row is not None
        if row is None:
            now = utcnow()
            conn.execute(
                "INSERT INTO external_actions (repo_id, op_key, kind, target, status, detail, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'pending', ?, ?, ?)",
                (repo_id, op_key, kind, target, json.dumps(detail or {}, sort_keys=True), now, now),
            )
            Store.append_event(conn, "external_action.intent", repo_id=repo_id, entity_type=kind, entity_id=target,
                               payload={"op_key": op_key})
            row = conn.execute("SELECT * FROM external_actions WHERE op_key = ?", (op_key,)).fetchone()
    return {**dict(row), "prior_attempt": prior}


def finish_action(conn: sqlite3.Connection, op_key: str, *, status: str, remote_id: str | None = None,
                  remote_url: str | None = None) -> None:
    conn.execute("UPDATE external_actions SET status = ?, remote_id = COALESCE(?, remote_id),"
                 " remote_url = COALESCE(?, remote_url), updated_at = ? WHERE op_key = ?",
                 (status, remote_id, remote_url, utcnow(), op_key))


class SqliteLookup:
    """Intake lookup backed by the repo-scoped store."""

    def __init__(self, store: Store):
        self.store = store

    def repo_known(self, repo: str) -> bool:
        return self.store.repo_pk(repo) is not None

    def get_epic(self, repo: str, epic_id: str) -> dict | None:
        from .plan import describe_epic

        return describe_epic(self.store, repo, epic_id)

    def get_task(self, repo: str, task_id: str) -> dict | None:
        from .plan import describe_task

        return describe_task(self.store, repo, task_id)
