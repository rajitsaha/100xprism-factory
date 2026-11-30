"""Execution context: installed vs. development mode and its capabilities."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import paths
from .errors import Conflict

INSTALLED = "installed"
DEV = "dev"

WORKER_LAUNCH = "worker_launch"
GITHUB_WRITE = "github_write"
DEPLOY = "deploy"
LOCAL_DRAFT = "local_draft"

_MODE_CAPABILITIES = {
    INSTALLED: frozenset({LOCAL_DRAFT, WORKER_LAUNCH, GITHUB_WRITE, DEPLOY}),
    DEV: frozenset({LOCAL_DRAFT}),
}


@dataclass
class Context:
    mode: str = INSTALLED
    source_root: Path | None = None
    state_dir: Path = field(default_factory=paths.state_root)
    lookup: Any = None  # tests may inject an intake Lookup
    github: Any = None  # tests may inject a GitHub adapter
    sandbox: Any = None  # tests may inject a sandbox
    command: Any = None  # tests may inject a session command builder
    provider: Any = None  # tests may inject a release provider

    @property
    def database_path(self) -> Path:
        return self.state_dir / "factory.sqlite3"

    def require(self, capability: str) -> None:
        if capability not in _MODE_CAPABILITIES[self.mode]:
            raise Conflict(
                "capability_denied",
                f"{capability} is not available in {self.mode} mode. Development mode only accepts local "
                "intake and draft actions; use the installed /factory for workers, GitHub, and deployments.",
                capability=capability,
                mode=self.mode,
            )

    def envelope_extras(self) -> dict:
        extras: dict = {"mode": self.mode}
        if self.mode == DEV and self.source_root is not None:
            extras["source_root"] = str(self.source_root)
        return extras


def installed_context() -> Context:
    return Context(mode=INSTALLED, state_dir=paths.state_root())


def dev_context(checkout: Path) -> Context:
    checkout = Path(checkout).resolve()
    state = paths.dev_state_dir(checkout)
    if paths.is_within(state, checkout):
        raise Conflict(
            "state_inside_checkout",
            f"Development state {state} would live inside the checkout {checkout}. Set XDG_STATE_HOME elsewhere.",
        )
    return Context(mode=DEV, source_root=checkout, state_dir=state)
