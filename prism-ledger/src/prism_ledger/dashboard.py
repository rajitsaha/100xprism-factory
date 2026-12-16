"""Read-only local dashboard over the ledger: ``prism-ledger dashboard``.

Serves one HTML page and a JSON API on 127.0.0.1. It only runs SELECTs.
"""

from __future__ import annotations

import errno
import json
from decimal import Decimal
from datetime import date, datetime
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import model

PAGE = Path(__file__).with_name("dashboard.html")


def _json(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    raise TypeError(type(v))


FACTORY_TABLES = ("repos", "epics", "tasks", "attempts", "invocations", "usage", "usage_fields",
                  "evidence", "github_check_runs")


def load_postgres(pg_url: str):
    """Raw factory rows, session rows and the last collection run from the ledger."""
    import psycopg

    from .collect import CONNECT_TIMEOUT

    with psycopg.connect(pg_url, connect_timeout=CONNECT_TIMEOUT) as pg, pg.cursor() as cur:
        cur.execute("SELECT host, tbl, data FROM ledger.raw_rows WHERE source = 'factory' AND tbl = ANY(%s)",
                    (list(FACTORY_TABLES),))
        factory = [(h, t, d) for h, t, d in cur.fetchall()]
        cur.execute("""SELECT host, session_key, tool, project, day, model, input_tokens, output_tokens,
                              cache_read_tokens, cache_creation_tokens FROM ledger.session_usage""")
        cols = [d.name for d in cur.description]
        sessions = [dict(zip(cols, r)) for r in cur.fetchall()]
        cur.execute("""SELECT host, started_at, finished_at, status, rows_seen, rows_changed
                       FROM ledger.runs ORDER BY id DESC LIMIT 1""")
        cols = [d.name for d in cur.description]
        runs = [dict(zip(cols, r)) for r in cur.fetchall()]
    return factory, sessions, runs


def load_local():
    """The same raw material read straight from this machine's SQLite files (read-only)."""
    from . import collect as c

    h, factory, sessions = c.host(), [], []
    if c.factory_db().exists():
        with c.open_ro(c.factory_db()) as conn:
            factory = [(h, t, d) for t, _, d in c.read_rows(conn, {k: c.FACTORY_TABLES[k] for k in FACTORY_TABLES})]
    if c.tokens_db().exists():
        with c.open_ro(c.tokens_db()) as conn:
            sessions = [{**r, "host": h} for r in c.flatten_sessions(c.read_rows(conn, c.TOKEN_TABLES))]
    return factory, sessions, []


def _price_token_sessions(sessions, days):
    """Use the installed 100xprism catalog for logs collected outside Factory."""
    import shutil
    import subprocess
    from datetime import date, datetime, timedelta, timezone

    companion = shutil.which("100xprism")
    if not companion or not sessions:
        return
    floor = datetime.now(timezone.utc).date() - timedelta(days=days) if days else date.min
    selected = [row for row in sessions if date.fromisoformat(str(row["day"])[:10]) >= floor]
    payload = {"sessions": [{"model": row["model"], "tokens": {
        "input": row["input_tokens"], "output": row["output_tokens"], "cache_read": row["cache_read_tokens"],
        "cache_write": row["cache_creation_tokens"],
    }} for row in selected]}
    try:
        proc = subprocess.run([companion, "usage-economics"], input=json.dumps(payload, default=_json),
                              capture_output=True, check=True, text=True, timeout=10)
        prices = json.loads(proc.stdout)
        for row, price in zip(selected, prices, strict=True):
            row["estimated_usd"] = float(price) if price is not None else None
    except (ValueError, TypeError, OSError, subprocess.SubprocessError):
        # Older companion releases lack the shared pricing command.
        return


def summary(pg_url: str | None, days: int | None, repo: str | None) -> dict:
    """Dashboard data from Postgres when a URL is given, else from the local SQLite files."""
    factory, sessions, runs = load_postgres(pg_url) if pg_url else load_local()
    _price_token_sessions(sessions, days)
    data = model.summarize(model.usage_rows(factory), sessions, model.work_rows(factory), runs, days, repo,
                           source="postgres" if pg_url else "local")
    data["test_runs"] = model.test_runs(factory, days, repo)
    return data


def summary_or_local(pg_url: str | None, days, repo, fallback_local: bool) -> dict:
    """``summary``; in auto mode an unreachable Postgres falls back to the local files."""
    if not pg_url or not fallback_local:
        return summary(pg_url, days, repo)
    try:
        return summary(pg_url, days, repo)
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


def serve(pg_url: str | None, port: int = 8766, fallback_local: bool = False, open_browser: bool = False) -> None:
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
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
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
    print(f"prism-ledger dashboard on http://127.0.0.1:{port}/ from {where}  (Ctrl-C to stop)")
    if open_browser:
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{port}/")
    with httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
