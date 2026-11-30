"""Launch and stop Factory-owned Claude sessions.

Each session runs in its own process group. Factory records the pid, process
group, and the OS-reported start time, and only signals a process whose start
time still matches (so a recycled pid is never touched). Shutdown asks for a
graceful exit, then terminates the verified owned group after a timeout, and
reports cleanup as pending until exit is confirmed. A terminal window is only
closed when Factory opened it for this session.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class SessionHandle:
    pid: int
    pgid: int
    proc_start: str | None
    terminal_id: str | None = None


def process_start_time(pid: int) -> str | None:
    try:
        proc = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True,
                              timeout=10, check=False, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):  # pragma: no cover - ps missing
        return None
    out = proc.stdout.strip()
    return out or None


def is_owned_alive(handle: SessionHandle) -> bool:
    """True only if the pid is alive *and* is the same process Factory started."""
    if handle.pid <= 0:
        return False
    try:
        os.kill(handle.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - not ours
        return False
    start = process_start_time(handle.pid)
    if start is None:
        return False
    zombie = subprocess.run(["ps", "-o", "stat=", "-p", str(handle.pid)], capture_output=True, text=True,
                            check=False).stdout.strip()
    if zombie.startswith("Z"):
        _reap(handle.pid)
        return False
    return handle.proc_start is None or start == handle.proc_start


def _reap(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass


def group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover
        return False


class HeadlessLauncher:
    """Run the session as a detached process group with output to a log file."""

    kind = "headless"

    def __init__(self) -> None:
        self._procs: dict[int, subprocess.Popen] = {}

    def start(self, argv: list[str], *, cwd: Path, env: dict, log_path: Path) -> SessionHandle:
        log = open(log_path, "ab")
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    start_new_session=True)
        finally:
            log.close()
        self._procs[proc.pid] = proc
        return SessionHandle(proc.pid, os.getpgid(proc.pid), process_start_time(proc.pid))

    def poll(self, handle: SessionHandle) -> int | None:
        proc = self._procs.get(handle.pid)
        if proc is not None:
            return proc.poll()
        return None if is_owned_alive(handle) else -1

    def close_terminal(self, terminal_id: str) -> bool:  # pragma: no cover - headless has none
        return True


class ITermLauncher:
    """Open the session in a new iTerm2 window that Factory owns."""

    kind = "iterm"

    def __init__(self, osascript: str = "/usr/bin/osascript") -> None:
        self.osascript = osascript

    def _script(self, source: str) -> str:
        proc = subprocess.run([self.osascript, "-e", source], capture_output=True, text=True, timeout=30, check=False)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip())
        return proc.stdout.strip()

    def start(self, argv: list[str], *, cwd: Path, env: dict, log_path: Path) -> SessionHandle:
        pidfile = log_path.with_suffix(".pid")
        env_prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(env.items()))
        inner = (f"cd {shlex.quote(str(cwd))} && echo $$ > {shlex.quote(str(pidfile))} && "
                 f"exec env -i {env_prefix} {shlex.join(argv)} 2>&1 | tee -a {shlex.quote(str(log_path))}")
        command = f"/bin/sh -c {shlex.quote('set -m; ' + inner)}"
        window = self._script(
            'tell application "iTerm"\n'
            '  set w to (create window with default profile)\n'
            f'  tell current session of w to write text {_applescript_string(command)}\n'
            '  return id of w\n'
            'end tell')
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text().strip():
                break
            time.sleep(0.1)
        pid = int(pidfile.read_text().strip())
        return SessionHandle(pid, os.getpgid(pid), process_start_time(pid), terminal_id=window)

    def poll(self, handle: SessionHandle) -> int | None:
        return None if is_owned_alive(handle) else -1

    def close_terminal(self, terminal_id: str) -> bool:
        try:
            self._script(f'tell application "iTerm" to close (first window whose id is {int(terminal_id)})')
        except (RuntimeError, ValueError):
            return False
        return True


def _applescript_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def shutdown(handle: SessionHandle, *, launcher, grace: float = 10.0, poll_interval: float = 0.05) -> dict:
    """Gracefully stop an owned session; escalate to SIGKILL; confirm exit."""
    steps = []
    if is_owned_alive(handle) or (handle.pgid and _owned_group(handle) and group_alive(handle.pgid)):
        _signal_group(handle, signal.SIGTERM)
        steps.append("sigterm")
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and _alive(handle, launcher):
            time.sleep(poll_interval)
        if _alive(handle, launcher):
            _signal_group(handle, signal.SIGKILL)
            steps.append("sigkill")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and _alive(handle, launcher):
                time.sleep(poll_interval)
    confirmed = not _alive(handle, launcher)
    terminal_closed = None
    if confirmed and handle.terminal_id:
        terminal_closed = launcher.close_terminal(handle.terminal_id)
        steps.append("terminal_closed" if terminal_closed else "terminal_close_failed")
    return {"confirmed": confirmed and terminal_closed is not False, "steps": steps}


def _owned_group(handle: SessionHandle) -> bool:
    # A group led by our recorded pid is ours as long as the leader is ours or gone.
    return handle.pgid == handle.pid


def _signal_group(handle: SessionHandle, sig: int) -> None:
    try:
        os.killpg(handle.pgid, sig)
    except ProcessLookupError:
        pass


def _alive(handle: SessionHandle, launcher) -> bool:
    poll = getattr(launcher, "poll", None)
    leader = poll(handle) is None if poll else is_owned_alive(handle)
    return leader or (_owned_group(handle) and group_alive(handle.pgid))


def python_entry() -> list[str]:
    return [sys.executable, "-I"]
