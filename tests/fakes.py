"""In-memory fakes for GitHub used across controller tests."""

from __future__ import annotations

import hashlib
import itertools
from dataclasses import replace
from pathlib import Path

from prism_factory.errors import FactoryError
from prism_factory.github import MARKER_RE, CheckRun, Commit, GitHubTimeout, Issue, PullRequest


def fake_sha(*parts: object) -> str:
    return hashlib.sha1(":".join(map(str, parts)).encode()).hexdigest()


class FakeGitHub:
    """Enough of GitHub for plan approval, task PRs, checks, and merges."""

    def __init__(self, repo: str = "github.com/example/checkout", viewer: str = "factory-bot"):
        self.repo = repo
        self.login = viewer
        self.slug = repo.split("/", 1)[1]
        self._numbers = itertools.count(1)
        self.issues: dict[int, Issue] = {}
        self.prs: dict[int, PullRequest] = {}
        self.files: dict[tuple[str, str], str] = {}  # (ref, path) -> content
        self.branches: dict[str, str] = {}  # branch -> sha
        self.branch_files: dict[str, dict[str, str]] = {}
        self.checks: dict[str, list[CheckRun]] = {}
        self.reviews: dict[tuple[int, str], str] = {}
        self.calls: list[tuple] = []
        self.candidates: dict[int, str] = {}
        self.target_commits: dict[str, set[str]] = {}
        self.commits: dict[str, Commit] = {}  # explicit commits; others get a tree derived from their SHA
        self.fail_next: dict[str, Exception] = {}
        self.timeout_after_create: set[str] = set()
        self.changed_files: dict[int, list[tuple[str, int, int]]] = {}
        self.merged_by_factory: list[tuple[int, str]] = []
        self.comments: list[tuple[int, str]] = []
        self.stale_bases: set[int] = set()  # PRs whose test merge GitHub has not rebuilt on the moved target yet

    # helpers
    def _maybe_fail(self, name: str) -> None:
        self.calls.append((name,))
        if name in self.fail_next:
            raise self.fail_next.pop(name)

    def _url(self, kind: str, number: int) -> str:
        return f"https://github.com/{self.slug}/{kind}/{number}"

    def viewer(self) -> str:
        return self.login

    # issues
    def find_issue_by_marker(self, op_key: str) -> Issue | None:
        self._maybe_fail("find_issue_by_marker")
        for issue in self.issues.values():
            if any(m == op_key for m in MARKER_RE.findall(issue.body)):
                return issue
        return None

    def create_issue(self, title: str, body: str, labels=None) -> Issue:
        self._maybe_fail("create_issue")
        number = next(self._numbers)
        issue = Issue(number, title, body, self._url("issues", number), author=self.login)
        self.issues[number] = issue
        if "create_issue" in self.timeout_after_create:
            self.timeout_after_create.discard("create_issue")
            raise GitHubTimeout("gh issue create timed out")
        return issue

    # pull requests
    def get_pr(self, number: int) -> PullRequest:
        self._maybe_fail("get_pr")
        return self.prs[int(number)]

    def find_pr_by_head(self, branch: str) -> PullRequest | None:
        self._maybe_fail("find_pr_by_head")
        for pr in self.prs.values():
            if pr.head_ref == branch:
                return pr
        return None

    def create_pr(self, *, base: str, head: str, title: str, body: str) -> PullRequest:
        self._maybe_fail("create_pr")
        number = next(self._numbers)
        pr = PullRequest(number, "OPEN", base, head, self.branches.get(head, fake_sha(head)), None,
                         self._url("pull", number), self.repo, author=self.login, extra={"title": title, "body": body})
        self.prs[number] = pr
        if "create_pr" in self.timeout_after_create:
            self.timeout_after_create.discard("create_pr")
            raise GitHubTimeout("gh pr create timed out")
        return pr

    def read_file(self, path: str, ref: str) -> str | None:
        self._maybe_fail("read_file")
        return self.files.get((ref, path))

    def publish_file(self, *, root: Path, base: str, branch: str, path: str, content: str, message: str) -> str:
        self._maybe_fail("publish_file")
        sha = fake_sha(branch, path, content)
        self.branches[branch] = sha
        self.branch_files.setdefault(branch, {})[path] = content
        return sha

    def push_branch(self, *, root: Path, sha: str, branch: str) -> None:
        self._maybe_fail("push_branch")
        self.branches[branch] = sha
        for pr in self.prs.values():
            if pr.head_ref == branch and pr.state == "OPEN":
                self.prs[pr.number] = replace(pr, head_sha=sha)

    def check_runs(self, sha: str) -> list[CheckRun]:
        self._maybe_fail("check_runs")
        return list(self.checks.get(sha, []))

    def failed_log(self, run: CheckRun) -> str | None:
        self._maybe_fail("failed_log")
        return getattr(self, "logs", {}).get(run.name)

    def candidate_checks(self, number: int, head_sha: str | None = None):
        self._maybe_fail("candidate_checks")
        pr = self.prs[int(number)]
        if head_sha is not None and pr.head_sha != head_sha:
            return None, []
        candidate = self.candidates.get(pr.number) or fake_sha("candidate", pr.number, pr.head_sha)
        # Like GhCli: runs on the candidate first, then pull_request runs reported on the head.
        return candidate, list(self.checks.get(candidate, [])) + list(self.checks.get(pr.head_sha, []))

    def commit(self, sha: str) -> Commit | None:
        self._maybe_fail("commit")
        return self.commits.get(sha) or Commit(sha, fake_sha("tree", sha), [])

    def candidate(self, number: int) -> str:
        return self.candidate_checks(number)[0]

    def move_base(self, number: int) -> str:
        """Simulate the target branch moving: same head, new merge candidate."""
        pr = self.prs[number]
        self.candidates[number] = fake_sha("candidate", number, pr.head_sha, len(self.calls))
        return self.candidates[number]

    def commit_in_branch(self, sha: str, branch: str) -> bool:
        self._maybe_fail("commit_in_branch")
        return sha in self.target_commits.get(branch, set())

    def push_head(self, number: int, sha: str) -> None:
        """Someone pushes a new head to the PR branch outside Factory."""
        pr = self.prs[number]
        self.branches[pr.head_ref] = sha
        self.prs[number] = replace(pr, head_sha=sha)
        self.candidates.pop(number, None)

    def get_issue(self, number: int):
        self._maybe_fail("get_issue")
        return self.issues.get(int(number))

    def create_deployment(self, *, ref: str, environment: str, description: str,
                          required_contexts: list[str] | None = None) -> dict:
        self._maybe_fail("create_deployment")
        if getattr(self, "refuse_deployments", False):
            from prism_factory.errors import Conflict

            raise Conflict("protected_ci_refused", "required checks have not passed")
        self.deployments = getattr(self, "deployments", [])
        self.deployments.append({"id": len(self.deployments) + 1, "ref": ref, "environment": environment,
                                 "statuses": []})
        return {"id": len(self.deployments), "environment": environment}

    def set_deployment_status(self, deployment_id: int, *, state: str, description: str) -> None:
        self.deployments[deployment_id - 1]["statuses"].append(state)

    def latest_review(self, number: int, head_sha: str) -> str | None:
        self._maybe_fail("latest_review")
        return self.reviews.get((int(number), head_sha))

    def pr_files(self, number: int) -> list[tuple[str, int, int]]:
        self._maybe_fail("pr_files")
        return list(self.changed_files.get(int(number), []))

    def candidate_is_current(self, number: int, candidate_sha: str | None, base: str) -> bool:
        self._maybe_fail("candidate_is_current")
        current = self.candidates.get(int(number)) or fake_sha("candidate", number, self.prs[int(number)].head_sha)
        return bool(candidate_sha) and candidate_sha == current and int(number) not in self.stale_bases

    def merge_pr(self, number: int, *, head_sha: str) -> None:
        self._maybe_fail("merge_pr")
        pr = self.prs[int(number)]
        if pr.state != "OPEN" or pr.head_sha != head_sha:
            raise FactoryError("github_error", "Head branch was modified. Review and try the merge again.")
        self.merged_by_factory.append((int(number), head_sha))
        self.merge(int(number))
        self.prs[int(number)] = replace(self.prs[int(number)], merged_by=self.login)

    def comment_pr(self, number: int, body: str) -> None:
        self._maybe_fail("comment_pr")
        self.comments.append((int(number), body))

    # test controls ("the human")
    def merge(self, number: int, *, base: str | None = None, files: dict[str, str] | None = None,
              merge_sha: str | None = None) -> str:
        pr = self.prs[number]
        sha = merge_sha or fake_sha("merge", number, pr.head_sha)
        # The merge builds what GitHub's current candidate holds (the target as it is now).
        current = self.candidates.get(number) or fake_sha("candidate", number, pr.head_sha)
        self.commits[sha] = Commit(sha, self.commit(current).tree, [current, pr.head_sha])
        contents = dict(self.branch_files.get(pr.head_ref, {}))
        contents.update(files or {})
        for path, content in contents.items():
            self.files[(sha, path)] = content
        self.prs[number] = replace(pr, state="MERGED", merge_commit=sha, base=base or pr.base, merged_by="human")
        self.target_commits.setdefault(base or pr.base, set()).add(sha)
        return sha

    def close(self, number: int) -> None:
        self.prs[number] = replace(self.prs[number], state="CLOSED")

    def set_checks(self, sha: str, *, app: str = "github-actions", started_at: str | None = None,
                   **results: str) -> None:
        import datetime as _dt

        started = started_at or _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="microseconds").replace(
            "+00:00", "Z")
        runs = []
        for name, result in results.items():
            if result in ("queued", "in_progress"):
                runs.append(CheckRun(name, result, None, sha, f"https://ci.example/{name}/{sha[:7]}",
                                     started_at=started, app=app))
            else:
                runs.append(CheckRun(name, "completed", result, sha, f"https://ci.example/{name}/{sha[:7]}",
                                     run_id=fake_sha(name, sha, result, started)[:8], started_at=started, app=app))
        self.checks[sha] = runs

    def set_review(self, number: int, head_sha: str, state: str) -> None:
        self.reviews[(number, head_sha)] = state
