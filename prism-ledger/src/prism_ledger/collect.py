"""Copy 100xprism-factory and 100xprism token-economics data into Postgres.

Sources are opened read-only. Every run is idempotent: unchanged rows only
bump ``last_seen``; new or changed rows also append to ``raw_history``.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

FACTORY_TABLES = {
    # table -> primary-key columns
    "repos": ["id"],
    "epics": ["id"],
    "tasks": ["id"],
    "attempts": ["id"],
    "invocations": ["id"],
    "usage": ["invocation_id"],
    "usage_fields": ["invocation_id", "field"],
    "usage_reports": None,
    "usage_conflicts": None,
    "infra_costs": ["id"],
    "releases": None,
    "closeouts": None,
    "events": None,
    "ci_failures": None,
    "evidence": ["id"],
    "github_check_runs": ["task_pk", "run_id"],
    "external_actions": None,
}
TOKEN_TABLES = {"session_summaries": ["session_key"], "session_contributions": ["contribution_key"]}


def factory_db() -> Path:
    env = os.environ.get("FACTORY_SQLITE_PATH")
    if env:
        return Path(env)
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "100xprism-factory" / "factory.sqlite3"


def tokens_db() -> Path:
    env = os.environ.get("TOKENS_SQLITE_PATH")
    return Path(env) if env else Path.home() / ".100xprism" / "token-economics" / "current" / "token-economics.sqlite3"


def host() -> str:
    if os.environ.get("PRISM_LEDGER_HOST"):
        return os.environ["PRISM_LEDGER_HOST"]
    try:  # macOS: stable Bonjour name, unlike gethostname() which can be an IP
        import subprocess
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=5).stdout.strip()
        if name:
            return name
    except (OSError, subprocess.SubprocessError):
        pass
    name = socket.gethostname()
    return name if name.replace(".", "").isdigit() else name.split(".")[0]


def open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _pk_columns(conn: sqlite3.Connection, table: str, declared) -> list[str]:
    if declared:
        return declared
    cols = sorted((r["pk"], r["name"]) for r in conn.execute(f"PRAGMA table_info({table})") if r["pk"])
    return [c for _, c in cols] or ["rowid"]


def read_rows(conn: sqlite3.Connection, tables: dict) -> list[tuple[str, str, dict]]:
    """Return (table, pk, row) for every table that exists in the source."""
    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    out = []
    for table, declared in tables.items():
        if table not in existing:
            continue
        pkcols = _pk_columns(conn, table, declared)
        select = "SELECT rowid AS rowid, *" if pkcols == ["rowid"] else "SELECT *"
        query = f"{select} FROM {table}"
        if table == "evidence":
            query = ("SELECT id, task_pk, kind, check_id, result, sha, created_at"
                     " FROM evidence WHERE kind = 'local_check'")
        for row in conn.execute(query):
            data = dict(row)
            pk = "|".join(str(data[c]) for c in pkcols)
            out.append((table, pk, data))
    return out


def row_hash(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def flatten_sessions(rows) -> list[dict]:
    """Turn session_summaries.summary_json into day x model token rows."""
    out = []
    for table, _, data in rows:
        if table != "session_summaries":
            continue
        try:
            s = json.loads(data["summary_json"])
        except (TypeError, ValueError):
            continue
        for day, models in (s.get("by_day_model") or {}).items():
            if day == "unknown":
                continue
            for model, t in models.items():
                out.append({
                    "session_key": data["session_key"], "tool": data["tool"], "project": data.get("project"),
                    "day": day, "model": model,
                    "input_tokens": int(t.get("input", 0)), "output_tokens": int(t.get("output", 0)),
                    "cache_read_tokens": int(t.get("cache_read", 0)),
                    "cache_creation_tokens": int(t.get("cache_write", 0)),
                })
    return out


def snapshot(dest: Path) -> list[Path]:
    """Write consistent dated copies of both source databases."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    dest.mkdir(parents=True, exist_ok=True)
    written = []
    for name, src in (("factory", factory_db()), ("tokens", tokens_db())):
        if not src.exists():
            continue
        target = dest / f"{name}-{stamp}.sqlite3"
        with open_ro(src) as s, sqlite3.connect(target) as d:
            s.backup(d)
        written.append(target)
    return written


RETRY_DELAYS = (5, 30, 120)  # seconds between attempts after a connection failure
CONNECT_TIMEOUT = 15
IPV6_HINT = (
    "The database host is unreachable. Supabase's direct host (db.<ref>.supabase.co) is IPv6-only; "
    "on an IPv4-only network use the Session pooler URL from Supabase > Connect "
    "(aws-0-<region>.pooler.supabase.com:5432) in PRISM_LEDGER_DATABASE_URL."
)


def collect_with_retry(pg_url: str, delays=RETRY_DELAYS, sleep=time.sleep) -> dict:
    """Run :func:`collect`, retrying when the connection fails.

    A run is one transaction and every write is an idempotent upsert, so a retry
    (or the next scheduled run) re-sends whatever a failed attempt did not commit.
    Only connection-level errors are retried; data errors raise immediately.
    """
    import psycopg

    for attempt, delay in enumerate((*delays, None), start=1):
        try:
            return collect(pg_url)
        except psycopg.OperationalError as exc:
            text = str(exc)
            if "No route to host" in text or "Network is unreachable" in text:
                print(IPV6_HINT, file=sys.stderr)
            if delay is None:
                raise
            print(f"prism-ledger: connection failed (attempt {attempt}): {text.splitlines()[0] if text else exc!r}; "
                  f"retrying in {delay}s", file=sys.stderr)
            sleep(delay)
    raise AssertionError("unreachable")


def collect(pg_url: str) -> dict:
    import psycopg
    from psycopg.types.json import Jsonb

    sources = []
    if factory_db().exists():
        with open_ro(factory_db()) as c:
            sources.append(("factory", read_rows(c, FACTORY_TABLES)))
    if tokens_db().exists():
        with open_ro(tokens_db()) as c:
            sources.append(("tokens", read_rows(c, TOKEN_TABLES)))

    h = host()
    schema = (Path(__file__).parent / "schema.sql").read_text()
    seen = changed = 0
    with psycopg.connect(pg_url, connect_timeout=CONNECT_TIMEOUT) as pg:
        pg.execute(schema)
        run_id = pg.execute("INSERT INTO ledger.runs (host) VALUES (%s) RETURNING id", (h,)).fetchone()[0]
        pg.commit()
        try:
            with pg.transaction():
                known = {(r[0], r[1], r[2]): r[3] for r in pg.execute(
                    "SELECT source, tbl, pk, row_hash FROM ledger.raw_rows WHERE host=%s", (h,))}
                upserts, history = [], []
                for source, rows in sources:
                    for table, pk, data in rows:
                        seen += 1
                        digest = row_hash(data)
                        if known.get((source, table, pk)) == digest:
                            continue
                        changed += 1
                        upserts.append((source, h, table, pk, Jsonb(data), digest))
                        history.append((source, h, table, pk, Jsonb(data), digest))
                with pg.cursor() as cur:
                    cur.executemany(
                        """INSERT INTO ledger.raw_rows (source, host, tbl, pk, data, row_hash)
                           VALUES (%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (source, host, tbl, pk) DO UPDATE
                             SET last_seen = now(), data = EXCLUDED.data, row_hash = EXCLUDED.row_hash""", upserts)
                    cur.executemany(
                        "INSERT INTO ledger.raw_history (source, host, tbl, pk, data, row_hash) VALUES (%s,%s,%s,%s,%s,%s)",
                        history)
                pg.execute("UPDATE ledger.raw_rows SET last_seen = now() WHERE host = %s", (h,))
                sessions = [{**r, "host": h} for src, rows in sources if src == "tokens" for r in flatten_sessions(rows)]
                with pg.cursor() as cur:
                    cur.executemany(
                        """INSERT INTO ledger.session_usage (host, session_key, tool, project, day, model,
                             input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens)
                           VALUES (%(host)s,%(session_key)s,%(tool)s,%(project)s,%(day)s,%(model)s,
                             %(input_tokens)s,%(output_tokens)s,%(cache_read_tokens)s,%(cache_creation_tokens)s)
                           ON CONFLICT (host, session_key, day, model) DO UPDATE SET
                             input_tokens=EXCLUDED.input_tokens, output_tokens=EXCLUDED.output_tokens,
                             cache_read_tokens=EXCLUDED.cache_read_tokens,
                             cache_creation_tokens=EXCLUDED.cache_creation_tokens, collected_at=now()""", sessions)
            pg.execute("UPDATE ledger.runs SET finished_at=now(), status='ok', rows_seen=%s, rows_changed=%s WHERE id=%s",
                       (seen, changed, run_id))
        except Exception as exc:
            pg.rollback()
            pg.execute("UPDATE ledger.runs SET finished_at=now(), status='failed', detail=%s WHERE id=%s",
                       (str(exc)[:2000], run_id))
            pg.commit()
            raise
        pg.commit()
    return {"host": h, "sources": [s for s, _ in sources], "rows_seen": seen, "rows_changed": changed}
