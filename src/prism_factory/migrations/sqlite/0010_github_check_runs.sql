CREATE TABLE github_check_runs (
  task_pk     INTEGER NOT NULL REFERENCES tasks(id),
  run_id      TEXT NOT NULL,
  pr_number   INTEGER NOT NULL,
  name        TEXT NOT NULL,
  sha         TEXT NOT NULL,
  status      TEXT NOT NULL,
  conclusion  TEXT,
  url         TEXT,
  started_at  TEXT,
  observed_at TEXT NOT NULL,
  PRIMARY KEY (task_pk, run_id)
);
