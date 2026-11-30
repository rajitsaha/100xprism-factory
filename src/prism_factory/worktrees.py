"""Factory-owned Git worktrees with stable IDs and restart-safe cleanup.

A worktree ID is never reused, even when a later worktree reuses its name or
path. Removal uses Git's normal ``worktree remove`` (never ``--force``), is
refused for dirty worktrees, live leases, or a pending reuse, and only after
the removal is confirmed are that worktree's own handoff files unlinked.
Durable history stays in SQLite.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from . import paths
from .errors import Conflict, FactoryError
from .store import Store, utcnow

HANDOFF_SUFFIX = ".handoff.json"
CHECKPOINT_SUFFIX = ".checkpoint.json"


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env, timeout=120,
                          check=False, stdin=subprocess.DEVNULL)
    if check and proc.returncode != 0:
        raise FactoryError("git_error", f"git {args[0]} failed: {proc.stderr.strip()[:400]}")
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


def head_sha(path: Path) -> str:
    return git(path, "rev-parse", "HEAD").stdout.strip()


def is_dirty(path: Path) -> bool:
    return bool(git(path, "status", "--porcelain", "--untracked-files=all").stdout.strip())


def _registered(main_root: Path, path: Path) -> bool:
    listing = git(main_root, "worktree", "list", "--porcelain").stdout
    target = os.path.realpath(path)
    return any(os.path.realpath(line[len("worktree "):]) == target
               for line in listing.splitlines() if line.startswith("worktree "))


def create_worktree(store: Store, *, repo: str, repo_id: int, task_pk: int, task_id: str, main_root: Path,
                    base_sha: str, name: str | None = None) -> dict:
    """Create a new worktree (new stable ID) for a task at ``base_sha``."""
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
    branch = f"factory/{task_id.lower()}"
    exists = git(main_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0
    if exists:
        git(main_root, "worktree", "add", "--quiet", str(path), branch)
    else:
        git(main_root, "worktree", "add", "--quiet", "-b", branch, str(path), base_sha)
    with store.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO worktrees (repo_id, task_pk, name, path, branch, base_sha, head_sha, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)",
            (repo_id, task_pk, name, str(path), branch, base_sha, head_sha(path), utcnow()))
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


def removal_blockers(store: Store, wt: dict, *, now: str | None = None) -> list[str]:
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
    if Path(wt["path"]).exists() and is_dirty(Path(wt["path"])):
        reasons.append("dirty")
    return reasons


def remove_worktree(store: Store, worktree_id: int, *, main_root: Path, reason: str,
                    _crash_after_remove: bool = False) -> dict:
    """Remove one owned worktree if eligible. Idempotent and restart-safe."""
    wt = dict(store.conn.execute("SELECT * FROM worktrees WHERE id = ?", (worktree_id,)).fetchone())
    path = Path(wt["path"])
    if wt["status"] == "removed":
        _unlink_files(store, worktree_id)
        return {"worktree_id": worktree_id, "removed": True, "already": True}
    if wt["status"] != "removal_pending":
        blockers = removal_blockers(store, wt)
        if blockers:
            with store.transaction() as conn:
                conn.execute("UPDATE worktrees SET status = CASE WHEN ? THEN 'retained' ELSE status END,"
                             " cleanup_note = ? WHERE id = ?",
                             ("dirty" in blockers, ",".join(blockers), worktree_id))
                Store.append_event(conn, "worktree.cleanup_refused", repo_id=wt["repo_id"], entity_type="worktree",
                                   entity_id=f"W{worktree_id}", payload={"path": str(path), "reasons": blockers})
            return {"worktree_id": worktree_id, "removed": False, "reasons": blockers, "path": str(path)}
        with store.transaction() as conn:
            conn.execute("UPDATE worktrees SET status = 'removal_pending', cleanup_note = ?, head_sha = ? WHERE id = ?",
                         (reason, head_sha(path) if path.exists() else wt["head_sha"], worktree_id))
    if path.exists() or _registered(main_root, path):
        proc = git(main_root, "worktree", "remove", str(path), check=False)
        if proc.returncode != 0:
            with store.transaction() as conn:
                conn.execute("UPDATE worktrees SET status = 'retained', cleanup_note = ? WHERE id = ?",
                             (f"remove failed: {proc.stderr.strip()[:200]}", worktree_id))
                Store.append_event(conn, "worktree.cleanup_failed", repo_id=wt["repo_id"], entity_type="worktree",
                                   entity_id=f"W{worktree_id}", payload={"path": str(path), "error": proc.stderr.strip()[:200]})
            return {"worktree_id": worktree_id, "removed": False, "reasons": ["remove_failed"], "path": str(path)}
    if path.exists() or _registered(main_root, path):
        return {"worktree_id": worktree_id, "removed": False, "reasons": ["not_confirmed"], "path": str(path)}
    if _crash_after_remove:
        raise KeyboardInterrupt("simulated crash after worktree removal")
    with store.transaction() as conn:
        conn.execute("UPDATE worktrees SET status = 'removed', removed_at = ? WHERE id = ?", (utcnow(), worktree_id))
        Store.append_event(conn, "worktree.removed", repo_id=wt["repo_id"], entity_type="worktree",
                           entity_id=f"W{worktree_id}", payload={"path": str(path), "reason": reason})
    _unlink_files(store, worktree_id)
    return {"worktree_id": worktree_id, "removed": True, "path": str(path)}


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
