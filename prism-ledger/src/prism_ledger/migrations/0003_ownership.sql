-- 0003: every ledger row belongs to a member, and Postgres enforces who can read it.
--
-- Existing rows go to the bootstrap admin (ledger.settings 'bootstrap_owner', set when
-- that admin first signs in). Run by `prism-ledger migrate`, which refuses to apply this
-- step before then. Clients older than this release stop at the new keys and write nothing.
DO $$
DECLARE
  v_owner uuid := (SELECT value::uuid FROM ledger.settings WHERE key = 'bootstrap_owner');
BEGIN
  IF v_owner IS NULL THEN
    RAISE EXCEPTION 'ledger.settings has no bootstrap_owner: sign in to the portal as the first admin, then migrate again';
  END IF;
  ALTER TABLE ledger.raw_rows ADD COLUMN IF NOT EXISTS owner_id uuid;
  ALTER TABLE ledger.raw_history ADD COLUMN IF NOT EXISTS owner_id uuid;
  ALTER TABLE ledger.session_usage ADD COLUMN IF NOT EXISTS owner_id uuid;
  ALTER TABLE ledger.runs ADD COLUMN IF NOT EXISTS owner_id uuid;
  UPDATE ledger.raw_rows SET owner_id = v_owner WHERE owner_id IS NULL;
  UPDATE ledger.raw_history SET owner_id = v_owner WHERE owner_id IS NULL;
  UPDATE ledger.session_usage SET owner_id = v_owner WHERE owner_id IS NULL;
  UPDATE ledger.runs SET owner_id = v_owner WHERE owner_id IS NULL;
END $$;

DROP VIEW IF EXISTS ledger.spend_by_task, ledger.spend_by_day, ledger.session_tokens_by_day,
  ledger.factory_infra_costs, ledger.factory_usage;

ALTER TABLE ledger.raw_rows ALTER COLUMN owner_id SET NOT NULL;
ALTER TABLE ledger.raw_history ALTER COLUMN owner_id SET NOT NULL;
ALTER TABLE ledger.session_usage ALTER COLUMN owner_id SET NOT NULL;
ALTER TABLE ledger.runs ALTER COLUMN owner_id SET NOT NULL;
ALTER TABLE ledger.raw_rows DROP CONSTRAINT raw_rows_pkey;
ALTER TABLE ledger.raw_rows ADD PRIMARY KEY (owner_id, source, host, lineage, tbl, pk);
ALTER TABLE ledger.session_usage DROP CONSTRAINT session_usage_pkey;
ALTER TABLE ledger.session_usage ADD PRIMARY KEY (owner_id, host, session_key, day, model);
DROP INDEX IF EXISTS ledger.raw_history_key;
CREATE INDEX raw_history_key ON ledger.raw_history (owner_id, source, host, tbl, pk);
CREATE INDEX IF NOT EXISTS raw_rows_owner_table ON ledger.raw_rows (owner_id, source, tbl);
CREATE INDEX IF NOT EXISTS runs_owner ON ledger.runs (owner_id, id DESC);

-- When each (owner, host, source, lineage) was last collected. Collection bumps one row here
-- instead of rewriting last_seen on every stored row.
CREATE TABLE IF NOT EXISTS ledger.sources_seen (
  owner_id   UUID NOT NULL,
  host       TEXT NOT NULL,
  source     TEXT NOT NULL,
  lineage    TEXT NOT NULL DEFAULT '',
  last_seen  TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (owner_id, host, source, lineage)
);
INSERT INTO ledger.sources_seen (owner_id, host, source, lineage, last_seen)
  SELECT owner_id, host, source, lineage, max(last_seen) FROM ledger.raw_rows GROUP BY 1, 2, 3, 4
  ON CONFLICT DO NOTHING;

-- Bumped by every collection that changes an owner's rows: the portal's cache key.
CREATE TABLE IF NOT EXISTS ledger.owner_versions (
  owner_id    UUID PRIMARY KEY,
  version     BIGINT NOT NULL DEFAULT 0,
  changed_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO ledger.owner_versions (owner_id, version)
  SELECT DISTINCT owner_id, 1 FROM ledger.raw_rows ON CONFLICT DO NOTHING;

-- An upload in progress: begin (manifest), rows (staged), commit (one transaction).
CREATE TABLE IF NOT EXISTS ledger.ingest_sessions (
  id           TEXT PRIMARY KEY,
  owner_id     UUID NOT NULL,
  host         TEXT NOT NULL,
  device_id    TEXT,
  lineage      TEXT NOT NULL DEFAULT '',
  need         JSONB NOT NULL,
  info         JSONB NOT NULL DEFAULT '{}'::jsonb,
  lease_until  TIMESTAMPTZ NOT NULL,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ingest_sessions_host ON ledger.ingest_sessions (owner_id, host);
CREATE TABLE IF NOT EXISTS ledger.ingest_staging (
  ingest_id  TEXT NOT NULL REFERENCES ledger.ingest_sessions (id) ON DELETE CASCADE,
  owner_id   UUID NOT NULL,
  source     TEXT NOT NULL,
  tbl        TEXT NOT NULL,
  pk         TEXT NOT NULL,
  data       JSONB NOT NULL,
  PRIMARY KEY (ingest_id, source, tbl, pk)
);

-- ------------------------------------------------------------------ views (caller's rights)
-- Joins stay inside one owner and lineage. An invocation id is random and unique, so a copy
-- in another lineage, host or account is the same invocation: count it once, from its newest copy.
CREATE VIEW ledger.factory_usage WITH (security_invoker = true) AS
WITH f AS (
  SELECT owner_id, host, lineage, data->>'invocation_id' AS inv,
         jsonb_object_agg(data->>'field', data->>'value') AS v
  FROM ledger.raw_rows WHERE source='factory' AND tbl='usage_fields'
  GROUP BY owner_id, host, lineage, data->>'invocation_id'
), u AS (
  SELECT DISTINCT ON (data->>'invocation_id') owner_id, host, lineage, data
  FROM ledger.raw_rows WHERE source='factory' AND tbl='usage'
  ORDER BY data->>'invocation_id', data->>'updated_at' DESC NULLS LAST, lineage DESC, last_seen DESC
)
SELECT u.owner_id,
       u.host,
       u.data->>'invocation_id' AS invocation_id,
       r.data->>'canonical'     AS repo,
       e.data->>'epic_id'       AS epic,
       t.data->>'task_id'       AS task,
       NULLIF(t.data->>'issue_number','')::int AS issue,
       NULLIF(t.data->>'pr_number','')::int    AS pr,
       u.data->>'role'          AS role,
       u.data->>'model'         AS model,
       u.data->>'cost_source'   AS cost_source,
       u.data->>'status'        AS usage_status,
       (u.data->>'first_at')::timestamptz AS at,
       COALESCE((f.v->>'input_tokens')::bigint,0)          AS input_tokens,
       COALESCE((f.v->>'output_tokens')::bigint,0)         AS output_tokens,
       COALESCE((f.v->>'cache_read_tokens')::bigint,0)     AS cache_read_tokens,
       COALESCE((f.v->>'cache_creation_tokens')::bigint,0) AS cache_creation_tokens,
       CASE WHEN u.data->>'cost_source' = 'unknown' THEN NULL
            ELSE (f.v->>'cost_usd')::numeric END            AS cost_usd,
       (f.v->>'active_seconds')::numeric                    AS active_seconds
FROM u
LEFT JOIN f ON f.owner_id=u.owner_id AND f.host=u.host AND f.lineage=u.lineage AND f.inv=u.data->>'invocation_id'
LEFT JOIN ledger.raw_rows i ON i.owner_id=u.owner_id AND i.source='factory' AND i.host=u.host AND i.lineage=u.lineage AND i.tbl='invocations' AND i.pk=u.data->>'invocation_id'
LEFT JOIN ledger.raw_rows a ON a.owner_id=u.owner_id AND a.source='factory' AND a.host=u.host AND a.lineage=u.lineage AND a.tbl='attempts' AND a.pk=i.data->>'attempt_id'
LEFT JOIN ledger.raw_rows t ON t.owner_id=u.owner_id AND t.source='factory' AND t.host=u.host AND t.lineage=u.lineage AND t.tbl='tasks' AND t.pk=a.data->>'task_pk'
LEFT JOIN ledger.raw_rows e ON e.owner_id=u.owner_id AND e.source='factory' AND e.host=u.host AND e.lineage=u.lineage AND e.tbl='epics' AND e.pk=COALESCE(t.data->>'epic_pk','')
LEFT JOIN ledger.raw_rows r ON r.owner_id=u.owner_id AND r.source='factory' AND r.host=u.host AND r.lineage=u.lineage AND r.tbl='repos' AND r.pk=u.data->>'repo_id';

CREATE VIEW ledger.factory_infra_costs WITH (security_invoker = true) AS
SELECT c.owner_id, c.host, r.data->>'canonical' AS repo, c.data->>'kind' AS kind,
       c.data->>'scope' AS scope, c.data->>'scope_ref' AS scope_ref,
       (c.data->>'amount_usd')::numeric AS amount_usd, c.data->>'source' AS cost_source,
       (c.data->>'at')::timestamptz AS at
FROM ledger.raw_rows c
LEFT JOIN ledger.raw_rows r ON r.owner_id=c.owner_id AND r.source='factory' AND r.host=c.host AND r.lineage=c.lineage
  AND r.tbl='repos' AND r.pk=c.data->>'repo_id'
WHERE c.source='factory' AND c.tbl='infra_costs';

CREATE VIEW ledger.spend_by_task WITH (security_invoker = true) AS
SELECT owner_id, repo, epic, task, issue, pr,
       count(*) AS invocations,
       sum(cost_usd) AS known_cost_usd,
       count(*) FILTER (WHERE cost_usd IS NULL) AS unknown_cost_invocations,
       sum(input_tokens+output_tokens+cache_read_tokens+cache_creation_tokens) AS total_tokens,
       min(at) AS first_at, max(at) AS last_at
FROM ledger.factory_usage GROUP BY 1,2,3,4,5,6;

CREATE VIEW ledger.spend_by_day WITH (security_invoker = true) AS
SELECT owner_id, date_trunc('day', at)::date AS day, repo, model,
       sum(cost_usd) AS known_cost_usd,
       count(*) FILTER (WHERE cost_usd IS NULL) AS unknown_cost_invocations,
       sum(input_tokens+output_tokens+cache_read_tokens+cache_creation_tokens) AS total_tokens
FROM ledger.factory_usage GROUP BY 1,2,3,4;

CREATE VIEW ledger.session_tokens_by_day WITH (security_invoker = true) AS
SELECT owner_id, day, tool, project, model,
       sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens,
       sum(cache_read_tokens) AS cache_read_tokens, sum(cache_creation_tokens) AS cache_creation_tokens
FROM ledger.session_usage GROUP BY 1,2,3,4,5;

-- ------------------------------------------------------------------ row security
DO $$
DECLARE
  t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['raw_rows', 'raw_history', 'session_usage', 'runs', 'sources_seen', 'owner_versions',
                           'ingest_sessions', 'ingest_staging'] LOOP
    EXECUTE format('ALTER TABLE ledger.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE ledger.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS %I ON ledger.%I', t || '_read', t);
    EXECUTE format('DROP POLICY IF EXISTS %I ON ledger.%I', t || '_insert', t);
    EXECUTE format('DROP POLICY IF EXISTS %I ON ledger.%I', t || '_update', t);
    EXECUTE format('DROP POLICY IF EXISTS %I ON ledger.%I', t || '_delete', t);
    -- Read: your own rows; an admin who chose a scope reads exactly that scope (everyone, or one
    -- member's rows without the admin's own mixed in).
    EXECUTE format($p$CREATE POLICY %I ON ledger.%I FOR SELECT TO ledger_user USING (
      (SELECT ledger.is_active()) AND CASE WHEN (SELECT ledger.is_admin()) AND (SELECT ledger.scope()) IS NOT NULL
        THEN (SELECT ledger.scope()) = 'all' OR (SELECT ledger.scope()) = owner_id::text
        ELSE owner_id = (SELECT ledger.uid()) END)$p$,
      t || '_read', t);
    -- Write: only your own rows, only while your account is active.
    EXECUTE format($p$CREATE POLICY %I ON ledger.%I FOR INSERT TO ledger_user
      WITH CHECK ((SELECT ledger.is_active()) AND owner_id = (SELECT ledger.uid()))$p$, t || '_insert', t);
    IF t <> 'raw_history' THEN  -- the history is append-only
      EXECUTE format($p$CREATE POLICY %I ON ledger.%I FOR UPDATE TO ledger_user
        USING ((SELECT ledger.is_active()) AND owner_id = (SELECT ledger.uid()))
        WITH CHECK ((SELECT ledger.is_active()) AND owner_id = (SELECT ledger.uid()))$p$, t || '_update', t);
    END IF;
    IF t IN ('session_usage', 'ingest_sessions', 'ingest_staging') THEN
      EXECUTE format($p$CREATE POLICY %I ON ledger.%I FOR DELETE TO ledger_user
        USING ((SELECT ledger.is_active()) AND owner_id = (SELECT ledger.uid()))$p$, t || '_delete', t);
    END IF;
  END LOOP;
END $$;

GRANT SELECT ON ledger.raw_rows, ledger.raw_history, ledger.session_usage, ledger.runs, ledger.sources_seen,
  ledger.owner_versions, ledger.ingest_sessions, ledger.ingest_staging, ledger.factory_usage,
  ledger.factory_infra_costs, ledger.spend_by_task, ledger.spend_by_day, ledger.session_tokens_by_day TO ledger_user;
GRANT INSERT, UPDATE ON ledger.raw_rows, ledger.session_usage, ledger.runs, ledger.sources_seen, ledger.owner_versions,
  ledger.ingest_sessions, ledger.ingest_staging TO ledger_user;
GRANT INSERT ON ledger.raw_history TO ledger_user;
GRANT DELETE ON ledger.session_usage, ledger.ingest_sessions, ledger.ingest_staging TO ledger_user;
GRANT USAGE ON SEQUENCE ledger.raw_history_id_seq, ledger.runs_id_seq TO ledger_user;

-- Removes everything a member uploaded, their machines and their account (audited).
CREATE OR REPLACE FUNCTION ledger.delete_member_data(p_target uuid)
  RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
  IF NOT ledger.is_admin() THEN
    RAISE EXCEPTION 'admin only' USING ERRCODE = '42501';
  END IF;
  IF p_target = ledger.uid() THEN
    RAISE EXCEPTION 'an admin cannot delete their own account here' USING ERRCODE = '23514';
  END IF;
  DELETE FROM ledger.ingest_sessions WHERE owner_id = p_target;
  DELETE FROM ledger.raw_rows WHERE owner_id = p_target;
  DELETE FROM ledger.raw_history WHERE owner_id = p_target;
  DELETE FROM ledger.session_usage WHERE owner_id = p_target;
  DELETE FROM ledger.runs WHERE owner_id = p_target;
  DELETE FROM ledger.sources_seen WHERE owner_id = p_target;
  DELETE FROM ledger.owner_versions WHERE owner_id = p_target;
  DELETE FROM ledger.devices WHERE user_id = p_target;
  DELETE FROM ledger.portal_sessions WHERE user_id = p_target;
  DELETE FROM ledger.members WHERE user_id = p_target;
  IF to_regclass('auth.users') IS NOT NULL THEN
    EXECUTE 'DELETE FROM auth.users WHERE id = $1' USING p_target;
  END IF;
  PERFORM ledger.audit_write('member.delete', p_target::text, NULL);
END $$;

-- Daily: history older than the retention period goes (raw_rows keeps every current copy).
CREATE OR REPLACE FUNCTION ledger.purge_history(p_keep interval)
  RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
  n bigint;
BEGIN
  DELETE FROM ledger.raw_history WHERE observed_at < now() - p_keep;
  GET DIAGNOSTICS n = ROW_COUNT;
  DELETE FROM ledger.ingest_sessions WHERE lease_until < now() - interval '1 day';
  RETURN n;
END $$;

REVOKE ALL ON FUNCTION ledger.delete_member_data(uuid), ledger.purge_history(interval) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ledger.delete_member_data(uuid) TO ledger_user;
GRANT EXECUTE ON FUNCTION ledger.purge_history(interval) TO portal_login;
