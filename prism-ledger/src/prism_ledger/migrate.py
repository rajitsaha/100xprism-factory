"""Versioned schema changes for the ledger: ``prism-ledger migrate``.

Migrations run only from here, with the database owner's URL, one at a time under
an advisory lock, each in its own transaction. Collection and the portal never
change the schema; they refuse to run against a ledger that is behind.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import minimize

MIGRATIONS = Path(__file__).with_name("migrations")
OWNERSHIP = 3  # needs the bootstrap admin before it can assign existing rows
LATEST = 4


class MigrationError(RuntimeError):
    """The ledger cannot be migrated yet, or is behind what this release needs."""


def _sql_steps() -> list[tuple[int, str, str]]:
    steps = []
    for path in sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        steps.append((int(path.name[:4]), path.stem, path.read_text()))
    return steps


def _scrub(pg) -> dict:
    """0004: remove from stored rows everything this release no longer uploads."""
    from .collect import row_hash

    counts = {"deleted": 0, "updated": 0}
    for table in ("raw_rows", "raw_history"):
        key = "id" if table == "raw_history" else "owner_id, source, host, lineage, tbl, pk"
        rows = pg.execute(f"SELECT {key}, source, tbl, pk, data FROM ledger.{table}").fetchall()
        for row in rows:
            ident, (source, tbl, pk, data) = row[:-4], row[-4:]
            kept = minimize.row(source, tbl, data)
            where = "id = %s" if table == "raw_history" else \
                "owner_id = %s AND source = %s AND host = %s AND lineage = %s AND tbl = %s AND pk = %s"
            if kept is None:
                pg.execute(f"DELETE FROM ledger.{table} WHERE {where}", ident)
                counts["deleted"] += 1
                continue
            new_pk = str(kept["session_key"]) if source == "tokens" and tbl == "session_summaries" else pk
            if kept == data and new_pk == pk:
                continue
            counts["updated"] += 1
            if table == "raw_rows" and new_pk != pk and pg.execute(
                    "SELECT 1 FROM ledger.raw_rows WHERE owner_id = %s AND source = %s AND host = %s AND lineage = %s"
                    " AND tbl = %s AND pk = %s", (*ident[:5], new_pk)).fetchone():
                pg.execute(f"DELETE FROM ledger.{table} WHERE {where}", ident)
                continue
            pg.execute(f"UPDATE ledger.{table} SET data = %s, row_hash = %s, pk = %s WHERE {where}",
                       (json.dumps(kept), row_hash(kept), new_pk, *ident))
    for key, project in pg.execute("SELECT DISTINCT session_key, project FROM ledger.session_usage").fetchall():
        new_key, new_project = minimize.session_key(key), minimize.project_label(project)
        if (new_key, new_project) != (key, project):
            pg.execute("UPDATE ledger.session_usage SET session_key = %s, project = %s"
                       " WHERE session_key = %s AND project IS NOT DISTINCT FROM %s",
                       (new_key, new_project, key, project))
            counts["updated"] += 1
    # Run details named the Factory file's path, and failures kept the error text.
    pg.execute(r"""UPDATE ledger.runs SET detail = regexp_replace(detail, '(sqlite|postgres(ql)?) [^;]*', '\1', 'g')
                  WHERE status <> 'failed' AND detail ~ '[/\\]'""")
    pg.execute(r"""UPDATE ledger.runs SET detail = 'failed' WHERE status = 'failed' AND detail IS NOT NULL""")
    return counts


def current(pg) -> int:
    """The newest migration applied (0 for a database without the ledger)."""
    if pg.execute("SELECT to_regclass('ledger.schema_migrations')").fetchone()[0] is None:
        return 1 if pg.execute("SELECT to_regclass('ledger.raw_rows')").fetchone()[0] else 0
    return pg.execute("SELECT COALESCE(max(version), 0) FROM ledger.schema_migrations").fetchone()[0]


def require(pg, needed: int = LATEST) -> None:
    have = current(pg)
    if have < needed:
        raise MigrationError(f"The ledger's schema is at version {have}; this prism-ledger needs {needed}. "
                             "Run `prism-ledger migrate` with the database owner's URL.")


def apply(url: str, bootstrap_admin_email: str | None = None, bootstrap_owner: str | None = None) -> dict:
    """Apply every pending migration. Stops before 0003 until the bootstrap admin exists.

    ``bootstrap_admin_email`` names the first admin: the first verified sign-in with that
    email becomes the admin and owns existing rows. ``bootstrap_owner`` assigns them to a
    known user id directly (tests and self-hosted ledgers without the portal).
    """
    import psycopg

    applied, waiting = [], None
    with psycopg.connect(url, prepare_threshold=None) as pg:
        with pg.transaction():
            pg.execute("SELECT pg_advisory_xact_lock(hashtext('prism-ledger migrate'))")
            pg.execute("CREATE SCHEMA IF NOT EXISTS ledger")
            pg.execute("""CREATE TABLE IF NOT EXISTS ledger.schema_migrations (
                version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
            pg.execute("REVOKE ALL ON ledger.schema_migrations FROM PUBLIC")
            pg.execute("ALTER TABLE ledger.schema_migrations ENABLE ROW LEVEL SECURITY")
            pg.execute("ALTER TABLE ledger.schema_migrations FORCE ROW LEVEL SECURITY")
        done = {v for (v,) in pg.execute("SELECT version FROM ledger.schema_migrations")}
        steps = [*_sql_steps(), (LATEST, "0004_minimize", None)]
        for version, name, sql in steps:
            if version in done:
                continue
            with pg.transaction():
                pg.execute("SELECT pg_advisory_xact_lock(hashtext('prism-ledger migrate'))")
                if pg.execute("SELECT 1 FROM ledger.schema_migrations WHERE version = %s", (version,)).fetchone():
                    continue
                if version == OWNERSHIP:
                    _bootstrap(pg, bootstrap_admin_email, bootstrap_owner)
                    if not pg.execute("SELECT 1 FROM ledger.settings WHERE key = 'bootstrap_owner'").fetchone():
                        waiting = ("Sign in to the portal once as the first admin "
                                   f"({_setting(pg, 'bootstrap_admin_email') or 'set --admin-email'}), "
                                   "then run `prism-ledger migrate` again to assign existing rows and turn on isolation.")
                        break
                if sql is not None:
                    pg.execute(sql)
                detail = _scrub(pg) if version == LATEST else None
                pg.execute("INSERT INTO ledger.schema_migrations (version, name) VALUES (%s, %s)", (version, name))
                applied.append({"version": version, "name": name, **({"scrubbed": detail} if detail else {})})
            if version == 2:
                with pg.transaction():
                    _bootstrap(pg, bootstrap_admin_email, None)
        version = current(pg)
    return {"applied": applied, "version": version, "latest": LATEST, **({"waiting": waiting} if waiting else {})}


def _setting(pg, key: str):
    row = pg.execute("SELECT value FROM ledger.settings WHERE key = %s", (key,)).fetchone()
    return row[0] if row else None


def _bootstrap(pg, email: str | None, owner: str | None) -> None:
    if pg.execute("SELECT to_regclass('ledger.settings')").fetchone()[0] is None:
        return
    if email and not _setting(pg, "bootstrap_owner"):
        pg.execute("""INSERT INTO ledger.settings (key, value) VALUES ('bootstrap_admin_email', lower(trim(%s)))
                      ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (email,))
    if owner and not _setting(pg, "bootstrap_owner"):
        pg.execute("INSERT INTO ledger.settings (key, value) VALUES ('bootstrap_owner', %s)", (owner,))
        pg.execute("""INSERT INTO ledger.members (user_id, email, role, status, decided_at)
                      VALUES (%s, COALESCE(%s, 'owner@localhost'), 'admin', 'active', now())
                      ON CONFLICT (user_id) DO NOTHING""", (owner, email))


def set_portal_password(url: str, password: str) -> None:
    """Give the portal's login role its password (kept in the host's secret store, never in a file)."""
    import psycopg
    from psycopg import sql

    if len(password) < 32:
        raise MigrationError("Use a random password of at least 32 characters for portal_login.")
    with psycopg.connect(url, prepare_threshold=None) as pg:
        pg.execute(sql.SQL("ALTER ROLE portal_login WITH LOGIN PASSWORD {}").format(sql.Literal(password)))
