"""Background services for an installed prism-ledger (macOS launchd).

Three per-user LaunchAgents, the only background jobs for scanning and the
dashboard on this machine:

* ``com.100xprism.prism-ledger.scanner`` runs ``prism-ledger scan`` at login and
  every minute: it reads only the bytes AI tool logs gained since the last run.
* ``com.100xprism.prism-ledger.dashboard`` serves the dashboard on 127.0.0.1.
  It starts at login and launchd restarts it if it stops. When another
  dashboard holds the port it waits for the port rather than failing.
* ``com.100xprism.prism-ledger`` runs ``snapshot`` then ``sync`` (upload or collect) at login
  and every five minutes. It is installed only once the ledger URL is configured, so
  an unconfigured machine does not log a failure on every run. It shares its
  label with the source-checkout job in ``launchd/``; installing one replaces
  the other.

``restart`` stops only prism-ledger dashboards on the dashboard port (the
service and any foreground ``prism-ledger dashboard``), starts the service on
the currently installed code, then runs a scan and a collection now. Factory's ``install``
calls ``install``, which does the same after rewriting both jobs.

Elsewhere, ``install`` prints the equivalent crontab line and a command to run
the dashboard under your own supervisor.
"""

from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

COLLECT_LABEL = "com.100xprism.prism-ledger"
DASHBOARD_LABEL = "com.100xprism.prism-ledger.dashboard"
SCANNER_LABEL = "com.100xprism.prism-ledger.scanner"
DEFAULT_PORT = 8766
COLLECT_SECONDS = 300  # the portal shows running work, so it must not lag by an hour


def _binary() -> str:
    found = shutil.which("prism-ledger") or sys.argv[0]
    return str(Path(found).resolve())


def _logs() -> Path:
    return Path.home() / ".local" / "share" / "prism-ledger"


def plist_path(label: str = COLLECT_LABEL) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def _environment() -> dict:
    # launchd starts jobs with a bare PATH; keep the one prism-ledger was installed
    # from, so jobs find the same tools (git for value metrics, claude) as the shell.
    return {"PATH": os.environ.get("PATH") or "/usr/bin:/bin:/usr/sbin:/sbin"}


def collect_plist(exe: str, log: Path) -> bytes:
    command = f"{shlex.quote(exe)} snapshot; {shlex.quote(exe)} sync"
    return plistlib.dumps({
        "Label": COLLECT_LABEL,
        "ProgramArguments": ["/bin/sh", "-c", command],
        "EnvironmentVariables": _environment(),
        "StartInterval": COLLECT_SECONDS,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    })


def scanner_plist(exe: str, log: Path) -> bytes:
    return plistlib.dumps({
        "Label": SCANNER_LABEL,
        "ProgramArguments": [exe, "scan"],
        "EnvironmentVariables": _environment(),
        "StartInterval": 60,
        "RunAtLoad": True,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    })


def dashboard_plist(exe: str, port: int, log: Path) -> bytes:
    return plistlib.dumps({
        "Label": DASHBOARD_LABEL,
        "ProgramArguments": [exe, "dashboard", "--port", str(port), "--wait-for-port"],
        "EnvironmentVariables": _environment(),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "ProcessType": "Background",
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    })


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _loaded(label: str) -> bool:
    return _launchctl("print", f"{_domain()}/{label}").returncode == 0


def _load(label: str, body: bytes) -> str | None:
    """Write the job and (re)load it; return an error message or None."""
    path = plist_path(label)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    _launchctl("bootout", _domain(), str(path))
    done = _launchctl("bootstrap", _domain(), str(path))
    return None if done.returncode == 0 else (done.stderr or done.stdout).strip() or f"exit {done.returncode}"


def _unload(label: str) -> bool:
    path = plist_path(label)
    if not path.exists():
        return False
    _launchctl("bootout", _domain(), str(path))
    path.unlink()
    return True


def configured_port() -> int:
    """The port the installed dashboard job serves, else the default."""
    try:
        args = plistlib.loads(plist_path(DASHBOARD_LABEL).read_bytes())["ProgramArguments"]
        return int(args[args.index("--port") + 1])
    except (OSError, KeyError, ValueError, IndexError, plistlib.InvalidFileException):
        return DEFAULT_PORT


PLATFORM = sys.platform  # read at call time, so tests can run the macOS paths on any OS


def _listeners(port: int) -> list[int]:
    proc = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                          capture_output=True, text=True, check=False)
    return sorted({int(pid) for pid in proc.stdout.split() if pid.isdigit()})


def _command_of(pid: int) -> str:
    # -ww: never cut the command line (Linux's ps cuts it at 80 columns when not writing to a terminal).
    proc = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                          check=False)
    return proc.stdout.strip()


def is_dashboard(command: str) -> bool:
    """A prism-ledger dashboard process, whichever way it was started."""
    words = command.split()
    return any(Path(w).name == "prism-ledger" for w in words) and "dashboard" in words


def stop_dashboards(port: int, timeout: float = 5.0) -> list[int]:
    """SIGTERM every prism-ledger dashboard listening on ``port``; leave anything else alone."""
    targets = [pid for pid in _listeners(port) if pid != os.getpid() and is_dashboard(_command_of(pid))]
    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and any(pid in targets for pid in _listeners(port)):
        time.sleep(0.2)
    return targets


def _unsupported(platform: str) -> dict:
    exe = shlex.quote(_binary())
    log = shlex.quote(str(_logs() / "collect.log"))
    return {"installed": False, "platform": platform,
            "cron": [f"* * * * * {exe} scan", f"*/5 * * * * {exe} snapshot; {exe} sync >> {log} 2>&1"],
            "dashboard": f"{exe} dashboard --port {DEFAULT_PORT} --wait-for-port",
            "hint": "Add the cron lines with `crontab -e`, and run the dashboard command under your "
                    "service manager (for example a systemd user unit with Restart=always)."}


def install(port: int | None = None, platform: str | None = None) -> dict:
    """Write and load both jobs, replacing any running dashboard, and collect now."""
    platform = platform or PLATFORM
    if platform != "darwin":
        return _unsupported(platform)
    port = port or configured_port()
    exe, logs = _binary(), _logs()
    logs.mkdir(parents=True, exist_ok=True)
    result: dict = {"installed": True, "url": f"http://127.0.0.1:{port}/", "logs": str(logs)}
    stopped = stop_dashboards(port)
    error = _load(DASHBOARD_LABEL, dashboard_plist(exe, port, logs / "dashboard.log"))
    result["dashboard"] = {"plist": str(plist_path(DASHBOARD_LABEL)), "replaced": stopped, "error": error}
    error = _load(SCANNER_LABEL, scanner_plist(exe, logs / "scanner-job.log"))
    result["scanner"] = {"plist": str(plist_path(SCANNER_LABEL)), "every_seconds": 60, "error": error}
    from .connect import device_file
    if os.environ.get("PRISM_LEDGER_DATABASE_URL") or device_file().exists():
        error = _load(COLLECT_LABEL, collect_plist(exe, logs / "collect.log"))
        result["collect"] = {"plist": str(plist_path(COLLECT_LABEL)), "every_seconds": COLLECT_SECONDS, "error": error}
    else:
        result["collect"] = {"skipped": "this machine is not connected to a portal or a ledger",
                             "hint": "Run `prism-ledger login --portal URL`, then `prism-ledger service install`."}
    result["installed"] = not any(result[job].get("error") for job in ("dashboard", "scanner", "collect"))
    return result


def restart(platform: str | None = None) -> dict:
    """Restart only the dashboard on the installed code, then collect now."""
    platform = platform or PLATFORM
    if platform != "darwin":
        return _unsupported(platform)
    port = configured_port()
    stopped = stop_dashboards(port)
    out: dict = {"url": f"http://127.0.0.1:{port}/", "stopped": stopped}
    if _loaded(DASHBOARD_LABEL):
        done = _launchctl("kickstart", "-k", f"{_domain()}/{DASHBOARD_LABEL}")
        out["dashboard"] = "restarted" if done.returncode == 0 else (done.stderr or done.stdout).strip()
    else:
        out["dashboard"] = "not installed: run `prism-ledger service install`"
    # Without -k: a scan or collection already in progress finishes rather than being cut short.
    for name, label in (("scanner", SCANNER_LABEL), ("collect", COLLECT_LABEL)):
        if _loaded(label):
            _launchctl("kickstart", f"{_domain()}/{label}")
            out[name] = "started"
        else:
            out[name] = "not installed"
    return out


def status(platform: str | None = None) -> dict:
    platform = platform or PLATFORM
    if platform != "darwin":
        return _unsupported(platform)
    from .dashboard import _dashboard_running

    port = configured_port()
    jobs = {}
    for name, label in (("dashboard", DASHBOARD_LABEL), ("scanner", SCANNER_LABEL), ("collect", COLLECT_LABEL)):
        shown = _launchctl("print", f"{_domain()}/{label}")
        fields = dict(line.strip().split(" = ", 1) for line in shown.stdout.splitlines()
                      if line.startswith("\t") and " = " in line and line.count("\t") == 1)
        jobs[name] = {"loaded": shown.returncode == 0, "state": fields.get("state"), "pid": fields.get("pid"),
                      "last_exit": fields.get("last exit code")}
    jobs["dashboard"]["url"] = f"http://127.0.0.1:{port}/"
    jobs["dashboard"]["serving"] = _dashboard_running(port)
    return jobs


def remove(platform: str | None = None) -> dict:
    platform = platform or PLATFORM
    if platform != "darwin":
        return {"removed": False, "hint": "Remove the prism-ledger cron line and dashboard unit you added."}
    return {"removed": {"dashboard": _unload(DASHBOARD_LABEL), "scanner": _unload(SCANNER_LABEL),
                        "collect": _unload(COLLECT_LABEL)}}
