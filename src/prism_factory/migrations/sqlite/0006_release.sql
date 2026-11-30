-- 0006 · release outcomes (written by the release controller) and attempt closeouts.

CREATE TABLE releases (
  id              INTEGER PRIMARY KEY,
  epic_pk         INTEGER NOT NULL REFERENCES epics(id),
  target          TEXT NOT NULL,                 -- staging | production
  sha             TEXT NOT NULL,                 -- pinned merged SHA
  artifact_digest TEXT,
  baseline_digest TEXT,                          -- prior eligible digest for recovery
  deployment_id   TEXT,
  status          TEXT NOT NULL,                 -- in_progress | verified | rolled_back | failed
  policy          TEXT NOT NULL DEFAULT '{}',
  evidence        TEXT NOT NULL DEFAULT '{}',
  started_at      TEXT NOT NULL,
  completed_at    TEXT
);
CREATE INDEX releases_epic ON releases (epic_pk, id);

-- A durable record for an attempt that ended without a handoff, saved before
-- its worktree may be removed.
CREATE TABLE closeouts (
  attempt_id     INTEGER PRIMARY KEY REFERENCES attempts(id),
  outcome        TEXT NOT NULL,
  last_sha       TEXT,
  evidence       TEXT NOT NULL DEFAULT '{}',
  handoff_status TEXT NOT NULL,                 -- none | accepted
  requested_by   TEXT NOT NULL,
  created_at     TEXT NOT NULL
);
