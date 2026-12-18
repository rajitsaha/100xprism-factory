"""The portal's only way into Postgres: as its own login for a few definer functions, or as a
member through ``ledger_user`` with verified claims. Both are transaction-local, so nothing
leaks from one request to the next through the transaction pooler.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager

KEEP = 4  # idle connections kept open between requests
IDLE_SECONDS = 60


class DB:
    def __init__(self, url: str):
        self.url = url
        self._idle: list = []  # (connection, when it was returned), newest last
        self._lock = threading.Lock()

    def _connect(self):
        import psycopg
        return psycopg.connect(self.url, prepare_threshold=None, connect_timeout=10)

    @staticmethod
    def _clean(pg) -> None:
        """A pooled server connection must arrive as the login itself, with no identity set."""
        same, claims = pg.execute("SELECT current_user = session_user, "
                                  "current_setting('request.jwt.claims', true)").fetchone()
        if not same or claims:
            raise RuntimeError("database connection arrived with a previous request's identity")

    def _take(self):
        """An open connection, checked clean. Reusing one saves several round trips per request."""
        import psycopg
        while True:
            with self._lock:
                pg, since = self._idle.pop() if self._idle else (None, 0.0)
            reused = pg is not None
            if reused and time.monotonic() - since > IDLE_SECONDS:
                pg.close()
                continue
            pg = pg or self._connect()
            try:
                self._clean(pg)
                return pg
            except psycopg.OperationalError:  # the server or pooler closed it while it was idle
                pg.close()
                if not reused:
                    raise
            except BaseException:
                pg.close()
                raise

    @contextmanager
    def _connection(self):
        """Commit, which drops every SET LOCAL, then keep the connection; close it after any error."""
        pg = self._take()
        try:
            yield pg
            pg.commit()
        except BaseException:
            pg.close()
            raise
        with self._lock:
            if len(self._idle) < KEEP:
                self._idle.append((pg, time.monotonic()))
                return
        pg.close()

    def close(self) -> None:
        """Close the idle connections."""
        with self._lock:
            idle, self._idle = self._idle, []
        for pg, _ in idle:
            pg.close()

    @contextmanager
    def login(self):
        """The portal login: can only execute its few definer functions."""
        with self._connection() as pg:
            with pg.transaction():
                yield pg

    @contextmanager
    def member(self, uid: str, aal: str = "aal1", scope: str | None = None):
        """One request as a member: every read and write goes through row-level security."""
        claims = {"sub": str(uid), "aal": aal, **({"scope": scope} if scope else {})}
        with self._connection() as pg:
            with pg.transaction():
                pg.execute("SET LOCAL ROLE ledger_user")
                pg.execute("SELECT set_config('request.jwt.claims', %s, true)", (json.dumps(claims),))
                yield pg
