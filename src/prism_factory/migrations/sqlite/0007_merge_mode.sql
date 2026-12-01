-- 0007 · the owner's per-task merge mode (EXEC-03). NULL follows the plan policy.

ALTER TABLE tasks ADD COLUMN merge_mode TEXT;
