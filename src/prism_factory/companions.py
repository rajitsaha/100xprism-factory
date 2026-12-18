"""Install or update the companion tools during ``100xprism-factory install``.

* **100xprism** (npm): ``npm install -g 100xprism@latest``, then ``100xprism install
  --no-open``, which pulls the stable clone (stashing local edits) and refreshes
  the Claude Code setup.
* **prism-ledger** (PyPI): ``uv tool install --upgrade prism-ledger``, or pipx.
  It provides ``100xprism-factory dashboard`` with no epic: one page for work,
  spend and session tokens. With ``install --portal URL`` this machine is also
  connected to a hosted portal: usage is collected locally first, then
  ``prism-ledger login`` (approved in the browser), then what was collected is
  uploaded. In a terminal, ``install`` asks which of the two you want, once.

Every step is informational, like ``check_tools``: a failure is reported with
a fix and never fails ``install``. ``FACTORY_COMPANIONS=off`` (or ``install
--no-companions``) skips them all.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from . import paths
from .errors import InvalidInput

LEDGER = "prism-ledger"
PRISM = "100xprism"
TIMEOUT = 600
LOGIN_TIMEOUT = 660  # prism-ledger's own sign-in request expires after 10 minutes


def _run(argv: list[str], timeout: float = TIMEOUT) -> tuple[bool, str]:
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {int(timeout)}s"
    except OSError as exc:
        return False, str(exc)
    out = (proc.stdout + proc.stderr).strip().splitlines()
    return proc.returncode == 0, out[-1] if out else f"exit {proc.returncode}"


def _login(argv: list[str]) -> bool:
    """Run ``prism-ledger login`` where the user can see it: it prints a link and a code, then waits.

    Its output goes to stderr, because Factory's stdout carries exactly one JSON object.
    """
    portal = argv[argv.index("--portal") + 1]
    print(f"\nUsage is now collected on this machine. Sign in to the portal to upload it.\n"
          f"New there? Open {portal}, sign in, and ask an admin to approve you first.\n"
          "Press Ctrl-C to skip: nothing is lost, and you can connect later.\n", file=sys.stderr, flush=True)
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=2, env=env, timeout=LOGIN_TIMEOUT,
                              check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt):
        return False


def portal_origin(value: str) -> str:
    """The portal's address without a trailing slash; the rules match ``prism-ledger login``."""
    try:
        url = urlsplit(value.strip())
        local = url.hostname in ("127.0.0.1", "localhost")
        valid = (url.scheme == "https" or (url.scheme == "http" and local)) and url.hostname \
            and url.path in ("", "/") and not (url.query or url.fragment or url.username or url.password)
    except ValueError:
        valid = False
    if not valid:
        raise InvalidInput("invalid_portal", "Give --portal the portal's address only, such as https://example.vercel.app")
    return f"{url.scheme}://{url.netloc}"


def connected_portal() -> str | None:
    """The portal this machine already uploads to, if any."""
    try:
        data = json.loads((Path.home() / ".config" / "prism-ledger" / "device.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data.get("portal") if isinstance(data, dict) and data.get("token") else None


def _choice_file() -> Path:
    return paths.state_root() / "usage-history.json"


def saved_choice() -> dict | None:
    """What was answered last time: ``{"portal": null}`` (this machine only) or a portal's address."""
    try:
        data = json.loads(_choice_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and "portal" in data else None


def save_choice(portal: str | None) -> None:
    path = _choice_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"portal": portal}) + "\n", encoding="utf-8")


def _own_ledger() -> bool:
    """prism-ledger already copies this machine's usage to the user's own Postgres."""
    if os.environ.get("PRISM_LEDGER_DATABASE_URL"):
        return True
    try:
        lines = (Path.home() / ".config" / "prism-ledger" / ".env").read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return False
    return any(line.strip().startswith("PRISM_LEDGER_DATABASE_URL=") for line in lines)


def ask_history(readline=None) -> tuple[str | None, bool]:
    """Ask where usage history should live; returns ``(portal or None, answered)``."""
    readline = readline or sys.stdin.readline

    def ask(prompt: str) -> str | None:
        print(prompt, end="", file=sys.stderr, flush=True)
        line = readline()
        return line.strip() if line else None  # None: input closed

    print("\nWhere should your AI usage history be kept?\n"
          "  1) On this machine only\n"
          "  2) In a central portal too, shared by your machines or team (you sign in next)", file=sys.stderr)
    while True:
        answer = ask("Choose 1 or 2 [1]: ")
        if answer is None:
            return None, False
        if answer in ("", "1"):
            return None, True
        if answer == "2":
            break
    while True:
        answer = ask("Portal address, such as https://example.vercel.app (empty: this machine only): ")
        if answer is None:
            return None, False
        if not answer:
            return None, True
        try:
            return portal_origin(answer), True
        except InvalidInput as exc:
            print(exc, file=sys.stderr)


def choose_history(portal: str | None, local: bool, interactive: bool, ask=ask_history) -> tuple[str | None, bool]:
    """The portal to connect to (or None), and whether that is a new decision worth remembering.

    Flags win, then what is already set up, then the last answer. Only a person at a terminal
    is asked, or sent back to an unfinished sign-in: agents and scripts never wait on one.
    """
    if portal:
        return portal_origin(portal), True
    current = connected_portal()
    if local:
        if current:
            print(f"This machine still uploads to {current}; run `prism-ledger logout` to stop.", file=sys.stderr)
        return None, True
    if current or _own_ledger():
        return None, False
    saved = saved_choice()
    if saved and saved["portal"]:
        if interactive:
            return portal_origin(str(saved["portal"])), False
        print("Not connected to the portal yet, so usage stays on this machine. Run `100xprism-factory install "
              f"--portal {saved['portal']}` to sign in and upload it.", file=sys.stderr)
        return None, False
    if saved or not interactive:
        return None, False
    return ask()


def _version(argv: list[str], run=_run) -> str | None:
    ok, last = run(argv, 30)
    return last.strip() if ok and last else None


def _npm_version(run=_run) -> str | None:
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


def _start_services(binary: str, row: dict, run=_run) -> str | None:
    """(Re)write the background jobs for the installed code; returns a hint when that fails.

    Replaces any running dashboard (and only dashboards), and scans and uploads now.
    """
    ok, detail = run([binary, "service", "install"])
    row["service"] = "installed" if ok else "failed"
    if ok:
        return None
    row["detail"] = detail
    return ("Run `prism-ledger service install` yourself to see the error." if sys.platform == "darwin" else
            "Run `prism-ledger service install` and add the cron lines it prints with `crontab -e`.")


def install_ledger(which=shutil.which, run=_run, portal: str | None = None, device_code: bool = False,
                   login=_login) -> dict:
    """Install prism-ledger and its services; with ``portal``, also connect this machine to it.

    Usage is collected on this machine first, so nothing depends on the sign-in: a declined or
    skipped one leaves a working local setup. What was collected is uploaded once it succeeds.
    """
    row = {"name": LEDGER, "ok": False, "action": None, "version": None, "detail": None, "hint": None}
    if portal:
        row["portal"] = "not connected"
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
    connect = bool(portal) and connected_portal() != portal
    if portal and not connect:
        row["portal"] = "already connected"
    if connect:
        run([binary, "scan"])  # before the services, whose own scan would make this one step aside
    service_hint = _start_services(binary, row, run) if services_enabled() else None
    portal_hint = None
    if connect:
        if login([binary, "login", "--portal", portal, *(["--device-code"] if device_code else [])]):
            row["portal"] = "connected"
            ok, detail = run([binary, "push"])
            row["upload"] = "done" if ok else "failed"
            if not ok:
                portal_hint = f"Connected, but the first upload failed ({detail}). Run `prism-ledger push` to retry."
            if services_enabled():  # the hourly upload is set up only on a connected machine
                service_hint = _start_services(binary, row, run)
        else:
            portal_hint = ("Not connected to the portal yet, so usage stays on this machine. To connect and upload it, "
                           f"run `100xprism-factory install --portal {portal}` again.")
    row["hint"] = " ".join(filter(None, (portal_hint, service_hint))) or None
    return row


def services_enabled(env=None) -> bool:
    """Background scanning and the dashboard daemon run unless FACTORY_LEDGER_SERVICE is off."""
    env = os.environ if env is None else env
    return env.get("FACTORY_LEDGER_SERVICE", "on").lower() not in ("off", "0", "false", "no")


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return env.get("FACTORY_COMPANIONS", "on").lower() not in ("off", "0", "false", "no")


def install_companions(which=shutil.which, run=_run, portal: str | None = None, device_code: bool = False) -> list[dict]:
    return [install_prism(which, run), install_ledger(which, run, portal, device_code)]
