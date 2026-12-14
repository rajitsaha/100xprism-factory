"""Read-only local dashboard over the ledger: ``prism-ledger dashboard``.

Serves one HTML page and a JSON API on 127.0.0.1. It only runs SELECTs.
"""

from __future__ import annotations

import json
from decimal import Decimal
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PAGE = Path(__file__).with_name("dashboard.html")


def _json(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    raise TypeError(type(v))


def _rows(cur, sql, params=()):
    cur.execute(sql, params)
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def summary(pg_url: str, days: int | None, repo: str | None) -> dict:
    import psycopg

    where, params = ["true"], []
    if days:
        where.append("at >= now() - make_interval(days => %s)")
        params.append(days)
    if repo:
        where.append("repo = %s")
        params.append(repo)
    w = " AND ".join(where)
    sw, sp = ("day >= (now() - make_interval(days => %s))::date", [days]) if days else ("true", [])
    with psycopg.connect(pg_url) as pg, pg.cursor() as cur:
        return {
            "repos": [r["repo"] for r in _rows(cur, "SELECT DISTINCT repo FROM ledger.factory_usage WHERE repo IS NOT NULL ORDER BY 1")],
            "kpi": _rows(cur, f"""SELECT coalesce(sum(cost_usd),0) AS known_cost_usd,
                       count(*) FILTER (WHERE cost_usd IS NULL) AS unknown_cost_invocations,
                       count(*) AS invocations, count(DISTINCT task) AS tasks,
                       coalesce(sum(input_tokens+output_tokens+cache_read_tokens+cache_creation_tokens),0) AS tokens,
                       coalesce(sum(active_seconds),0) AS active_seconds
                     FROM ledger.factory_usage WHERE {w}""", params)[0],
            "by_day": _rows(cur, f"""SELECT date_trunc('day', at)::date AS day, role,
                       coalesce(sum(cost_usd),0) AS cost_usd, count(*) AS invocations,
                       count(*) FILTER (WHERE cost_usd IS NULL) AS unknown
                     FROM ledger.factory_usage WHERE {w} AND at IS NOT NULL GROUP BY 1,2 ORDER BY 1""", params),
            "by_task": _rows(cur, f"""SELECT repo, epic, task, issue, pr, count(*) AS invocations,
                       sum(cost_usd) AS cost_usd, count(*) FILTER (WHERE cost_usd IS NULL) AS unknown,
                       sum(input_tokens+output_tokens+cache_read_tokens+cache_creation_tokens) AS tokens,
                       sum(active_seconds) AS active_seconds, max(at) AS last_at
                     FROM ledger.factory_usage WHERE {w} GROUP BY 1,2,3,4,5
                     ORDER BY cost_usd DESC NULLS LAST""", params),
            "by_model": _rows(cur, f"""SELECT coalesce(model,'unknown') AS model, coalesce(sum(cost_usd),0) AS cost_usd,
                       count(*) AS invocations FROM ledger.factory_usage WHERE {w} GROUP BY 1 ORDER BY 2 DESC""", params),
            "sessions": _rows(cur, f"""SELECT day, model, sum(input_tokens+output_tokens+cache_read_tokens+cache_creation_tokens) AS tokens,
                       sum(output_tokens) AS output_tokens, count(DISTINCT session_key) AS sessions
                     FROM ledger.session_usage WHERE {sw} GROUP BY 1,2 ORDER BY 1""", sp),
            "runs": _rows(cur, """SELECT host, started_at, finished_at, status, rows_seen, rows_changed
                     FROM ledger.runs ORDER BY id DESC LIMIT 1"""),
        }


def serve(pg_url: str, port: int = 8766) -> None:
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
                    data = summary(pg_url, days, (q.get("repo") or [None])[0] or None)
                    return self._send(200, json.dumps(data, default=_json).encode(), "application/json")
                except Exception as exc:  # report, never leak the URL
                    return self._send(500, json.dumps({"error": type(exc).__name__}).encode(), "application/json")
            self._send(404, b"not found", "text/plain")

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"prism-ledger dashboard on http://127.0.0.1:{port}/  (Ctrl-C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
