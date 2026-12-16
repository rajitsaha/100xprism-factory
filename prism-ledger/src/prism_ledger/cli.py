"""prism-ledger CLI: collect | snapshot | report."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import collect as c


def _load_env() -> None:
    env = Path(os.environ.get("PRISM_LEDGER_ENV", Path.home() / ".config" / "prism-ledger" / ".env"))
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("prism-ledger")
    except PackageNotFoundError:
        return "unknown"


def _url() -> str:
    url = os.environ.get("PRISM_LEDGER_DATABASE_URL")
    if not url:
        sys.exit("PRISM_LEDGER_DATABASE_URL is not set (put it in ~/.config/prism-ledger/.env)")
    return url


REPORT = """SELECT repo, epic, task, issue, invocations, round(known_cost_usd, 4), unknown_cost_invocations, total_tokens
           FROM ledger.spend_by_task ORDER BY last_at DESC NULLS LAST LIMIT %s"""


def main(argv=None) -> int:
    _load_env()
    p = argparse.ArgumentParser(prog="prism-ledger")
    p.add_argument("--version", action="version", version=_version())
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("collect", help="Copy factory and token-economics data into Postgres")
    s = sub.add_parser("snapshot", help="Write dated read-only copies of both SQLite sources")
    s.add_argument("--dest", default=str(Path.home() / ".local" / "share" / "prism-ledger" / "backups"))
    s.add_argument("--keep", type=int, default=60, help="Daily snapshots to keep per source")
    s.add_argument("--force", action="store_true", help="Snapshot even if one exists for today (UTC)")
    r = sub.add_parser("report", help="Spend per task from Postgres")
    r.add_argument("--limit", type=int, default=20)
    sub.add_parser("sources", help="Show which source databases were found")
    d = sub.add_parser("dashboard", help="Serve the interactive dashboard on 127.0.0.1")
    d.add_argument("--port", type=int, default=8766)
    d.add_argument("--source", choices=("auto", "postgres", "local"), default="auto",
                   help="auto: Postgres when PRISM_LEDGER_DATABASE_URL is set, else this machine's SQLite files")
    d.add_argument("--open", action="store_true", help="Open the dashboard in the browser")
    a = p.parse_args(argv)

    if a.cmd == "sources":
        print(json.dumps({"factory": str(c.factory_db()), "factory_exists": c.factory_db().exists(),
                          "tokens": str(c.tokens_db()), "tokens_exists": c.tokens_db().exists(),
                          "host": c.host()}, indent=2))
    elif a.cmd == "snapshot":
        dest = Path(a.dest)
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if not a.force and list(dest.glob(f"factory-{today}T*.sqlite3")):
            print(f"snapshot for {today} already exists; skipping (use --force)")
            return 0
        for f in c.snapshot(dest):
            print(f)
        for prefix in ("factory-", "tokens-"):
            old = sorted(dest.glob(f"{prefix}*.sqlite3"))[:-a.keep]
            for f in old:
                f.unlink()
    elif a.cmd == "collect":
        print(json.dumps(c.collect_with_retry(_url())))
    elif a.cmd == "dashboard":
        from .dashboard import serve
        url = os.environ.get("PRISM_LEDGER_DATABASE_URL")
        if a.source == "postgres":
            url = _url()
        elif a.source == "local":
            url = None
        serve(url, a.port, fallback_local=a.source == "auto", open_browser=a.open)
    elif a.cmd == "report":
        import psycopg
        with psycopg.connect(_url()) as pg:
            rows = pg.execute(REPORT, (a.limit,)).fetchall()
        print("repo | epic | task | issue | invocations | known $ | unknown-cost | tokens")
        for row in rows:
            print(" | ".join("" if v is None else str(v) for v in row))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
