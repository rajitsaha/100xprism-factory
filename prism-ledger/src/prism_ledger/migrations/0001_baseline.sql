-- 0001: the ledger as it was before the portal (raw rows, history, session usage, runs, views).
CREATE SCHEMA IF NOT EXISTS ledger;

-- Latest copy of every source row, stored verbatim so schema drift in the
-- source tools never breaks collection.
CREATE TABLE IF NOT EXISTS ledger.raw_rows (
  source       TEXT NOT NULL,          -- factory | tokens
  host         TEXT NOT NULL,          -- machine the row came from
  lineage      TEXT NOT NULL DEFAULT '', -- which Factory database history (ids restart in a rebuilt one)
  tbl          TEXT NOT NULL,
  pk           TEXT NOT NULL,
  data         JSONB NOT NULL,
  row_hash     TEXT NOT NULL,
  first_seen   TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_seen    TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (source, host, lineage, tbl, pk)
);

-- Append-only audit trail: one row each time a source row is first seen or changes.
CREATE TABLE IF NOT EXISTS ledger.raw_history (
  id           BIGSERIAL PRIMARY KEY,
  source       TEXT NOT NULL,
  host         TEXT NOT NULL,
  lineage      TEXT NOT NULL DEFAULT '',
  tbl          TEXT NOT NULL,
  pk           TEXT NOT NULL,
  data         JSONB NOT NULL,
  row_hash     TEXT NOT NULL,
  observed_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS raw_history_key ON ledger.raw_history (source, host, tbl, pk);

-- Ledgers created before lineages: existing rows become the first lineage ('').
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                 WHERE table_schema = 'ledger' AND table_name = 'raw_rows' AND column_name = 'lineage') THEN
    ALTER TABLE ledger.raw_rows ADD COLUMN lineage TEXT NOT NULL DEFAULT '';
    ALTER TABLE ledger.raw_rows DROP CONSTRAINT raw_rows_pkey;
    ALTER TABLE ledger.raw_rows ADD PRIMARY KEY (source, host, lineage, tbl, pk);
  END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                 WHERE table_schema = 'ledger' AND table_name = 'raw_history' AND column_name = 'lineage') THEN
    ALTER TABLE ledger.raw_history ADD COLUMN lineage TEXT NOT NULL DEFAULT '';
  END IF;
END $$;

-- Claude session usage flattened to day x model (from token-economics summaries).
CREATE TABLE IF NOT EXISTS ledger.session_usage (
  host           TEXT NOT NULL,
  session_key    TEXT NOT NULL,
  tool           TEXT NOT NULL,
  project        TEXT,
  day            DATE NOT NULL,
  model          TEXT NOT NULL,
  input_tokens   BIGINT NOT NULL DEFAULT 0,
  output_tokens  BIGINT NOT NULL DEFAULT 0,
  cache_read_tokens     BIGINT NOT NULL DEFAULT 0,
  cache_creation_tokens BIGINT NOT NULL DEFAULT 0,
  collected_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (host, session_key, day, model)
);

CREATE TABLE IF NOT EXISTS ledger.runs (
  id           BIGSERIAL PRIMARY KEY,
  host         TEXT NOT NULL,
  started_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at  TIMESTAMPTZ,
  status       TEXT NOT NULL DEFAULT 'running',
  rows_seen    INTEGER,
  rows_changed INTEGER,
  detail       TEXT
);

-- Factory invocations with tokens, cost and their repo / epic / task.
-- cost_usd stays NULL when cost_source is 'unknown': never reported as zero.
-- Factory invocations with tokens, cost and their repo / epic / task.
-- Joins stay inside one lineage, and an invocation id (INV-<random>) is unique,
-- so each invocation is counted once, from its newest copy.
CREATE OR REPLACE VIEW ledger.factory_usage AS
WITH f AS (
  SELECT host, lineage, data->>'invocation_id' AS inv,
         jsonb_object_agg(data->>'field', data->>'value') AS v
  FROM ledger.raw_rows WHERE source='factory' AND tbl='usage_fields'
  GROUP BY host, lineage, data->>'invocation_id'
), u AS (
  SELECT DISTINCT ON (data->>'invocation_id') host, lineage, data
  FROM ledger.raw_rows WHERE source='factory' AND tbl='usage'
  ORDER BY data->>'invocation_id', data->>'updated_at' DESC NULLS LAST, lineage DESC, last_seen DESC
)
SELECT u.host,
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
LEFT JOIN f ON f.host=u.host AND f.lineage=u.lineage AND f.inv=u.data->>'invocation_id'
LEFT JOIN ledger.raw_rows i ON i.source='factory' AND i.host=u.host AND i.lineage=u.lineage AND i.tbl='invocations' AND i.pk=u.data->>'invocation_id'
LEFT JOIN ledger.raw_rows a ON a.source='factory' AND a.host=u.host AND a.lineage=u.lineage AND a.tbl='attempts' AND a.pk=i.data->>'attempt_id'
LEFT JOIN ledger.raw_rows t ON t.source='factory' AND t.host=u.host AND t.lineage=u.lineage AND t.tbl='tasks' AND t.pk=a.data->>'task_pk'
LEFT JOIN ledger.raw_rows e ON e.source='factory' AND e.host=u.host AND e.lineage=u.lineage AND e.tbl='epics' AND e.pk=COALESCE(t.data->>'epic_pk','')
LEFT JOIN ledger.raw_rows r ON r.source='factory' AND r.host=u.host AND r.lineage=u.lineage AND r.tbl='repos' AND r.pk=u.data->>'repo_id';

CREATE OR REPLACE VIEW ledger.factory_infra_costs AS
SELECT c.host, r.data->>'canonical' AS repo, c.data->>'kind' AS kind,
       c.data->>'scope' AS scope, c.data->>'scope_ref' AS scope_ref,
       (c.data->>'amount_usd')::numeric AS amount_usd, c.data->>'source' AS cost_source,
       (c.data->>'at')::timestamptz AS at
FROM ledger.raw_rows c
LEFT JOIN ledger.raw_rows r ON r.source='factory' AND r.host=c.host AND r.lineage=c.lineage AND r.tbl='repos' AND r.pk=c.data->>'repo_id'
WHERE c.source='factory' AND c.tbl='infra_costs';

CREATE OR REPLACE VIEW ledger.spend_by_task AS
SELECT repo, epic, task, issue, pr,
       count(*) AS invocations,
       sum(cost_usd) AS known_cost_usd,
       count(*) FILTER (WHERE cost_usd IS NULL) AS unknown_cost_invocations,
       sum(input_tokens+output_tokens+cache_read_tokens+cache_creation_tokens) AS total_tokens,
       min(at) AS first_at, max(at) AS last_at
FROM ledger.factory_usage GROUP BY 1,2,3,4,5;

CREATE OR REPLACE VIEW ledger.spend_by_day AS
SELECT date_trunc('day', at)::date AS day, repo, model,
       sum(cost_usd) AS known_cost_usd,
       count(*) FILTER (WHERE cost_usd IS NULL) AS unknown_cost_invocations,
       sum(input_tokens+output_tokens+cache_read_tokens+cache_creation_tokens) AS total_tokens
FROM ledger.factory_usage GROUP BY 1,2,3;

CREATE OR REPLACE VIEW ledger.session_tokens_by_day AS
SELECT day, tool, project, model,
       sum(input_tokens) AS input_tokens, sum(output_tokens) AS output_tokens,
       sum(cache_read_tokens) AS cache_read_tokens, sum(cache_creation_tokens) AS cache_creation_tokens
FROM ledger.session_usage GROUP BY 1,2,3,4;
