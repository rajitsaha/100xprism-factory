"""Background jobs: install, restart only dashboards, status, remove (launchctl is faked)."""

import json
import os
import plistlib
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from prism_ledger import cli, service


class Launchd:
    """A fake launchctl: tracks loaded labels and records every call."""

    def __init__(self, fail=()):
        self.loaded, self.calls, self.fail = set(), [], set(fail)

    def __call__(self, *args):
        self.calls.append(args)
        verb = args[0]
        label = None
        if verb in ("bootstrap", "bootout"):
            label = plistlib.loads(open(args[2], "rb").read())["Label"]
        elif verb in ("print", "kickstart"):
            label = args[-1].rsplit("/", 1)[1]
        if verb == "bootstrap" and label in self.fail:
            return subprocess.CompletedProcess(args, 5, "", "Bootstrap failed: 5: Input/output error")
        if verb == "bootstrap":
            self.loaded.add(label)
        elif verb == "bootout":
            self.loaded.discard(label)
        elif verb == "print":
            if label not in self.loaded:
                return subprocess.CompletedProcess(args, 113, "", "Could not find service")
            out = "{\n\tstate = running\n\tpid = 4242\n\tlast exit code = 0\n\tnested = {\n\t\tx = y\n\t}\n}\n"
            return subprocess.CompletedProcess(args, 0, out, "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def verbs(self, label):
        return [a[0] for a in self.calls if (a[-1].endswith(label) or a[-1].endswith(f"{label}.plist"))]


@pytest.fixture
def launchd(monkeypatch):
    fake = Launchd()
    monkeypatch.setattr(service, "_launchctl", fake)
    monkeypatch.setattr(service, "_binary", lambda: "/opt/my tools/prism-ledger")
    monkeypatch.setattr(service, "stop_dashboards", lambda port, timeout=5.0: [])
    monkeypatch.setattr(service, "PLATFORM", "darwin")  # the CLI takes the launchd paths on any OS
    return fake


def test_install_writes_three_jobs_and_loads_them(launchd, monkeypatch):
    monkeypatch.setenv("PRISM_LEDGER_DATABASE_URL", "postgresql://u@h/db")
    monkeypatch.setenv("PATH", "/opt/my tools:/usr/bin:/bin")
    out = service.install(port=8799, platform="darwin")
    assert out["installed"] and out["url"] == "http://127.0.0.1:8799/"
    assert launchd.loaded == {service.DASHBOARD_LABEL, service.SCANNER_LABEL, service.COLLECT_LABEL}
    dash = plistlib.loads(service.plist_path(service.DASHBOARD_LABEL).read_bytes())
    assert dash["ProgramArguments"] == ["/opt/my tools/prism-ledger", "dashboard", "--port", "8799", "--wait-for-port"]
    assert dash["KeepAlive"] is True and dash["RunAtLoad"] is True
    assert dash["EnvironmentVariables"]["PATH"] == "/opt/my tools:/usr/bin:/bin"
    scan = plistlib.loads(service.plist_path(service.SCANNER_LABEL).read_bytes())
    assert scan["ProgramArguments"] == ["/opt/my tools/prism-ledger", "scan"] and scan["StartInterval"] == 60
    collect = plistlib.loads(service.plist_path(service.COLLECT_LABEL).read_bytes())
    assert collect["ProgramArguments"][-1] == ("'/opt/my tools/prism-ledger' snapshot; "
                                               "'/opt/my tools/prism-ledger' collect")
    assert collect["StartInterval"] == 3600
    assert launchd.verbs(service.SCANNER_LABEL) == ["bootout", "bootstrap"]
    # The port stays as installed when install runs again without --port (Factory's install does that).
    assert service.configured_port() == 8799
    assert service.install(platform="darwin")["url"] == "http://127.0.0.1:8799/"


def test_install_without_a_ledger_skips_only_collection(launchd):
    out = service.install(platform="darwin")
    assert out["installed"] and "PRISM_LEDGER_DATABASE_URL" in out["collect"]["skipped"]
    assert launchd.loaded == {service.DASHBOARD_LABEL, service.SCANNER_LABEL}
    assert not service.plist_path(service.COLLECT_LABEL).exists()


def test_failed_bootstrap_is_reported(launchd, monkeypatch, capsys):
    launchd.fail.add(service.SCANNER_LABEL)
    out = service.install(platform="darwin")
    assert out["installed"] is False and "Bootstrap failed" in out["scanner"]["error"]
    assert cli.main(["service", "install"]) == 1
    assert json.loads(capsys.readouterr().out)["scanner"]["error"]


def test_restart_touches_only_dashboards_then_scans_and_collects(launchd, monkeypatch):
    monkeypatch.setenv("PRISM_LEDGER_DATABASE_URL", "postgresql://u@h/db")
    service.install(port=8799, platform="darwin")
    stopped = []
    monkeypatch.setattr(service, "stop_dashboards", lambda port, timeout=5.0: stopped.append(port) or [123])
    launchd.calls.clear()
    out = service.restart(platform="darwin")
    assert stopped == [8799] and out["stopped"] == [123]
    assert (out["dashboard"], out["scanner"], out["collect"]) == ("restarted", "started", "started")
    kicks = [a for a in launchd.calls if a[0] == "kickstart"]
    assert kicks[0] == ("kickstart", "-k", f"gui/{os.getuid()}/{service.DASHBOARD_LABEL}")
    # A scan or collection in progress is never killed: no -k for those.
    assert all(a[1] != "-k" for a in kicks[1:]) and len(kicks) == 3


def test_restart_before_install(launchd):
    out = service.restart(platform="darwin")
    assert out["dashboard"].startswith("not installed") and out["scanner"] == out["collect"] == "not installed"


def test_restart_reports_a_failed_kickstart(launchd, monkeypatch):
    service.install(platform="darwin")
    real = launchd.__call__

    def failing(*args):
        if args[:2] == ("kickstart", "-k"):
            return subprocess.CompletedProcess(args, 1, "", "kickstart failed")
        return real(*args)

    monkeypatch.setattr(service, "_launchctl", failing)
    assert service.restart(platform="darwin")["dashboard"] == "kickstart failed"


def test_status_and_remove(launchd, monkeypatch):
    service.install(platform="darwin")
    monkeypatch.setattr("prism_ledger.dashboard._dashboard_running", lambda port: True)
    out = service.status(platform="darwin")
    assert out["dashboard"] == {"loaded": True, "state": "running", "pid": "4242", "last_exit": "0",
                                "url": "http://127.0.0.1:8766/", "serving": True}
    assert out["collect"]["loaded"] is False
    removed = service.remove(platform="darwin")["removed"]
    assert removed == {"dashboard": True, "scanner": True, "collect": False}
    assert not launchd.loaded and not service.plist_path(service.DASHBOARD_LABEL).exists()


def test_cli_service_actions(launchd, capsys):
    assert cli.main(["service", "install", "--port", "8798"]) == 0
    assert json.loads(capsys.readouterr().out)["url"] == "http://127.0.0.1:8798/"
    for action in ("restart", "status", "remove"):
        assert cli.main(["service", action]) == 0
        assert json.loads(capsys.readouterr().out)


def test_other_platforms_get_instructions(monkeypatch):
    monkeypatch.setattr(service, "_binary", lambda: "/usr/local/bin/prism-ledger")
    for action in (service.install, service.restart, service.status):
        out = action(platform="linux")
        assert out["installed"] is False and "systemd" in out["hint"]
        assert out["cron"][0] == "* * * * * /usr/local/bin/prism-ledger scan"
        assert out["dashboard"].endswith("dashboard --port 8766 --wait-for-port")
    assert "cron" in service.remove(platform="linux")["hint"]


def test_configured_port_survives_a_damaged_plist():
    assert service.configured_port() == service.DEFAULT_PORT
    path = service.plist_path(service.DASHBOARD_LABEL)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a plist")
    assert service.configured_port() == service.DEFAULT_PORT
    path.write_bytes(plistlib.dumps({"ProgramArguments": ["x", "dashboard"]}))
    assert service.configured_port() == service.DEFAULT_PORT


def test_binary_falls_back_to_argv(monkeypatch):
    monkeypatch.setattr(service.shutil, "which", lambda name: None)
    monkeypatch.setattr(service.sys, "argv", ["/opt/bin/prism-ledger"])
    assert service._binary().endswith("/opt/bin/prism-ledger")
    monkeypatch.delenv("PATH")
    assert service._environment()["PATH"].startswith("/usr/bin")


def test_is_dashboard_matches_only_prism_ledger_dashboards():
    assert service.is_dashboard("/Users/x/.local/share/uv/tools/prism-ledger/bin/python "
                                "/Users/x/.local/bin/prism-ledger dashboard --port 8766")
    assert service.is_dashboard("/opt/my-tools/prism-ledger dashboard --port 8766 --wait-for-port")
    assert not service.is_dashboard("/usr/bin/python3 -m http.server 8766")
    assert not service.is_dashboard("/Users/x/.local/bin/prism-ledger collect")
    assert not service.is_dashboard("/usr/bin/python3 /tmp/prism-ledger-dashboard.py")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_listening(port, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.1)
    return False


@pytest.mark.skipif(sys.platform != "darwin" and not os.path.exists("/usr/bin/lsof"), reason="needs lsof")
def test_stop_dashboards_stops_a_real_dashboard_and_nothing_else(tmp_path):
    """Real processes: a prism-ledger dashboard is stopped; an unrelated server on another port is not."""
    exe = tmp_path / "prism-ledger"
    exe.write_text(f"#!{sys.executable}\nimport sys\nfrom prism_ledger.cli import main\nsys.exit(main())\n")
    exe.chmod(0o755)
    port, other_port = _free_port(), _free_port()
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    dash = subprocess.Popen([str(exe), "dashboard", "--port", str(port), "--source", "local"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    other = subprocess.Popen([sys.executable, "-m", "http.server", str(other_port), "--bind", "127.0.0.1"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _wait_listening(port) and _wait_listening(other_port)
        assert service.stop_dashboards(other_port) == []  # not a dashboard: left alone
        assert other.poll() is None
        assert service.stop_dashboards(port) == [dash.pid]
        assert dash.wait(timeout=10) is not None
        assert other.poll() is None
    finally:
        for proc in (dash, other):
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)


def test_stop_dashboards_tolerates_a_process_that_already_exited(monkeypatch):
    monkeypatch.setattr(service, "_listeners", lambda port: [999999])
    monkeypatch.setattr(service, "_command_of", lambda pid: "/x/prism-ledger dashboard --port 1")
    monkeypatch.setattr(service.os, "kill", lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()))
    assert service.stop_dashboards(1, timeout=0.3) == [999999]


def test_dashboard_waits_for_a_busy_port_then_serves(monkeypatch):
    """--wait-for-port: the service keeps its place while another program holds the port."""
    from prism_ledger import dashboard

    port = _free_port()

    class Quiet(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

    holder = HTTPServer(("127.0.0.1", port), Quiet)
    attempts = []
    real_sleep = dashboard.time.sleep

    def sleep(seconds):
        attempts.append(seconds)
        if len(attempts) == 2:
            holder.server_close()  # the other program exits
        real_sleep(0.01)

    monkeypatch.setattr(dashboard.time, "sleep", sleep)
    server = dashboard._bind(port, Quiet, wait=True)
    try:
        assert server.server_address[1] == port and len(attempts) == 2
    finally:
        server.server_close()
    with pytest.raises(OSError):
        busy = HTTPServer(("127.0.0.1", port), Quiet)
        try:
            dashboard._bind(port, Quiet, wait=False)
        finally:
            busy.server_close()
