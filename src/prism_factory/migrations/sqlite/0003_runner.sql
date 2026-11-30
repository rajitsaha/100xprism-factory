-- 0003 · worktrees, attempts with leases, invocations, durable handoffs, evidence.

CREATE TABLE worktrees (
  id           INTEGER PRIMARY KEY,           -- stable worktree ID; never reused
  repo_id      INTEGER NOT NULL REFERENCES repos(id),
  task_pk      INTEGER NOT NULL REFERENCES tasks(id),
  name         TEXT NOT NULL,                 -- may be reused by a later worktree
  path         TEXT NOT NULL,
  branch       TEXT NOT NULL,
  base_sha     TEXT NOT NULL,
  head_sha     TEXT,
  status       TEXT NOT NULL DEFAULT 'active', -- active | removal_pending | removed | retained
  reserved_for INTEGER,                       -- attempt scheduled to reuse it
  cleanup_note TEXT,
  created_at   TEXT NOT NULL,
  removed_at   TEXT
);
CREATE INDEX worktrees_task ON worktrees (task_pk);

CREATE TABLE attempts (
  id               INTEGER PRIMARY KEY,
  task_pk          INTEGER NOT NULL REFERENCES tasks(id),
  number           INTEGER NOT NULL,
  worktree_id      INTEGER REFERENCES worktrees(id),
  lease_token      TEXT NOT NULL,
  lease_expires_at TEXT NOT NULL,
  status           TEXT NOT NULL DEFAULT 'active', -- active | succeeded | failed | expired | abandoned | cancelled | superseded
  base_sha         TEXT NOT NULL,
  head_sha         TEXT,
  plan_revision    INTEGER NOT NULL,
  policy_digest    TEXT,
  next_action      TEXT,
  outcome          TEXT,
  created_at       TEXT NOT NULL,
  ended_at         TEXT,
  UNIQUE (task_pk, number)
);
-- At most one live attempt per task.
CREATE UNIQUE INDEX attempts_one_active ON attempts (task_pk) WHERE status = 'active';

CREATE TABLE invocations (
  id             TEXT PRIMARY KEY,            -- INV-<random>
  attempt_id     INTEGER NOT NULL REFERENCES attempts(id),
  worktree_id    INTEGER REFERENCES worktrees(id),
  role           TEXT NOT NULL,               -- worker | reviewer
  model          TEXT,
  inbox          TEXT NOT NULL,
  context        TEXT NOT NULL DEFAULT '{}',  -- redacted brief summary, source revisions, tools
  status         TEXT NOT NULL DEFAULT 'starting', -- starting | running | handed_off | exited | failed | timed_out
  pid            INTEGER,
  pgid           INTEGER,
  proc_start     TEXT,
  terminal_id    TEXT,
  exit_code      INTEGER,
  cleanup_status TEXT NOT NULL DEFAULT 'none', -- none | pending | confirmed
  started_at     TEXT NOT NULL,
  ended_at       TEXT,
  active_seconds REAL
);
CREATE INDEX invocations_attempt ON invocations (attempt_id);
CREATE INDEX invocations_worktree ON invocations (worktree_id);

CREATE TABLE handoffs (
  id            INTEGER PRIMARY KEY,
  invocation_id TEXT NOT NULL UNIQUE REFERENCES invocations(id),
  attempt_id    INTEGER NOT NULL REFERENCES attempts(id),
  worktree_id   INTEGER REFERENCES worktrees(id),
  kind          TEXT NOT NULL,                -- checkpoint | handoff | closeout
  path          TEXT,
  content_hash  TEXT NOT NULL,
  document      TEXT NOT NULL,
  sha           TEXT,
  result        TEXT NOT NULL,
  next_action   TEXT,
  accepted_at   TEXT NOT NULL
);

CREATE TABLE evidence (
  id          INTEGER PRIMARY KEY,
  task_pk     INTEGER NOT NULL REFERENCES tasks(id),
  attempt_id  INTEGER REFERENCES attempts(id),
  kind        TEXT NOT NULL,                  -- local_check | review | ci | regression | merge | ...
  check_id    TEXT,
  result      TEXT NOT NULL,                  -- pass | fail | pending | stale
  sha         TEXT,
  sha_kind    TEXT,                           -- head | candidate | merged | artifact
  url         TEXT,
  source      TEXT NOT NULL,
  revision    INTEGER,
  detail      TEXT NOT NULL DEFAULT '{}',
  created_at  TEXT NOT NULL
);
CREATE INDEX evidence_task ON evidence (task_pk, kind);
