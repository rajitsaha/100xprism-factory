"""Factory session routing and 100xprism pair-loop preferences."""

import json
import os
from dataclasses import dataclass

from . import paths
from .errors import InvalidInput


@dataclass(frozen=True)
class Providers:
    worker: str = "claude"
    reviewer: str = "claude"
    worker_model: str | None = None
    reviewer_model: str | None = None
    max_rounds: int | None = None
    worker_reasoning_effort: str | None = None
    reviewer_reasoning_effort: str | None = None


CODEX_REVIEWER_MODEL = "gpt-6.2-sol"
CODEX_REVIEWER_EFFORT = "medium"
REASONING_EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max", "ultra"}


def resolve(provider=None, pair_loop=False):
    provider = provider or os.getenv("FACTORY_PROVIDER")
    if provider not in (None, "claude", "codex"):
        raise InvalidInput("invalid_provider", "Choose claude or codex.")
    if not pair_loop and os.getenv("FACTORY_PAIR_LOOP") != "1":
        if provider == "codex":
            return Providers("codex", "codex", reviewer_model=CODEX_REVIEWER_MODEL,
                             reviewer_reasoning_effort=CODEX_REVIEWER_EFFORT)
        return Providers()

    path = paths.home() / ".100xprism" / "config.json"
    try:
        config = {}
        if path.exists():
            config = json.loads(path.read_text(encoding="utf-8")).get("pair_loop", {})
        configured_coder = config.get("coder", "claude")
        configured_reviewer = config.get("reviewer", "codex")
        if sorted([configured_coder, configured_reviewer]) != ["claude", "codex"]:
            raise ValueError
        rounds = config.get("max_rounds", 3)
        if type(rounds) is not int or rounds < 1:
            raise ValueError
        models = [config.get(key) for key in ("coder_model", "reviewer_model")]
        if any(m is not None and (not isinstance(m, str) or not m.strip()) for m in models):
            raise ValueError
        efforts = [config.get(key) for key in ("coder_reasoning_effort", "reviewer_reasoning_effort")]
        if any(effort is not None and effort not in REASONING_EFFORTS for effort in efforts):
            raise ValueError
        coder, reviewer = configured_coder, configured_reviewer
        if provider and provider != coder:
            coder, reviewer = reviewer, coder
            models.reverse()
            efforts.reverse()
        if reviewer == "codex":
            models[1] = models[1] or CODEX_REVIEWER_MODEL
            efforts[1] = efforts[1] or CODEX_REVIEWER_EFFORT
        return Providers(coder, reviewer, *models, rounds, *efforts)
    except (ValueError, AttributeError, TypeError, OSError) as exc:
        raise InvalidInput("invalid_pair_loop", f"Check pair_loop in {path}. Use claude and codex in "
                           "opposite roles, string models, a positive integer max_rounds and valid reasoning effort.") from exc
