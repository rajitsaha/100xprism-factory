"""Factory-owned task working copies with stable IDs and restart-safe cleanup.

Each task works in its own ``git clone --shared`` of the repository rather
than a linked ``git worktree``. The clone borrows the repository's objects
read-only (alternates), and everything else — its refs, config, hooks, and
any new objects — belongs to the clone alone. The repository therefore never
references anything a session wrote: no dangling refs, no shared config or
hooks, and no session-writable alternates.

Factory treats a clone as untrusted once a session has used it:

* accepted commits are imported into the repository by reading the clone's
  objects for one command and verifying them with ``index-pack --strict``;
* any Git command Factory must run *inside* a clone (status, reset) runs in
  the same OS sandbox as a session, so clone-controlled config cannot act
  with more authority than the session already had.

A working copy's ID is never reused, even when a later copy reuses its name or
path. Removal is refused for dirty copies, live leases, running sessions, or a
pending reuse; only after the directory is confirmed gone are that copy's own
handoff files unlinked. Durable history stays in SQLite.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import paths
from .errors import Conflict, FactoryError
from .store import Store, utcnow

HANDOFF_SUFFIX = ".handoff.json"
CHECKPOINT_SUFFIX = ".checkpoint.json"

# Controller-side Git never runs hooks or an fsmonitor and ignores the
# untracked cache. It also never starts background maintenance: a detached
# `git gc` after a fetch would keep writing packs into the operator's checkout
# (or a task clone being removed) after the command that Factory ran has returned.
HARDENED = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.untrackedCache=false",
            "-c", "protocol.ext.allow=never", "-c", "gc.auto=0", "-c", "maintenance.auto=false")

_sandbox = None  # the sandbox used for Git inside untrusted clones (default: the OS sandbox)


def use_sandbox(sandbox) -> None:
    global _sandbox
    _sandbox = sandbox


def _clean_env() -> dict:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1"}
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        env.pop(var, None)
    return env


def git(cwd: Path, *args: str, check: bool = True, env: dict | None = None) -> subprocess.CompletedProcess:
    """Run Git in a *trusted* repository (the operator's main checkout)."""
    proc = subprocess.run(["git", *HARDENED, "-C", str(cwd), *args], capture_output=True, text=True,
                          env={**_clean_env(), **(env or {})}, timeout=120, check=False, stdin=subprocess.DEVNULL)
    if check and proc.returncode != 0:
        raise FactoryError("git_error", f"git {args[0]} failed: {proc.stderr.strip()[:400]}")
    return proc


def clone_git(path: Path, *args: str, main_root: Path, writable: bool = False,
              check: bool = True) -> subprocess.CompletedProcess:
    """Run Git inside an untrusted task clone, confined by the session sandbox.

    ``main_root`` (the operator's checkout) is always protected, alongside
    ``$HOME`` and the Factory state root.
    """
    from .sandbox import Policy, default_sandbox, session_env

    sandbox = _sandbox or default_sandbox()
    tmp = Path(tempfile.gettempdir())
    policy = Policy(writable=[tmp, path] if writable else [tmp],
                    protected=[paths.home(), paths.state_root(), Path(main_root)],
                    readonly_worktree=None if writable else path)
    argv = sandbox.wrap(["git", *HARDENED, "-C", str(path), *args], policy)
    env = session_env({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1"})
    proc = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=120, check=False,
                          stdin=subprocess.DEVNULL)
    if check and proc.returncode != 0:
        raise FactoryError("git_error", f"git {args[0]} (in clone) failed: {proc.stderr.strip()[:400]}")
    return proc


def repo_key(canonical: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", canonical.lower()).strip("-")


def worktrees_root(canonical: str) -> Path:
    return paths.state_root() / "worktrees" / repo_key(canonical)


def inboxes_root(canonical: str) -> Path:
    return paths.state_root() / "inboxes" / repo_key(canonical)


def git_common_dir(path: Path) -> Path:
    out = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    return Path(out)


def task_branch(task_id: str) -> str:
    """The remote branch a task's PR is published from."""
    return f"factory/{task_id.lower()}/work"


def is_dirty(path: Path, *, main_root: Path) -> bool:
    out = clone_git(path, "status", "--porcelain", "--untracked-files=all", main_root=main_root, check=False)
    if out.returncode != 0:
        raise Conflict("worktree_unreadable", f"Cannot read {path} status: {out.stderr.strip()[:200]}")
    return bool(out.stdout.strip())


def reset_to(path: Path, sha: str, *, main_root: Path) -> None:
    """Move a task clone to ``sha`` (already in the repository it borrows from)."""
    clone_git(path, "reset", "--quiet", "--hard", sha, main_root=main_root, writable=True)


def make_review_checkout(main_root: Path, path: Path, sha: str) -> Path:
    """A fresh, controller-made checkout of exactly ``sha`` for a reviewer.

    Reviewers never run in a worker's clone, whose config, hooks, attributes
    drivers, or info files a worker could have rigged to change what the
    reviewer sees.
    """
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha or ""):
        raise Conflict("invalid_sha", f"Refusing to check out {sha!r}: not a full object ID.")
    git(path.parent, "clone", "--quiet", "--shared", "--no-checkout", str(main_root), str(path))
    git(path, "remote", "remove", "origin")
    # The checkout materializes worker-authored files (and .gitattributes that
    # could name filter drivers from the operator's Git config), so it runs in
    # the sandbox, not with controller authority.
    clone_git(path, "checkout", "--quiet", "--detach", sha, main_root=main_root, writable=True)
    return path


def import_objects(main_root: Path, sha: str, *, base_sha: str, objects: Path) -> None:
    """Copy a session commit into the repository's own store, re-hashed and fsck'd.

    ``objects`` is the task clone's object directory. It is made visible to one
    ``pack-objects`` command through the environment only — never through the
    repository's alternates file. ``index-pack --strict`` then recomputes every
    object ID from its content and fsck-checks it, and every object reachable
    from the commit (beyond the base) must be in that verified pack under its
    true ID, so a forged object is rejected.
    """
    borrow = {"GIT_ALTERNATE_OBJECT_DIRECTORIES": str(objects)}
    if git(main_root, "merge-base", "--is-ancestor", base_sha, sha, check=False, env=borrow).returncode != 0:
        raise Conflict("handoff_not_based_on_base", f"{sha[:12]} does not build on the attempt base {base_sha[:12]}.")
    pack = subprocess.run(["git", *HARDENED, "-C", str(main_root), "pack-objects", "--revs", "--stdout", "-q"],
                          input=f"{sha}\n^{base_sha}\n".encode(), capture_output=True,
                          env={**_clean_env(), **borrow}, timeout=300, check=False)
    if pack.returncode != 0:
        raise Conflict("handoff_objects_invalid", f"Could not read the session commit: {pack.stderr.decode()[:300]}")
    index = subprocess.run(["git", *HARDENED, "-C", str(main_root), "index-pack", "--stdin", "--strict"],
                           input=pack.stdout, capture_output=True, env=_clean_env(), timeout=300, check=False)
    if index.returncode != 0:
        raise Conflict("handoff_objects_invalid", f"The session commit failed verification: {index.stderr.decode()[:300]}")
    pack_hash = index.stdout.decode().split()[-1]
    idx = git_common_dir(main_root) / "objects" / "pack" / f"pack-{pack_hash}.idx"
    with open(idx, "rb") as handle:
        listing = subprocess.run(["git", *HARDENED, "-C", str(main_root), "show-index"], stdin=handle,
                                 capture_output=True, env=_clean_env(), timeout=60, check=False).stdout.decode()
    imported = {line.split()[1] for line in listing.splitlines() if len(line.split()) >= 2}
    needed = git(main_root, "rev-list", "--objects", sha, f"^{base_sha}", check=False, env=borrow).stdout
    missing = [line.split()[0] for line in needed.splitlines() if line.split() and line.split()[0] not in imported]
    if sha not in imported or missing:
        raise Conflict("handoff_objects_invalid",
                       f"{len(missing) or 1} object(s) of {sha[:12]} did not verify against their content.")


def create_worktree(store: Store, *, repo: str, repo_id: int, task_pk: int, task_id: str, main_root: Path,
                    base_sha: str, name: str | None = None) -> dict:
    """Create a new task clone (new stable ID) checked out at ``base_sha``."""
    name = name or task_id.lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name):
        raise Conflict("invalid_worktree_name", f"Unsupported worktree name {name!r}.")
    active = store.conn.execute(
        "SELECT id FROM worktrees WHERE repo_id = ? AND name = ? AND status IN ('active', 'removal_pending', 'retained')",
        (repo_id, name)).fetchone()
    if active:
        raise Conflict("worktree_name_in_use", f"Worktree {name} (W{active['id']}) is still present.", worktree_id=active["id"])
    root = worktrees_root(repo)
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    if path.exists():
        raise Conflict("worktree_path_exists", f"{path} already exists and is not a tracked Factory worktree.")
    branch = task_branch(task_id)
    # A fresh clone is trusted until a session touches it.
    git(root, "clone", "--quiet", "--shared", "--no-checkout", str(main_root), str(path))
    git(path, "remote", "remove", "origin")
    git(path, "checkout", "--quiet", "-b", "work", base_sha)
    with store.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO worktrees (repo_id, task_pk, name, path, branch, base_sha, head_sha, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)",
            (repo_id, task_pk, name, str(path), branch, base_sha, base_sha, utcnow()))
        wt_id = int(cur.lastrowid)
        Store.append_event(conn, "worktree.created", repo_id=repo_id, entity_type="worktree", entity_id=f"W{wt_id}",
                           payload={"task_id": task_id, "name": name, "branch": branch, "base_sha": base_sha})
    return dict(store.conn.execute("SELECT * FROM worktrees WHERE id = ?", (wt_id,)).fetchone())


def handoff_files(store: Store, worktree_id: int) -> list[Path]:
    """Temporary handoff/checkpoint files owned by this worktree's invocations."""
    row = store.conn.execute("SELECT name FROM worktrees WHERE id = ?", (worktree_id,)).fetchone()
    files = []
    for inv in store.conn.execute("SELECT inbox FROM invocations WHERE worktree_id = ?", (worktree_id,)):
        for suffix in (HANDOFF_SUFFIX, CHECKPOINT_SUFFIX):
            files.append(Path(inv["inbox"]) / f"{row['name']}{suffix}")
    return files


def removal_blockers(store: Store, wt: dict, *, main_root: Path, now: str | None = None) -> list[str]:
    now = now or utcnow()
    reasons = []
    if wt["reserved_for"] is not None:
        reasons.append("reserved_for_reuse")
    live = store.conn.execute(
        "SELECT COUNT(*) FROM attempts WHERE worktree_id = ? AND status = 'active' AND lease_expires_at > ?",
        (wt["id"], now)).fetchone()[0]
    if live:
        reasons.append("live_lease")
    running = store.conn.execute(
        "SELECT COUNT(*) FROM invocations WHERE worktree_id = ? AND (status IN ('starting', 'running')"
        " OR cleanup_status = 'pending')", (wt["id"],)).fetchone()[0]
    if running:
        reasons.append("session_not_exited")
    if Path(wt["path"]).exists():
        try:
            if is_dirty(Path(wt["path"]), main_root=main_root):
                reasons.append("dirty")
        except Conflict:
            reasons.append("unreadable")
    return reasons


def remove_worktree(store: Store, worktree_id: int, *, main_root: Path, reason: str,
                    _crash_after_remove: bool = False) -> dict:
    """Remove one owned task clone if eligible. Idempotent and restart-safe."""
    wt = dict(store.conn.execute("SELECT * FROM worktrees WHERE id = ?", (worktree_id,)).fetchone())
    path = Path(wt["path"])
    if wt["status"] == "removed":
        _unlink_files(store, worktree_id)
        return {"worktree_id": worktree_id, "removed": True, "already": True}
    if wt["status"] != "removal_pending":
        blockers = removal_blockers(store, wt, main_root=main_root)
        if blockers:
            with store.transaction() as conn:
                conn.execute("UPDATE worktrees SET status = CASE WHEN ? THEN 'retained' ELSE status END,"
                             " cleanup_note = ? WHERE id = ?",
                             ("dirty" in blockers or "unreadable" in blockers, ",".join(blockers), worktree_id))
                Store.append_event(conn, "worktree.cleanup_refused", repo_id=wt["repo_id"], entity_type="worktree",
                                   entity_id=f"W{worktree_id}", payload={"path": str(path), "reasons": blockers})
            return {"worktree_id": worktree_id, "removed": False, "reasons": blockers, "path": str(path)}
        with store.transaction() as conn:
            conn.execute("UPDATE worktrees SET status = 'removal_pending', cleanup_note = ? WHERE id = ?",
                         (reason, worktree_id))
    if path.exists():
        if not paths.is_within(path, worktrees_root_for(store, wt)):
            raise Conflict("unsafe_path", f"Refusing to remove {path}: not a Factory worktree path.")
        try:
            shutil.rmtree(path)  # does not follow symlinks inside the clone
        except OSError as exc:
            with store.transaction() as conn:
                conn.execute("UPDATE worktrees SET status = 'retained', cleanup_note = ? WHERE id = ?",
                             (f"remove failed: {exc}"[:200], worktree_id))
                Store.append_event(conn, "worktree.cleanup_failed", repo_id=wt["repo_id"], entity_type="worktree",
                                   entity_id=f"W{worktree_id}", payload={"path": str(path), "error": str(exc)[:200]})
            return {"worktree_id": worktree_id, "removed": False, "reasons": ["remove_failed"], "path": str(path)}
    if path.exists():
        return {"worktree_id": worktree_id, "removed": False, "reasons": ["not_confirmed"], "path": str(path)}
    if _crash_after_remove:
        raise KeyboardInterrupt("simulated crash after worktree removal")
    with store.transaction() as conn:
        conn.execute("UPDATE worktrees SET status = 'removed', removed_at = ? WHERE id = ?", (utcnow(), worktree_id))
        Store.append_event(conn, "worktree.removed", repo_id=wt["repo_id"], entity_type="worktree",
                           entity_id=f"W{worktree_id}", payload={"path": str(path), "reason": reason})
    _unlink_files(store, worktree_id)
    return {"worktree_id": worktree_id, "removed": True, "path": str(path)}


def worktrees_root_for(store: Store, wt: dict) -> Path:
    canonical = store.conn.execute("SELECT canonical FROM repos WHERE id = ?", (wt["repo_id"],)).fetchone()[0]
    return worktrees_root(canonical)


def _unlink_files(store: Store, worktree_id: int) -> None:
    for file in handoff_files(store, worktree_id):
        try:
            file.unlink()
        except FileNotFoundError:
            pass
        try:
            file.parent.rmdir()  # remove the inbox only when nothing else is left in it
        except OSError:
            pass


def reconcile_cleanup(store: Store, *, main_root: Path) -> list[dict]:
    """Finish cleanups interrupted after ``removal_pending`` (e.g. on restart)."""
    results = []
    for row in store.conn.execute("SELECT id FROM worktrees WHERE status = 'removal_pending' ORDER BY id").fetchall():
        results.append(remove_worktree(store, int(row["id"]), main_root=main_root, reason="reconcile"))
    for row in store.conn.execute("SELECT id FROM worktrees WHERE status = 'removed' ORDER BY id").fetchall():
        _unlink_files(store, int(row["id"]))
    return results
