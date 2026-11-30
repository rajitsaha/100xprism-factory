"""Resolve the Git root and canonical GitHub identity of a project.

Git is always called with fixed argument vectors (never a shell), and the
canonical identity ``github.com/<owner>/<name>`` is lowercase because GitHub
owner and repository names are case-insensitive.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import paths
from .errors import Conflict, InvalidInput

INSTRUCTION_FILES = ("CLAUDE.md", "AGENTS.md", ".claude/100xprism.yml", ".claude/settings.json", ".cursorrules")

_GITHUB_PATTERNS = (
    re.compile(r"^https?://(?:[^@/]+@)?github\.com(?::443)?/(?P<owner>[^/]+)/(?P<name>[^/]+?)(?:\.git)?/?$", re.I),
    re.compile(r"^(?:ssh://)?git@github\.com[:/](?P<owner>[^/]+)/(?P<name>[^/]+?)(?:\.git)?/?$", re.I),
    re.compile(r"^git://github\.com/(?P<owner>[^/]+)/(?P<name>[^/]+?)(?:\.git)?/?$", re.I),
)
_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass(frozen=True)
class RepoIdentity:
    root: Path
    origin_url: str
    canonical: str  # github.com/<owner>/<name>
    owner: str
    name: str
    hints: dict = field(default_factory=dict, compare=False)

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"

    def as_dict(self) -> dict:
        return {
            "root": str(self.root),
            "origin_url": redact_url(self.origin_url),
            "canonical": self.canonical,
            "owner": self.owner,
            "name": self.name,
            "hints": self.hints,
        }


def redact_url(url: str) -> str:
    """Drop any credentials embedded in an origin URL."""
    return re.sub(r"(?<=://)[^@/]+@", "", url)


def canonicalize_origin(url: str) -> tuple[str, str, str]:
    """Return ``(canonical, owner, name)`` for a supported GitHub origin."""
    url = url.strip()
    for pattern in _GITHUB_PATTERNS:
        match = pattern.match(url)
        if match:
            owner, name = match.group("owner"), match.group("name")
            if _NAME.match(owner) and _NAME.match(name) and name not in {".", ".."}:
                owner, name = owner.lower(), name.lower()
                return f"github.com/{owner}/{name}", owner, name
    raise Conflict(
        "origin_unsupported",
        f"Origin {redact_url(url)!r} is not a supported GitHub repository URL. Point `origin` at github.com.",
        origin_url=redact_url(url),
    )


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=30, check=False,
    )


def git_root(path: Path) -> Path:
    path = Path(path).expanduser()
    if not path.exists():
        raise InvalidInput("path_not_found", f"{path} does not exist.", path=str(path))
    start = path if path.is_dir() else path.parent
    proc = _git(["rev-parse", "--show-toplevel"], start)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise Conflict(
            "not_a_git_repo",
            f"{path.resolve()} is not inside a Git repository. Run Factory from your project checkout.",
            path=str(path.resolve()),
        )
    return Path(proc.stdout.strip()).resolve()


def origin_url(root: Path) -> str:
    proc = _git(["remote", "get-url", "origin"], root)
    url = proc.stdout.strip()
    if proc.returncode != 0 or not url:
        raise Conflict(
            "origin_missing",
            f"{root} has no `origin` remote. Add one with `git remote add origin https://github.com/<owner>/<repo>.git`.",
            root=str(root),
        )
    return url


def setup_hints(root: Path) -> dict:
    """Report detected repo instructions and 100xPrism registry entries."""
    instructions = [rel for rel in INSTRUCTION_FILES if (root / rel).is_file()]
    registry = paths.home() / ".100xprism" / "tracked-projects"
    tracked = False
    if registry.is_file():
        try:
            entries = {line.strip() for line in registry.read_text(encoding="utf-8").splitlines() if line.strip()}
        except OSError:
            entries = set()
        for entry in entries:
            try:
                if Path(entry).expanduser().resolve() == root:
                    tracked = True
                    break
            except OSError:  # pragma: no cover - unreadable registry entry
                continue
    return {
        "instructions": instructions,
        "registry_path": str(registry),
        "registry_entry": tracked,
        "setup": "100xprism" if tracked else ("claude_only" if instructions else "none"),
    }


def discover_repo(path: Path | str) -> RepoIdentity:
    root = git_root(Path(path))
    url = origin_url(root)
    canonical, owner, name = canonicalize_origin(url)
    return RepoIdentity(root=root, origin_url=url, canonical=canonical, owner=owner, name=name, hints=setup_hints(root))
