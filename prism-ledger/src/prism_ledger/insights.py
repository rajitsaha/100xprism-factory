"""This machine's AI sessions in detail, for the "AI sessions" part of the dashboard.

These are the views of 100xprism's former token dashboard (port 8787), computed from
the scanner's per-session summaries: spend per day by model and by token purpose,
models with cache use, projects, sessions, skills, main agent versus sub-agents,
fixed context, content composition, data coverage and recommendations.

Prices follow the ledger's rule: tokens of a model with no listed price stay
unpriced (counted in ``unpriced_tokens``) instead of being estimated at another
model's rates or counted as $0. Only the date range filters the numbers; when a
summary has no per-day breakdown of a measure (older Codex summaries), the
session-level value counts on the session's last active day.
"""

from __future__ import annotations

import json
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from .scanner import pricing
from .scanner.adapters.claude_code import COMP_CATS, COMP_LABELS

KEYS = pricing.TOKEN_KEYS
PREMIUM_MARKERS = ("fable", "opus", "gpt-5.5", "gpt-5.6")


def load() -> list[dict]:
    """Every session summary in this machine's scanner database (read-only), keyed."""
    from . import collect as c

    path = c.tokens_db()
    if not path.exists():
        return []
    with closing(c.open_ro(path)) as conn:
        rows = conn.execute("SELECT session_key, summary_json FROM session_summaries").fetchall()
    out = []
    for key, data in rows:
        try:
            summary = json.loads(data)
        except (TypeError, ValueError):
            continue
        if isinstance(summary, dict):
            out.append({**summary, "session_key": key})
    return out


def _empty() -> dict:
    return dict.fromkeys(KEYS, 0)


def _add(dst: dict, tokens: dict) -> None:
    for key in KEYS:
        value = tokens.get(key, 0)
        dst[key] += value if isinstance(value, int) and value > 0 else 0


def _price(tokens: dict, model: str) -> Decimal | None:
    return pricing.cost_of_decimal(tokens, model, allow_fallback=False)


def _money(value) -> float:
    return round(float(value), 4)


def _day(value) -> str | None:
    text = str(value or "")[:10]
    try:
        date.fromisoformat(text)
    except ValueError:
        return None
    return text


def _last_day(s: dict) -> str | None:
    days = [d for d in (s.get("by_day_model") or {}) if _day(d)]
    return _day(s.get("last_activity")) or (max(days) if days else None)


def _cache(tokens: dict, models: dict) -> dict:
    """Cache reads over all context read, and the list-price saving of reading from cache."""
    saving = Decimal(0)
    for model, t in models.items():
        rates, fallback = pricing.rates_for_model(model)
        if not fallback:
            saving += Decimal(str(t.get("cache_read", 0))) * (
                Decimal(str(rates["input"])) - Decimal(str(rates["cache_read"]))) / 1_000_000
    read = tokens["input"] + tokens["cache_read"]
    return {"hit_ratio": tokens["cache_read"] / read if read else 0.0, "saving_usd": _money(saving)}


class _Totals:
    """Token buckets with their priced cost and the tokens that have no listed price."""

    def __init__(self):
        self.tokens, self.cost, self.unpriced, self.models = _empty(), Decimal(0), 0, defaultdict(_empty)

    def add(self, tokens: dict, model: str) -> Decimal | None:
        _add(self.tokens, tokens)
        _add(self.models[model], tokens)
        price = _price(tokens, model)
        if price is None:
            self.unpriced += sum(tokens.get(k, 0) for k in KEYS)
        else:
            self.cost += price
        return price

    def row(self) -> dict:
        return {**self.tokens, "tokens": sum(self.tokens.values()), "cost_usd": _money(self.cost),
                "unpriced_tokens": self.unpriced, "cache": _cache(self.tokens, self.models)}


def report(summaries: list[dict], days: int | None = None, project: str | None = None,
           now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    today = now.date()
    floor = (today - timedelta(days=days)).isoformat() if days else None

    def in_range(day: str | None) -> bool:
        return bool(day) and (floor is None or day >= floor)

    projects = sorted({s.get("project") or "?" for s in summaries})
    chosen = [s for s in summaries if not project or (s.get("project") or "?") == project]

    total = _Totals()
    by_day = defaultdict(_Totals)              # (day, model)
    by_tool = defaultdict(_Totals)
    by_project = defaultdict(_Totals)
    purpose = dict.fromkeys(KEYS, Decimal(0))
    period = {"today": Decimal(0), "week": Decimal(0), "month": Decimal(0), "lifetime": Decimal(0)}
    project_meta = defaultdict(lambda: {"sessions": 0, "tools": set(), "first": None, "last": None})
    sessions, skills = [], defaultdict(lambda: {"cost": Decimal(0), "invocations": 0, "exact": False,
                                                 "tools": set(), "projects": set()})
    roles = {"main": Decimal(0), "subagent": Decimal(0)}
    comp = defaultdict(int)
    bloat, activity_only = [], defaultdict(lambda: {"sessions": 0, "messages": 0})
    usage_sources = defaultdict(int)
    window = []

    for s in chosen:
        tool = s.get("tool") or "unknown"
        proj = s.get("project") or "?"
        if s.get("activity_only"):
            activity = s.get("activity") or {}
            if in_range(_day(activity.get("day"))):
                activity_only[tool]["sessions"] += 1
                activity_only[tool]["messages"] += activity.get("messages") or 0
            continue
        last = _last_day(s)
        day_model = {d: m for d, m in (s.get("by_day_model") or {}).items() if _day(d)}

        for day, models in day_model.items():
            for model, tokens in models.items():
                price = _price(tokens, model)
                if price is not None:
                    period["lifetime"] += price
                    for name, span in (("today", 0), ("week", 6), ("month", 29)):
                        if day >= (today - timedelta(days=span)).isoformat():
                            period[name] += price

        session = _Totals()
        day_cost = {}
        for day, models in day_model.items():
            if not in_range(day):
                continue
            window.append(day)
            cost = Decimal(0)
            for model, tokens in models.items():
                price = session.add(tokens, model)
                total.add(tokens, model)
                by_day[(day, model)].add(tokens, model)
                by_tool[tool].add(tokens, model)
                by_project[proj].add(tokens, model)
                if price is not None:
                    cost += price
                    rates, _ = pricing.rates_for_model(model)
                    for key in KEYS:
                        purpose[key] += Decimal(str(tokens.get(key, 0))) * Decimal(str(rates[key])) / 1_000_000
            day_cost[day] = cost
        if not day_cost:
            continue

        usage_sources[tool] += 1
        meta = project_meta[proj]
        meta["sessions"] += 1
        meta["tools"].add(tool)
        meta["first"] = min(filter(None, (meta["first"], min(day_cost))))
        meta["last"] = max(filter(None, (meta["last"], max(day_cost))))

        model_costs = {}
        for model, tokens in session.models.items():
            price = _price(tokens, model)
            model_costs[model] = None if price is None else _money(price)
        row = session.row()
        sessions.append({
            "session_key": s["session_key"], "tool": tool, "project": proj,
            "models": sorted(session.models), "model_costs": model_costs,
            "msgs": s.get("msgs") or 0, "first_activity": s.get("first_activity"),
            "last_activity": s.get("last_activity"), "context_growth": s.get("context_growth"),
            "historical": bool(s.get("historical")), **row,
        })

        # Main agent versus sub-agents: each day's cost split by the tokens each role used.
        for day, buckets in (s.get("main_subagent_by_day") or {}).items():
            used = {role: sum((buckets.get(role) or {}).get(k, 0) for k in KEYS) for role in roles}
            if day in day_cost and sum(used.values()):
                for role in roles:
                    roles[role] += day_cost[day] * used[role] / sum(used.values())

        # Skills: each skill's share of its model's tokens that day, at that model's price.
        skill_days = s.get("by_skill_day_model")
        if skill_days is None and in_range(last):
            skill_days = {last: s.get("by_skill_model") or {}}
        for day, by_skill in (skill_days or {}).items():
            if not in_range(day):
                continue
            for skill, models in by_skill.items():
                entry = skills[skill]
                entry["tools"].add(tool)
                entry["projects"].add(proj)
                for model, tokens in models.items():
                    model_tokens = (day_model.get(day) or {}).get(model) or {}
                    whole = sum(model_tokens.get(k, 0) for k in KEYS)
                    price = _price(model_tokens, model)
                    if whole and price is not None:
                        entry["cost"] += price * sum(tokens.get(k, 0) for k in KEYS) / whole
        invocations = s.get("skill_invocations_by_day")
        if invocations is None:
            invocations = {last: s.get("skill_invocations") or {}} if in_range(last) else {}
        for day, counts in invocations.items():
            if in_range(day):
                for skill, n in counts.items():
                    skills[skill]["invocations"] += n
                    skills[skill]["tools"].add(tool)
                    skills[skill]["projects"].add(proj)
        for skill in s.get("skill_exact") or []:
            if skill in skills:
                skills[skill]["exact"] = True

        comp_days = s.get("comp_by_day")
        if comp_days is None:
            comp_days = {last: s.get("comp") or {}} if in_range(last) else {}
        for day, cats in comp_days.items():
            if in_range(day):
                for cat, chars in cats.items():
                    comp[cat] += chars
        fixed_day = _day(s.get("first_fixed_day")) or _day(s.get("first_activity")) or min(day_cost)
        if s.get("first_fixed") and in_range(fixed_day):
            bloat.append(s["first_fixed"])

    # Colors follow the model, so order models by lifetime spend over every project.
    lifetime = defaultdict(Decimal)
    for s in summaries:
        for models in (s.get("by_day_model") or {}).values():
            for model, tokens in models.items():
                lifetime[model] += _price(tokens, model) or 0
    order = sorted((m for m in lifetime if lifetime[m] > 0), key=lambda m: (-lifetime[m], m))  # priced models only
    sessions.sort(key=lambda r: (-r["cost_usd"], -r["tokens"]))
    comp_tokens = {cat: comp.get(cat, 0) // 4 for cat in COMP_CATS}
    comp_total = sum(comp_tokens.values())
    bloat.sort()
    totals = total.row()
    data = {
        "projects": projects,
        "model_order": order,
        "totals": {**totals, "sessions": len(sessions), "messages": sum(r["msgs"] for r in sessions)},
        "period_cost": {k: round(float(v), 2) for k, v in period.items()},
        "by_day": [{"day": day, "model": model, **t.row()} for (day, model), t in sorted(by_day.items())],
        "purpose": {k: _money(v) for k, v in purpose.items()},
        "by_model": sorted(({"model": m, **_model_row(t, m)} for m, t in total.models.items()),
                           key=lambda r: (-(r["cost_usd"] or 0), -r["tokens"])),
        "by_tool": {tool: t.row() for tool, t in sorted(by_tool.items())},
        "by_project": sorted(({"project": p, **t.row(), "sessions": project_meta[p]["sessions"],
                               "tools": sorted(project_meta[p]["tools"]), "first_day": project_meta[p]["first"],
                               "last_day": project_meta[p]["last"]} for p, t in by_project.items()),
                             key=lambda r: (-r["cost_usd"], -r["tokens"])),
        "sessions": sessions,
        "skills": sorted(({"skill": k, "cost_usd": _money(v["cost"]), "invocations": v["invocations"],
                           "exact": v["exact"], "tools": sorted(v["tools"]), "projects": sorted(v["projects"])}
                          for k, v in skills.items()), key=lambda r: (-r["cost_usd"], -r["invocations"])),
        "agents": {role: _money(cost) for role, cost in roles.items()},
        "bloat": {"median": bloat[len(bloat) // 2] if bloat else 0,
                  "average": round(sum(bloat) / len(bloat)) if bloat else 0, "samples": len(bloat)},
        "composition": sorted(({"category": COMP_LABELS[c], "tokens": n,
                                "share": round(100 * n / comp_total, 1)} for c, n in comp_tokens.items() if n),
                              key=lambda r: -r["tokens"]),
        "coverage": {
            "usage_sources": dict(sorted(usage_sources.items())),
            "activity_only": {k: dict(v) for k, v in sorted(activity_only.items())},
            "priced_pct": round(100 * (1 - totals["unpriced_tokens"] / totals["tokens"]), 1) if totals["tokens"] else 100.0,
            "first_day": min(window) if window else None, "last_day": max(window) if window else None,
            "pricing_as_of": pricing.PRICING_AS_OF,
        },
    }
    data["suggestions"] = suggestions(data)
    return data


def _model_row(t: dict, model: str) -> dict:
    price = _price(t, model)
    return {**t, "tokens": sum(t.values()), "cost_usd": None if price is None else _money(price),
            "cache": _cache(t, {model: t})}


# ---------- recommendations: rule-based, offline, from the numbers above ----------

def _blended_rate(d):
    priced = d["totals"]["tokens"] - d["totals"]["unpriced_tokens"]
    return d["totals"]["cost_usd"] / priced if priced else 0.0


def _startup_bloat(d):
    median, n = d["bloat"]["median"], d["bloat"]["samples"]
    if median <= 15000 or not n:
        return None
    impact = median * n * _blended_rate(d)
    return (impact, "Shrink fixed context",
            f"About {median // 1000}K tokens load at the start of every session; across {n} sessions "
            f"that is about ${impact:,.2f} at the blended list price.",
            "Move rarely used instructions to on-demand skills and remove duplicate MCP or tool descriptions.")


def _model_tiering(d):
    light = []
    for s in d["sessions"]:
        premium = sum(c or 0 for m, c in s["model_costs"].items() if any(p in m.lower() for p in PREMIUM_MARKERS))
        if s["msgs"] < 5 and premium > 0.50:
            light.append(premium)
    if not light:
        return None
    return (sum(light), "Route short tasks by difficulty",
            f"{len(light)} short sessions (under 5 messages) used premium models and cost ${sum(light):,.2f}.",
            "Keep premium models for ambiguous or high-risk work; send lookups, formatting and "
            "deterministic edits to a capable lower-cost model.")


def _cache_hygiene(d):
    t = d["totals"]
    read = t["input"] + t["cache_read"]
    if not read or t["cache_read"] / read >= 0.70:
        return None
    impact = t["input"] * 0.013 / 1000  # ranking proxy: the input versus cache-read price gap
    return (impact, "Stabilize reusable context",
            f"Cache reads are {100 * t['cache_read'] / read:.0f}% of context read; repeated uncached "
            f"input costs roughly ${impact:,.2f}.",
            "Keep system instructions stable within a task and start a fresh session only at a real task boundary.")


def _read_delegation(d):
    comp = {r["category"]: r["tokens"] for r in d["composition"]}
    whole = sum(comp.values())
    files = comp.get(COMP_LABELS["files_read"], 0)
    if not whole or files / whole <= 0.30:
        return None
    impact = files * 0.25 / 1_000_000 * 15.0  # 25% reducible at an input-rate proxy
    return (impact, "Narrow file retrieval",
            f"{100 * files / whole:.0f}% of conversation text is raw file reads; reading a quarter less "
            f"ranks at about ${impact:,.2f}.",
            "Search the repository and look up symbols first, then read only the relevant ranges.")


def _skill_outlier(d):
    rows = [s for s in d["skills"] if s["invocations"]]
    if len(rows) < 2:
        return None
    rates = sorted(((s["cost_usd"] / s["invocations"], s) for s in rows), key=lambda x: -x[0])
    top_rate, top = rates[0]
    rest = sorted(r for r, _ in rates[1:])
    median = rest[len(rest) // 2]
    if not median or top_rate < 3 * median:
        return None
    return ((top_rate - median) * top["invocations"], "Right-size an expensive skill",
            f"'{top['skill']}' costs ${top_rate:,.2f} per use against a ${median:,.2f} median for other skills.",
            "Keep the skill, but load its examples and references on demand and tighten its default output.")


def _output_verbosity(d):
    spend = d["purpose"]
    whole = sum(spend.values())
    if not whole or spend["output"] / whole < 0.50:
        return None
    impact = spend["output"] * 0.20
    return (impact, "Compress narration, not reasoning",
            f"Model output is {100 * spend['output'] / whole:.0f}% of spend; a 20% reduction ranks at about ${impact:,.2f}.",
            "Keep planning, tool calls, tests and self-checks; ask for terse progress updates and one complete handoff.")


RULES = (_startup_bloat, _model_tiering, _cache_hygiene, _read_delegation, _skill_outlier, _output_verbosity)


def suggestions(d: dict, limit: int = 5) -> list[dict]:
    """The highest-impact recommendations; impacts rank them and are not promised savings."""
    found = [r for rule in RULES if (r := rule(d)) and r[0] > 0]
    found.sort(key=lambda r: -r[0])
    return [{"impact_usd": round(i, 2), "title": t, "message": m, "action": a} for i, t, m, a in found[:limit]]


def search(query: str, days: int | None = None, project: str | None = None, now: datetime | None = None) -> dict:
    """Full-text search over prompts and prose when content search is on (``prism-ledger scan
    --enable-content-search``). Results are plain text segments; no HTML comes from transcripts."""
    from . import collect as c
    from .scanner.store import TokenStore

    class ReadOnlyStore:  # the store's own search, over a read-only connection
        get_meta, search_fenced, search = TokenStore.get_meta, TokenStore.search_fenced, TokenStore.search

        def __init__(self, conn, root):
            self.conn, self.root = conn, root

    path = c.tokens_db()
    if not path.exists():
        return {"enabled": False, "results": []}
    with closing(c.open_ro(path)) as conn:
        store = ReadOnlyStore(conn, path.parent)
        if not store.get_meta("search_enabled") or store.search_fenced():
            return {"enabled": False, "results": []}
        since = ((now or datetime.now(timezone.utc)).date() - timedelta(days=days)).isoformat() if days else None
        return {"enabled": True, "results": store.search(query, project=project or None, date_from=since, limit=50)}
