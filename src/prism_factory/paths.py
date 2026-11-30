"""Filesystem locations owned by Factory.

The state root holds controller databases and inboxes, always outside any Git
checkout. The lock directory is fixed under ``~/.local/state`` so changing
``$XDG_STATE_HOME`` cannot create a second lock for the same repo.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

APP = "100xprism-factory"


def home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def state_root() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else home() / ".local" / "state"
    return base / APP


def lock_dir() -> Path:
    """Per-user lock directory that ignores ``$XDG_STATE_HOME`` by design."""
    return home() / ".local" / "state" / APP / "locks"


def claude_config_dir() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override) if override else home() / ".claude"


def installed_skill_dir() -> Path:
    return claude_config_dir() / "skills" / "factory"


def checkout_key(checkout: Path) -> str:
    """Stable key derived from the canonical checkout path."""
    canonical = str(Path(checkout).resolve())
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", Path(canonical).name).strip("-") or "checkout"
    return f"{slug}-{digest}"


def dev_state_dir(checkout: Path) -> Path:
    return state_root() / "dev" / checkout_key(checkout)


def default_database_path() -> Path:
    return state_root() / "factory.sqlite3"


def is_within(path: Path, parent: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False
