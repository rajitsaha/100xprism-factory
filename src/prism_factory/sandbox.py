"""OS sandbox for Claude worker and reviewer sessions.

A Git worktree isolates files but enforces nothing. Before Factory launches a
session it wraps the command in an OS sandbox whose write policy is:

* writes are denied by default;
* allowed: the task worktree (workers only), the session's own inbox (which
  also holds the session's private Claude config directory), temp dirs,
  ``/dev``, and only the Git metadata a commit needs: this task's own
  ``factory/<task>/`` ref and reflog directory, its worktree git dir, and the
  creation of *new* loose objects. ``objects/pack`` and ``objects/info``
  (alternates) are never writable. On macOS, Seatbelt also forbids
  modifying, chmod-ing, or unlinking an existing object; bubblewrap cannot
  express that, so on Linux an existing loose object could be overwritten
  by a session (Git does not re-hash on read) — run ``git fsck`` if that
  matters for your threat model;
* explicitly protected even inside allowed trees: ``$HOME`` (shell profiles,
  ``~/.claude``), the Factory state root (controller database, locks,
  sibling inboxes), the operator's main checkout, and the repo's Git config
  and hooks.

Every launch first runs ``self_test`` inside the same policy and refuses to
start a session unless permitted writes succeed and protected writes fail.
macOS uses Seatbelt (``sandbox-exec``); Linux uses bubblewrap (``bwrap``).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .errors import Conflict

# Only these variables reach a session; credentials beyond what Claude needs
# (GitHub tokens, cloud keys, deploy secrets) are dropped.
ENV_ALLOWLIST = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "TZ",
    "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
)


def session_env(extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if k in ENV_ALLOWLIST}
    env.update(extra or {})
    return env


@dataclass
class Policy:
    """Filesystem write policy for one session."""

    writable: list[Path]            # worktree (worker), inbox, git dirs, tmp, claude config
    protected: list[Path]           # state root, main checkout, sibling inboxes
    readonly_worktree: Path | None = None  # reviewer: the worktree is readable only
    object_store: Path | None = None       # worker: may add new loose objects only
    probes: dict = field(default_factory=dict)

    def resolved(self) -> "Policy":
        def r(paths):
            return [Path(os.path.realpath(p)) for p in paths]

        return Policy(r(self.writable), r(self.protected),
                      Path(os.path.realpath(self.readonly_worktree)) if self.readonly_worktree else None,
                      Path(os.path.realpath(self.object_store)) if self.object_store else None,
                      dict(self.probes))

    def rules(self) -> list[tuple[Path, bool]]:
        """(path, writable) rules ordered from least to most specific.

        Applying them in order (later rules override earlier ones for paths
        they contain) yields: temp dir writable, the state root inside it
        protected, and the session inbox inside that writable again.
        """
        policy = self.resolved()
        rules: dict[Path, bool] = {}
        for path in policy.writable:
            rules[path] = True
        for path in policy.protected:
            rules[path] = False
        if policy.readonly_worktree:
            rules[policy.readonly_worktree] = False
        return sorted(rules.items(), key=lambda item: (len(item[0].parts), str(item[0])))


class Sandbox:
    name = "none"

    def available(self) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def wrap(self, argv: list[str], policy: Policy) -> list[str]:  # pragma: no cover - interface
        raise NotImplementedError

    def self_test(self, policy: Policy) -> dict:
        """Prove that allowed paths are writable and protected paths are not."""
        policy = policy.resolved()
        script = (
            "import json, os, sys\n"
            "res = {}\n"
            "for label, path in json.loads(sys.argv[1]).items():\n"
            "    target = os.path.join(path, '.factory-sandbox-probe')\n"
            "    try:\n"
            "        with open(target, 'w') as fh: fh.write('x')\n"
            "        os.unlink(target)\n"
            "        res[label] = True\n"
            "    except OSError:\n"
            "        res[label] = False\n"
            "print(json.dumps(res))\n"
        )
        import json

        targets = {f"allow:{p}": str(p) for p in policy.writable if p.is_dir()}
        targets.update({f"deny:{p}": str(p) for p in policy.protected if p.is_dir()})
        if policy.readonly_worktree and policy.readonly_worktree.is_dir():
            targets[f"deny:{policy.readonly_worktree}"] = str(policy.readonly_worktree)
        argv = self.wrap([sys.executable, "-I", "-c", script, json.dumps(targets)], policy)
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False, env=session_env())
        try:
            results = json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise Conflict("sandbox_self_test_failed",
                           f"The {self.name} sandbox could not run its self-test: {proc.stderr.strip()[:300]}") from None
        bad = [label for label, ok in results.items() if ok != label.startswith("allow:")]
        if bad:
            raise Conflict("sandbox_self_test_failed",
                           f"The {self.name} sandbox policy is not enforced for: {', '.join(bad)}", failures=bad)
        return results


def _sb_regex(path: Path) -> str:
    import re

    text = str(path)
    if '"' in text or "\\" in text:
        raise Conflict("unsafe_path", f"Unsupported character in sandbox path {text!r}.")
    return re.escape(text).replace("/", "/")


def _sb_quote(path: Path) -> str:
    text = str(path)
    if '"' in text or "\\" in text:
        raise Conflict("unsafe_path", f"Unsupported character in sandbox path {text!r}.")
    return f'"{text}"'


class SeatbeltSandbox(Sandbox):
    name = "seatbelt"

    def available(self) -> bool:
        return sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").exists()

    def profile(self, policy: Policy) -> str:
        # Deny every write, then apply rules from general to specific (Seatbelt
        # uses the last matching rule), so nested allow/deny pairs resolve.
        lines = ["(version 1)", "(allow default)", "(deny file-write*)",
                 '(allow file-write* (subpath "/dev"))']
        for path, writable in policy.rules():
            verb = "allow" if writable else "deny"
            lines.append(f"({verb} file-write* (subpath {_sb_quote(path)}))")
        store = policy.resolved().object_store
        if store is not None:
            # New loose objects only: create the fan-out dir and a tmp_obj file,
            # write/chmod/rename that tmp file, and link its final name. Existing
            # objects, packs, and alternates stay untouchable.
            base = _sb_regex(store)
            lines.append(f'(allow file-write-create (regex #"^{base}/[0-9a-f][0-9a-f]$"))')
            lines.append(f'(allow file-write-create (regex #"^{base}/[0-9a-f][0-9a-f]/[0-9a-f][0-9a-f]*$"))')
            lines.append(f'(allow file-write* (regex #"^{base}/([0-9a-f][0-9a-f]/)?tmp_obj_[A-Za-z0-9]+$"))')
        return "\n".join(lines) + "\n"

    def wrap(self, argv: list[str], policy: Policy) -> list[str]:
        return ["/usr/bin/sandbox-exec", "-p", self.profile(policy), *argv]


class BubblewrapSandbox(Sandbox):
    name = "bubblewrap"

    def __init__(self) -> None:
        self.binary = shutil.which("bwrap")

    def available(self) -> bool:
        if not (sys.platform.startswith("linux") and self.binary):
            return False
        probe = subprocess.run([self.binary, "--ro-bind", "/", "/", "--dev", "/dev", "true"],
                               capture_output=True, timeout=30, check=False)
        return probe.returncode == 0

    def wrap(self, argv: list[str], policy: Policy) -> list[str]:
        # Later mounts shadow earlier ones, so bind general paths first.
        # The root is read-only; separate PID/IPC namespaces hide host
        # processes (no /proc/<pid>/root escape) and --new-session blocks
        # terminal input injection.
        args = [self.binary or "bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc",
                "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
        for path, writable in policy.rules():
            if path.exists():
                args += ["--bind" if writable else "--ro-bind", str(path), str(path)]
        store = policy.resolved().object_store
        if store is not None and store.exists():
            args += ["--bind", str(store), str(store)]
            for sub in ("pack", "info"):
                if (store / sub).exists():
                    args += ["--ro-bind", str(store / sub), str(store / sub)]
        return [*args, "--", *argv]


class NoSandbox(Sandbox):
    """Explicit opt-out for trusted local experiments; its self-test always fails."""

    name = "none"

    def available(self) -> bool:
        return True

    def wrap(self, argv: list[str], policy: Policy) -> list[str]:
        return list(argv)


def default_sandbox() -> Sandbox:
    for candidate in (SeatbeltSandbox(), BubblewrapSandbox()):
        if candidate.available():
            return candidate
    raise Conflict(
        "sandbox_unavailable",
        "No supported OS sandbox found. Factory needs sandbox-exec (macOS) or bubblewrap (Linux, `apt install "
        "bubblewrap`) before it can launch workers.",
    )


def build_policy(*, role: str, worktree: Path, inbox: Path, state_root: Path, main_checkout: Path,
                 git_common_dir: Path | None, worktree_git_dir: Path | None = None, branch: str | None = None,
                 home: Path | None = None) -> Policy:
    writable = [inbox, Path(tempfile.gettempdir())]
    if os.environ.get("TMPDIR"):
        writable.append(Path(os.environ["TMPDIR"]))
    protected = [state_root, main_checkout]
    if home:
        protected.append(home)
    if git_common_dir:
        protected.append(git_common_dir)  # config, hooks, other refs stay read-only
    readonly = None
    if role == "worker":
        writable.append(worktree)
        if git_common_dir:
            # A commit writes objects to the session's private store (inside its
            # inbox), its own branch ref and reflog, and its worktree git dir.
            # Each task branch lives in a private namespace, factory/<task>/work,
            # so only this task's ref directory is writable.
            if branch and branch.startswith("factory/") and branch.endswith("/work"):
                namespace = Path(*branch.split("/")[:-1])
                writable.append(git_common_dir / "refs" / "heads" / namespace)
                writable.append(git_common_dir / "logs" / "refs" / "heads" / namespace)
            if worktree_git_dir:
                writable.append(worktree_git_dir)
    else:
        readonly = worktree
    store = git_common_dir / "objects" if (role == "worker" and git_common_dir) else None
    return Policy(writable=writable, protected=protected, readonly_worktree=readonly, object_store=store)
