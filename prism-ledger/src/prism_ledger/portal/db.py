"""The portal's only way into Postgres: as its own login for a few definer functions, or as a
member through ``ledger_user`` with verified claims. Both are transaction-local, so nothing
leaks from one request to the next through the transaction pooler.
"""

from __future__ import annotations

import json
from contextlib import contextmanager


class DB:
    def __init__(self, url: str):
        self.url = url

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

    @contextmanager
    def login(self):
        """The portal login: can only execute its few definer functions."""
        with self._connect() as pg:
            self._clean(pg)
            with pg.transaction():
                yield pg

    @contextmanager
    def member(self, uid: str, aal: str = "aal1", scope: str | None = None):
        """One request as a member: every read and write goes through row-level security."""
        claims = {"sub": str(uid), "aal": aal, **({"scope": scope} if scope else {})}
        with self._connect() as pg:
            self._clean(pg)
            with pg.transaction():
                pg.execute("SET LOCAL ROLE ledger_user")
                pg.execute("SELECT set_config('request.jwt.claims', %s, true)", (json.dumps(claims),))
                yield pg
