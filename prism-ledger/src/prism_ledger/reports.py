"""Reports over this machine's scanned sessions, for other tools and the terminal.

* :func:`run_cost`: ``prism-ledger run-cost``, the cost and models of one 100xprism pair-loop run.
* :func:`usage`: ``prism-ledger tokens``, tokens and sessions per AI tool.

Both scan first, so a session still being written is counted up to its last complete record.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from .insights import load
from .scanner import pricing
from .scanner.value import mangle_path

USAGE_SCHEMA_VERSION = 1
# How far each tool's local log can be trusted: only "exact" and "best_effort" carry token counters.
SOURCES = {
    "claude-code": ("exact", "~/.claude/projects/**/*.jsonl", ()),
    "codex": ("exact", "~/.codex/sessions/**/rollout-*.jsonl", ()),
    "cursor": ("activity_only", "~/.cursor/projects/*/agent-transcripts/**/*.jsonl",
               ("local transcripts carry no provider token counters",)),
    "antigravity": ("activity_only", "~/.gemini/antigravity",
                    ("the local format carries no provider token counters",)),
    "pi": ("best_effort", "~/.pi/agent/sessions/**/*.jsonl",
           ("only rows with native usage fields are metered",)),
}


class ScanError(RuntimeError):
    """The logs could not be scanned, so any number reported would be out of date."""


def fresh_summaries() -> list[dict]:
    """Scan (waiting for a scan already in progress), then read every session summary."""
    from .scanner import collector

    if collector.run(["--wait"]) != 0:
        raise ScanError("scanning the AI tool logs failed; see ~/.local/share/prism-ledger/scanner/scanner.log")
    return load()


# ------------------------------------------------------------------ run-cost

def _tool(name: str | None) -> str | None:
    return "claude-code" if name == "claude" else name


def _cost(summary: dict) -> tuple[float, int]:
    return pricing.cost_by_model(summary.get("by_model") or {})


def _dominant_model(summary: dict) -> str | None:
    """The model with the most input and output tokens; None when no line names one."""
    models = {m: t for m, t in (summary.get("by_model") or {}).items() if m and m != "unknown"}
    if not models:
        return None
    return max(models, key=lambda m: models[m].get("input", 0) + models[m].get("output", 0))


def _timestamp(value: str) -> float:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def _in_window(round_: dict, cwd: str | None, summaries: list[dict]) -> list[dict]:
    """Sessions of this project last written during the round, for rounds without a session id.

    Without a project to match, nothing is returned: another project's spend is never guessed in.
    """
    if not (cwd and round_.get("started") and round_.get("ended")):
        return []
    start, end = _timestamp(round_["started"]), _timestamp(round_["ended"])
    project, tool = mangle_path(os.path.abspath(cwd)), _tool(round_.get("tool"))
    return [s for s in summaries if s.get("projdir") == project and s.get("tool") == tool
            and start <= (s.get("mtime") or 0) <= end]


def run_cost(manifest: dict, summaries: list[dict]) -> dict:
    """List-price cost of a pair-loop run by role, and each session's cost and main model.

    ``manifest`` is the run file 100xprism keeps: ``rounds`` with ``role``, ``tool`` and
    ``session_id`` (or ``started``/``ended``), and the run's ``cwd``. One session often spans
    several rounds, so each is counted once, for the first round that names it. A model with no
    listed price is charged at the fallback rate and reported in ``fallback_tokens``, so an
    unknown model cannot slip under a spending cap.
    """
    known = {(s.get("tool"), s["session_id"]): s for s in summaries if s.get("session_id")}
    by_role, sessions, counted, fallback_tokens = {"coder": 0.0, "reviewer": 0.0}, {}, set(), 0
    for round_ in manifest["rounds"]:
        sid = round_.get("session_id")
        if sid:
            match = known.get((_tool(round_.get("tool")), sid))
            found = [match] if match else []
            sessions.setdefault(sid, {"model": None, "cost_usd": None})
        else:
            found = _in_window(round_, manifest.get("cwd"), summaries)
        for summary in found:
            key = (summary.get("tool"), summary.get("session_id") or summary.get("session_key"))
            cost, unlisted = _cost(summary)
            if sid:
                sessions[sid] = {"model": _dominant_model(summary), "cost_usd": round(cost, 4)}
            if key in counted:
                continue
            counted.add(key)
            by_role[round_["role"]] = by_role.get(round_["role"], 0.0) + cost
            fallback_tokens += unlisted
    return {"total": round(sum(by_role.values()), 4), "coder": round(by_role["coder"], 4),
            "reviewer": round(by_role["reviewer"], 4), "fallback_tokens": fallback_tokens, "sessions": sessions}


# -------------------------------------------------------------------- tokens

def usage(summaries: list[dict], tool: str | None = None) -> dict:
    """Tokens and sessions per AI tool. Activity-only tools are listed, never counted as usage."""
    totals, sources = dict.fromkeys(pricing.TOKEN_KEYS, 0), []
    for name, (measurement, source, limitations) in SOURCES.items():
        if tool and name != tool:
            continue
        rows = [s for s in summaries if s.get("tool") == name]
        tokens, metered = dict.fromkeys(pricing.TOKEN_KEYS, 0), 0
        if measurement != "activity_only":
            for row in rows:
                counts = {k: int((row.get("totals") or {}).get(k, 0) or 0) for k in pricing.TOKEN_KEYS}
                metered += any(counts.values())
                for k, n in counts.items():
                    tokens[k] += n
                    totals[k] += n
        sources.append({"tool": name, "measurement": measurement, "source": source,
                        "limitations": list(limitations), "sessions": len(rows), "metered_sessions": metered,
                        "tokens": tokens})
    return {"schema_version": USAGE_SCHEMA_VERSION,
            "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
            "totals": totals, "sources": sources}


def usage_text(report: dict) -> str:
    lines = [f"AI tool usage on this machine: {sum(report['totals'].values()):,} tokens"]
    for s in report["sources"]:
        lines.append(f"- {s['tool']}: {sum(s['tokens'].values()):,} tokens in {s['sessions']} sessions "
                     f"({s['measurement'].replace('_', ' ')})")
        lines += [f"  {note}" for note in s["limitations"]]
    return "\n".join(lines)
