"""What a directory shipped in a date range, to read next to what it cost (``prism-ledger value``).

Uses git history, or file modification times for a directory that is not a git repository.
Everything is read locally; nothing is stored.
"""

from __future__ import annotations

import os
import re
import subprocess
import time

from .scanner.value import _SKIP_DIRS, project_label_for_path

# A squash merge ends "Title (#42)". The parentheses matter: "fix: resolve #100" is an issue reference.
_SQUASH_PR = re.compile(r"\(#(\d+)\)")
_MERGE_PR = re.compile(r"#(\d+)")


def _git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=30, check=True).stdout


def _window(since: str | None, until: str | None) -> list[str]:
    return ([f"--since={since} 00:00:00"] if since else []) + ([f"--until={until} 23:59:59"] if until else [])


def git_value(repo: str, since: str | None = None, until: str | None = None) -> dict | None:
    """Commits, merged PRs, releases and changed lines; None when ``repo`` is not a readable git work tree."""
    window = _window(since, until)
    try:
        _git(repo, "rev-parse", "--is-inside-work-tree")
        if not _git(repo, "rev-list", "-n", "1", "--all").strip():
            return {"commits": 0, "prs": 0, "files": 0, "insertions": 0, "deletions": 0, "subjects": [], "releases": []}
        subjects = [s for s in _git(repo, "log", "--no-merges", "--pretty=%s", *window).splitlines() if s]
        merges = _git(repo, "log", "--merges", "--pretty=%s", *window).splitlines()
        numstat = _git(repo, "log", "--no-merges", "--numstat", "--pretty=format:", *window).splitlines()
        tags = _git(repo, "for-each-ref", "refs/tags", "--sort=-creatordate",
                    "--format=%(creatordate:short) %(refname:short)").splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    prs = {m.group(1) for s in subjects if (m := _SQUASH_PR.search(s))}
    prs |= {m.group(1) for s in merges if (m := _MERGE_PR.search(s))}
    files, insertions, deletions = set(), 0, 0
    for line in numstat:
        parts = line.split("\t")
        if len(parts) == 3:  # binary files show "-" instead of counts
            insertions += int(parts[0]) if parts[0].isdigit() else 0
            deletions += int(parts[1]) if parts[1].isdigit() else 0
            files.add(parts[2])
    dated = (line.partition(" ") for line in tags)
    releases = [name for day, _, name in dated if name and (not since or day >= since) and (not until or day <= until)]
    return {"commits": len(subjects), "prs": len(prs), "files": len(files), "insertions": insertions,
            "deletions": deletions, "subjects": subjects[:5], "releases": releases}


def files_touched(directory: str, since: str | None = None, until: str | None = None) -> int:
    """Files last modified in the range: an estimate for directories without git."""
    low = time.mktime(time.strptime(f"{since} 00:00:00", "%Y-%m-%d %H:%M:%S")) if since else None
    high = time.mktime(time.strptime(f"{until} 23:59:59", "%Y-%m-%d %H:%M:%S")) if until else None
    count = 0
    for folder, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        for name in files:
            try:
                modified = os.stat(os.path.join(folder, name)).st_mtime
            except OSError:
                continue
            count += (low is None or modified >= low) and (high is None or modified <= high)
    return count


def report(directory: str, since: str | None = None, until: str | None = None) -> dict:
    path = os.path.abspath(os.path.expanduser(directory))
    if not os.path.isdir(path):
        raise ValueError(f"not a directory: {path}")
    for day in (since, until):
        if day:
            try:
                time.strptime(day, "%Y-%m-%d")
            except ValueError:
                raise ValueError(f"not a date (use YYYY-MM-DD): {day}") from None
    out = {"directory": path, "label": project_label_for_path(path), "since": since, "until": until}
    found = git_value(path, since, until)
    if found is not None:
        return {**out, "kind": "git", **found}
    return {**out, "kind": "files", "files_touched": files_touched(path, since, until)}


def text(r: dict) -> str:
    lines = [f"What shipped in {r['label']}"]
    if r["kind"] == "git":
        lines.append(f"  {r['commits']} commits, {r['prs']} merged PRs, {len(r['releases'])} releases, "
                     f"{r['files']} files (+{r['insertions']}/-{r['deletions']})")
        lines += [f"  - {s}" for s in r["subjects"]]
    else:
        lines.append(f"  {r['files_touched']} files modified (not a git repository, so this is an estimate)")
    return "\n".join(lines)
