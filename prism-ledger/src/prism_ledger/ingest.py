"""Uploads from connected machines, in three steps that keep collection's single-transaction meaning.

1. ``begin``: the machine sends a manifest (each row's table, key, hash, birth and
   version, no data). The server takes a lease on the machine, picks the Factory
   lineage the snapshot continues, and answers with the keys it needs.
2. ``rows``: batches of needed rows go into staging. Sending a batch again is a no-op.
3. ``commit``: one transaction applies the staged rows exactly as a local
   collection would, then records the run.

Every function runs inside the caller's request transaction, as ``ledger_user`` with
the device owner's claims, so row-level security checks every read and write. Rows
are minimized again here: an old or modified client cannot store more than the
allowlist.
"""

from __future__ import annotations

import json
import re
import uuid

from . import collect as c
from . import minimize

LEASE_SECONDS = 600
MAX_MANIFEST_ROWS = 500_000
MAX_BATCH_ROWS = 5_000
HASH = re.compile(r"^[0-9a-f]{64}$")


class IngestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _manifest(held) -> dict:
    """Validated manifest: only uploadable tables, well-formed entries, bounded size."""
    if not isinstance(held, dict) or not set(held) <= {"factory", "tokens"}:
        raise IngestError(400, "manifest must map 'factory' and/or 'tokens' to row lists")
    allowed = {"factory": minimize.FACTORY_COLUMNS, "tokens": minimize.TOKEN_COLUMNS}
    out, total = {}, 0
    for name, entries in held.items():
        if not isinstance(entries, list):
            raise IngestError(400, f"manifest {name} must be a list")
        total += len(entries)
        if total > MAX_MANIFEST_ROWS:
            raise IngestError(413, "manifest too large")
        rows = []
        for entry in entries:
            if not (isinstance(entry, list) and len(entry) == 5 and isinstance(entry[0], str)
                    and isinstance(entry[1], str) and isinstance(entry[2], str) and HASH.match(entry[2])
                    and (entry[3] is None or isinstance(entry[3], str))
                    and (entry[4] is None or (isinstance(entry[4], list)
                                              and all(isinstance(v, (int, str)) for v in entry[4])))):
                raise IngestError(400, "malformed manifest entry")
            if entry[0] in allowed[name] and len(entry[1]) <= 500:
                rows.append(entry)
        out[name] = rows
    return out


def begin(pg, owner: str, host: str, device_id: str | None, held) -> dict:
    manifest = _manifest(held)
    c.lock(pg, owner, host)
    pg.execute("DELETE FROM ledger.ingest_sessions WHERE owner_id = %s AND host = %s AND lease_until < now()",
               (owner, host))
    if pg.execute("SELECT 1 FROM ledger.ingest_sessions WHERE owner_id = %s AND host = %s",
                  (owner, host)).fetchone():
        raise IngestError(409, "another upload from this machine is in progress; try again shortly")
    p = c.plan(pg, owner, host, manifest)
    ingest_id = uuid.uuid4().hex
    info = {"present": sorted(manifest), "seen": sum(len(v) for v in manifest.values()), "stale": p["stale"]}
    pg.execute("""INSERT INTO ledger.ingest_sessions (id, owner_id, host, device_id, lineage, need, info, lease_until)
                  VALUES (%s, %s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))""",
               (ingest_id, owner, host, device_id, p["lineage"], json.dumps(p["need"]), json.dumps(info),
                LEASE_SECONDS))
    return {"ingest": ingest_id, "need": p["need"], "lineage": p["lineage"], "stale": p["stale"]}


def _session(pg, owner: str, ingest_id: str, lock: bool = False):
    row = pg.execute(f"""SELECT host, lineage, need, info, lease_until > now() FROM ledger.ingest_sessions
                         WHERE id = %s AND owner_id = %s{' FOR UPDATE' if lock else ''}""",
                     (str(ingest_id), owner)).fetchone()
    if row is None:
        raise IngestError(404, "no such upload; start again")
    if not row[4]:
        raise IngestError(410, "this upload expired; start again")
    return row


def rows(pg, owner: str, ingest_id: str, batch) -> dict:
    _, _, need, _, _ = _session(pg, owner, ingest_id)
    if not isinstance(batch, list) or len(batch) > MAX_BATCH_ROWS:
        raise IngestError(413 if isinstance(batch, list) else 400, f"send at most {MAX_BATCH_ROWS} rows per batch")
    wanted = {tuple(k) for k in need}
    staged = []
    for item in batch:
        if not (isinstance(item, list) and len(item) == 4 and all(isinstance(v, str) for v in item[:3])
                and isinstance(item[3], dict)):
            raise IngestError(400, "malformed row")
        name, table, pk, data = item
        if (name, table, pk) not in wanted:
            raise IngestError(400, "row not requested by this upload")
        kept = minimize.row(name, table, data)
        if kept is None:
            continue
        staged.append((ingest_id, owner, name, table, pk, json.dumps(kept, sort_keys=True)))
    with pg.cursor() as cur:
        cur.executemany("""INSERT INTO ledger.ingest_staging (ingest_id, owner_id, source, tbl, pk, data)
                           VALUES (%s, %s, %s, %s, %s, %s)
                           ON CONFLICT (ingest_id, source, tbl, pk) DO UPDATE SET data = EXCLUDED.data""", staged)
    return {"staged": len(staged)}


def commit(pg, owner: str, ingest_id: str, device_id: str | None = None) -> dict:
    host, lineage, need, info, _ = _session(pg, owner, ingest_id, lock=True)
    c.lock(pg, owner, host)
    staged = [(name, table, pk, data) for name, table, pk, data in pg.execute(
        "SELECT source, tbl, pk, data FROM ledger.ingest_staging WHERE ingest_id = %s", (ingest_id,))]
    missing = len({tuple(k) for k in need} - {(n, t, pk) for n, t, pk, _ in staged})
    if missing:
        raise IngestError(409, f"{missing} requested rows were not sent; send them, then commit")
    changed = c.write(pg, owner, host, lineage, staged, info.get("present", []))
    detail = f"upload{f' from device {device_id}' if device_id else ''}; lineage: {lineage or 'first'}"
    if info.get("stale"):
        detail += f"; {info['stale']} rows older than the ledger's copy were skipped"
    pg.execute("""INSERT INTO ledger.runs (owner_id, host, finished_at, status, rows_seen, rows_changed, detail)
                  VALUES (%s, %s, now(), 'ok', %s, %s, %s)""", (owner, host, info.get("seen"), changed, detail))
    pg.execute("DELETE FROM ledger.ingest_sessions WHERE id = %s", (ingest_id,))
    return {"host": host, "lineage": lineage, "rows_changed": changed, "rows_stale": info.get("stale", 0)}
