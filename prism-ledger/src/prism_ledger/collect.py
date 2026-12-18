"""Copy 100xprism-factory and 100xprism token-economics data into Postgres.

Sources are opened read-only. The Factory source is the database Factory is
configured to use (``backend.json`` in its state root: SQLite or Postgres),
never a file left behind by a backend switch. Only the columns in
:mod:`prism_ledger.minimize` leave the machine. Every run is idempotent:
unchanged rows are not sent again; new or changed rows also append to
``raw_history``. Every row belongs to an owner (a portal member).

Row identity. Factory's integer ids restart in a rebuilt database, so
``(host, table, id)`` alone can name two different records. Every stored row
also carries a *lineage*: the history of one Factory database, which survives
backend moves that keep ids (SQLite to Postgres). A snapshot continues the
lineage whose stored rows agree with it on the birth fields of every row they
share (``created_at`` and the like). When every lineage disagrees, the
snapshot starts a new lineage and the old rows stay untouched as history.
An older copy of a row never replaces a newer one (:data:`VERSION_FIELDS`).
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import sys
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

FACTORY_TABLES = {
    # table -> primary-key columns
    "repos": ["id"],
    "epics": ["id"],
    "plan_revisions": ["id"],  # immutable plan documents: each epic's task graph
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
    # the agent session that drove Factory, per day and epic: priced as orchestration
    "orchestrator_sessions": ["repo_id", "epic_pk", "tool", "session_id", "day"],
}
TOKEN_TABLES = {"session_summaries": ["session_key"], "session_contributions": ["contribution_key"]}

# Fields fixed when a record is created. The same id with different values here
# is a different record (the id was reused by a rebuilt database).
BIRTH_FIELDS = {
    "repos": ("created_at",), "epics": ("created_at",), "tasks": ("epic_pk", "task_id"),
    "attempts": ("created_at",), "invocations": ("started_at",), "usage": ("first_at",),
    "evidence": ("created_at",), "plan_revisions": ("digest",), "orchestrator_sessions": ("first_at",),
}
# Fields that only move forward as Factory updates a record. A source whose copy
# is behind the ledger's (a stale file or backup) must not roll the ledger back.
VERSION_FIELDS = {
    "usage": ("updated_at",), "usage_fields": ("rank_exit", "rank_seq"),
    "epics": ("updated_at",), "tasks": ("state_changed_at",), "orchestrator_sessions": ("last_at",),
}
IDENTITY_COLUMNS = sorted({f for table in (BIRTH_FIELDS, VERSION_FIELDS) for fields in table.values() for f in fields})
MANAGED_PG_PORT = 55432


class SourceError(RuntimeError):
    """The Factory source is configured but cannot be read as configured."""


def factory_state_root() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "100xprism-factory"


def factory_db() -> Path:
    env = os.environ.get("FACTORY_SQLITE_PATH")
    return Path(env) if env else factory_state_root() / "factory.sqlite3"


def factory_source() -> tuple[str, object] | None:
    """Where Factory keeps its data: ``("postgres", url)``, ``("sqlite", path)`` or ``None``.

    Follows Factory's own choice, so a database left behind by a backend switch is
    never read as current. ``PRISM_LEDGER_FACTORY_DATABASE_URL`` (set by
    ``100xprism-factory dashboard``) and ``FACTORY_SQLITE_PATH`` override it.
    """
    url = os.environ.get("PRISM_LEDGER_FACTORY_DATABASE_URL")
    if url:
        return "postgres", url
    if not os.environ.get("FACTORY_SQLITE_PATH"):
        root = factory_state_root()
        try:
            conf = json.loads((root / "backend.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            conf = {}  # Factory reads a missing or unreadable file as SQLite too
        if isinstance(conf, dict) and conf.get("backend") == "postgres":
            if conf.get("managed"):
                try:
                    creds = json.loads((root / "postgres" / "credentials.json").read_text(encoding="utf-8"))
                    password = creds["password"]
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    raise SourceError("Factory uses its managed Postgres, but its credentials file "
                                      f"{root / 'postgres' / 'credentials.json'} could not be read.") from exc
                port = int(conf.get("port") or MANAGED_PG_PORT)
                from urllib.parse import quote
                return "postgres", f"postgresql://factory:{quote(str(password), safe='')}@127.0.0.1:{port}/factory"
            url = os.environ.get("FACTORY_DATABASE_URL")
            if not url:  # backend.json keeps only a redacted URL
                raise SourceError("Factory uses an external Postgres database, but FACTORY_DATABASE_URL is not set. "
                                  "Add FACTORY_DATABASE_URL=... to ~/.config/prism-ledger/.env so scheduled "
                                  "collections can read it.")
            return "postgres", url
    path = factory_db()
    return ("sqlite", path) if path.exists() else None


def describe_source(source) -> str | None:
    """``source`` for messages and ``ledger.runs``: user, host, port and database only.

    Rebuilt from the parsed connection string, so no password or query parameter
    (which may also carry one) can appear, whatever characters it contains.
    """
    if source is None:
        return None
    kind, target = source
    if kind != "postgres":
        return f"sqlite {target}"
    try:
        from psycopg.conninfo import conninfo_to_dict
        info = conninfo_to_dict(str(target))
    except Exception:  # never echo a string we could not parse
        return "postgres (unparseable connection string)"
    host, port = str(info.get("host") or ""), str(info.get("port") or "")
    parts = (host, port, str(info.get("user") or ""), str(info.get("dbname") or ""))
    # A raw "@" or "/" in a password splits the string early and pushes pieces of the
    # password into the host, port or database; describe none of it then.
    if any("@" in part for part in parts) or "/" in host or (port and not port.isdigit()):
        return "postgres (unparseable connection string)"
    where = str(info.get("host") or "localhost") + (f":{info['port']}" if info.get("port") else "")
    user = f"{info['user']}@" if info.get("user") else ""
    database = f"/{info['dbname']}" if info.get("dbname") else ""
    return f"postgres {user}{where}{database}"


def tokens_db() -> Path:
    """prism-ledger's own scanner database; 100xprism's until the scanner has run once."""
    env = os.environ.get("TOKENS_SQLITE_PATH")
    if env:
        return Path(env)
    from .scanner import collector

    own = collector.database(collector.default_root())
    return own if own.exists() else collector.legacy_database()


def host_file() -> Path:
    return Path.home() / ".config" / "prism-ledger" / "host"


def host(save: bool = False) -> str:
    """This machine's name in the ledger.

    The first collection saves it to :func:`host_file`, so renaming the machine
    later does not file its history under a second name.
    """
    if os.environ.get("PRISM_LEDGER_HOST"):
        return os.environ["PRISM_LEDGER_HOST"]
    try:
        saved = host_file().read_text(encoding="utf-8").strip()
    except OSError:
        saved = ""
    if saved:
        return saved
    name = _detect_host()
    if save:
        try:
            host_file().parent.mkdir(parents=True, exist_ok=True)
            host_file().write_text(name + "\n", encoding="utf-8")
        except OSError:
            pass
    return name


def _detect_host() -> str:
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
                     f" FROM evidence WHERE kind IN ({EVIDENCE_KINDS})")
        for row in conn.execute(query):
            data = dict(row)
            pk = "|".join(str(data[c]) for c in pkcols)
            out.append((table, pk, data))
    return out


# Results only: what an evidence row says in detail, and its link, stay on this machine.
EVIDENCE_KINDS = "'local_check', 'review', 'ci', 'merge', 'regression'"

PG_PRIMARY_KEY = """SELECT a.attname FROM pg_index i
  JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
  WHERE i.indrelid = to_regclass(%s::text) AND i.indisprimary
  ORDER BY array_position(i.indkey::int2[], a.attnum)"""


def read_rows_pg(url: str, tables: dict) -> list[tuple[str, str, dict]]:
    """:func:`read_rows` for a Factory Postgres database: one read-only, consistent snapshot."""
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row

    with psycopg.connect(url, connect_timeout=CONNECT_TIMEOUT, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        existing = {r["table_name"] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()")}
        if "repos" not in existing:
            raise SourceError("The Factory Postgres database has no Factory tables; run `100xprism-factory install`.")
        out = []
        for table, declared in tables.items():
            if table not in existing:
                continue
            pkcols = declared or [r["attname"] for r in conn.execute(PG_PRIMARY_KEY, (table,))]
            if not pkcols:
                raise SourceError(f"Factory table {table} has no primary key.")
            query = sql.SQL("SELECT * FROM {}").format(sql.Identifier(table))
            if table == "evidence":  # same columns as the SQLite reader, so both hash alike
                query = sql.SQL("SELECT id, task_pk, kind, check_id, result, sha, created_at"
                                " FROM evidence WHERE kind IN ({})").format(sql.SQL(EVIDENCE_KINDS))
            for row in conn.execute(query):
                data = dict(row)
                out.append((table, "|".join(str(data[c]) for c in pkcols), data))
        return out


def read_factory(source=None, tables: dict | None = None) -> list[tuple[str, str, dict]]:
    """Rows from the database Factory is configured to use (see :func:`factory_source`)."""
    source = factory_source() if source is None else source
    if source is None:
        return []
    kind, target = source
    tables = FACTORY_TABLES if tables is None else tables
    if kind == "postgres":
        rows = read_rows_pg(str(target), tables)
    else:
        with closing(open_ro(Path(target))) as conn:
            rows = read_rows(conn, tables)
    return [(t, pk, plan_graph(d) if t == "plan_revisions" else d) for t, pk, d in rows]


def plan_graph(row: dict) -> dict:
    """Only the task graph of a plan revision: each task's id and prerequisites, the target
    branch and the parallelism limit. The plan's goal, scope, requirements and checks never
    leave this machine; ``digest`` still identifies the exact revision."""
    try:
        doc = json.loads(row.get("document") or "{}")
    except (TypeError, ValueError):
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    tasks = [{"id": t.get("id"), "depends_on": [d for d in t.get("depends_on") or [] if isinstance(d, str)]}
             for t in doc.get("tasks") or [] if isinstance(t, dict) and isinstance(t.get("id"), str)]
    graph = {"tasks": tasks, "target_branch": doc.get("target_branch"),
             "policy": {"max_parallel": (doc.get("policy") or {}).get("max_parallel")}}
    return {**{k: v for k, v in row.items() if k != "document"}, "document": json.dumps(graph, sort_keys=True)}


def birth(table: str, data: dict) -> str | None:
    fields = BIRTH_FIELDS.get(table)
    values = [data.get(f) for f in fields] if fields else []
    if not values or any(v in (None, "") for v in values):
        return None
    return "|".join(str(v) for v in values)


def version(table: str, data: dict) -> tuple | None:
    """Comparable position of a record in its own update history, or ``None``."""
    fields = VERSION_FIELDS.get(table)
    values = [data.get(f) for f in fields] if fields else []
    if not values or any(v in (None, "") for v in values):
        return None
    return tuple(int(v) if isinstance(v, int) or str(v).lstrip("-").isdigit() else str(v) for v in values)


def match_births(stored: dict, births) -> str | None:
    """The lineage that a snapshot continues, or ``None`` when it starts a new one.

    ``stored`` maps each lineage to ``{(table, pk): birth}``; ``births`` lists the
    snapshot's ``(table, pk, birth)``. A lineage qualifies when no row it shares with
    the snapshot has a different birth; the one sharing the most rows wins, and ties
    go to the newest.
    """
    best, best_overlap = None, -1
    for lineage in sorted(stored, reverse=True):  # ids are creation timestamps; "" is the oldest
        known, overlap = stored[lineage], 0
        for table, pk, born in births:
            seen = known.get((table, pk))
            if seen is None:
                continue
            if seen != born:
                break
            overlap += 1
        else:
            if overlap > best_overlap:
                best, best_overlap = lineage, overlap
    return best


def match_lineage(stored: dict, snapshot) -> str | None:
    """:func:`match_births` for ``(table, pk, data)`` rows."""
    return match_births(stored, [(table, pk, birth(table, data)) for table, pk, data in snapshot])


def choose_births(stored: dict, births) -> str:
    """:func:`match_births`, or a new lineage id (``""`` for a host's first)."""
    found = match_births(stored, births)
    if found is not None:
        return found
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") if stored else ""


def choose_lineage(stored: dict, snapshot) -> str:
    """:func:`match_lineage`, or a new lineage id (``""`` for a host's first)."""
    return choose_births(stored, [(table, pk, birth(table, data)) for table, pk, data in snapshot])


def session_keys(rows) -> set[str]:
    """Sessions whose summary parsed: their day x model rows are complete and current."""
    keys = set()
    for table, _, data in rows:
        if table == "session_summaries":
            try:
                if isinstance(json.loads(data["summary_json"]), dict):
                    keys.add(data["session_key"])
            except (TypeError, ValueError, KeyError):
                continue
    return keys


def row_hash(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _plausible_day(day) -> bool:
    """``YYYY-MM-DD`` between 2020 and two days from now."""
    try:
        parsed = datetime.strptime(str(day), "%Y-%m-%d").date()
    except ValueError:
        return False
    return parsed.year >= 2020 and parsed <= (datetime.now(timezone.utc) + timedelta(days=2)).date() and len(str(day)) == 10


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
            if not _plausible_day(day) or not isinstance(models, dict):
                continue  # "unknown", or a malformed or forged date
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
    source = factory_source()
    factory = Path(source[1]) if source and source[0] == "sqlite" else None
    for name, src in (("factory", factory), ("tokens", tokens_db())):
        if src is None or not src.exists():
            continue
        target = dest / f"{name}-{stamp}.sqlite3"
        with closing(open_ro(src)) as s, closing(sqlite3.connect(target)) as d:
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


UPSERT = """INSERT INTO ledger.raw_rows (owner_id, source, host, lineage, tbl, pk, data, row_hash)
  VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
  ON CONFLICT (owner_id, source, host, lineage, tbl, pk) DO UPDATE
    SET last_seen = now(), data = EXCLUDED.data, row_hash = EXCLUDED.row_hash"""
HISTORY = """INSERT INTO ledger.raw_history (owner_id, source, host, lineage, tbl, pk, data, row_hash)
  VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"""
SESSION_UPSERT = """INSERT INTO ledger.session_usage (owner_id, host, session_key, tool, project, day, model,
    input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens)
  VALUES (%(owner_id)s,%(host)s,%(session_key)s,%(tool)s,%(project)s,%(day)s,%(model)s,
    %(input_tokens)s,%(output_tokens)s,%(cache_read_tokens)s,%(cache_creation_tokens)s)
  ON CONFLICT (owner_id, host, session_key, day, model) DO UPDATE SET
    tool=EXCLUDED.tool, project=EXCLUDED.project,
    input_tokens=EXCLUDED.input_tokens, output_tokens=EXCLUDED.output_tokens,
    cache_read_tokens=EXCLUDED.cache_read_tokens,
    cache_creation_tokens=EXCLUDED.cache_creation_tokens, collected_at=now()"""
# A session whose summary was just written is complete: drop day x model rows it no longer has.
SESSION_PRUNE = """DELETE FROM ledger.session_usage s
  WHERE s.owner_id = %s AND s.host = %s AND s.session_key = ANY(%s)
    AND NOT EXISTS (SELECT 1 FROM unnest(%s::text[], %s::date[], %s::text[]) AS k(session_key, day, model)
                    WHERE k.session_key = s.session_key AND k.day = s.day AND k.model = s.model)"""
SEEN = """INSERT INTO ledger.sources_seen (owner_id, host, source, lineage) VALUES (%s, %s, %s, %s)
  ON CONFLICT (owner_id, host, source, lineage) DO UPDATE SET last_seen = now()"""
BUMP = """INSERT INTO ledger.owner_versions (owner_id, version) VALUES (%s, 1)
  ON CONFLICT (owner_id) DO UPDATE SET version = ledger.owner_versions.version + 1, changed_at = now()"""


def gather(source=None) -> list[tuple[str, list]]:
    """This machine's uploadable rows, per source: read read-only, then minimized."""
    from . import minimize

    sources = []
    source = factory_source() if source is None else source
    if source is not None:
        sources.append(("factory", minimize.rows("factory", read_factory(source))))
    if tokens_db().exists():
        with closing(open_ro(tokens_db())) as c:
            sources.append(("tokens", minimize.rows("tokens", read_rows(c, TOKEN_TABLES))))
    return sources


def manifest(sources) -> dict:
    """What a machine holds, without the rows: ``{source: [[table, pk, hash, birth, version]]}``."""
    out = {}
    for name, rows in sources:
        out[name] = [[table, pk, row_hash(data), birth(table, data) if name == "factory" else None,
                      list(v) if name == "factory" and (v := version(table, data)) is not None else None]
                     for table, pk, data in rows]
    return out


def _stored(pg, owner: str, h: str):
    """Row hashes, factory births per lineage, and versions for one owner's host."""
    fields = ", ".join(f"data->>'{f}'" for f in IDENTITY_COLUMNS)
    hashes, births, versions = {}, defaultdict(dict), {}
    for source, lineage, table, pk, digest, *values in pg.execute(
            f"SELECT source, lineage, tbl, pk, row_hash, {fields} FROM ledger.raw_rows"
            " WHERE owner_id = %s AND host = %s", (owner, h)):
        hashes[(source, lineage, table, pk)] = digest
        if source != "factory":
            continue
        data = dict(zip(IDENTITY_COLUMNS, values))
        known = births[lineage]
        if (b := birth(table, data)) is not None:
            known[(table, pk)] = b
        if (v := version(table, data)) is not None:
            versions[(lineage, table, pk)] = v
    return hashes, births, versions


def plan(pg, owner: str, h: str, held: dict) -> dict:
    """Which of a machine's rows the ledger needs, and which Factory lineage they continue.

    A row is needed when its hash differs from the stored copy, unless it is an older
    version of a record the ledger already holds (a stale file or backup).
    """
    hashes, births, versions = _stored(pg, owner, h)
    lineage = ""
    if "factory" in held:
        lineage = choose_births(births, [(t, pk, b) for t, pk, _, b, _ in held["factory"]])
    need, stale = [], 0
    for name, entries in held.items():
        row_lineage = lineage if name == "factory" else ""
        for table, pk, digest, _, ver in entries:
            if hashes.get((name, row_lineage, table, pk)) == digest:
                continue
            stored_version = versions.get((row_lineage, table, pk)) if name == "factory" else None
            if stored_version is not None and ver is not None and tuple(ver) < stored_version:
                stale += 1  # an older copy never replaces a newer one
                continue
            need.append((name, table, pk))
    return {"lineage": lineage, "need": need, "stale": stale}


def write(pg, owner: str, h: str, lineage: str, rows, present) -> int:
    """Store ``rows`` ``[(source, table, pk, data)]`` for one owner's host, in the caller's transaction.

    ``present`` names the sources the machine reported, so their last-seen time moves on.
    Returns the number of rows written.
    """
    from psycopg.types.json import Jsonb

    upserts = []
    for name, table, pk, data in rows:
        row_lineage = lineage if name == "factory" else ""
        upserts.append((owner, name, h, row_lineage, table, pk, Jsonb(data), row_hash(data)))
    with pg.cursor() as cur:
        cur.executemany(UPSERT, upserts)
        cur.executemany(HISTORY, upserts)
        cur.executemany(SEEN, [(owner, h, name, lineage if name == "factory" else "") for name in present])
    token_rows = [(table, pk, data) for name, table, pk, data in rows if name == "tokens"]
    sessions = [{**r, "host": h, "owner_id": owner} for r in flatten_sessions(token_rows)]
    current = session_keys(token_rows)
    with pg.cursor() as cur:
        cur.executemany(SESSION_UPSERT, sessions)
        if current:
            cur.execute(SESSION_PRUNE, (owner, h, sorted(current), [r["session_key"] for r in sessions],
                                        [r["day"] for r in sessions], [r["model"] for r in sessions]))
    if upserts:
        pg.execute(BUMP, (owner,))
    return len(upserts)


def lock(pg, owner: str, h: str) -> None:
    """One collection per owner's host at a time (transaction-scoped)."""
    pg.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))", (str(owner), h))


def direct_owner(pg) -> str:
    """Whose rows a collection with the database owner's URL writes (self-hosted ledgers)."""
    owner = os.environ.get("PRISM_LEDGER_OWNER_ID")
    if not owner:
        row = pg.execute("SELECT value FROM ledger.settings WHERE key = 'bootstrap_owner'").fetchone()
        owner = row[0] if row else None
    if not owner:
        raise SourceError("The ledger has no owner yet: run `prism-ledger migrate` (see its message).")
    return owner


def run_detail(source, lineage: str, stale: int) -> str:
    """What ``ledger.runs`` records: the kind of Factory source, never its path or URL."""
    detail = f"factory: {source[0] if source else 'none'}; lineage: {lineage or 'first'}"
    if stale:
        detail += f"; {stale} rows older than the ledger's copy were skipped"
    return detail


def collect(pg_url: str) -> dict:
    """Collect this machine into a ledger reached with its owner's URL (self-hosted, single owner).

    Machines connected to the portal upload with ``prism-ledger push`` instead; both go
    through :func:`plan` and :func:`write`.
    """
    import psycopg

    from . import migrate

    source = factory_source()
    sources = gather(source)
    held = manifest(sources)
    h = host(save=True)
    with psycopg.connect(pg_url, connect_timeout=CONNECT_TIMEOUT, prepare_threshold=None) as pg:
        migrate.require(pg)
        owner = direct_owner(pg)
        run_id = pg.execute("INSERT INTO ledger.runs (owner_id, host) VALUES (%s, %s) RETURNING id",
                            (owner, h)).fetchone()[0]
        pg.commit()
        try:
            with pg.transaction():
                lock(pg, owner, h)
                pg.execute("""UPDATE ledger.runs SET status = 'interrupted', finished_at = now()
                              WHERE owner_id = %s AND host = %s AND status = 'running' AND id <> %s
                                AND started_at < now() - interval '1 hour'""", (owner, h, run_id))
                p = plan(pg, owner, h, held)
                wanted = set(p["need"])
                rows = [(name, table, pk, data) for name, items in sources for table, pk, data in items
                        if (name, table, pk) in wanted]
                changed = write(pg, owner, h, p["lineage"], rows, [name for name, _ in sources])
                pg.execute("""UPDATE ledger.runs SET finished_at = now(), status = 'ok', rows_seen = %s,
                              rows_changed = %s, detail = %s WHERE id = %s""",
                           (sum(len(r) for _, r in sources), changed, run_detail(source, p["lineage"], p["stale"]),
                            run_id))
        except Exception as exc:
            pg.rollback()
            pg.execute("UPDATE ledger.runs SET finished_at=now(), status='failed', detail=%s WHERE id=%s",
                       (f"failed: {type(exc).__name__}", run_id))
            pg.commit()
            raise
        pg.commit()
    if p["stale"]:
        print(f"prism-ledger: skipped {p['stale']} rows older than the ledger's copy; is the Factory source current?",
              file=sys.stderr)
    return {"host": h, "sources": [s for s, _ in sources], "factory": describe_source(source),
            "lineage": p["lineage"], "rows_seen": sum(len(r) for _, r in sources), "rows_changed": changed,
            "rows_stale": p["stale"]}
