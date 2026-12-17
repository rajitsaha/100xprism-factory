"""Shared offline test fixtures: isolated home, stub Docker, temp Git repos."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Tests swap $HOME; keep the Docker CLI pointed at the operator's real context.
REAL_DOCKER_CONFIG = os.environ.get("DOCKER_CONFIG") or str(Path.home() / ".docker")
SRC = ROOT / "src"
from prism_factory import usage as _usage  # noqa: E402

# Never price through the prism-ledger or 100xprism installed on this machine: tests price with
# Factory's own table, so results and coverage do not depend on what happens to be installed.
# SharedPriceSourceTests restores the real order to test it.
REAL_PRICE_COMMANDS = _usage.PRICE_COMMANDS
_usage.PRICE_COMMANDS = ()

FAKE_DOCKER_READY = "#!/bin/sh\necho 27.0.1\n"
FAKE_DOCKER_DOWN = "#!/bin/sh\necho 'Cannot connect to the Docker daemon' >&2\nexit 1\n"


def write_exe(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)
    return path


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    out = subprocess.run(
        ["git", "-c", "user.name=Factory Test", "-c", "user.email=factory@example.invalid",
         "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, env=env, check=True, capture_output=True, text=True,
    )
    return out.stdout.strip()


def make_repo(path: Path, origin: str | None = "https://github.com/example/checkout.git") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    (path / "README.md").write_text("demo\n")
    git(path, "add", "README.md")
    git(path, "commit", "-qm", "init")
    if origin:
        git(path, "remote", "add", "origin", origin)
    return path


class IsolatedTestCase(unittest.TestCase):
    """Runs each test with a temporary HOME and a ready stub Docker."""

    docker = "ready"

    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="factory-test-")
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self._env = mock_env(
            HOME=str(self.home),
            XDG_STATE_HOME=None,
            CLAUDE_CONFIG_DIR=None,
            FACTORY_DATABASE_URL=None,
            FACTORY_DOCKER_BIN=None,
            DOCKER_CONFIG=REAL_DOCKER_CONFIG,
            FACTORY_CLAUDE_CREDENTIALS_FILE=None,
            ANTHROPIC_API_KEY=None,
            CLAUDE_CODE_OAUTH_TOKEN=None,
            # Tests often run inside an agent session: never record it as Factory's orchestrator.
            CLAUDE_CODE_SESSION_ID=None,
            CODEX_THREAD_ID=None,
            FACTORY_INVOCATION_ID=None,
            FACTORY_LAUNCHER="headless",
            FACTORY_COMPANIONS="off",  # never run npm or uv against the real machine in tests  # `--launcher auto` must never open real iTerm2 windows in tests
        )
        self._env.__enter__()
        self.set_docker(self.docker)
        # Never read the operator's real Claude login in tests.
        fake_login = self.tmp / "fake-claude-login.json"
        fake_login.write_text('{"claudeAiOauth": {"accessToken": "fake-access", "refreshToken": "fake-refresh",'
                              ' "expiresAt": 32503680000000, "subscriptionType": "max"}}')
        os.environ["FACTORY_CLAUDE_CREDENTIALS_FILE"] = str(fake_login)

    def tearDown(self) -> None:
        self._env.__exit__(None, None, None)
        self._tmp.cleanup()
        super().tearDown()

    def set_docker(self, mode: str) -> None:
        if mode == "ready":
            os.environ["FACTORY_DOCKER_BIN"] = str(write_exe(self.bin / "docker", FAKE_DOCKER_READY))
        elif mode == "down":
            os.environ["FACTORY_DOCKER_BIN"] = str(write_exe(self.bin / "docker", FAKE_DOCKER_DOWN))
        elif mode == "missing":
            os.environ["FACTORY_DOCKER_BIN"] = str(self.bin / "no-such-docker")
        else:  # pragma: no cover
            raise ValueError(mode)

    @property
    def state_root(self) -> Path:
        return self.home / ".local" / "state" / "100xprism-factory"

    def cli(self, argv: list[str], *, stdin: str | None = None, ctx=None) -> tuple[int, dict, str]:
        from prism_factory import cli

        out, err = io.StringIO(), io.StringIO()
        old_stdin = sys.stdin
        try:
            if stdin is not None:
                sys.stdin = io.StringIO(stdin)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.run(argv, ctx)
        finally:
            sys.stdin = old_stdin
        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, f"expected one JSON object on stdout, got: {out.getvalue()!r}")
        return code, json.loads(lines[0]), err.getvalue()


@contextlib.contextmanager
def _noop():
    yield


class mock_env:
    """Set or unset environment variables, restoring them afterwards."""

    def __init__(self, **values):
        self.values = values
        self.saved: dict = {}

    def __enter__(self):
        for key, value in self.values.items():
            self.saved[key] = os.environ.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return self

    def __exit__(self, *exc):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def python_cmd() -> list[str]:
    """Interpreter prefix for subprocesses, measured when coverage is active."""
    try:
        import coverage

        if coverage.Coverage.current() is not None:
            return [sys.executable, "-m", "coverage", "run", "--parallel-mode", f"--rcfile={ROOT / '.coveragerc'}"]
    except ImportError:  # pragma: no cover
        pass
    return [sys.executable]


def tree_snapshot(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def have(binary: str) -> bool:
    return shutil.which(binary) is not None
