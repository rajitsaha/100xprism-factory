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
from urllib.parse import quote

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
    author: str | None = None
    cross_repository: bool = False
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
    author: str | None = None


@dataclass
class CheckRun:
    name: str
    status: str  # queued | in_progress | completed
    conclusion: str | None  # success | failure | cancelled | skipped | ...
    head_sha: str
    url: str = ""
    run_id: str | None = None
    started_at: str | None = None  # ISO-8601 UTC
    app: str | None = None         # producing GitHub App slug, e.g. github-actions


@dataclass
class Commit:
    sha: str
    tree: str
    parents: list[str] = field(default_factory=list)


class GitHub(Protocol):
    def viewer(self) -> str: ...

    def find_issue_by_marker(self, op_key: str) -> Issue | None: ...

    def create_issue(self, title: str, body: str, labels: list[str] | None = None) -> Issue: ...

    def get_pr(self, number: int) -> PullRequest: ...

    def find_pr_by_head(self, branch: str) -> PullRequest | None: ...

    def create_pr(self, *, base: str, head: str, title: str, body: str) -> PullRequest: ...

    def read_file(self, path: str, ref: str) -> str | None: ...

    def publish_file(self, *, root: Path, base: str, branch: str, path: str, content: str, message: str) -> str: ...

    def push_branch(self, *, root: Path, sha: str, branch: str) -> None: ...

    def check_runs(self, sha: str) -> list[CheckRun]: ...

    def get_issue(self, number: int) -> Issue | None: ...

    def create_deployment(self, *, ref: str, environment: str, description: str,
                          required_contexts: list[str] | None = None) -> dict: ...

    def set_deployment_status(self, deployment_id: int, *, state: str, description: str) -> None: ...

    def candidate_checks(self, number: int, head_sha: str | None = None) -> tuple[str | None, list[CheckRun]]: ...

    def commit(self, sha: str) -> Commit | None: ...

    def commit_in_branch(self, sha: str, branch: str) -> bool: ...

    def latest_review(self, number: int, head_sha: str) -> str | None: ...

    def pr_files(self, number: int) -> list[tuple[str, int, int]]: ...

    def candidate_is_current(self, number: int, candidate_sha: str | None, base: str) -> bool: ...

    def merge_pr(self, number: int, *, head_sha: str) -> None: ...

    def comment_pr(self, number: int, body: str) -> None: ...


_SAFE_PATH = re.compile(r"^(?!/)(?!.*(?:^|/)\.\.?(?:/|$))[A-Za-z0-9._/-]+$")


def validate_repo_path(path: str) -> str:
    """Reject absolute, traversing, or unusual repo-relative paths."""
    if not _SAFE_PATH.match(path) or "//" in path or path.endswith("/") or path.startswith(".git/") or path == ".git":
        raise Conflict("unsafe_path", f"Refusing to publish to {path!r}.")
    return path


def _gh_binary() -> str:
    return os.environ.get("FACTORY_GH_BIN", "gh")


_LOG_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z ")


def log_excerpt(text: str, *, lines: int = 120, chars: int = 12000) -> str:
    """The part of a CI job log a fix needs: the lines that lead up to its last error."""
    rows = [_LOG_TIMESTAMP.sub("", row.rstrip()) for row in text.splitlines()]
    errors = [i for i, row in enumerate(rows) if row.startswith("##[error]")]
    if errors:
        rows = rows[:errors[-1] + 1]
    excerpt = "\n".join(rows[-lines:])
    return excerpt[-chars:]


class GhCli:
    """Real adapter backed by the ``gh`` and ``git`` CLIs."""

    def __init__(self, repo_slug: str, *, timeout: float = 60.0):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo_slug):
            raise Conflict("origin_unsupported", f"Unsupported repo slug {repo_slug!r}.")
        self.slug = repo_slug
        self.canonical = f"github.com/{repo_slug.lower()}"
        self.timeout = timeout
        self._viewer: str | None = None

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
    def _git(root: Path, *args: str, env: dict | None = None) -> str:
        full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, env=full_env,
                              timeout=120, check=False, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            raise FactoryError("git_error", f"git {args[0]} failed: {proc.stderr.strip()[:500]}")
        return proc.stdout.strip()

    @staticmethod
    def _git_input(root: Path, data: str, *args: str) -> str:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        proc = subprocess.run(["git", "-C", str(root), *args], input=data, capture_output=True, text=True, env=env,
                              timeout=120, check=False)
        if proc.returncode != 0:
            raise FactoryError("git_error", f"git {args[0]} failed: {proc.stderr.strip()[:500]}")
        return proc.stdout.strip()

    def viewer(self) -> str:
        """Login of the authenticated GitHub identity Factory writes as."""
        if self._viewer is None:
            login = self._run(["api", "user", "--jq", ".login"]).strip()
            if not login:
                raise Conflict("gh_unauthenticated", "gh is not authenticated; run `gh auth login`.")
            self._viewer = login
        return self._viewer

    # ---------------------------------------------------------------- issues

    def find_issue_by_marker(self, op_key: str) -> Issue | None:
        rows = self._json(["issue", "list", "--repo", self.slug, "--state", "all", "--limit", "100",
                           "--search", f'"factory:op={op_key}" in:body', "--json", "number,title,body,url,state,author"]) or []
        for row in rows:
            if marker(op_key) in (row.get("body") or ""):
                return Issue(row["number"], row["title"], row["body"], row["url"], row.get("state", "OPEN"),
                             (row.get("author") or {}).get("login"))
        return None

    def create_issue(self, title: str, body: str, labels: list[str] | None = None) -> Issue:
        args = ["issue", "create", "--repo", self.slug, "--title", title, "--body-file", "-"]
        for label in labels or []:
            args += ["--label", label]
        url = self._run(args, stdin=body).strip().splitlines()[-1]
        number = int(url.rstrip("/").rsplit("/", 1)[-1])
        return Issue(number, title, body, url, author=self.viewer())

    # ------------------------------------------------------------------- PRs

    _PR_FIELDS = ("number,state,baseRefName,headRefName,headRefOid,mergeCommit,url,mergedBy,reviewDecision,"
                  "mergeable,author,isCrossRepository")

    def _pr(self, row: dict) -> PullRequest:
        url = row["url"]
        match = re.match(r"https://github\.com/([^/]+)/([^/]+)/pull/\d+", url)
        repo = f"github.com/{match.group(1).lower()}/{match.group(2).lower()}" if match else ""
        merge = (row.get("mergeCommit") or {}).get("oid")
        merged_by = (row.get("mergedBy") or {}).get("login")
        return PullRequest(row["number"], row["state"], row["baseRefName"], row["headRefName"], row["headRefOid"],
                           merge, url, repo, merged_by, row.get("reviewDecision"), row.get("mergeable"),
                           (row.get("author") or {}).get("login"), bool(row.get("isCrossRepository")))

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

    def pr_files(self, number: int) -> list[tuple[str, int, int]]:
        """Each changed path of the PR as ``(path, additions, deletions)``; a rename lists both paths."""
        pages = self._json(["api", "--paginate", "--slurp", f"repos/{self.slug}/pulls/{int(number)}/files?per_page=100"])
        rows = [r for page in pages or [] for r in (page if isinstance(page, list) else [page])]
        files = []
        for r in rows:
            files.append((r["filename"], int(r.get("additions") or 0), int(r.get("deletions") or 0)))
            if r.get("previous_filename"):  # a rename also changes its old path (e.g. moving a workflow away)
                files.append((r["previous_filename"], 0, 0))
        return files

    def candidate_is_current(self, number: int, candidate_sha: str | None, base: str) -> bool:
        """True when ``candidate_sha`` is still GitHub's test merge and was built on ``base``'s current tip."""
        if not candidate_sha:
            return False
        data = self._json(["api", f"repos/{self.slug}/pulls/{int(number)}"]) or {}
        if data.get("merge_commit_sha") != candidate_sha:
            return False
        tip = ((self._json(["api", f"repos/{self.slug}/branches/{quote(base, safe='')}"]) or {}).get("commit")
               or {}).get("sha")
        commit = self.commit(candidate_sha)
        return bool(tip and commit and commit.parents and commit.parents[0] == tip)

    def merge_pr(self, number: int, *, head_sha: str) -> None:
        """Squash-merge exactly ``head_sha``; ``--admin`` bypasses branch protection's review requirement."""
        if not re.fullmatch(r"[0-9a-f]{40}", head_sha):
            raise Conflict("invalid_sha", f"Refusing to merge an invalid head {head_sha!r}.")
        self._run(["pr", "merge", str(int(number)), "--repo", self.slug, "--squash", "--admin",
                   "--match-head-commit", head_sha])

    def comment_pr(self, number: int, body: str) -> None:
        self._run(["pr", "comment", str(int(number)), "--repo", self.slug, "--body-file", "-"], stdin=body)

    def check_runs(self, sha: str) -> list[CheckRun]:
        data = self._json(["api", f"repos/{self.slug}/commits/{sha}/check-runs?per_page=100"]) or {}
        return [CheckRun(r["name"], r["status"], r.get("conclusion"), r["head_sha"], r.get("html_url", ""),
                         str(r.get("id")), r.get("started_at"), (r.get("app") or {}).get("slug"))
                for r in data.get("check_runs", [])]

    def failed_log(self, run: CheckRun) -> str | None:
        """The end of a failed GitHub Actions job's log, or None when there is none to read.

        A worker session has no GitHub credentials, so the controller fetches the log and
        puts it in the fix brief. For Actions the check run ID is the job ID.
        """
        if run.app not in (None, "github-actions") or not (run.run_id or "").isdigit():
            return None
        try:
            text = self._run(["api", f"repos/{self.slug}/actions/jobs/{run.run_id}/logs"])
        except FactoryError:
            return None  # expired, not an Actions job, or unreachable: the brief still names the check
        return log_excerpt(text) or None

    def candidate_checks(self, number: int, head_sha: str | None = None) -> tuple[str | None, list[CheckRun]]:
        """The PR's current merge candidate and the checks that can be evidence for it.

        GitHub computes a test merge commit (``merge_commit_sha``) for an open
        PR. It is computed asynchronously, so a candidate is returned only when
        it is a merge of the expected head (``head_sha``, the head the caller
        observed); otherwise ``(None, [])`` and CI stays pending.

        Runs reported on the candidate SHA itself (merge-queue / candidate
        workflows) come first and are bound exactly. Actions ``pull_request``
        runs build the candidate but report on the PR head; those are returned
        too and the gate accepts them only by the candidate's observation time.
        """
        data = self._json(["api", f"repos/{self.slug}/pulls/{int(number)}"]) or {}
        candidate = data.get("merge_commit_sha")
        head = (data.get("head") or {}).get("sha")
        if not candidate or not head or (head_sha is not None and head != head_sha):
            return None, []
        commit = self.commit(candidate)
        if commit is None or head not in commit.parents[1:]:
            return None, []  # a stale test merge of an earlier head
        runs = self.check_runs(candidate)
        seen = {r.run_id for r in runs}
        runs += [r for r in self.check_runs(head) if r.run_id not in seen]
        return candidate, runs

    def commit(self, sha: str) -> Commit | None:
        """Tree and parents of a commit (None if GitHub does not know it)."""
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha or ""):
            return None
        try:
            data = self._json(["api", f"repos/{self.slug}/git/commits/{sha}"]) or {}
        except FactoryError as exc:
            if "404" in exc.message or "Not Found" in exc.message or "422" in exc.message:
                return None
            raise
        tree = (data.get("tree") or {}).get("sha")
        if not tree:
            return None
        return Commit(data.get("sha") or sha, tree, [p["sha"] for p in data.get("parents") or []])

    def commit_in_branch(self, sha: str, branch: str) -> bool:
        data = self._json(["api", f"repos/{self.slug}/compare/{branch}...{sha}"]) or {}
        return data.get("status") in ("behind", "identical")

    def get_issue(self, number: int) -> Issue | None:
        try:
            row = self._json(["issue", "view", str(int(number)), "--repo", self.slug, "--json",
                              "number,title,body,url,state,author"])
        except FactoryError as exc:
            if "Could not resolve" in exc.message or "not found" in exc.message.lower():
                return None
            raise
        return Issue(row["number"], row["title"], row["body"], row["url"], row.get("state", "OPEN"),
                     (row.get("author") or {}).get("login"))

    def create_deployment(self, *, ref: str, environment: str, description: str,
                          required_contexts: list[str] | None = None) -> dict:
        """Register a deployment. GitHub refuses it (409) unless the required checks passed on ``ref``.

        With ``required_contexts`` the checks are named explicitly (this works without branch
        protection); otherwise GitHub uses the branch's required status checks.
        """
        args = ["api", f"repos/{self.slug}/deployments", "--method", "POST", "-f", f"ref={ref}",
                "-f", f"environment={environment}", "-f", f"description={description[:140]}",
                "-F", "auto_merge=false", "-F", "production_environment=false", "-F", "transient_environment=false"]
        for context in required_contexts or []:
            args += ["-f", f"required_contexts[]={context}"]
        try:
            return self._json(args) or {}
        except FactoryError as exc:
            if "409" in exc.message or "Conflict" in exc.message:
                raise Conflict("protected_ci_refused", f"GitHub refused the {environment} deployment of {ref[:12]}: "
                               "its required status checks have not passed.") from exc
            raise

    def set_deployment_status(self, deployment_id: int, *, state: str, description: str) -> None:
        self._json(["api", f"repos/{self.slug}/deployments/{int(deployment_id)}/statuses", "--method", "POST",
                    "-f", f"state={state}", "-f", f"description={description[:140]}"])

    # ------------------------------------------------------------- git writes

    def publish_file(self, *, root: Path, base: str, branch: str, path: str, content: str, message: str) -> str:
        """Commit ``content`` at ``path`` on top of ``origin/<base>`` and push ``branch``.

        Built entirely with Git plumbing (blob, temporary index, tree, commit),
        so nothing is written to any working tree and no symlink is followed.
        """
        validate_repo_path(path)
        self._git(root, "fetch", "--quiet", "origin", f"refs/heads/{base}")
        parent = self._git(root, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
        blob = self._git_input(root, content, "hash-object", "-w", "--stdin")
        fd, index = tempfile.mkstemp(prefix="factory-index-")
        os.close(fd)
        os.unlink(index)
        try:
            env = {"GIT_INDEX_FILE": index}
            self._git(root, "read-tree", parent, env=env)
            self._git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
            tree = self._git(root, "write-tree", env=env)
        finally:
            if os.path.exists(index):
                os.unlink(index)
        sha = self._git_input(root, message + "\n", "-c", "user.name=100xPrism Factory",
                              "-c", "user.email=factory@users.noreply.github.com", "commit-tree", tree, "-p", parent,
                              "-F", "-")
        self._git(root, "push", "--quiet", "origin", f"{sha}:refs/heads/{branch}")
        return sha

    def push_branch(self, *, root: Path, sha: str, branch: str) -> None:
        self._git(root, "push", "--quiet", "origin", f"{sha}:refs/heads/{branch}")
