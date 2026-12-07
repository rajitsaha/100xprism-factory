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


VIEWER_MODULE = "prism_factory.sessionview"


class ITermLauncher(HeadlessLauncher):
    """Run the session headless and follow it in a Factory-owned iTerm2 window.

    ``start`` is the headless start: its own process group, output to
    ``session.log``, nothing typed into a shell. Once the runner has recorded the
    session, ``attach_view`` opens a window running the read-only viewer
    (``prism_factory.sessionview``) on that log, so the environment never passes
    through the terminal and closing the window cannot stop the session. The
    terminal ID is the viewer's pid file; closing the terminal asks that viewer
    to finish, and iTerm2 then closes its window.
    """

    kind = "iterm"

    def __init__(self, osascript: str = "/usr/bin/osascript", python: str = sys.executable) -> None:
        super().__init__()
        self.osascript = osascript
        self.python = python

    def _script(self, source: str) -> str:
        proc = subprocess.run([self.osascript, "-e", source], capture_output=True, text=True, timeout=30, check=False)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip())
        return proc.stdout.strip()

    def attach_view(self, handle: SessionHandle, *, env: dict, log_path: Path) -> str | None:
        """Open the window for an already started (and recorded) session; return its terminal ID.

        The session runs whether or not this succeeds, so a failure is reported and ignored.
        """
        title = " ".join(part for part in (env.get("FACTORY_WORKTREE_NAME"), env.get("FACTORY_ROLE"),
                                           env.get("FACTORY_INVOCATION_ID")) if part) or log_path.parent.name
        # Beside the inbox, not in it: the sandboxed session can write its inbox but not this directory.
        pidfile = log_path.parent.with_name(f"{log_path.parent.name}.viewer.pid")
        package_root = str(Path(__file__).resolve().parent.parent)
        # `ps -o lstart` prints local time, so the viewer compares start times in the controller's time zone.
        tz = [f"TZ={os.environ['TZ']}"] if "TZ" in os.environ else ["-u", "TZ"]
        argv = ["/usr/bin/env", *tz, f"PYTHONPATH={package_root}", self.python, "-m", VIEWER_MODULE,
                "--pid", str(handle.pid), "--pidfile", str(pidfile), "--title", title]
        if handle.proc_start:
            argv += ["--proc-start", handle.proc_start]
        command = shlex.join([*argv, str(log_path)])
        try:
            self._script(
                'tell application "iTerm"\n'
                f'  set w to (create window with default profile command {_applescript_string(command)})\n'
                f'  tell current session of w to set name to {_applescript_string(title)}\n'
                'end tell')
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            print(f"factory: could not open an iTerm2 window for {title}: {exc}", file=sys.stderr)
            return None
        return str(pidfile)

    def close_terminal(self, terminal_id: str) -> bool:
        """Ask the window's viewer to finish. A window that is already gone counts as closed."""
        pidfile = Path(terminal_id)
        if not pidfile.name.endswith(".viewer.pid"):
            return True  # not a window this launcher opened
        try:
            pid = int(pidfile.read_text().strip())
        except (OSError, ValueError):
            return True  # the viewer never started or already exited
        command = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                                 check=False).stdout
        if VIEWER_MODULE not in command or str(pidfile) not in command:
            return True  # that pid is no longer our viewer
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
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


def session_alive(handle: SessionHandle, launcher) -> bool:
    """True while the session (or its owned process group) is still running."""
    return _alive(handle, launcher)


LAUNCHERS = ("headless", "iterm")
ITERM_APPS = ("/Applications/iTerm.app", "~/Applications/iTerm.app")


def default_launcher() -> str:
    """The launcher ``--launcher auto`` picks.

    ``FACTORY_LAUNCHER`` (headless or iterm) wins. Otherwise each session gets its own
    iTerm2 window on a Mac that has iTerm2, and runs headless everywhere else.
    """
    chosen = os.environ.get("FACTORY_LAUNCHER", "").strip().lower()
    if chosen in LAUNCHERS:
        return chosen
    if sys.platform == "darwin" and any(Path(app).expanduser().is_dir() for app in ITERM_APPS):
        return "iterm"
    return "headless"


def python_entry() -> list[str]:
    return [sys.executable, "-I"]
