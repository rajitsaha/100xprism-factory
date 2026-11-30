-- 0004 · task PR, gate pins, fix budget, pause/cancel bookkeeping, CI failure dedupe.

ALTER TABLE tasks ADD COLUMN pr_number INTEGER;
ALTER TABLE tasks ADD COLUMN pr_url TEXT;
ALTER TABLE tasks ADD COLUMN pr_head_sha TEXT;         -- head Factory last observed/published
ALTER TABLE tasks ADD COLUMN candidate_sha TEXT;       -- merge candidate CI must pass on
ALTER TABLE tasks ADD COLUMN candidate_since TEXT;     -- base moved under the same head: only later runs count
ALTER TABLE tasks ADD COLUMN approved_head_sha TEXT;   -- head with passing review + candidate CI
ALTER TABLE tasks ADD COLUMN merge_sha TEXT;           -- observed merged commit on the target
ALTER TABLE tasks ADD COLUMN fix_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN blocked_reason TEXT;
ALTER TABLE tasks ADD COLUMN blocked_decision TEXT;
ALTER TABLE tasks ADD COLUMN blocked_action TEXT;
ALTER TABLE tasks ADD COLUMN blocked_owner TEXT;
ALTER TABLE tasks ADD COLUMN pause_requested_at TEXT;
ALTER TABLE tasks ADD COLUMN paused_from TEXT;
ALTER TABLE tasks ADD COLUMN cancel_reason TEXT;
ALTER TABLE tasks ADD COLUMN successor_task_id TEXT;
ALTER TABLE tasks ADD COLUMN state_changed_at TEXT;

-- A failed required check is acted on once per (candidate, check, run).
CREATE TABLE ci_failures (
  id          INTEGER PRIMARY KEY,
  task_pk     INTEGER NOT NULL REFERENCES tasks(id),
  check_name  TEXT NOT NULL,
  sha         TEXT NOT NULL,
  run_id      TEXT NOT NULL,
  kind        TEXT NOT NULL,                    -- candidate | regression
  action      TEXT NOT NULL,                    -- retry_scheduled | blocked | ignored_duplicate
  created_at  TEXT NOT NULL,
  UNIQUE (task_pk, check_name, sha, run_id, kind)
);
