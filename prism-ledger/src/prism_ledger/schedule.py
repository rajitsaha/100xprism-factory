"""Hourly background collection for an installed prism-ledger.

macOS: a per-user LaunchAgent that runs ``prism-ledger snapshot`` then
``prism-ledger collect`` every hour and at login. It shares its label with the
source-checkout job in ``launchd/``, so installing one replaces the other.
Elsewhere: prints the equivalent crontab line.
"""

from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "com.100xprism.prism-ledger"


def _binary() -> str:
    found = shutil.which("prism-ledger") or sys.argv[0]
    return str(Path(found).resolve())


def _log() -> Path:
    return Path.home() / ".local" / "share" / "prism-ledger" / "collect.log"


def _command() -> str:
    exe = shlex.quote(_binary())
    return f"{exe} snapshot; {exe} collect"


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def plist(command: str, log: Path) -> bytes:
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": ["/bin/sh", "-c", command],
        "StartInterval": 3600,
        "RunAtLoad": True,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    })


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def install(platform: str = sys.platform) -> dict:
    command = _command()
    if platform != "darwin":
        line = f"17 * * * * {command} >> {shlex.quote(str(_log()))} 2>&1"
        return {"scheduled": False, "hint": "Add this line with `crontab -e`.", "cron": line}
    log = _log()
    log.parent.mkdir(parents=True, exist_ok=True)
    path = plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plist(command, log))
    domain = f"gui/{os.getuid()}"
    _launchctl("bootout", domain, str(path))
    done = _launchctl("bootstrap", domain, str(path))
    if done.returncode != 0:
        return {"scheduled": False, "plist": str(path), "error": (done.stderr or done.stdout).strip()}
    return {"scheduled": True, "plist": str(path), "log": str(log), "every_seconds": 3600}


def remove(platform: str = sys.platform) -> dict:
    if platform != "darwin":
        return {"removed": False, "hint": "Remove the prism-ledger line with `crontab -e`."}
    path = plist_path()
    if path.exists():
        _launchctl("bootout", f"gui/{os.getuid()}", str(path))
        path.unlink()
        return {"removed": True, "plist": str(path)}
    return {"removed": False, "plist": str(path), "detail": "not scheduled"}
