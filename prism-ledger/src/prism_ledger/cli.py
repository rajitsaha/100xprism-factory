"""prism-ledger CLI: scan, collect, push, login, migrate, dashboard, portal, service and reports."""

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
    sub.add_parser("price", help="Price token usage read as JSON from stdin (list prices)", add_help=False)
    sub.add_parser("scan", help="Scan local AI tool logs (Claude Code, Codex, Cursor, Pi) into the token database",
                   add_help=False)
    sub.add_parser("run-cost", help="Cost and models of a 100xprism pair-loop run, read as JSON from stdin")
    tk = sub.add_parser("tokens", help="Tokens and sessions per AI tool on this machine")
    tk.add_argument("--json", action="store_true")
    tk.add_argument("--tool", choices=("claude-code", "codex", "cursor", "antigravity", "pi"), help="Only this tool")
    vl = sub.add_parser("value", help="What a directory shipped: commits, merged PRs, releases, changed lines")
    vl.add_argument("directory", nargs="?", default=".")
    vl.add_argument("--since", metavar="YYYY-MM-DD")
    vl.add_argument("--until", metavar="YYYY-MM-DD")
    vl.add_argument("--json", action="store_true")
    lg = sub.add_parser("login", help="Connect this machine to the hosted portal (upload-only token, approved in the browser)")
    lg.add_argument("--portal", required=True, help="The portal's address, e.g. https://example.vercel.app")
    lg.add_argument("--device-code", action="store_true",
                    help="For a machine without a browser: type the printed code at the portal's /connect page")
    sub.add_parser("logout", help="Forget this machine's portal token (also revoke it on the Machines page)")
    sub.add_parser("push", help="Upload this machine's changes to the portal it is connected to")
    sub.add_parser("sync", help="push when connected to a portal, else collect when a ledger URL is set (scheduled job)")
    pt = sub.add_parser("portal", help="Run the hosted portal locally (needs prism-ledger[portal] and PORTAL_* settings)")
    pt.add_argument("--port", type=int, default=8800)
    m = sub.add_parser("migrate", help="Apply pending ledger schema changes (needs the database owner's URL)")
    m.add_argument("--admin-email", help="The portal's first admin: their first verified sign-in becomes admin "
                                         "and owns the rows already in the ledger")
    m.add_argument("--portal-password-stdin", action="store_true",
                   help="Read a password for the portal's database login (portal_login) from stdin and set it")
    s = sub.add_parser("snapshot", help="Write dated read-only copies of both SQLite sources")
    s.add_argument("--dest", default=str(Path.home() / ".local" / "share" / "prism-ledger" / "backups"))
    s.add_argument("--keep", type=int, default=60, help="Daily snapshots to keep per source")
    s.add_argument("--force", action="store_true", help="Snapshot even if one exists for today (UTC)")
    r = sub.add_parser("report", help="Spend per task from Postgres")
    r.add_argument("--limit", type=int, default=20)
    sub.add_parser("sources", help="Show which source databases were found")
    sv = sub.add_parser("service", help="Run the dashboard and regular collection in the background (macOS launchd)")
    sv.add_argument("action", choices=("install", "restart", "status", "remove"),
                    help="install: start both now and at every login; restart: restart only the dashboard "
                         "and collect now; status; remove: stop and delete both")
    sv.add_argument("--port", type=int, help="Dashboard port for install (default: the installed one, else 8766)")
    d = sub.add_parser("dashboard", help="Serve the interactive dashboard on 127.0.0.1")
    d.add_argument("--port", type=int, default=8766)
    d.add_argument("--source", choices=("auto", "postgres", "local"), default="auto",
                   help="auto: Postgres when PRISM_LEDGER_DATABASE_URL is set, else this machine's SQLite files")
    d.add_argument("--open", action="store_true", help="Open the dashboard in the browser")
    d.add_argument("--wait-for-port", action="store_true",
                   help="If the port is busy, wait for it instead of exiting (used by the service)")
    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["price"]:  # stdin JSON in, JSON out: Factory and pair-loop price usage here
        from .scanner import pricing

        try:
            json.dump(pricing.answer(json.load(sys.stdin)), sys.stdout)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            sys.exit(f"prism-ledger price: invalid request ({type(exc).__name__})")
        return 0
    if argv[:1] == ["scan"]:  # the scanner owns its own flags
        from .scanner import collector

        return collector.run(argv[1:])
    a = p.parse_args(argv)

    if a.cmd == "sources":
        try:
            factory, error = c.describe_source(c.factory_source()), None
        except c.SourceError as exc:
            factory, error = None, str(exc)
        print(json.dumps({"factory": factory, "factory_error": error,
                          "tokens": str(c.tokens_db()), "tokens_exists": c.tokens_db().exists(),
                          "host": c.host()}, indent=2))
    elif a.cmd == "run-cost":
        from . import reports
        try:
            manifest = json.load(sys.stdin)
            if not isinstance(manifest, dict) or not isinstance(manifest.get("rounds"), list):
                raise ValueError("no rounds")
            print(json.dumps(reports.run_cost(manifest, reports.fresh_summaries())))
        except reports.ScanError as exc:
            sys.exit(f"prism-ledger run-cost: {exc}")
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            sys.exit(f"prism-ledger run-cost: invalid request ({type(exc).__name__})")
    elif a.cmd == "tokens":
        from . import reports
        try:
            out = reports.usage(reports.fresh_summaries(), a.tool)
        except reports.ScanError as exc:
            sys.exit(f"prism-ledger tokens: {exc}")
        print(json.dumps(out, sort_keys=True) if a.json else reports.usage_text(out))
    elif a.cmd == "value":
        from . import shipped
        try:
            out = shipped.report(a.directory, a.since, a.until)
        except ValueError as exc:
            sys.exit(f"prism-ledger value: {exc}")
        print(json.dumps(out) if a.json else shipped.text(out))
    elif a.cmd == "service":
        from . import service
        out = service.install(a.port) if a.action == "install" else getattr(service, a.action)()
        print(json.dumps(out, indent=2))
        return 0 if out.get("installed", True) is not False or a.action != "install" else 1
    elif a.cmd == "snapshot":
        dest = Path(a.dest)
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if not a.force and list(dest.glob(f"*-{today}T*.sqlite3")):  # only tokens-* when Factory uses Postgres
            print(f"snapshot for {today} already exists; skipping (use --force)")
            return 0
        for f in c.snapshot(dest):
            print(f)
        for prefix in ("factory-", "tokens-"):
            old = sorted(dest.glob(f"{prefix}*.sqlite3"))[:-a.keep]
            for f in old:
                f.unlink()
    elif a.cmd in ("login", "logout", "push", "sync"):
        from . import connect
        from .migrate import MigrationError
        try:
            if a.cmd == "login":
                out = connect.login(a.portal, device_code=a.device_code)
            elif a.cmd == "logout":
                out = connect.logout()
            elif a.cmd == "push" or connect.load_device():
                out = connect.push()
            elif os.environ.get("PRISM_LEDGER_DATABASE_URL"):
                out = c.collect_with_retry(_url())
            else:
                print("prism-ledger: not connected to a portal or a ledger; nothing to upload "
                      "(run `prism-ledger login --portal URL`)", file=sys.stderr)
                return 0
        except (connect.ConnectError, c.SourceError, MigrationError) as exc:
            sys.exit(f"prism-ledger: {exc}")
        print(json.dumps(out))
    elif a.cmd == "portal":
        try:
            import uvicorn

            from .portal.app import build
        except ImportError:
            sys.exit("prism-ledger portal needs the portal extra: pip install 'prism-ledger[portal]'")
        from .portal.config import ConfigError
        try:
            app = build()
        except ConfigError as exc:
            sys.exit(f"prism-ledger: {exc}")
        uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")
    elif a.cmd == "migrate":
        from . import migrate
        try:
            if a.portal_password_stdin:
                migrate.set_portal_password(_url(), sys.stdin.readline().strip())
            out = migrate.apply(_url(), bootstrap_admin_email=a.admin_email)
        except migrate.MigrationError as exc:
            sys.exit(f"prism-ledger: {exc}")
        print(json.dumps(out, indent=2))
        return 0 if "waiting" not in out else 3
    elif a.cmd == "collect":
        from .migrate import MigrationError
        try:
            print(json.dumps(c.collect_with_retry(_url())))
        except (c.SourceError, MigrationError) as exc:
            sys.exit(f"prism-ledger: {exc}")
    elif a.cmd == "dashboard":
        from .dashboard import serve
        url = os.environ.get("PRISM_LEDGER_DATABASE_URL")
        if a.source == "postgres":
            url = _url()
        elif a.source == "local":
            url = None
        # With --wait-for-port a busy port is waited for, never handed off, so auto mode keeps
        # its live merge and local fallback in the service too.
        serve(url, a.port, fallback_local=a.source == "auto", open_browser=a.open, wait_for_port=a.wait_for_port)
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
