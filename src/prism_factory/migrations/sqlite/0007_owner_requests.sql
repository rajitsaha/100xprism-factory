-- 0007 · owner actions submitted while another process holds the controller lock.
-- The running controller applies them in order under its lock.

CREATE TABLE owner_requests (
  id           INTEGER PRIMARY KEY,
  repo_id      INTEGER NOT NULL REFERENCES repos(id),
  task_id      TEXT NOT NULL,
  action       TEXT NOT NULL,                  -- pause | resume | cancel | retry
  owner        TEXT,
  args         TEXT NOT NULL DEFAULT '{}',
  status       TEXT NOT NULL DEFAULT 'pending', -- pending | applied | refused
  result       TEXT,
  submitted_at TEXT NOT NULL,
  applied_at   TEXT
);
CREATE INDEX owner_requests_pending ON owner_requests (repo_id, status, id);
