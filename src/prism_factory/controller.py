"""Assemble a running controller (store, lock, runner, gates, scheduler) for the CLI."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from pathlib import Path

from .errors import Conflict
from .store import ControllerLock, Store


@dataclass
class Controller:
    repo: object  # RepoIdentity
    store: Store
    lock: ControllerLock
    runner: object
    gates: object
    gh: object

    def scheduler(self, epic_id: str):
        from .scheduler import Scheduler

        return Scheduler(self.store, self.gates, repo=self.repo.canonical, epic_id=epic_id, lock=self.lock)


@contextlib.contextmanager
def open_controller(ctx, repo_path: str, *, launcher: str = "auto", open_store=None, github=None,
                    idle_timeout: int | None = None, session_timeout: int | None = None,
                    provider=None, pair_loop=False):
    """Resolve the repo, take the repo-keyed lock, and build the controller."""
    from . import providers, sessions
    from .gates import Gates
    from .github import GhCli
    from .repo import discover_repo
    from .runner import Runner

    repo = discover_repo(repo_path)
    store = open_store(ctx)
    lock = ControllerLock(repo.canonical)
    try:
        lock.acquire()
        if launcher == "auto":
            launcher = sessions.default_launcher()
        if launcher == "iterm":
            chosen = sessions.ITermLauncher()
        elif launcher == "headless":
            chosen = sessions.HeadlessLauncher()
        else:
            raise Conflict("invalid_launcher", f"Unknown launcher {launcher!r}; use auto, headless or iterm.")
        gh = github or ctx.github or GhCli(repo.slug)
        limits = {} if idle_timeout is None else {"idle_timeout": idle_timeout}
        if session_timeout is not None:
            # The lease must outlive the session it covers, or a long session's handoff is stale.
            limits.update(session_timeout=session_timeout, lease_seconds=max(3600, session_timeout))
        runner = Runner(store, repo=repo.canonical, root=Path(repo.root), lock=lock, launcher=chosen,
                        sandbox=getattr(ctx, "sandbox", None), command=getattr(ctx, "command", None), **limits)
        runner.providers = providers.resolve(provider, pair_loop)
        gates = Gates(store, gh, runner, repo=repo.canonical, root=Path(repo.root), lock=lock)
        yield Controller(repo, store, lock, runner, gates, gh)
    finally:
        lock.release()
        store.close()
