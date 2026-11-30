-- 0001 · repos, epics, immutable plan revisions, tasks, and ordered events.

CREATE TABLE schema_migrations (
  version    INTEGER PRIMARY KEY,
  name       TEXT NOT NULL,
  applied_at TEXT NOT NULL
);

CREATE TABLE repos (
  id           INTEGER PRIMARY KEY,
  canonical    TEXT NOT NULL UNIQUE,          -- github.com/<owner>/<name>
  origin_url   TEXT NOT NULL,                 -- credentials redacted
  confirmed_at TEXT NOT NULL,
  created_at   TEXT NOT NULL
);

CREATE TABLE epics (
  id               INTEGER PRIMARY KEY,
  repo_id          INTEGER NOT NULL REFERENCES repos(id),
  number           INTEGER NOT NULL CHECK (number > 0),
  epic_id          TEXT NOT NULL,             -- EPIC-<number>
  title            TEXT NOT NULL,
  owner            TEXT NOT NULL,
  status           TEXT NOT NULL DEFAULT 'draft',
  current_revision INTEGER NOT NULL,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  UNIQUE (repo_id, number),
  UNIQUE (repo_id, epic_id)
);

CREATE TABLE plan_revisions (
  id         INTEGER PRIMARY KEY,
  epic_pk    INTEGER NOT NULL REFERENCES epics(id),
  revision   INTEGER NOT NULL CHECK (revision > 0),
  document   TEXT NOT NULL,                   -- canonical JSON with final task IDs
  digest     TEXT NOT NULL,                   -- sha256 of document
  created_at TEXT NOT NULL,
  UNIQUE (epic_pk, revision)
);

CREATE TRIGGER plan_revisions_immutable_update BEFORE UPDATE ON plan_revisions
BEGIN SELECT RAISE(ABORT, 'plan revisions are immutable'); END;
CREATE TRIGGER plan_revisions_immutable_delete BEFORE DELETE ON plan_revisions
BEGIN SELECT RAISE(ABORT, 'plan revisions are immutable'); END;

CREATE TABLE tasks (
  id          INTEGER PRIMARY KEY,
  repo_id     INTEGER NOT NULL REFERENCES repos(id),
  number      INTEGER NOT NULL CHECK (number > 0),
  task_id     TEXT NOT NULL,                  -- TASK-<number>
  epic_pk     INTEGER NOT NULL REFERENCES epics(id),
  title       TEXT NOT NULL,
  state       TEXT NOT NULL DEFAULT 'draft',
  priority    INTEGER NOT NULL DEFAULT 0,
  created_rev INTEGER NOT NULL,
  removed_rev INTEGER,                        -- revision that dropped the task, if any
  UNIQUE (repo_id, number),
  UNIQUE (repo_id, task_id)
);

CREATE TABLE events (
  seq         INTEGER PRIMARY KEY AUTOINCREMENT,
  type        TEXT NOT NULL,
  at          TEXT NOT NULL,
  repo_id     INTEGER REFERENCES repos(id),
  entity_type TEXT,
  entity_id   TEXT,
  payload     TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX events_repo_seq ON events (repo_id, seq);
CREATE INDEX tasks_epic ON tasks (epic_pk);
