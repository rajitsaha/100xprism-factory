"""Worker/reviewer handoff files: create-only atomic publish and validation.

A session publishes ``<worktree-name>.handoff.json`` into its own inbox. The
file is written to a temp file and hard-linked into place, so readers never see
a partial document and an existing handoff is never replaced. Re-publishing
identical bytes is idempotent; different bytes are a conflict and the first
submission wins.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from .errors import Conflict, InvalidInput

WORKER_RESULTS = ("success", "failed", "blocked")
REVIEWER_RESULTS = ("approve", "changes_requested")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def publish(inbox: Path, name: str, data: bytes, *, suffix: str = ".handoff.json") -> str:
    """Create ``<inbox>/<name><suffix>`` atomically. Returns 'created' or 'identical'."""
    if not _NAME.match(name):
        raise InvalidInput("invalid_handoff_name", f"Unsupported worktree name {name!r}.")
    inbox = Path(inbox)
    final = inbox / f"{name}{suffix}"
    tmp = inbox / f".{name}{suffix}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, final)
            return "created"
        except FileExistsError:
            existing = final.read_bytes()
            if existing == data:
                return "identical"
            raise Conflict("handoff_conflict", f"{final} already holds a different handoff; the first one stands.")
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def replace_checkpoint(inbox: Path, name: str, data: bytes) -> None:
    """Checkpoints are cumulative snapshots and may be replaced atomically."""
    if not _NAME.match(name):
        raise InvalidInput("invalid_handoff_name", f"Unsupported worktree name {name!r}.")
    final = Path(inbox) / f"{name}.checkpoint.json"
    tmp = Path(inbox) / f".{name}.checkpoint.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, final)


def parse(data: bytes, *, role: str) -> dict:
    """Validate a handoff document's shape (identity checks happen in the runner)."""
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise InvalidInput("invalid_handoff", f"Handoff is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise InvalidInput("invalid_handoff", "Handoff must be a JSON object.")
    problems = []
    for key in ("invocation_id", "worktree", "summary", "next_action"):
        if not isinstance(doc.get(key), str) or not doc[key].strip():
            problems.append(f"{key} must be a non-empty string")
    if not isinstance(doc.get("attempt_id"), int):
        problems.append("attempt_id must be an integer")
    allowed = WORKER_RESULTS if role == "worker" else REVIEWER_RESULTS
    if doc.get("result") not in allowed:
        problems.append(f"result must be one of {', '.join(allowed)}")
    sha = doc.get("sha")
    if role == "worker" and doc.get("result") == "success" and not (isinstance(sha, str) and _SHA.match(sha)):
        problems.append("sha must be the 40-character commit SHA for a successful worker handoff")
    if sha is not None and not (isinstance(sha, str) and _SHA.match(sha)):
        problems.append("sha must be a 40-character hex commit SHA")
    for key in ("blockers", "checks", "findings"):
        if key in doc and not isinstance(doc[key], list):
            problems.append(f"{key} must be a list")
    if doc.get("merge_risk") is not None and doc["merge_risk"] not in ("low", "medium", "high"):
        problems.append("merge_risk must be low, medium, or high")
    if doc.get("merge_reason") is not None and not (isinstance(doc["merge_reason"], str)
                                                     and len(doc["merge_reason"]) <= 500):
        problems.append("merge_reason must be a string of at most 500 characters")
    if "usage" in doc and not isinstance(doc["usage"], dict):
        problems.append("usage must be an object")
    if problems:
        raise InvalidInput("invalid_handoff", "; ".join(problems), problems=problems)
    return doc


def _bind_identity(data: bytes, name: str) -> bytes:
    """Fill missing identity fields from this session's environment and refuse wrong ones.

    The handoff file is create-only, so a wrong identity must be caught before
    it is written, while the session can still correct it.
    """
    doc = json.loads(data.decode("utf-8"))
    if not isinstance(doc, dict):
        return data  # parse() reports the shape problem
    expected: dict = {"worktree": name}
    if os.environ.get("FACTORY_INVOCATION_ID"):
        expected["invocation_id"] = os.environ["FACTORY_INVOCATION_ID"]
    if (os.environ.get("FACTORY_ATTEMPT_ID") or "").isdigit():
        expected["attempt_id"] = int(os.environ["FACTORY_ATTEMPT_ID"])
    wrong = [f"{key} must be {value!r}, not {doc[key]!r}" for key, value in expected.items()
             if key in doc and doc[key] != value]
    if wrong:
        raise InvalidInput("handoff_identity_mismatch", "; ".join(wrong) + ". Omit these fields or copy them exactly.")
    missing = {key: value for key, value in expected.items() if key not in doc}
    if not missing:
        return data
    return json.dumps({**doc, **missing}).encode("utf-8")


def main(argv: list[str] | None = None) -> int:
    """Session-side helper: ``python3 -m prism_factory.handoff publish|checkpoint < doc.json``.

    The inbox, worktree name, and role come from the environment the runner
    set for this invocation, so a session can only target its own inbox path.
    """
    import sys

    args = sys.argv[1:] if argv is None else argv
    command = args[0] if args else ""
    try:
        inbox = Path(os.environ["FACTORY_INBOX"])
        name = os.environ["FACTORY_WORKTREE_NAME"]
    except KeyError as exc:
        sys.stderr.write(f"handoff: {exc.args[0]} is not set; run this from a Factory session.\n")
        return 2
    data = sys.stdin.buffer.read()
    try:
        if command == "publish":
            data = _bind_identity(data, name)
            parse(data, role=os.environ.get("FACTORY_ROLE", "worker"))
            outcome = publish(inbox, name, data)
        elif command == "checkpoint":
            json.loads(data.decode("utf-8"))
            replace_checkpoint(inbox, name, data)
            outcome = "replaced"
        else:
            sys.stderr.write("usage: python3 -m prism_factory.handoff publish|checkpoint < doc.json\n")
            return 2
    except (InvalidInput, Conflict, ValueError, OSError) as exc:
        sys.stderr.write(f"handoff: {getattr(exc, 'message', exc)}\n")
        return 3
    sys.stdout.write(json.dumps({"status": "ok", "outcome": outcome}) + "\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
