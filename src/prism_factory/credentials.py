"""Carry the operator's Claude Code subscription login into worker sessions.

Each session runs with a private ``CLAUDE_CONFIG_DIR`` (so it can never edit
the operator's ``~/.claude``). To authenticate it with the operator's Claude
Code subscription, Factory reads the operator's existing login (the macOS
Keychain item ``Claude Code-credentials``, or ``.credentials.json`` in the
Claude config directory) and writes a session copy that holds **only the
access token** — never the refresh token, so a session cannot rotate the
operator's login. The copy is 0600, lives in the session inbox, and is
deleted on every launch outcome: when setup or the launcher fails, before the
session's exit is recorded as confirmed, and by restart recovery for any copy
a crash left behind. A token that would expire
during the session is refused with an instruction to refresh it.

``ANTHROPIC_API_KEY`` or ``CLAUDE_CODE_OAUTH_TOKEN`` in the environment take
precedence and need no carried login.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import paths
from .errors import Conflict

KEYCHAIN_SERVICE = "Claude Code-credentials"
FILENAME = ".credentials.json"


def _read_operator_login() -> dict | None:
    override = os.environ.get("FACTORY_CLAUDE_CREDENTIALS_FILE")  # tests and unusual setups
    if override:
        return json.loads(Path(override).read_text(encoding="utf-8"))
    if sys.platform == "darwin" and os.path.exists("/usr/bin/security"):
        proc = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                              capture_output=True, text=True, timeout=30, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout.strip())
    path = paths.claude_config_dir() / FILENAME
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return None


def session_login(*, min_valid_seconds: float) -> dict | None:
    """An access-token-only login for a session, or None when env auth is used."""
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return None
    try:
        login = _read_operator_login()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise Conflict("claude_login_unreadable", f"Could not read your Claude Code login: {exc}") from None
    oauth = (login or {}).get("claudeAiOauth") or {}
    if not oauth.get("accessToken"):
        raise Conflict("claude_login_missing", "Workers carry your Claude Code login, but none was found. Run "
                       "`claude` and `/login`, or set CLAUDE_CODE_OAUTH_TOKEN (`claude setup-token`).")
    expires = oauth.get("expiresAt")
    if isinstance(expires, (int, float)) and expires / 1000 - time.time() < min_valid_seconds:
        raise Conflict("claude_login_expiring", "Your Claude Code access token expires before a worker session "
                       "could finish. Run any `claude` command to refresh it, then retry.")
    return {"claudeAiOauth": {k: v for k, v in oauth.items() if k not in ("refreshToken", "refreshTokenExpiresAt")}}


def codex_login() -> dict | None:
    if os.getenv("CODEX_API_KEY") or os.getenv("OPENAI_API_KEY"):
        return None
    home = Path(os.getenv("CODEX_HOME") or paths.home() / ".codex")
    try:
        login = json.loads((home / "auth.json").read_text(encoding="utf-8"))
        if login.get("OPENAI_API_KEY"):
            return {"OPENAI_API_KEY": login["OPENAI_API_KEY"]}
        tokens = login["tokens"]
        if not tokens["access_token"]:
            raise ValueError
        # A session must never rotate the operator's refresh token.
        return {"auth_mode": "chatgpt", "tokens": {**tokens, "refresh_token": ""},
                "last_refresh": login.get("last_refresh")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Conflict("codex_login_missing", "Run codex login or set CODEX_API_KEY.") from exc


def install(config_dir: Path, login: dict, *, codex=False) -> Path:
    path = Path(config_dir) / ("auth.json" if codex else FILENAME)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(login, handle)
    return path


def remove(config_dir: Path) -> bool:
    removed = False
    for name in (FILENAME, "auth.json"):
        try:
            (Path(config_dir) / name).unlink()
            removed = True
        except FileNotFoundError:
            pass
    return removed


def carried(inboxes_root: Path) -> list[tuple[str, Path]]:
    """Every carried login under an inboxes root, as (invocation id, its claude-config dir).

    Inboxes are laid out ``<task>/attempt-<n>/<role>/<invocation>/claude-config``.
    """
    root = Path(inboxes_root)
    if not root.is_dir():
        return []
    found = []
    for path in root.glob("*/*/*/*/claude-config/*"):
        if path.name in (FILENAME, "auth.json") and (path.is_file() or path.is_symlink()):
            found.append((path.parent.parent.name, path.parent))
    return found
