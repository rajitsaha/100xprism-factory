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


# Controller-side Git never runs hooks or an fsmonitor and ignores the
# untracked cache, so nothing a session could plant is executed by Factory.
HARDENED = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.untrackedCache=false",
            "-c", "protocol.ext.allow=never")


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1"}
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS"):
        env.pop(var, None)
    proc = subprocess.run(["git", *HARDENED, "-C", str(cwd), *args], capture_output=True, text=True, env=env,
                          timeout=120, check=False, stdin=subprocess.DEVNULL)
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


def branch_head(main_root: Path, branch: str) -> str:
    """Read a task branch from the main repo, never through worktree metadata."""
    return git(main_root, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").stdout.strip()


def task_branch(task_id: str) -> str:
    """Each task owns a private ref namespace: ``factory/<task>/work``."""
    return f"factory/{task_id.lower()}/work"


def verify_link(main_root: Path, wt_path: Path, name: str, *, branch: str | None = None) -> Path:
    """Confirm the worktree still points at this repo's own worktree git dir.

    A session can write its worktree and its ``worktrees/<name>`` git dir, so
    before Factory runs Git *inside* a worktree it checks that ``.git``,
    ``gitdir`` and ``commondir`` were not redirected to attacker-controlled
    metadata (which could carry config that executes commands).
    """
    common = Path(git(main_root, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()).resolve()
    expected = common / "worktrees" / name
    dotgit = Path(wt_path) / ".git"
    problems = []
    if dotgit.is_symlink() or not dotgit.is_file():
        problems.append(".git is not a regular file")
    else:
        text = dotgit.read_text(encoding="utf-8", errors="replace").strip()
        target = text[len("gitdir: "):] if text.startswith("gitdir: ") else ""
        if not os.path.isabs(target) or os.path.realpath(target) != str(expected):
            problems.append(".git points elsewhere")
    commondir = expected / "commondir"
    if commondir.is_symlink() or not commondir.is_file() or (expected / commondir.read_text().strip()).resolve() != common:
        problems.append("commondir was changed")
    gitdir = expected / "gitdir"
    if gitdir.is_symlink() or not gitdir.is_file() or Path(gitdir.read_text().strip()).resolve() != dotgit.resolve():
        problems.append("gitdir was changed")
    config_wt = expected / "config.worktree"
    if config_wt.exists():
        problems.append("config.worktree present")
    if branch is not None:
        head = expected / "HEAD"
        if head.is_symlink() or not head.is_file() or head.read_text().strip() != f"ref: refs/heads/{branch}":
            problems.append("HEAD no longer names the task branch")
    if problems:
        raise Conflict("worktree_tampered", f"Worktree {name} metadata was modified ({'; '.join(problems)}); "
                       "Factory will not run Git in it.", problems=problems)
    return expected


def is_dirty(path: Path, *, main_root: Path | None = None, name: str | None = None) -> bool:
    if main_root is not None and name is not None:
        git_dir = verify_link(main_root, path, name)
        # Use the verified git dir explicitly instead of discovering it via .git.
        out = git(path, f"--git-dir={git_dir}", f"--work-tree={path}", "status", "--porcelain",
                  "--untracked-files=all").stdout
        return bool(out.strip())
    return bool(git(path, "status", "--porcelain", "--untracked-files=all").stdout.strip())


def _alternates_file(main_root: Path) -> Path:
    return git_common_dir(main_root) / "objects" / "info" / "alternates"


def register_alternate(main_root: Path, store: Path) -> None:
    """Let the repo *read* a session's private object store (never write it).

    Git looks up local objects before alternates, so a session store can add
    objects but can never shadow an object the repo already has.
    """
    alt = _alternates_file(main_root)
    alt.parent.mkdir(parents=True, exist_ok=True)
    lines = alt.read_text().splitlines() if alt.exists() else []
    if str(store) not in lines:
        lines.append(str(store))
        _write_alternates(alt, lines)


def unregister_alternate(main_root: Path, store: Path) -> None:
    alt = _alternates_file(main_root)
    if not alt.exists():
        return
    lines = [l for l in alt.read_text().splitlines() if l.strip() and l != str(store)]
    _write_alternates(alt, lines)


def _write_alternates(alt: Path, lines: list[str]) -> None:
    tmp = alt.with_name(f".alternates.{os.getpid()}.tmp")
    tmp.write_text("".join(f"{l}\n" for l in lines))
    os.replace(tmp, alt)


def import_objects(main_root: Path, sha: str, *, base_sha: str) -> None:
    """Copy a session commit into the repo's own store, re-hashed and fsck'd.

    ``pack-objects`` reads through the session alternate; ``index-pack
    --strict`` recomputes every object ID from its content and runs fsck
    checks before the pack lands in the repo, so a forged object is rejected.
    """
    if git(main_root, "merge-base", "--is-ancestor", base_sha, sha, check=False).returncode != 0:
        raise Conflict("handoff_not_based_on_base", f"{sha[:12]} does not build on the attempt base {base_sha[:12]}.")
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1"}
    pack = subprocess.run(["git", *HARDENED, "-C", str(main_root), "pack-objects", "--revs", "--stdout", "-q"],
                          input=f"{sha}\n^{base_sha}\n".encode(), capture_output=True, env=env, timeout=300,
                          check=False)
    if pack.returncode != 0:
        raise Conflict("handoff_objects_invalid", f"Could not read the session commit: {pack.stderr.decode()[:300]}")
    index = subprocess.run(["git", *HARDENED, "-C", str(main_root), "index-pack", "--stdin", "--strict"],
                           input=pack.stdout, capture_output=True, env=env, timeout=300, check=False)
    if index.returncode != 0:
        raise Conflict("handoff_objects_invalid", f"The session commit failed verification: {index.stderr.decode()[:300]}")
    # The commit must now be in the repo's own pack under its true ID.
    pack_hash = index.stdout.decode().split()[-1]
    idx = git_common_dir(main_root) / "objects" / "pack" / f"pack-{pack_hash}.idx"
    listing = subprocess.run(["git", *HARDENED, "-C", str(main_root), "show-index"], stdin=open(idx, "rb"),
                             capture_output=True, env=env, timeout=60, check=False).stdout.decode()
    imported = {line.split()[1] for line in listing.splitlines() if len(line.split()) >= 2}
    # Every object the commit needs (beyond the base) must be in that pack under
    # its recomputed ID; a forged object would only resolve via the alternate.
    needed = subprocess.run(["git", *HARDENED, "-C", str(main_root), "rev-list", "--objects", sha, f"^{base_sha}"],
                            capture_output=True, env=env, timeout=300, check=False).stdout.decode()
    missing = [line.split()[0] for line in needed.splitlines() if line.split() and line.split()[0] not in imported]
    if sha not in imported or missing:
        raise Conflict("handoff_objects_invalid",
                       f"{len(missing) or 1} object(s) of {sha[:12]} did not verify against their content.")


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
    branch = task_branch(task_id)
    exists = git(main_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0
    if exists:
        git(main_root, "worktree", "add", "--quiet", str(path), branch)
    else:
        git(main_root, "worktree", "add", "--quiet", "-b", branch, str(path), base_sha)
    with store.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO worktrees (repo_id, task_pk, name, path, branch, base_sha, head_sha, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)",
            (repo_id, task_pk, name, str(path), branch, base_sha, branch_head(main_root, branch), utcnow()))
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
            if is_dirty(Path(wt["path"]), main_root=main_root, name=wt["name"]):
                reasons.append("dirty")
        except Conflict:
            reasons.append("tampered")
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
        blockers = removal_blockers(store, wt, main_root=main_root)
        if blockers:
            with store.transaction() as conn:
                conn.execute("UPDATE worktrees SET status = CASE WHEN ? THEN 'retained' ELSE status END,"
                             " cleanup_note = ? WHERE id = ?",
                             ("dirty" in blockers or "tampered" in blockers, ",".join(blockers), worktree_id))
                Store.append_event(conn, "worktree.cleanup_refused", repo_id=wt["repo_id"], entity_type="worktree",
                                   entity_id=f"W{worktree_id}", payload={"path": str(path), "reasons": blockers})
            return {"worktree_id": worktree_id, "removed": False, "reasons": blockers, "path": str(path)}
        with store.transaction() as conn:
            conn.execute("UPDATE worktrees SET status = 'removal_pending', cleanup_note = ?, head_sha = ? WHERE id = ?",
                         (reason, branch_head(main_root, wt["branch"]), worktree_id))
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
    # Point the task branch at its last accepted (imported) head, then stop
    # reading this worktree's session stores, so no ref is left dangling.
    accepted = wt["head_sha"] or wt["base_sha"]
    git(main_root, "update-ref", f"refs/heads/{wt['branch']}", accepted)
    for inv in store.conn.execute("SELECT inbox FROM invocations WHERE worktree_id = ? AND role = 'worker'",
                                  (worktree_id,)).fetchall():
        unregister_alternate(main_root, Path(inv["inbox"]) / "objects")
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
