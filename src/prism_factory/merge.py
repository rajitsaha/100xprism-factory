"""EXEC-03 merge decision: who merges an approved task PR.

``decide`` is pure. It takes what the gates observed for one approved head and
returns whether Factory may merge that head itself, with every reason it may
not. Hard gates apply in every mode; ``decide`` mode also weighs risk signals
and leaves the merge to a human whenever it is in doubt.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field

MODES = ("human", "auto", "decide")
RISKS = ("low", "medium", "high")
MAX_CHANGED_LINES = 400
MAX_CHANGED_FILES = 10
BLOCKING_SEVERITIES = ("critical", "important", "high", "blocker")

# CI definitions decide whether "CI passed" means anything, so a change to them always goes to a human.
CI_DEFINITION_PATHS = (".github/workflows/*", ".github/actions/*", ".github/workflows/**", ".github/actions/**")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def clean_text(text, *, limit: int = 300) -> str:
    """Untrusted text (file names, reviewer prose) made safe for a PR comment and a terminal line."""
    text = _CONTROL.sub(" ", str(text)).replace("`", "'").replace("@", "@\u200b")
    return text if len(text) <= limit else text[:limit - 1] + "…"


# Paths where a mistake weakens Factory's own safety or the build itself.
SENSITIVE_PATHS = (
    "src/prism_factory/sandbox.py", "src/prism_factory/credentials.py", "src/prism_factory/runner.py",
    "src/prism_factory/sessions.py", "src/prism_factory/gates.py", "src/prism_factory/merge.py",
    "src/prism_factory/plan.py", "src/prism_factory/migrations/*", "*/migrations/*", "migrations/*",
    ".github/*", "pyproject.toml", "setup.py", "setup.cfg", "requirements*.txt", "package.json",
    "package-lock.json", "*.lock", "Dockerfile", "*/Dockerfile",
    "*secret*", "*credential*", "*.pem", "*.key", ".env*",
)


@dataclass(frozen=True)
class ChangedFile:
    path: str
    additions: int = 0
    deletions: int = 0


@dataclass
class Observation:
    """What the gates know about one approved head."""

    mode: str
    mergeable: str | None
    human_changes_requested: bool
    findings: list = field(default_factory=list)
    merge_risk: str | None = None
    merge_reason: str | None = None
    human_review_checks: list = field(default_factory=list)
    files: list = field(default_factory=list)
    planned_paths: list = field(default_factory=list)
    sensitive_extra: list = field(default_factory=list)
    fix_attempts: int = 0
    attempts: int = 1
    ci_checks: int = 0


@dataclass
class Decision:
    outcome: str          # merge | human | wait
    mode: str
    reasons: list
    signals: dict

    def as_detail(self) -> dict:
        return {"outcome": self.outcome, "mode": self.mode, "reasons": list(self.reasons), "signals": self.signals}


def _matches(path: str, patterns) -> bool:
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(path.rsplit("/", 1)[-1], p) for p in patterns)


def _in_plan(path: str, planned) -> bool:
    for p in planned:
        p = p.rstrip("/")
        if path == p or path.startswith(p + "/") or fnmatch.fnmatch(path, p):
            return True
    return False


def _blocking(finding) -> bool:
    severity = finding.get("severity") if isinstance(finding, dict) else None
    return str(severity or "").lower() in BLOCKING_SEVERITIES


def decide(obs: Observation) -> Decision:
    mode = obs.mode if obs.mode in MODES else "human"
    signals: dict = {}
    # GitHub computes mergeability asynchronously: wait rather than decide on a guess.
    if obs.mergeable in (None, "UNKNOWN"):
        return Decision("wait", mode, ["GitHub has not computed mergeability yet"], {"mergeable": obs.mergeable})

    hard: list[str] = []
    if obs.mergeable != "MERGEABLE":
        hard.append(f"GitHub reports the PR as {clean_text(obs.mergeable.lower(), limit=40)}")
    if obs.human_changes_requested:
        hard.append("a human requested changes")
    blocking = [f for f in obs.findings if _blocking(f)]
    if blocking:
        hard.append(f"{len(blocking)} unresolved important review finding(s)")
    if obs.human_review_checks:
        hard.append("acceptance check(s) need an owner's recorded review: "
                    + ", ".join(clean_text(c, limit=64) for c in sorted(obs.human_review_checks)))
    ci_defs = sorted(f.path for f in obs.files if _matches(f.path, CI_DEFINITION_PATHS))
    if ci_defs:
        hard.append("changes CI definitions: " + ", ".join(clean_text(p, limit=80) for p in ci_defs[:5]))
    signals["hard_gates"] = hard

    if mode == "human":
        return Decision("human", mode, ["merge mode is human", *hard], signals)
    if hard:
        return Decision("human", mode, hard, signals)
    if mode == "auto":
        return Decision("merge", mode, [], signals)

    doubts: list[str] = []
    paths = [f.path for f in obs.files]
    sensitive = sorted(p for p in paths if _matches(p, (*SENSITIVE_PATHS, *obs.sensitive_extra)))
    signals["sensitive_paths"] = sensitive
    if sensitive:
        doubts.append("touches sensitive paths: " + ", ".join(clean_text(p, limit=80) for p in sensitive[:5])
                      + (" …" if len(sensitive) > 5 else ""))
    drift = sorted(p for p in paths if obs.planned_paths and not _in_plan(p, obs.planned_paths))
    signals["outside_plan"] = drift
    if not obs.planned_paths:
        doubts.append("the plan lists no paths for this task")
    elif drift:
        doubts.append("changes files outside the planned paths: " + ", ".join(clean_text(p, limit=80) for p in drift[:5]))
    lines = sum(f.additions + f.deletions for f in obs.files)
    signals["changed_lines"], signals["changed_files"] = lines, len(paths)
    if not paths:
        doubts.append("GitHub listed no changed files")
    if lines > MAX_CHANGED_LINES or len(paths) > MAX_CHANGED_FILES:
        doubts.append(f"large change ({len(paths)} files, {lines} lines)")
    signals["findings"] = len(obs.findings)
    if obs.findings:
        doubts.append(f"the reviewer left {len(obs.findings)} finding(s)")
    signals["merge_risk"] = obs.merge_risk
    if obs.merge_risk != "low":
        risk = obs.merge_risk or "no rating"
        reason = f" ({clean_text(obs.merge_reason, limit=200)})" if obs.merge_reason else ""
        doubts.append(f"reviewer merge risk is {clean_text(risk, limit=20)}{reason}")
    signals["fix_attempts"], signals["attempts"] = obs.fix_attempts, obs.attempts
    if obs.fix_attempts or obs.attempts > 1:
        doubts.append(f"needed {obs.fix_attempts} fix attempt(s) over {obs.attempts} attempt(s)")
    signals["ci_checks"] = obs.ci_checks
    if obs.ci_checks == 0:
        doubts.append("no CI check reported on the merge candidate")
    if doubts:
        return Decision("human", mode, doubts, signals)
    return Decision("merge", mode, [], signals)
