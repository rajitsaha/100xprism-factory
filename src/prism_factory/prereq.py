"""Docker readiness: a required setup prerequisite checked before any writes."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass

from .errors import Conflict

DOCKER_INSTALL_HINT = "Install Docker Engine or Docker Desktop: https://docs.docker.com/engine/install/"
DOCKER_START_HINT = "Start Docker (open Docker Desktop, or run `sudo systemctl start docker`) and retry."


@dataclass(frozen=True)
class DockerStatus:
    ready: bool
    code: str
    message: str
    server_version: str | None = None

    def as_dict(self) -> dict:
        return {
            "ready": self.ready,
            "code": self.code,
            "message": self.message,
            "server_version": self.server_version,
        }


def docker_binary() -> str:
    """The Docker CLI to probe. ``FACTORY_DOCKER_BIN`` lets tests stub it."""
    return os.environ.get("FACTORY_DOCKER_BIN", "docker")


def check_docker(timeout: float = 15.0) -> DockerStatus:
    binary = docker_binary()
    resolved = shutil.which(binary) if os.sep not in binary else (binary if os.access(binary, os.X_OK) else None)
    if not resolved:
        return DockerStatus(False, "docker_cli_missing", f"Docker CLI not found ({binary}). {DOCKER_INSTALL_HINT}")
    try:
        proc = subprocess.run(
            [resolved, "info", "--format", "{{.ServerVersion}}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return DockerStatus(False, "docker_engine_unreachable", f"Docker Engine did not respond. {DOCKER_START_HINT}")
    except OSError as exc:
        return DockerStatus(False, "docker_cli_missing", f"Docker CLI could not run: {exc}. {DOCKER_INSTALL_HINT}")
    version = proc.stdout.strip()
    if proc.returncode != 0 or not version:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        reason = detail[-1] if detail else f"exit {proc.returncode}"
        return DockerStatus(
            False, "docker_engine_unreachable", f"Docker Engine is unreachable ({reason}). {DOCKER_START_HINT}"
        )
    return DockerStatus(True, "docker_ready", "Docker Engine is reachable.", version)


TOOL_HINTS = {
    "git": "Install Git: `brew install git` (macOS) or your package manager.",
    "gh": "Install the GitHub CLI: `brew install gh`, then run `gh auth login`.",
    "codex": "For Codex sessions, run npm install -g @openai/codex and codex login.",
    "claude": (
        "Install Claude Code: `brew install node` (provides npm), then "
        "`npm install -g @anthropic-ai/claude-code`, then run `claude`. "
        "Anthropic's setup guide also covers installing without npm: "
        "https://support.claude.com/en/articles/14552382-your-first-day-in-claude-code"
    ),
    # The /factory skill calls the CLI by name, so it must be on PATH too.
    # The hint depends on how the CLI was installed: see cli_path_hint.
    "100xprism-factory": None,
}


CLI_NAME = "100xprism-factory"


def cli_path_hint(env=None, argv0=None) -> str:
    """How to put the factory CLI on PATH, for the way it was launched.

    uv, pipx and ``pip install --user`` put the command in a folder a fresh
    shell often lacks (``~/.local/bin``, ``~/Library/Python/3.x/bin``, a venv's
    ``bin``). ``npx`` runs it from a temporary cache and installs nothing.
    """
    env = os.environ if env is None else env
    argv0 = sys.argv[0] if argv0 is None else argv0
    why = f" The /factory skill calls `{CLI_NAME}` by name."
    if env.get("npm_command") == "exec" or "_npx" in env.get("npm_execpath", "") + argv0:
        return f"npx runs {CLI_NAME} without installing it. Run `npm install -g {CLI_NAME}`, then `{CLI_NAME} install`." + why
    bin_dir = os.path.dirname(os.path.abspath(argv0)) if argv0 and os.path.basename(argv0) == CLI_NAME else None
    path_dirs = [os.path.normpath(d) for d in env.get("PATH", "").split(os.pathsep) if d]
    if bin_dir and os.path.normpath(bin_dir) not in path_dirs:
        return (
            f"Add {bin_dir} to PATH: `echo 'export PATH=\"{bin_dir}:$PATH\"' >> ~/.zshrc` "
            "(or ~/.bashrc), then open a new terminal. uv and pipx users can run "
            "`uv tool update-shell` or `pipx ensurepath` instead." + why
        )
    return (
        "Put the CLI on PATH: `uv tool update-shell` (uv), `pipx ensurepath` (pipx), "
        "or add pip's script folder (`python3 -m site --user-base`, plus /bin) to PATH, "
        "then open a new terminal." + why
    )


def check_tools(which=shutil.which) -> list[dict]:
    """Report whether the host tools a fresh laptop needs are on PATH.

    Informational only: a missing tool is reported with a fix, never raised,
    so ``install`` still completes and the caller decides what to do next.
    """
    rows = []
    for name, hint in TOOL_HINTS.items():
        found = which(name)
        if not found and name == CLI_NAME:
            hint = cli_path_hint()
        rows.append({"name": name, "ok": bool(found), "path": found, "hint": None if found else hint})
    return rows


def require_docker() -> DockerStatus:
    status = check_docker()
    if not status.ready:
        raise Conflict(status.code, status.message, docker=status.as_dict())
    return status
