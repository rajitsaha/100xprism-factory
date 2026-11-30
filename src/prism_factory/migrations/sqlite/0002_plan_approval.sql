-- 0002 · plan approval pins and idempotent external actions.

ALTER TABLE epics ADD COLUMN plan_pr INTEGER;
ALTER TABLE epics ADD COLUMN approved_revision INTEGER;
ALTER TABLE epics ADD COLUMN approved_commit TEXT;
ALTER TABLE epics ADD COLUMN approved_digest TEXT;
ALTER TABLE epics ADD COLUMN policy_digest TEXT;

ALTER TABLE tasks ADD COLUMN issue_number INTEGER;

-- Every GitHub (or other external) write is keyed by a stable operation key
-- persisted *before* the write, so an ambiguous outcome can be reconciled by
-- looking the action up instead of repeating it.
CREATE TABLE external_actions (
  id          INTEGER PRIMARY KEY,
  repo_id     INTEGER NOT NULL REFERENCES repos(id),
  op_key      TEXT NOT NULL UNIQUE,
  kind        TEXT NOT NULL,                  -- plan_pr | issue | task_pr | deployment ...
  target      TEXT NOT NULL,                  -- entity the action is for, e.g. TASK-3
  status      TEXT NOT NULL,                  -- pending | done | failed | unknown
  remote_id   TEXT,
  remote_url  TEXT,
  detail      TEXT NOT NULL DEFAULT '{}',
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);
CREATE INDEX external_actions_status ON external_actions (repo_id, status);
