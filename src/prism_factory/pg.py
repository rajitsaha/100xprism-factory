"""Optional PostgreSQL backend: the same database contract as SQLite.

``PgConnection`` gives psycopg the small slice of the ``sqlite3`` connection
API that Factory's store uses (``?`` placeholders, rows addressable by name or
index, ``lastrowid``, ``in_transaction``, and ``sqlite3`` exception types), so
the same controller code runs on either backend.

Provisioning (``install --database postgres``):

* ``FACTORY_DATABASE_URL`` set → verify that server, apply Factory's migrations
  with the configured identity, and run a rolled-back write probe;
* otherwise → reuse or start the Factory-owned Docker Compose service (pinned
  image, named volume, loopback port, generated credentials in a 0600 file
  outside the repo), wait for health, then migrate and probe.

The chosen backend is persisted; switching backends is an explicit migration.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
from pathlib import Path

from . import __version__, paths
from .errors import Conflict

PG_IMAGE = "postgres:16-alpine"
WRITER_LOCK_KEY = 0x100F_AC70  # one advisory lock key for all Factory writers
DEFAULT_PORT = 55432
_ID_COLUMNS = {
    "repos": "id", "epics": "id", "plan_revisions": "id", "tasks": "id", "events": "seq", "external_actions": "id",
    "worktrees": "id", "attempts": "id", "handoffs": "id", "evidence": "id", "ci_failures": "id",
    "usage_conflicts": "id", "infra_costs": "id", "releases": "id", "owner_requests": "id",
}
_INSERT = re.compile(r"^\s*INSERT\s+INTO\s+(\w+)", re.IGNORECASE)


def _psycopg():
    try:
        import psycopg  # type: ignore
    except ImportError as exc:
        raise Conflict("postgres_driver_missing", "PostgreSQL support needs psycopg: "
                       f"For uv: `uv tool install --force '100xprism-factory[postgres]=={__version__}'`. "
                       "For pipx: `pipx inject 100xprism-factory 'psycopg[binary]'`. "
                       "For pip: `pip install '100xprism-factory[postgres]'`.") from exc
    return psycopg


def is_url(value) -> bool:
    return isinstance(value, str) and value.startswith(("postgres://", "postgresql://"))


def redact_url(url: str) -> str:
    return re.sub(r"(?<=://)([^:/@]+):[^@]*@", r"\1:***@", url)


class PgRow:
    """A row usable like sqlite3.Row: by column name, by index, and via dict()."""

    __slots__ = ("_cols", "_vals")

    def __init__(self, cols, vals):
        self._cols = cols
        self._vals = vals

    def keys(self):
        return list(self._cols)

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._vals[key]
        try:
            return self._vals[self._cols.index(key)]
        except ValueError:
            raise IndexError(f"No item with that key: {key}") from None

    def __len__(self):
        return len(self._vals)

    def __iter__(self):
        return iter(self._vals)


class PgCursor:
    def __init__(self, cur, lastrowid=None):
        self._cur = cur
        self.lastrowid = lastrowid
        self.rowcount = cur.rowcount

    def _wrap(self, row):
        if row is None:
            return None
        cols = [d.name for d in self._cur.description] if self._cur.description else []
        return PgRow(cols, tuple(row))

    def fetchone(self):
        if self._cur.description is None:
            return None
        return self._wrap(self._cur.fetchone())

    def fetchall(self):
        if self._cur.description is None:
            return []
        return [self._wrap(r) for r in self._cur.fetchall()]

    def __iter__(self):
        return iter(self.fetchall())


class PgConnection:
    backend = "postgres"

    def __init__(self, url: str):
        psycopg = _psycopg()
        try:
            self.raw = psycopg.connect(url, autocommit=True, connect_timeout=10)
        except psycopg.Error as exc:
            raise sqlite3.OperationalError(f"cannot connect to {redact_url(url)}: {exc}") from exc
        self.url = url

    @property
    def in_transaction(self) -> bool:
        from psycopg.pq import TransactionStatus

        return self.raw.info.transaction_status != TransactionStatus.IDLE

    def execute(self, sql: str, params=()):
        psycopg = _psycopg()
        stripped = sql.strip()
        upper = stripped.upper()
        if upper.startswith("PRAGMA"):
            return PgCursor(self.raw.cursor())
        if upper.startswith("BEGIN"):
            # SQLite's BEGIN IMMEDIATE serializes writers. Match it with a
            # transaction-scoped advisory lock, so read-then-write sequences
            # (next IDs, leases, slot counts, migrations) cannot interleave.
            # A plain BEGIN (read views) takes no lock.
            writer = "IMMEDIATE" in upper
            try:
                self.raw.execute("BEGIN")
                if writer:
                    self.raw.execute("SELECT pg_advisory_xact_lock(%s)", (WRITER_LOCK_KEY,))
            except psycopg.Error as exc:
                raise sqlite3.OperationalError(str(exc)) from exc
            return PgCursor(self.raw.cursor())
        returning = None
        match = _INSERT.match(stripped)
        if match and "RETURNING" not in upper and match.group(1).lower() in _ID_COLUMNS:
            returning = _ID_COLUMNS[match.group(1).lower()]
            stripped = f"{stripped} RETURNING {returning}"
        if params:
            stripped = stripped.replace("%", "%%").replace("?", "%s")
        try:
            cur = self.raw.cursor()
            cur.execute(stripped, tuple(params) if params else None)
        except psycopg.errors.IntegrityError as exc:
            raise sqlite3.IntegrityError(str(exc)) from exc
        except psycopg.errors.InsufficientPrivilege as exc:
            raise sqlite3.OperationalError(f"attempt to write a readonly database: {exc}") from exc
        except psycopg.Error as exc:
            raise sqlite3.OperationalError(str(exc)) from exc
        lastrowid = None
        if returning:
            row = cur.fetchone()
            lastrowid = row[0] if row else None
        return PgCursor(cur, lastrowid)

    def executescript(self, script: str) -> None:
        psycopg = _psycopg()
        try:
            self.raw.execute(script)
        except psycopg.Error as exc:
            raise sqlite3.OperationalError(str(exc)) from exc

    def close(self) -> None:
        self.raw.close()


# ---------------------------------------------------------------- backend config


def backend_file(state_root: Path | None = None) -> Path:
    return (state_root or paths.state_root()) / "backend.json"


def configured_backend(state_root: Path | None = None) -> dict:
    path = backend_file(state_root)
    if not path.is_file():
        return {"backend": "sqlite"}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {"backend": "sqlite"}


def database_url(state_root: Path | None = None) -> str | None:
    """The PostgreSQL URL for this state root, or None when SQLite is in use."""
    conf = configured_backend(state_root)
    if conf.get("backend") != "postgres":
        return None
    if conf.get("managed"):
        creds = _read_credentials(state_root or paths.state_root())
        return _managed_url(creds, int(conf.get("port", DEFAULT_PORT)))
    return os.environ.get("FACTORY_DATABASE_URL") or conf.get("url")


def _save_backend(state_root: Path, data: dict) -> None:
    path = backend_file(state_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# ---------------------------------------------------------------- managed service


def project_name(state_root: Path) -> str:
    return "factory-pg-" + hashlib.sha256(str(state_root.resolve()).encode()).hexdigest()[:10]


def compose_yaml(project: str, port: int, image: str = PG_IMAGE) -> str:
    return (
        f"name: {project}\n"
        "services:\n"
        "  db:\n"
        f"    image: {image}\n"
        f"    container_name: {project}-db\n"
        # Factory and its collectors need the database after a reboot too, without rerunning `install`.
        "    restart: unless-stopped\n"
        "    environment:\n"
        "      POSTGRES_USER: factory\n"
        "      POSTGRES_DB: factory\n"
        "      POSTGRES_PASSWORD_FILE: /run/factory/password\n"
        "    volumes:\n"
        "      - data:/var/lib/postgresql/data\n"
        "      - ./password:/run/factory/password:ro\n"
        "    ports:\n"
        f"      - \"127.0.0.1:{port}:5432\"\n"
        "    labels:\n"
        "      org.factory.owner: 100xprism-factory\n"
        "    healthcheck:\n"
        "      test: [\"CMD-SHELL\", \"pg_isready -U factory -d factory\"]\n"
        "      interval: 1s\n"
        "      timeout: 3s\n"
        "      retries: 60\n"
        "volumes:\n"
        "  data:\n"
        f"    name: {project}-data\n"
    )


def _read_credentials(state_root: Path) -> dict:
    path = state_root / "postgres" / "credentials.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _managed_url(creds: dict, port: int) -> str:
    return f"postgresql://factory:{creds['password']}@127.0.0.1:{port}/factory"


def _docker() -> str:
    return os.environ.get("FACTORY_DOCKER_BIN", "docker")


def _run(*args: str, cwd: Path | None = None, timeout: float = 300) -> subprocess.CompletedProcess:
    return subprocess.run([_docker(), *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


def require_compose() -> str:
    proc = _run("compose", "version", "--short", timeout=60)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise Conflict("compose_missing", "Docker Compose is required for the Factory-managed PostgreSQL service. "
                       "Install the Compose plugin (https://docs.docker.com/compose/install/) or set "
                       "FACTORY_DATABASE_URL to a configured server.")
    return proc.stdout.strip()


def start_managed(state_root: Path, *, port: int = DEFAULT_PORT, image: str = PG_IMAGE) -> str:
    """Reuse or start the Factory-owned Compose service; return its URL."""
    from .prereq import require_docker

    require_docker()
    require_compose()
    project = project_name(state_root)
    container = f"{project}-db"
    owner = _run("ps", "-a", "--filter", f"name=^/{container}$", "--format",
                 '{{.Label "com.docker.compose.project"}}', timeout=60).stdout.strip()
    if owner and owner != project:
        raise Conflict("container_name_conflict", f"A container named {container} exists but is not owned by the "
                       f"Factory Compose project {project}. Rename or remove it.", container=container)
    home = state_root / "postgres"
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    creds_path = home / "credentials.json"
    if not creds_path.exists():
        creds = {"user": "factory", "password": secrets.token_urlsafe(24), "database": "factory"}
        creds_path.write_text(json.dumps(creds))
        os.chmod(creds_path, 0o600)
    creds = _read_credentials(state_root)
    password_file = home / "password"
    password_file.write_text(creds["password"])
    os.chmod(password_file, 0o644)  # read by the container's postgres user; directory stays 0700
    (home / "compose.yml").write_text(compose_yaml(project, port, image))
    up = _run("compose", "-p", project, "-f", str(home / "compose.yml"), "up", "-d", "--wait", "--quiet-pull",
              cwd=home, timeout=600)
    if up.returncode != 0:
        raise Conflict("postgres_start_failed", f"The Factory PostgreSQL service did not become healthy: "
                       f"{up.stderr.strip()[-400:]}")
    return _managed_url(creds, port)


def stop_managed(state_root: Path, *, remove_volume: bool = False) -> None:
    home = state_root / "postgres"
    args = ["compose", "-p", project_name(state_root), "-f", str(home / "compose.yml"), "down"]
    if remove_volume:
        args.append("-v")
    _run(*args, cwd=home, timeout=300)


def _reachable(url: str) -> bool:
    match = re.match(r"postgres(?:ql)?://[^@]*@?([^:/]+)(?::(\d+))?/", url)
    if not match:
        return True  # let psycopg decide (sockets, service names, ...)
    host, port = match.group(1), int(match.group(2) or 5432)
    try:
        with socket.create_connection((host, port), timeout=5):
            return True
    except OSError:
        return False


def provision(*, state_root: Path | None = None, url: str | None = None, port: int = DEFAULT_PORT) -> dict:
    """Prepare PostgreSQL (configured or managed), migrate, and probe writes."""
    from . import store

    state_root = state_root or paths.state_root()
    _psycopg()
    configured = url or os.environ.get("FACTORY_DATABASE_URL")
    managed = not configured
    if managed:
        target = start_managed(state_root, port=port)
    else:
        target = configured
        if not _reachable(target):
            raise Conflict("database_unreachable", f"The configured PostgreSQL server {redact_url(target)} is not "
                           "reachable. Check FACTORY_DATABASE_URL and that the server is running.")
    try:
        conn = PgConnection(target)
    except sqlite3.OperationalError as exc:
        raise Conflict("database_unreachable", str(exc)) from exc
    try:
        before = store.current_version(conn)
        applied = store.migrate(conn, store.bundled_migrations("postgres"))
        store.verify_schema(conn)
        store.write_probe(conn)
        version = store.current_version(conn)
    finally:
        conn.close()
    _save_backend(state_root, {"backend": "postgres", "managed": managed, "port": port,
                               **({} if managed else {"url": redact_url(target)})})
    return {"backend": "postgres", "managed": managed, "url": redact_url(target), "previous_schema_version": before,
            "schema_version": version, "applied_migrations": applied, "write_check": "passed", "ready": True}


def readiness(url: str) -> dict:
    from . import store

    base = {"backend": "postgres", "url": redact_url(url)}
    try:
        conn = PgConnection(url)
    except (sqlite3.OperationalError, Conflict) as exc:
        return {**base, "ready": False, "code": "database_unreachable", "message": str(exc)}
    try:
        store.verify_schema(conn)
        store.write_probe(conn)
        return {**base, "ready": True, "code": "database_ready", "schema_version": store.current_version(conn),
                "write_check": "passed"}
    except Conflict as exc:
        return {**base, "ready": False, "code": exc.code, "message": exc.message}
    finally:
        conn.close()


def have_tooling() -> bool:
    try:
        import psycopg  # noqa: F401
    except ImportError:
        return False
    return shutil.which("docker") is not None
