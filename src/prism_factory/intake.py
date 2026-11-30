"""Classify ``/factory`` input and resolve it against a repo-scoped lookup.

An ID occupies the whole (outer-trimmed) input and matches the ASCII,
case-insensitive pattern ``^(EPIC|TASK)-[1-9][0-9]*$``. A lone token with a
reserved prefix that fails the pattern is ``invalid_input``; a valid ID
followed by more text is ``ambiguous_input``. Everything else is feature text,
preserved byte-for-byte. No error path creates a draft or launches a worker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from .errors import FactoryError, InvalidInput, NotFound

ID_PATTERN = re.compile(r"^(EPIC|TASK)-[1-9][0-9]*$", re.IGNORECASE | re.ASCII)
RESERVED_PREFIX = re.compile(r"^(EPIC|TASK)", re.IGNORECASE | re.ASCII)

FEATURE = "feature"
EPIC = "epic"
TASK = "task"


@dataclass(frozen=True)
class Classification:
    intent: str  # feature | epic | task
    item_id: str | None
    text: str


def classify_input(text: str) -> Classification:
    stripped = text.strip()
    if not stripped:
        raise InvalidInput("invalid_input", "Enter a feature description, an EPIC-<n> ID, or a TASK-<n> ID.")
    tokens = stripped.split()
    first = tokens[0]
    first_is_id = first.isascii() and ID_PATTERN.match(first) is not None
    if len(tokens) == 1:
        if first_is_id:
            item = first.upper()
            return Classification(EPIC if item.startswith("EPIC-") else TASK, item, text)
        if RESERVED_PREFIX.match(first):
            raise InvalidInput(
                "invalid_input",
                f"{first!r} is not a valid ID. Use EPIC-<n> or TASK-<n> with a positive number, or describe the feature.",
                token=first,
            )
        return Classification(FEATURE, None, text)
    if first_is_id:
        raise InvalidInput(
            "ambiguous_input",
            f"{first.upper()} is followed by more text. Enter the ID by itself, or restate the feature request.",
            token=first.upper(),
        )
    return Classification(FEATURE, None, text)


class Lookup(Protocol):
    """Repo-scoped item lookup. T03 backs this with the SQLite store."""

    def repo_known(self, repo: str) -> bool: ...

    def get_epic(self, repo: str, epic_id: str) -> dict | None: ...

    def get_task(self, repo: str, task_id: str) -> dict | None: ...


class EmptyLookup:
    """A lookup with no saved items (no database yet)."""

    def repo_known(self, repo: str) -> bool:
        return False

    def get_epic(self, repo: str, epic_id: str) -> dict | None:
        return None

    def get_task(self, repo: str, task_id: str) -> dict | None:
        return None


def resolve(classification: Classification, repo: str, lookup: Lookup) -> dict:
    """Return intake result fields. Raises on a missing item or lookup failure."""
    if classification.intent == FEATURE:
        known = _call(lookup.repo_known, repo)
        return {
            "code": "intake_required",
            "intent": FEATURE,
            "epic_id": None,
            "task_id": None,
            "repo_confirmation_required": not known,
            "next_action": "draft_plan" if known else "confirm_repo_then_draft_plan",
        }
    item_id = classification.item_id
    if classification.intent == EPIC:
        item = _call(lookup.get_epic, repo, item_id)
        if item is None:
            raise NotFound("not_found", f"{item_id} does not exist in {repo}. Check the ID or the repo.", item_id=item_id)
        return {
            "code": "epic_found",
            "intent": EPIC,
            "epic_id": item_id,
            "task_id": None,
            "item": item,
            "next_action": item.get("next_action", "review_plan"),
        }
    item = _call(lookup.get_task, repo, item_id)
    if item is None:
        raise NotFound("not_found", f"{item_id} does not exist in {repo}. Check the ID or the repo.", item_id=item_id)
    return {
        "code": "task_found",
        "intent": TASK,
        "epic_id": item.get("epic_id"),
        "task_id": item_id,
        "item": item,
        "next_action": item.get("next_action", "await_plan_approval"),
    }


def _call(fn, *args):
    try:
        return fn(*args)
    except FactoryError:
        raise
    except Exception as exc:  # a failed lookup must never fall back to a feature request
        raise FactoryError("lookup_failed", f"Could not read Factory state: {exc}") from exc
