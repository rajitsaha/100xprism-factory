-- 0005 · metered usage per invocation, cost attribution, and shared-PR allocations.

-- One record per Claude invocation (worker, reviewer, supervisor, intake ...).
CREATE TABLE usage (
  invocation_id TEXT PRIMARY KEY,
  repo_id       INTEGER REFERENCES repos(id),
  role          TEXT,
  model         TEXT,
  scope         TEXT NOT NULL DEFAULT 'derived', -- derived (from attempt) | epic | product | unattributed
  scope_ref     TEXT,                            -- EPIC-n for scope 'epic'
  cost_source   TEXT NOT NULL DEFAULT 'unknown', -- provider | estimated | unknown
  status        TEXT NOT NULL DEFAULT 'partial', -- partial (no exit report yet) | final
  revision      INTEGER NOT NULL DEFAULT 0,      -- bumps on every accepted change
  first_at      TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

-- Latest accepted value per field, with the report rank that set it.
CREATE TABLE usage_fields (
  invocation_id TEXT NOT NULL REFERENCES usage(invocation_id),
  field         TEXT NOT NULL,   -- input_tokens | output_tokens | cache_read_tokens | cache_creation_tokens | cost_usd | active_seconds
  value         TEXT NOT NULL,   -- decimal string at source precision
  rank_exit     INTEGER NOT NULL,-- 1 when set by the exit report (supersedes all others)
  rank_seq      INTEGER NOT NULL,
  PRIMARY KEY (invocation_id, field)
);

-- Every report as received, for idempotent replay and conflict detection.
CREATE TABLE usage_reports (
  invocation_id TEXT NOT NULL,
  seq           INTEGER NOT NULL,
  kind          TEXT NOT NULL,   -- checkpoint | handoff | exit
  payload       TEXT NOT NULL,
  received_at   TEXT NOT NULL,
  PRIMARY KEY (invocation_id, seq)
);

CREATE TABLE usage_conflicts (
  id            INTEGER PRIMARY KEY,
  invocation_id TEXT NOT NULL,
  seq           INTEGER NOT NULL,
  field         TEXT NOT NULL,
  kept          TEXT,
  rejected      TEXT,
  at            TEXT NOT NULL
);

-- Approved weights for a PR shared by several features (sum to 1).
CREATE TABLE pr_allocations (
  repo_id   INTEGER NOT NULL REFERENCES repos(id),
  pr_number INTEGER NOT NULL,
  epic_id   TEXT NOT NULL,
  weight    TEXT NOT NULL,       -- decimal fraction
  PRIMARY KEY (repo_id, pr_number, epic_id)
);

-- CI and infrastructure charges, reported separately from model spend.
CREATE TABLE infra_costs (
  id         INTEGER PRIMARY KEY,
  repo_id    INTEGER REFERENCES repos(id),
  kind       TEXT NOT NULL,      -- ci | infrastructure
  scope      TEXT NOT NULL,      -- pr | epic | product
  scope_ref  TEXT,
  amount_usd TEXT NOT NULL,
  source     TEXT NOT NULL,
  at         TEXT NOT NULL
);
