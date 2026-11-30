"""GitHub access through the GitHub CLI with fixed argument vectors.

Factory reads and writes GitHub through the narrow ``GitHub`` protocol so the
controller can be tested against a fake. ``GhCli`` is the real adapter: every
call is an argv list (never a shell string) and free text such as issue bodies
travels on stdin.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .errors import Conflict, FactoryError

MARKER_RE = re.compile(r"<!-- factory:op=([A-Za-z0-9:._/#-]+) -->")


def marker(op_key: str) -> str:
    return f"<!-- factory:op={op_key} -->"


class GitHubTimeout(FactoryError):
    """The outcome of a write is unknown; reconcile by operation key."""

    def __init__(self, message: str):
        super().__init__("github_timeout", message)


@dataclass
class PullRequest:
    number: int
    state: str  # OPEN | CLOSED | MERGED
    base: str
    head_ref: str
    head_sha: str
    merge_commit: str | None
    url: str
    repo: str  # github.com/<owner>/<name>
    merged_by: str | None = None
    review_decision: str | None = None
    mergeable: str | None = None
    extra: dict = field(default_factory=dict)

    @property
    def merged(self) -> bool:
        return self.state == "MERGED" and bool(self.merge_commit)


@dataclass
class Issue:
    number: int
    title: str
    body: str
    url: str
    state: str = "OPEN"


@dataclass
class CheckRun:
    name: str
    status: str  # queued | in_progress | completed
    conclusion: str | None  # success | failure | cancelled | skipped | ...
    head_sha: str
    url: str = ""
    run_id: str | None = None


class GitHub(Protocol):
    def find_issue_by_marker(self, op_key: str) -> Issue | None: ...

    def create_issue(self, title: str, body: str, labels: list[str] | None = None) -> Issue: ...

    def get_pr(self, number: int) -> PullRequest: ...

    def find_pr_by_head(self, branch: str) -> PullRequest | None: ...

    def create_pr(self, *, base: str, head: str, title: str, body: str) -> PullRequest: ...

    def read_file(self, path: str, ref: str) -> str | None: ...

    def publish_file(self, *, root: Path, base: str, branch: str, path: str, content: str, message: str) -> str: ...

    def check_runs(self, sha: str) -> list[CheckRun]: ...

    def latest_review(self, number: int, head_sha: str) -> str | None: ...

    def push_branch(self, *, root: Path, sha: str, branch: str) -> None: ...


def _gh_binary() -> str:
    return os.environ.get("FACTORY_GH_BIN", "gh")


class GhCli:
    """Real adapter backed by the ``gh`` and ``git`` CLIs."""

    def __init__(self, repo_slug: str, *, timeout: float = 60.0):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo_slug):
            raise Conflict("origin_unsupported", f"Unsupported repo slug {repo_slug!r}.")
        self.slug = repo_slug
        self.canonical = f"github.com/{repo_slug.lower()}"
        self.timeout = timeout

    # -------------------------------------------------------------- plumbing

    def _run(self, args: list[str], *, stdin: str | None = None) -> str:
        binary = _gh_binary()
        if not (shutil.which(binary) if os.sep not in binary else os.access(binary, os.X_OK)):
            raise Conflict("gh_missing", "GitHub CLI (gh) is required for GitHub steps. Install it and run `gh auth login`.")
        try:
            proc = subprocess.run([binary, *args], input=stdin, capture_output=True, text=True,
                                  timeout=self.timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise GitHubTimeout(f"gh {args[0]} timed out after {self.timeout}s") from exc
        if proc.returncode != 0:
            raise FactoryError("github_error", f"gh {' '.join(args[:2])} failed: {proc.stderr.strip()[:500]}")
        return proc.stdout

    def _json(self, args: list[str], *, stdin: str | None = None):
        out = self._run(args, stdin=stdin)
        return json.loads(out) if out.strip() else None

    @staticmethod
    def _git(root: Path, *args: str) -> str:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, env=env,
                              timeout=120, check=False, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise FactoryError("git_error", f"git {args[0]} failed: {proc.stderr.strip()[:500]}")
        return proc.stdout.strip()

    # ---------------------------------------------------------------- issues

    def find_issue_by_marker(self, op_key: str) -> Issue | None:
        rows = self._json(["issue", "list", "--repo", self.slug, "--state", "all", "--limit", "100",
                           "--search", f'"factory:op={op_key}" in:body', "--json", "number,title,body,url,state"]) or []
        for row in rows:
            if marker(op_key) in (row.get("body") or ""):
                return Issue(row["number"], row["title"], row["body"], row["url"], row.get("state", "OPEN"))
        return None

    def create_issue(self, title: str, body: str, labels: list[str] | None = None) -> Issue:
        args = ["issue", "create", "--repo", self.slug, "--title", title, "--body-file", "-"]
        for label in labels or []:
            args += ["--label", label]
        url = self._run(args, stdin=body).strip().splitlines()[-1]
        number = int(url.rstrip("/").rsplit("/", 1)[-1])
        return Issue(number, title, body, url)

    # ------------------------------------------------------------------- PRs

    _PR_FIELDS = "number,state,baseRefName,headRefName,headRefOid,mergeCommit,url,mergedBy,reviewDecision,mergeable"

    def _pr(self, row: dict) -> PullRequest:
        url = row["url"]
        match = re.match(r"https://github\.com/([^/]+)/([^/]+)/pull/\d+", url)
        repo = f"github.com/{match.group(1).lower()}/{match.group(2).lower()}" if match else ""
        merge = (row.get("mergeCommit") or {}).get("oid")
        merged_by = (row.get("mergedBy") or {}).get("login")
        return PullRequest(row["number"], row["state"], row["baseRefName"], row["headRefName"], row["headRefOid"],
                           merge, url, repo, merged_by, row.get("reviewDecision"), row.get("mergeable"))

    def get_pr(self, number: int) -> PullRequest:
        return self._pr(self._json(["pr", "view", str(int(number)), "--repo", self.slug, "--json", self._PR_FIELDS]))

    def find_pr_by_head(self, branch: str) -> PullRequest | None:
        rows = self._json(["pr", "list", "--repo", self.slug, "--state", "all", "--head", branch,
                           "--json", self._PR_FIELDS]) or []
        return self._pr(rows[0]) if rows else None

    def create_pr(self, *, base: str, head: str, title: str, body: str) -> PullRequest:
        url = self._run(["pr", "create", "--repo", self.slug, "--base", base, "--head", head, "--title", title,
                         "--body-file", "-"], stdin=body).strip().splitlines()[-1]
        return self.get_pr(int(url.rstrip("/").rsplit("/", 1)[-1]))

    def read_file(self, path: str, ref: str) -> str | None:
        try:
            return self._run(["api", "-H", "Accept: application/vnd.github.raw+json",
                              f"repos/{self.slug}/contents/{path}?ref={ref}"])
        except FactoryError as exc:
            if "404" in exc.message or "Not Found" in exc.message:
                return None
            raise

    def latest_review(self, number: int, head_sha: str) -> str | None:
        """State of the latest review submitted for exactly ``head_sha``."""
        reviews = self._json(["api", f"repos/{self.slug}/pulls/{int(number)}/reviews"]) or []
        states = [r["state"] for r in reviews if r.get("commit_id") == head_sha and r.get("state") != "COMMENTED"]
        return states[-1] if states else None

    def check_runs(self, sha: str) -> list[CheckRun]:
        data = self._json(["api", f"repos/{self.slug}/commits/{sha}/check-runs?per_page=100"]) or {}
        return [CheckRun(r["name"], r["status"], r.get("conclusion"), r["head_sha"], r.get("html_url", ""),
                         str(r.get("id"))) for r in data.get("check_runs", [])]

    # ------------------------------------------------------------- git writes

    def publish_file(self, *, root: Path, base: str, branch: str, path: str, content: str, message: str) -> str:
        """Commit ``content`` at ``path`` on top of ``origin/<base>`` and push ``branch``.

        Uses a temporary detached worktree so the operator's checkout is never touched.
        """
        self._git(root, "fetch", "--quiet", "origin", f"refs/heads/{base}")
        tmp = Path(tempfile.mkdtemp(prefix="factory-publish-"))
        work = tmp / "wt"
        self._git(root, "worktree", "add", "--quiet", "--detach", str(work), "FETCH_HEAD")
        try:
            target = work / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            self._git(work, "add", "--", path)
            self._git(work, "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", message)
            sha = self._git(work, "rev-parse", "HEAD")
            self._git(work, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
            return sha
        finally:
            self._git(root, "worktree", "remove", "--force", str(work))
            shutil.rmtree(tmp, ignore_errors=True)

    def push_branch(self, *, root: Path, sha: str, branch: str) -> None:
        self._git(root, "push", "--quiet", "origin", f"{sha}:refs/heads/{branch}")
