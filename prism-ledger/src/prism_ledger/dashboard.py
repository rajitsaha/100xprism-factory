"""Read-only local dashboard over the ledger: ``prism-ledger dashboard``.

Serves one HTML page and a JSON API on 127.0.0.1. It only runs SELECTs.
"""

from __future__ import annotations

import errno
import json
import time
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
from datetime import date, datetime
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import insights, model

PAGE = Path(__file__).with_name("dashboard.html")


def _json(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    raise TypeError(type(v))


FACTORY_TABLES = ("repos", "epics", "plan_revisions", "tasks", "attempts", "invocations", "usage", "usage_fields",
                  "evidence", "github_check_runs")


def load_postgres(pg_url: str):
    """Raw factory rows ``(owner, host, lineage, table, pk, data)``, session rows and the last run from the ledger."""
    import psycopg

    from .collect import CONNECT_TIMEOUT

    with psycopg.connect(pg_url, connect_timeout=CONNECT_TIMEOUT, prepare_threshold=None) as pg, pg.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")  # one consistent picture
        cur.execute("""SELECT owner_id::text, host, lineage, tbl, pk, data FROM ledger.raw_rows
                       WHERE source = 'factory' AND tbl = ANY(%s)""", (list(FACTORY_TABLES),))
        factory = [tuple(r) for r in cur.fetchall()]
        cur.execute("""SELECT owner_id::text AS owner, host, session_key, tool, project, day, model, input_tokens, output_tokens,
                              cache_read_tokens, cache_creation_tokens FROM ledger.session_usage""")
        cols = [d.name for d in cur.description]
        sessions = [dict(zip(cols, r)) for r in cur.fetchall()]
        cur.execute("""SELECT host, started_at, finished_at, status, rows_seen, rows_changed
                       FROM ledger.runs WHERE status <> 'running' ORDER BY id DESC LIMIT 1""")
        cols = [d.name for d in cur.description]
        runs = [dict(zip(cols, r)) for r in cur.fetchall()]
    return factory, sessions, runs


def _local_factory():
    """This machine's Factory rows, from the database Factory is configured to use."""
    from . import collect as c

    tables = {k: c.FACTORY_TABLES[k] for k in FACTORY_TABLES}
    return [(t, pk, d) for t, pk, d in c.read_factory(tables=tables)]


def _local_sessions(h: str):
    from . import collect as c

    if not c.tokens_db().exists():
        return []
    with closing(c.open_ro(c.tokens_db())) as conn:
        return [{**r, "host": h} for r in c.flatten_sessions(c.read_rows(conn, c.TOKEN_TABLES))]


def load_local():
    """The same raw material read straight from this machine's databases (read-only)."""
    from . import collect as c

    h = c.host()
    return [("", h, "", t, pk, d) for t, pk, d in _local_factory()], _local_sessions(h), []


def merge_live(archive, live, h: str):
    """The ledger as the next collection will leave it: ``live`` rows from host ``h``
    replace their stored copies in the lineage they continue (see ``collect.match_lineage``)."""
    from . import collect as c

    births, owner = defaultdict(dict), ""
    for row_owner, host, lineage, table, pk, data in archive:
        if host == h:
            owner = owner or row_owner
            known = births[lineage]
            if (b := c.birth(table, data)) is not None:
                known[(table, pk)] = b
    lineage = c.choose_lineage(births, live)
    fresh = {(table, pk) for table, pk, _ in live}
    kept = [r for r in archive if not (r[1] == h and r[2] == lineage and (r[3], r[4]) in fresh)]
    return kept + [(owner, h, lineage, table, pk, data) for table, pk, data in live]


def merge_sessions(archive, live):
    """A session on this machine replaces its stored day x model rows, as collection does."""
    current = {(r["host"], r["session_key"]) for r in live}
    return [r for r in archive if (r["host"], r["session_key"]) not in current] + list(live)


def scoped(rows):
    """``(owner, host, lineage, table, pk, data)`` to the model's ``(scope, table, data)``."""
    return [(model.scope_of(owner, h, lineage), t, d) for owner, h, lineage, t, _, d in rows]


def _price_token_sessions(sessions, days):
    """Price logs collected outside Factory with the scanner's catalog (list prices)."""
    from datetime import date, datetime, timedelta, timezone

    from .scanner import pricing

    floor = datetime.now(timezone.utc).date() - timedelta(days=days) if days else date.min
    for row in sessions:
        if date.fromisoformat(str(row["day"])[:10]) < floor:
            continue
        price = pricing.cost_of_decimal({
            "input": row["input_tokens"], "output": row["output_tokens"], "cache_read": row["cache_read_tokens"],
            "cache_write": row["cache_creation_tokens"]}, row["model"], allow_fallback=False)
        row["estimated_usd"] = float(price) if price is not None else None


def summary(pg_url: str | None, days: int | None, repo: str | None, *, live: bool = False) -> dict:
    """Dashboard data from the Postgres ledger when a URL is given, else from this machine's databases.

    With ``live``, this machine's current Factory and token data are merged over the
    ledger exactly as the next collection would store them, so the page is current
    without double counting anything the ledger already holds.
    """
    from . import collect as c

    notes, merged = [], False
    if pg_url:
        factory, sessions, runs = load_postgres(pg_url)
        if live:
            h = c.host()
            try:
                factory = merge_live(factory, _local_factory(), h)
                sessions = merge_sessions(sessions, _local_sessions(h))
                merged = True
            except Exception as exc:  # e.g. Factory's Postgres is stopped; never leak a URL
                notes.append(f"This machine's live data is unavailable ({type(exc).__name__}); "
                             "showing the ledger as of its last collection.")
    else:
        factory, sessions, runs = load_local()
    factory = scoped(factory)
    _price_token_sessions(sessions, days)
    usage = model.usage_rows(factory)
    data = model.summarize(usage, sessions, model.work_rows(factory, usage), runs, days, repo,
                           source="postgres" if pg_url else "local")
    data["test_runs"] = model.test_runs(factory, days, repo)
    data["live_factory"] = merged
    if notes:
        data["fallback"] = " ".join(notes)
    return data


def summary_or_local(pg_url: str | None, days, repo, fallback_local: bool) -> dict:
    """``summary``; auto mode adds this machine's live data and, when the ledger is unreachable, falls back to it."""
    if not pg_url or not fallback_local:
        return summary(pg_url, days, repo)
    try:
        return summary(pg_url, days, repo, live=True)
    except Exception as exc:  # psycopg errors; never leak the URL
        data = summary(None, days, repo)
        data["fallback"] = f"Postgres unavailable ({type(exc).__name__}); showing this machine's local data."
        return data


def _dashboard_running(port: int) -> bool:
    """Recognize the loopback dashboard, including instances from earlier releases."""
    conn = HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.request("GET", "/")
        response = conn.getresponse()
        if response.status != 200 or response.getheader("Content-Type") != "text/html; charset=utf-8":
            return False
        page = response.read(128 * 1024)
        return (b"<title>100xPrism dashboard</title>" in page and b'id="usage-detail"' in page
                and b'id="work"' in page)
    except (OSError, HTTPException):
        return False
    finally:
        conn.close()


def _bind(port: int, handler, wait: bool, pause: float = 5.0) -> ThreadingHTTPServer | None:
    """Bind the loopback port; with ``wait``, keep retrying while something else holds it."""
    told = False
    while True:
        try:
            return ThreadingHTTPServer(("127.0.0.1", port), handler)
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE or not wait:
                raise
            if not told:
                print(f"Dashboard port {port} is in use; serving as soon as it is free.", flush=True)
                told = True
            time.sleep(pause)


def serve(pg_url: str | None, port: int = 8766, fallback_local: bool = False, open_browser: bool = False,
          wait_for_port: bool = False) -> None:
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            # Block DNS rebinding: only answer requests addressed to this loopback server.
            if self.headers.get("Host", "") not in allowed_hosts:
                return self._send(403, b"forbidden host", "text/plain")
            url = urlparse(self.path)
            if url.path == "/":
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if url.path in ("/api/sessions", "/api/search"):
                q = parse_qs(url.query)
                try:
                    days = int(q["days"][0]) if q.get("days", ["all"])[0] != "all" else None
                    project = (q.get("project") or [None])[0] or None
                    data = (insights.report(insights.load(), days, project) if url.path == "/api/sessions"
                            else insights.search((q.get("q") or [""])[0], days, project))
                    return self._send(200, json.dumps(data, default=_json).encode(), "application/json")
                except Exception as exc:  # report the class only
                    return self._send(500, json.dumps({"error": type(exc).__name__}).encode(), "application/json")
            if url.path == "/api/summary":
                q = parse_qs(url.query)
                try:
                    days = int(q["days"][0]) if q.get("days", ["all"])[0] != "all" else None
                    data = summary_or_local(pg_url, days, (q.get("repo") or [None])[0] or None, fallback_local)
                    return self._send(200, json.dumps(data, default=_json).encode(), "application/json")
                except Exception as exc:  # report, never leak the URL
                    return self._send(500, json.dumps({"error": type(exc).__name__}).encode(), "application/json")
            self._send(404, b"not found", "text/plain")

    address = f"http://127.0.0.1:{port}/"
    try:
        httpd = _bind(port, Handler, wait_for_port)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        if fallback_local and _dashboard_running(port):
            print(f"100xPrism dashboard is already running at {address}")
            if open_browser:
                import webbrowser
                webbrowser.open(address)
            return
        raise SystemExit(f"Dashboard port {port} is already in use. Choose another with --port.") from None
    where = "Postgres" if pg_url else "this machine's local data"
    print(f"prism-ledger dashboard on http://127.0.0.1:{port}/ from {where}  (Ctrl-C to stop)", flush=True)
    if open_browser:
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{port}/")
    with httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
