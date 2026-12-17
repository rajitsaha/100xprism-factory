"""Metered usage per invocation and spend rollups per PR, feature, and product.

Metering contract (ARCHITECTURE › Cost accounting):

* One usage record per invocation. Reports are *cumulative* snapshots with a
  durable per-invocation sequence number. A report replaces the value of each
  field it supplies; omitted fields keep their last known value.
* A field only moves forward: an older or replayed report leaves it alone. An
  ``exit`` report outranks every non-exit report for the fields it supplies.
* The same sequence arriving with a different value keeps the first value and
  records a conflict. Without an exit report the record stays ``partial``.
* Amounts are stored and summed as decimals at source precision; rounding
  happens only for display. Provider-reported, estimated, and unknown costs
  stay distinct, and spend with unresolved ownership stays visible as
  unattributed until it is assigned (without re-ingesting anything).

Attribution: an invocation tied to a task attempt belongs to that task's PR
when the task has one, otherwise directly to the task's feature (epic). A PR
shared by several features is split by approved weights. Product spend is
feature spend plus product-wide work; unattributed spend is shown on its own.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from decimal import Decimal, InvalidOperation
from typing import Iterable

from . import _prism_pricing
from .errors import Conflict, InvalidInput, NotFound
from .redact import redact
from .store import Store, utcnow

FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "cost_usd",
          "active_seconds")
TOKEN_FIELDS = FIELDS[:4]
COST_SOURCES = ("provider", "estimated", "unknown")
ACTIVITIES = ("coding", "review", "review_fix", "testing", "test_fix", "design", "design_review",
              "docs", "docs_review", "document_reading", "image_generation", "planning", "other")
PLAN_ACTIVITIES = ("coding", "testing", "design", "docs", "document_reading", "image_generation", "planning", "other")
KINDS = ("checkpoint", "handoff", "exit")
ZERO = Decimal("0")

# Aliases from Claude Code's `--output-format json` result and Anthropic usage objects.
ALIASES = {
    "cache_read_input_tokens": "cache_read_tokens",
    "cache_creation_input_tokens": "cache_creation_tokens",
    "total_cost_usd": "cost_usd",
    "cost": "cost_usd",
}


def _dec(value) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise InvalidInput("invalid_usage", f"Not a number: {value!r}") from exc
    if number.is_nan() or number.is_infinite() or number < 0:
        raise InvalidInput("invalid_usage", f"Usage values must be finite and non-negative: {value!r}")
    if number.adjusted() > 12 or (number != 0 and number.adjusted() < -12):
        raise InvalidInput("invalid_usage", f"Usage value out of range: {value!r}")
    return number


def normalize(report: dict) -> dict[str, str]:
    """Map a provider report onto Factory's cumulative fields (decimal strings)."""
    if not isinstance(report, dict):
        raise InvalidInput("invalid_usage", "A usage report must be an object.")
    flat: dict = {}
    for key, value in report.items():
        if isinstance(value, dict) and key == "usage":
            flat.update(value)
        else:
            flat[key] = value
    out: dict[str, str] = {}
    for key, value in flat.items():
        field = ALIASES.get(key, key)
        if field in FIELDS and value is not None:
            out[field] = str(_dec(value))
    return out


def report(store: Store, invocation_id: str, *, kind: str, fields: dict, seq: int | None = None,
           cost_source: str | None = None, model: str | None = None, role: str | None = None,
           repo_id: int | None = None, scope: str | None = None, scope_ref: str | None = None,
           receipt: dict | None = None) -> dict:
    """Apply one cumulative usage report. Idempotent; returns the record's totals."""
    if kind not in KINDS:
        raise InvalidInput("invalid_usage", f"Unknown report kind {kind!r}.")
    if cost_source is not None and cost_source not in COST_SOURCES:
        raise InvalidInput("invalid_usage", f"Unknown cost source {cost_source!r}.")
    values = normalize(fields)
    now = utcnow()
    with store.transaction() as conn:
        row = conn.execute("SELECT * FROM usage WHERE invocation_id = ?", (invocation_id,)).fetchone()
        if row is None:
            inv = conn.execute(
                "SELECT i.role, i.model, t.repo_id FROM invocations i JOIN attempts a ON a.id = i.attempt_id"
                " JOIN tasks t ON t.id = a.task_pk WHERE i.id = ?", (invocation_id,)).fetchone()
            conn.execute(
                "INSERT INTO usage (invocation_id, repo_id, role, model, scope, scope_ref, cost_source, status,"
                " revision, first_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'unknown', 'partial', 0, ?, ?)",
                (invocation_id, repo_id if repo_id is not None else (inv["repo_id"] if inv else None),
                 role or (inv["role"] if inv else None), model or (inv["model"] if inv else None),
                 scope or ("derived" if inv else "unattributed"), scope_ref, now, now))
            if receipt is not None:
                conn.execute("UPDATE usage SET provider = ?, activity = ?, pr_number = ?, activity_breakdown = ?"
                             " WHERE invocation_id = ?",
                             (receipt["provider"], receipt["activity"], receipt["pr_number"],
                              json.dumps(receipt["breakdown"], sort_keys=True), invocation_id))
            row = conn.execute("SELECT * FROM usage WHERE invocation_id = ?", (invocation_id,)).fetchone()
        if seq is None:
            seq = int(conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM usage_reports WHERE invocation_id = ?",
                                   (invocation_id,)).fetchone()[0])
        document = {"kind": kind, "fields": values, "cost_source": cost_source, "model": model}
        if receipt is not None:
            document["receipt"] = {**receipt, "scope_ref": scope_ref}
        payload = json.dumps(document, sort_keys=True)
        prior = conn.execute("SELECT * FROM usage_reports WHERE invocation_id = ? AND seq = ?",
                             (invocation_id, seq)).fetchone()
        changed = False
        if prior is not None:
            if prior["payload"] != payload:
                if receipt is not None:
                    raise Conflict("usage_receipt_conflict", "This session already has a different receipt.")
                kept = json.loads(prior["payload"])["fields"]
                for field, value in values.items():
                    if kept.get(field) != value:
                        conn.execute("INSERT INTO usage_conflicts (invocation_id, seq, field, kept, rejected, at)"
                                     " VALUES (?, ?, ?, ?, ?, ?)", (invocation_id, seq, field, kept.get(field), value, now))
                Store.append_event(conn, "usage.conflict", repo_id=row["repo_id"], entity_type="invocation",
                                   entity_id=invocation_id, payload={"seq": seq})
            # Replays (identical or conflicting) never change totals.
        else:
            conn.execute("INSERT INTO usage_reports (invocation_id, seq, kind, payload, received_at)"
                         " VALUES (?, ?, ?, ?, ?)", (invocation_id, seq, kind, payload, now))
            rank = (1 if kind == "exit" else 0, seq)
            for field, value in values.items():
                cur = conn.execute("SELECT * FROM usage_fields WHERE invocation_id = ? AND field = ?",
                                   (invocation_id, field)).fetchone()
                if cur is None or rank > (cur["rank_exit"], cur["rank_seq"]):
                    conn.execute(
                        "INSERT INTO usage_fields (invocation_id, field, value, rank_exit, rank_seq) VALUES (?, ?, ?, ?, ?)"
                        " ON CONFLICT(invocation_id, field) DO UPDATE SET value = excluded.value,"
                        " rank_exit = excluded.rank_exit, rank_seq = excluded.rank_seq",
                        (invocation_id, field, value, rank[0], rank[1]))
                    changed = changed or cur is None or cur["value"] != value
            updates = {}
            if kind == "exit" and row["status"] != "final":
                updates["status"] = "final"
            if cost_source and (row["cost_source"] == "unknown" or kind == "exit") and row["cost_source"] != cost_source:
                updates["cost_source"] = cost_source
            if model and not row["model"]:
                updates["model"] = model
            if updates or changed:
                updates["revision"] = int(row["revision"]) + 1
                updates["updated_at"] = now
                sets = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(f"UPDATE usage SET {sets} WHERE invocation_id = ?",  # nosec B608
                             (*updates.values(), invocation_id))
                Store.append_event(conn, "usage.updated", repo_id=row["repo_id"], entity_type="invocation",
                                   entity_id=invocation_id,
                                   payload={"revision": updates["revision"], "kind": kind, "seq": seq,
                                            "totals": _totals(conn, invocation_id)})
    return record(store, invocation_id)


def _totals(conn, invocation_id: str) -> dict:
    return {r["field"]: r["value"] for r in conn.execute(
        "SELECT field, value FROM usage_fields WHERE invocation_id = ?", (invocation_id,))}


def record(store: Store, invocation_id: str) -> dict:
    row = store.conn.execute("SELECT * FROM usage WHERE invocation_id = ?", (invocation_id,)).fetchone()
    if row is None:
        raise NotFound("not_found", f"No usage for {invocation_id}.")
    totals = _totals(store.conn, invocation_id)
    return {"invocation_id": invocation_id, "role": row["role"], "model": row["model"], "status": row["status"],
            "cost_source": row["cost_source"], "revision": row["revision"], "scope": row["scope"],
            "scope_ref": row["scope_ref"],
            "activity": row["activity"], "provider": row["provider"], "pr_number": row["pr_number"],
            "activity_breakdown": json.loads(row["activity_breakdown"] or "{}"),
            "fields": {f: totals.get(f) for f in FIELDS}}  # None = unavailable, never silently zero


def receipt_breakdown(fields: dict, breakdown: dict, *, estimate_model: str | None = None) -> dict:
    """Validate activity slices and balance them against the authoritative session receipt."""
    if not isinstance(breakdown, dict):
        raise InvalidInput("invalid_usage", "activities must map activity names to measured usage.")
    if not breakdown:
        return {}
    remaining = {field: Decimal(value) for field, value in fields.items() if value is not None}
    result = {activity: normalize(counters) for activity, counters in breakdown.items()}
    if estimate_model:
        billable = [counters for counters in result.values() if "cost_usd" not in counters and
                    any(field in counters for field in TOKEN_FIELDS)]
        for counters, price in zip(billable, _estimate_batch(billable, estimate_model), strict=True):
            if price is not None:
                counters["cost_usd"] = price
    for activity, counters in result.items():
        if activity not in ACTIVITIES:
            raise InvalidInput("invalid_usage", f"Unsupported activity {activity!r}.")
        for field, value in counters.items():
            if field not in remaining or Decimal(value) > remaining[field]:
                raise InvalidInput("invalid_usage", f"Activity usage exceeds the session total for {field}.")
            remaining[field] -= Decimal(value)
    unallocated = {field: str(value) for field, value in remaining.items() if value}
    if unallocated:
        result["unallocated"] = unallocated
    return result


def set_activity_breakdown(store: Store, invocation_id: str, *, repo_id: int, breakdown: dict) -> dict:
    """Attach measured slices to the completed session, without adding usage."""
    with store.transaction() as conn:
        row = conn.execute("SELECT status, model, cost_source FROM usage WHERE invocation_id = ? AND repo_id = ?",
                           (invocation_id, repo_id)).fetchone()
        if row is None:
            raise NotFound("not_found", f"No usage for {invocation_id} in this repo.")
        if row["status"] != "final":
            raise Conflict("usage_not_final", "The session must have a final usage receipt.")
        fields = _totals(conn, invocation_id)
        estimate_model = None
        if row["cost_source"] == "estimated" and "cost_usd" in fields:
            price = estimate_usage(fields, row["model"])
            if price is not None and Decimal(price) == Decimal(fields["cost_usd"]):
                estimate_model = row["model"]
        values = receipt_breakdown(fields, breakdown, estimate_model=estimate_model)
        serialized = json.dumps(values, sort_keys=True)
        changed = conn.execute(
            "UPDATE usage SET activity_breakdown = ?, updated_at = ?, revision = revision + 1"
            " WHERE invocation_id = ? AND COALESCE(activity_breakdown, '') != ?",
            (serialized, utcnow(), invocation_id, serialized))
        if changed.rowcount:
            Store.append_event(conn, "usage.activities_updated", repo_id=repo_id, entity_type="invocation",
                               entity_id=invocation_id)
    return record(store, invocation_id)


def attribute(store: Store, invocation_id: str, *, epic_id: str | None = None, product: bool = False) -> None:
    """Assign ownership to usage recorded without one (e.g. intake before a feature existed)."""
    scope, ref = ("epic", epic_id) if epic_id else (("product", None) if product else ("unattributed", None))
    with store.transaction() as conn:
        row = conn.execute("SELECT * FROM usage WHERE invocation_id = ?", (invocation_id,)).fetchone()
        if row is None:
            raise NotFound("not_found", f"No usage for {invocation_id}.")
        if row["scope"] == "derived":
            raise Conflict("attribution_derived", "Task usage is attributed through its task; it cannot be moved.")
        conn.execute("UPDATE usage SET scope = ?, scope_ref = ?, revision = revision + 1, updated_at = ?"
                     " WHERE invocation_id = ?", (scope, ref, utcnow(), invocation_id))
        Store.append_event(conn, "usage.attributed", repo_id=row["repo_id"], entity_type="invocation",
                           entity_id=invocation_id, payload={"scope": scope, "scope_ref": ref})


def set_pr_allocation(store: Store, *, repo_id: int, pr_number: int, weights: dict[str, object]) -> None:
    """Record approved weights for a PR shared by several features (must total 1)."""
    parsed = {epic: _dec(w) for epic, w in weights.items()}
    if not parsed or sum(parsed.values()) != Decimal("1") or any(w <= 0 for w in parsed.values()):
        raise InvalidInput("invalid_allocation", "Shared PR weights must be positive and total exactly 1 (100%).")
    with store.transaction() as conn:
        conn.execute("DELETE FROM pr_allocations WHERE repo_id = ? AND pr_number = ?", (repo_id, pr_number))
        for epic, weight in parsed.items():
            conn.execute("INSERT INTO pr_allocations (repo_id, pr_number, epic_id, weight) VALUES (?, ?, ?, ?)",
                         (repo_id, pr_number, epic, str(weight)))
        Store.append_event(conn, "usage.pr_allocation", repo_id=repo_id, entity_type="pr", entity_id=str(pr_number),
                           payload={k: str(v) for k, v in parsed.items()})


def record_infra_cost(store: Store, *, repo_id: int, kind: str, scope: str, scope_ref: str | None,
                      amount_usd, source: str) -> None:
    if kind not in ("ci", "infrastructure") or scope not in ("pr", "epic", "product"):
        raise InvalidInput("invalid_cost", "kind must be ci|infrastructure and scope pr|epic|product.")
    with store.transaction() as conn:
        conn.execute("INSERT INTO infra_costs (repo_id, kind, scope, scope_ref, amount_usd, source, at)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?)", (repo_id, kind, scope, scope_ref, str(_dec(amount_usd)),
                                                       source, utcnow()))


# ---------------------------------------------------------------- rollups


class _Bucket:
    def __init__(self) -> None:
        self.known = ZERO      # provider-reported
        self.estimated = ZERO
        self.unknown = 0       # invocations whose cost is unknown
        self.tokens = {f: ZERO for f in TOKEN_FIELDS}
        self.invocations: list[str] = []

    def add(self, rec: dict, weight: Decimal = Decimal("1")) -> None:
        cost = rec["fields"].get("cost_usd")
        if rec["cost_source"] == "unknown" or cost is None:
            self.unknown += 1
        elif rec["cost_source"] == "estimated":
            self.estimated += Decimal(cost) * weight
        else:
            self.known += Decimal(cost) * weight
        for f in TOKEN_FIELDS:
            if rec["fields"].get(f) is not None:
                self.tokens[f] += Decimal(rec["fields"][f]) * weight
        self.invocations.append(rec["invocation_id"])

    def as_dict(self) -> dict:
        return {"provider_usd": str(self.known), "estimated_usd": str(self.estimated),
                "total_usd": str(self.known + self.estimated), "unknown_cost_invocations": self.unknown,
                "tokens": {k: str(v) for k, v in self.tokens.items()}, "invocations": sorted(set(self.invocations))}


def _owner(store: Store, invocation_id: str, rec_row) -> tuple[str, str | None, int | None]:
    """(scope, epic_id, pr_number) for an invocation's usage."""
    if rec_row["scope"] == "pr":
        epic_id = rec_row["scope_ref"]
        if not epic_id:
            epics = store.conn.execute(
                "SELECT DISTINCT e.epic_id FROM tasks t JOIN epics e ON e.id = t.epic_pk"
                " WHERE t.repo_id = ? AND t.pr_number = ?", (rec_row["repo_id"], rec_row["pr_number"])).fetchall()
            if len(epics) == 1:
                epic_id = epics[0]["epic_id"]
        return "pr", epic_id, rec_row["pr_number"]
    if rec_row["scope"] != "derived":
        return rec_row["scope"], rec_row["scope_ref"], None
    row = store.conn.execute(
        "SELECT e.epic_id, t.pr_number FROM invocations i JOIN attempts a ON a.id = i.attempt_id"
        " JOIN tasks t ON t.id = a.task_pk JOIN epics e ON e.id = t.epic_pk WHERE i.id = ?",
        (invocation_id,)).fetchone()
    if row is None:
        return "unattributed", None, None
    return ("pr", row["epic_id"], row["pr_number"]) if row["pr_number"] else ("epic", row["epic_id"], None)


def rollup(store: Store, *, repo_id: int, since: str | None = None, until: str | None = None) -> dict:
    """Spend per PR, per feature, and for the product, without double counting."""
    rows = store.conn.execute("SELECT * FROM usage WHERE repo_id = ? ORDER BY invocation_id", (repo_id,)).fetchall()
    prs: dict[int, _Bucket] = {}
    pr_sessions: dict[int, list[dict]] = {}
    features: dict[str, _Bucket] = {}
    product_wide = _Bucket()
    unattributed = _Bucket()
    product = _Bucket()
    allocations: dict[int, dict[str, Decimal]] = {}
    for a in store.conn.execute("SELECT * FROM pr_allocations WHERE repo_id = ?", (repo_id,)):
        allocations.setdefault(int(a["pr_number"]), {})[a["epic_id"]] = Decimal(a["weight"])
    for row in rows:
        if since and row["first_at"] < since or until and row["first_at"] >= until:
            continue
        rec = record(store, row["invocation_id"])
        scope, epic_id, pr = _owner(store, row["invocation_id"], row)
        if scope == "pr":
            prs.setdefault(pr, _Bucket()).add(rec)
            session = store.conn.execute("SELECT context FROM invocations WHERE id = ?",
                                         (rec["invocation_id"],)).fetchone()
            context = json.loads(session["context"]) if session else {}
            pr_sessions.setdefault(pr, []).append({
                "invocation_id": rec["invocation_id"], "provider": rec["provider"] or context.get("provider"),
                "activity": rec["activity"] or context.get("activity")
                or {"worker": "coding", "reviewer": "review"}.get(rec["role"], "other"),
                "model": rec["model"], "cost_source": rec["cost_source"], "fields": rec["fields"],
                "activity_breakdown": rec["activity_breakdown"],
            })
            for epic, weight in (allocations.get(pr) or ({epic_id: Decimal("1")} if epic_id else {})).items():
                features.setdefault(epic, _Bucket()).add(rec, weight)
            product.add(rec)
        elif scope == "epic":
            features.setdefault(epic_id, _Bucket()).add(rec)
            product.add(rec)
        elif scope == "product":
            product_wide.add(rec)
            product.add(rec)
        else:
            unattributed.add(rec)
    infra = [dict(r) for r in store.conn.execute(
        "SELECT kind, scope, scope_ref, amount_usd, source, at FROM infra_costs WHERE repo_id = ? ORDER BY id",
        (repo_id,))]
    return {
        "period": {"since": since, "until": until},
        "pr": {str(k): {**v.as_dict(), "sessions": pr_sessions[k]} for k, v in sorted(prs.items())},
        "feature": {k: v.as_dict() for k, v in sorted(features.items())},
        "product": {**product.as_dict(), "product_wide": product_wide.as_dict()},
        "unattributed": unattributed.as_dict(),
        "infrastructure": infra,
        "note": "Model spend only; CI and infrastructure charges are listed separately.",
    }


def display_usd(value: str | None) -> str:
    """Round for display only."""
    if value is None:
        return "unavailable"
    return f"${Decimal(value).quantize(Decimal('0.01'))}"


# Where the shared price table lives, newest first: prism-ledger owns it now; older
# installs still have it in 100xprism. Standalone Factory uses its vendored snapshot.
PRICE_COMMANDS = (("prism-ledger", "price"), ("100xprism", "usage-economics"))


def _shared_economics(payload: dict, fallback):
    for name, command in PRICE_COMMANDS:
        companion = shutil.which(name)
        if not companion:
            continue
        try:
            result = subprocess.run(
                [companion, command], input=json.dumps(payload),
                capture_output=True, text=True, timeout=5, check=True,
            )
            return json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue  # an older release without the command: try the next source
    return fallback()


def _estimate_batch(rows: list[dict], model: str) -> list:
    if not rows:
        return []
    buckets = [dict(zip(_prism_pricing.TOKEN_KEYS, (row.get(field, "0") for field in TOKEN_FIELDS), strict=True))
               for row in rows]

    def standalone():
        prices = [_prism_pricing.cost_of_decimal(tokens, model, allow_fallback=False) for tokens in buckets]
        return [str(price) if price is not None else None for price in prices]

    return _shared_economics({"sessions": [{"tokens": tokens, "model": model} for tokens in buckets]}, standalone)


def estimate_usage(fields: dict, model: str | None) -> str | None:
    if not model or not {"input_tokens", "output_tokens"} <= fields.keys():
        return None
    return _estimate_batch([fields], model)[0]


def parse_codex_result(text: str, model: str | None = None) -> dict | None:
    """Extract normalized usage and its list-price estimate from a completed turn."""
    for line in reversed(text.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "turn.completed":
            continue
        counters = event.get("usage")
        result = _shared_economics({"usage": counters, "model": model},
                                   lambda: _prism_pricing.codex_turn_economics(counters, model))
        if result is None:
            continue
        tokens = result["tokens"]
        fields = {"input_tokens": tokens["input"], "cache_read_tokens": tokens["cache_read"],
                  "output_tokens": tokens["output"]}
        if counters.get("cache_write_input_tokens") is not None:
            fields["cache_creation_tokens"] = tokens["cache_write"]
        return {"fields": fields, "estimated_usd": result["estimated_usd"]}
    return None


def parse_claude_result(text: str) -> dict | None:
    """Extract the usage/cost from Claude Code's final `--output-format json` result."""
    for line in reversed(text.strip().splitlines()):
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("type") == "result":
            fields = dict(doc.get("usage") or {}) if isinstance(doc.get("usage"), dict) else {}
            if doc.get("total_cost_usd") is not None:
                fields["total_cost_usd"] = doc["total_cost_usd"]
            if doc.get("duration_ms") is not None:
                fields["active_seconds"] = Decimal(str(doc["duration_ms"])) / 1000
            return {"fields": fields, "model": next(iter((doc.get("modelUsage") or {}).keys()), None)}
    return None


# Per-message usage in a stream-json log. Input and cache figures are final when the message
# starts; output_tokens there is only the count at that moment, so it is never taken from here.
STREAM_FIELDS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
# The session writes its own log, so reading it is bounded: longer lines are skipped, and the
# scan stops after this many bytes or distinct messages (far beyond any real session).
STREAM_MAX_LINE = 4 * 1024 * 1024
STREAM_MAX_BYTES = 512 * 1024 * 1024
STREAM_MAX_MESSAGES = 100_000


def _bounded_lines(handle, *, max_line: int, max_bytes: int):
    """Yield complete lines no longer than ``max_line``, reading at most ``max_bytes``."""
    read = 0
    while read < max_bytes:
        line = handle.readline(max_line + 1)
        if not line:
            return
        read += len(line)
        if len(line) > max_line:  # skip the rest of an overlong line
            while line and not line.endswith(b"\n") and read < max_bytes:
                line = handle.readline(max_line)
                read += len(line)
            continue
        yield line.decode("utf-8", "replace")


def parse_claude_stream(log_path) -> dict | None:
    """Sum the input and cache tokens of every model message in a stream-json session log.

    For a session that was stopped before Claude Code printed its final ``result``. Each
    message is counted once (by its id, whatever number of events repeat it).
    """
    messages: dict[str, dict] = {}
    model = None
    try:
        with open(log_path, "rb") as handle:
            for line in _bounded_lines(handle, max_line=STREAM_MAX_LINE, max_bytes=STREAM_MAX_BYTES):
                if len(messages) >= STREAM_MAX_MESSAGES:
                    break
                if '"assistant"' not in line:
                    continue
                try:
                    doc = json.loads(line)
                except ValueError:
                    continue
                message = doc.get("message") if isinstance(doc, dict) and doc.get("type") == "assistant" else None
                if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
                    continue
                key = message.get("id") if isinstance(message.get("id"), str) else f"line-{len(messages)}"
                messages[key] = {f: message["usage"].get(f) for f in STREAM_FIELDS}
                if isinstance(message.get("model"), str):
                    model = message["model"]
    except OSError:
        return None
    if not messages:
        return None
    fields = {f: sum(_dec(m[f]) for m in messages.values() if m.get(f) is not None) for f in STREAM_FIELDS}
    return {"fields": {k: str(v) for k, v in fields.items()}, "model": model, "messages": len(messages)}


def iter_records(store: Store, invocation_ids: Iterable[str]) -> list[dict]:
    return [redact(record(store, i)) for i in invocation_ids]
