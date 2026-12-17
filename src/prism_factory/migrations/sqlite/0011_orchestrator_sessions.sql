-- The interactive agent session (Claude Code or Codex) that ran state-changing Factory commands,
-- one row per session, day and epic. The ledger prices that session's usage on those days as the
-- epic's orchestration. epic_pk 0 means a command that names no epic.
CREATE TABLE orchestrator_sessions (
  repo_id     INTEGER NOT NULL REFERENCES repos(id),
  epic_pk     INTEGER NOT NULL DEFAULT 0,
  tool        TEXT NOT NULL CHECK (tool IN ('claude-code', 'codex')),
  session_id  TEXT NOT NULL,
  day         TEXT NOT NULL,
  commands    INTEGER NOT NULL DEFAULT 1,
  first_at    TEXT NOT NULL,
  last_at     TEXT NOT NULL,
  PRIMARY KEY (repo_id, epic_pk, tool, session_id, day)
);
