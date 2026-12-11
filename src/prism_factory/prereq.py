"""Docker readiness: a required setup prerequisite checked before any writes."""

from __future__ import annotations

import os
import shutil
import subprocess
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
    "claude": (
        "Install Claude Code: `brew install node` (provides npm), then "
        "`npm install -g @anthropic-ai/claude-code`, then run `claude`. "
        "Anthropic's setup guide also covers installing without npm: "
        "https://support.claude.com/en/articles/14552382-your-first-day-in-claude-code"
    ),
}


def check_tools(which=shutil.which) -> list[dict]:
    """Report whether the host tools a fresh laptop needs are on PATH.

    Informational only: a missing tool is reported with a fix, never raised,
    so ``install`` still completes and the caller decides what to do next.
    """
    rows = []
    for name, hint in TOOL_HINTS.items():
        found = which(name)
        rows.append({"name": name, "ok": bool(found), "path": found, "hint": None if found else hint})
    return rows


def require_docker() -> DockerStatus:
    status = check_docker()
    if not status.ready:
        raise Conflict(status.code, status.message, docker=status.as_dict())
    return status
