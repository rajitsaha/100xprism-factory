"""What the portal's pages show, computed by the same code as the local dashboard.

Rows come from Postgres under row-level security, so these functions never filter by
member themselves: a member's connection can only see what it may see.
"""

from __future__ import annotations

import json
import re
import threading
from collections import OrderedDict

from .. import dashboard, insights

DAY = re.compile(r"^(20[2-9]\d)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
DAY_MAPS = ("by_day", "by_day_model", "comp_by_day", "main_subagent_by_day", "skill_invocations_by_day")


def version(pg) -> tuple:
    """Changes whenever anything this connection can see changes: the cache key."""
    return tuple(pg.execute("""SELECT COALESCE(sum(version), 0), count(*),
                                      (SELECT COALESCE(max(id), 0) FROM ledger.runs)
                               FROM ledger.owner_versions""").fetchone())


def summary(pg, days, repo) -> dict:
    with pg.cursor() as cur:
        factory, sessions, runs = dashboard.load_rows(cur)
    data = dashboard.from_rows(factory, sessions, runs, days, repo, "portal")
    data["owners"] = sorted({r[0] for r in factory} | {s["owner"] for s in sessions})
    return data


def _clean_summary(summary: dict) -> dict:
    """Uploaded summaries are data from a machine: keep only plausible day keys before charting."""
    for key in DAY_MAPS:
        if isinstance(summary.get(key), dict):
            summary[key] = {d: v for d, v in summary[key].items() if isinstance(d, str) and DAY.match(d)}
    if isinstance(summary.get("by_skill_day_model"), dict):
        summary["by_skill_day_model"] = {
            skill: {d: v for d, v in days.items() if isinstance(d, str) and DAY.match(d)}
            for skill, days in summary["by_skill_day_model"].items() if isinstance(days, dict)}
    for key in ("first_fixed_day",):
        if summary.get(key) is not None and not (isinstance(summary[key], str) and DAY.match(summary[key])):
            summary[key] = None
    return summary


def session_summaries(pg) -> list[dict]:
    """Uploaded scanner summaries, in the shape ``insights.load()`` gives for local data."""
    out = []
    for owner, data in pg.execute("""SELECT owner_id::text, data FROM ledger.raw_rows
                                     WHERE source = 'tokens' AND tbl = 'session_summaries'"""):
        try:
            summary = json.loads(data.get("summary_json") or "")
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(summary, dict):
            out.append({**_clean_summary(summary), "session_key": data.get("session_key"), "owner": owner})
    return out


def sessions(pg, days, project) -> dict:
    return insights.report(session_summaries(pg), days, project)


class Cache:
    """Small per-instance cache of computed pages, keyed by scope, data version and filters."""

    def __init__(self, size: int = 64):
        self.size = size
        self.items: OrderedDict = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            if key in self.items:
                self.items.move_to_end(key)
                return self.items[key]
        return None

    def put(self, key, value):
        with self.lock:
            self.items[key] = value
            self.items.move_to_end(key)
            while len(self.items) > self.size:
                self.items.popitem(last=False)
        return value
