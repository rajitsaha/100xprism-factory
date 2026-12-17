"""Install or update the companion tools during ``100xprism-factory install``.

* **100xprism** (npm): ``npm install -g 100xprism@latest``, then ``100xprism install
  --no-open``, which pulls the stable clone (stashing local edits) and refreshes
  the Claude Code setup.
* **prism-ledger** (PyPI): ``uv tool install --upgrade prism-ledger``, or pipx.
  It provides ``100xprism-factory dashboard`` with no epic: one page for work,
  spend and session tokens.

Every step is informational, like ``check_tools``: a failure is reported with
a fix and never fails ``install``. ``FACTORY_COMPANIONS=off`` (or ``install
--no-companions``) skips them all.
"""

from __future__ import annotations

import os
import shutil
import subprocess

LEDGER = "prism-ledger"
PRISM = "100xprism"
TIMEOUT = 600


def _run(argv: list[str], timeout: float = TIMEOUT) -> tuple[bool, str]:
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {int(timeout)}s"
    except OSError as exc:
        return False, str(exc)
    out = (proc.stdout + proc.stderr).strip().splitlines()
    return proc.returncode == 0, out[-1] if out else f"exit {proc.returncode}"


def _version(argv: list[str], run=_run) -> str | None:
    ok, last = run(argv, 30)
    return last.strip() if ok and last else None


def _npm_version(run=_run) -> str | None:
    import json

    try:
        proc = subprocess.run(["npm", "ls", "-g", "--depth=0", "--json", PRISM], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60, check=False) if run is _run else None
        data = json.loads(proc.stdout) if proc else {}
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    return ((data.get("dependencies") or {}).get(PRISM) or {}).get("version")


def install_prism(which=shutil.which, run=_run) -> dict:
    row = {"name": PRISM, "ok": False, "action": None, "version": None, "detail": None, "hint": None}
    if not which("npm"):
        row["hint"] = "Install Node.js 18+ (`brew install node`), then rerun `100xprism-factory install`."
        return row
    ok, detail = run(["npm", "install", "-g", f"{PRISM}@latest"])
    if not ok:
        row.update(action="npm install", detail=detail,
                   hint=f"Run `npm install -g {PRISM}@latest` yourself to see the error (permissions, network).")
        return row
    binary = which(PRISM)
    if not binary:
        row.update(action="npm install", detail="installed, but `100xprism` is not on PATH",
                   hint="Add npm's global bin folder (`npm prefix -g`, plus /bin) to PATH.")
        return row
    ok, detail = run([binary, "install", "--no-open"])
    row.update(ok=ok, action="install", detail=detail, version=_npm_version(run))
    if not ok:
        row["hint"] = "Run `100xprism install` yourself to see the error."
    return row


def install_ledger(which=shutil.which, run=_run) -> dict:
    row = {"name": LEDGER, "ok": False, "action": None, "version": None, "detail": None, "hint": None}
    if which("uv"):
        argv = ["uv", "tool", "install", "--upgrade", LEDGER]
    elif which("pipx"):
        argv = ["pipx", "install", "--force", LEDGER]
    else:
        row["hint"] = f"Install uv (`brew install uv`) or pipx, then rerun install, or run `uv tool install {LEDGER}`."
        return row
    ok, detail = run(argv)
    row.update(ok=ok, action=" ".join(argv[:2]), detail=detail)
    if not ok:
        row["hint"] = f"Run `{' '.join(argv)}` yourself to see the error."
        return row
    binary = which(LEDGER)
    row["version"] = _version([binary, "--version"], run) if binary else None
    if not binary:
        row.update(ok=False, hint="prism-ledger installed but is not on PATH: run `uv tool update-shell` "
                                  "or `pipx ensurepath`, then open a new terminal.")
        return row
    if services_enabled():
        # Rewrites the background jobs for the just-installed code, replaces any running
        # dashboard (and only dashboards), and starts a scan and collection now.
        ok, detail = run([binary, "service", "install"])
        row["service"] = "installed" if ok else "failed"
        if not ok:
            row.update(detail=detail, hint="Run `prism-ledger service install` yourself to see the error.")
    return row


def services_enabled(env=None) -> bool:
    """Background scanning and the dashboard daemon run unless FACTORY_LEDGER_SERVICE is off."""
    env = os.environ if env is None else env
    return env.get("FACTORY_LEDGER_SERVICE", "on").lower() not in ("off", "0", "false", "no")


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return env.get("FACTORY_COMPANIONS", "on").lower() not in ("off", "0", "false", "no")


def install_companions(which=shutil.which, run=_run) -> list[dict]:
    return [install_prism(which, run), install_ledger(which, run)]
