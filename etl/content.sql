-- Apply before starting the API, scheduler and workers. Does not touch rank tables.
BEGIN;
SET LOCAL lock_timeout='3s';
CREATE SCHEMA IF NOT EXISTS content;
CREATE TABLE IF NOT EXISTS content.source (
    source text PRIMARY KEY CHECK (source ~ '^[a-z0-9_]+$'),
    config jsonb NOT NULL,
    interval_override integer CHECK (interval_override BETWEEN 300 AND 2592000),
    next_due timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE content.source ADD COLUMN IF NOT EXISTS network_override jsonb NOT NULL DEFAULT '{}';
-- Diagnostics have one independent slot per source. No content, cookies or headers.
CREATE TABLE IF NOT EXISTS content.network_test (
    source text PRIMARY KEY REFERENCES content.source ON DELETE CASCADE,
    state text NOT NULL CHECK (state IN ('queued','running','done','failed')),
    queued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    started_at timestamptz,
    finished_at timestamptz,
    results jsonb NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS content.collection_job (
    id uuid PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    request jsonb NOT NULL
);
-- A run can satisfy many callers. Results remain tied to the original job.
CREATE TABLE IF NOT EXISTS content.collection_run (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source text NOT NULL REFERENCES content.source,
    url text NOT NULL DEFAULT '',
    details boolean NOT NULL,
    item_limit smallint NOT NULL CHECK(item_limit BETWEEN 1 AND 25),
    priority smallint NOT NULL DEFAULT 0,
    state text NOT NULL CHECK (state IN ('queued','running','ok','failed')),
    queued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    started_at timestamptz,
    finished_at timestamptz,
    attempts integer NOT NULL DEFAULT 0,
    stats jsonb NOT NULL DEFAULT '{}',
    board jsonb
);
CREATE INDEX IF NOT EXISTS run_ready ON content.collection_run(priority DESC,id) WHERE state IN ('queued','running');
CREATE INDEX IF NOT EXISTS run_recent ON content.collection_run(source,url,finished_at DESC) WHERE state='ok';
CREATE INDEX IF NOT EXISTS run_history ON content.collection_run(source,id DESC);
CREATE INDEX IF NOT EXISTS run_reliability ON content.collection_run(source,finished_at DESC)
    INCLUDE(state) WHERE url='' AND state IN ('ok','failed');
CREATE TABLE IF NOT EXISTS content.job_run (
    job_id uuid NOT NULL REFERENCES content.collection_job,
    source text NOT NULL,
    run_id bigint REFERENCES content.collection_run,
    -- cached miss has no run; never misreport it as a failed network attempt
    origin text NOT NULL CHECK (origin IN ('new','shared','cache','miss')),
    fallback_id bigint REFERENCES content.collection_run,
    PRIMARY KEY (job_id,source)
);
CREATE TABLE IF NOT EXISTS content.article (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source text NOT NULL REFERENCES content.source,
    identity_key text NOT NULL,
    url text NOT NULL,
    first_seen timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_seen timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (source,identity_key)
);
CREATE INDEX IF NOT EXISTS article_url ON content.article(source,url);
CREATE TABLE IF NOT EXISTS content.article_version (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    article_id bigint NOT NULL REFERENCES content.article,
    fetched_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    digest text NOT NULL,
    published_at timestamptz,
    published_day date,
    kind text NOT NULL CHECK(kind IN ('article','abstract','dataset','lead')),
    payload jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS version_latest ON content.article_version(article_id,id DESC);
CREATE INDEX IF NOT EXISTS version_time ON content.article_version(published_at DESC);
CREATE TABLE IF NOT EXISTS content.attachment (
    version_id bigint REFERENCES content.article_version,
    ordinal integer, data jsonb NOT NULL, PRIMARY KEY (version_id,ordinal)
);
CREATE TABLE IF NOT EXISTS content.dataset (
    version_id bigint REFERENCES content.article_version,
    ordinal integer, data jsonb NOT NULL, PRIMARY KEY (version_id,ordinal)
);
CREATE TABLE IF NOT EXISTS content.run_item (
    run_id bigint REFERENCES content.collection_run,
    version_id bigint REFERENCES content.article_version,
    ordinal integer NOT NULL, PRIMARY KEY (run_id,version_id)
);
-- Observation metadata can vary between runs without changing the article.
ALTER TABLE content.run_item ADD COLUMN IF NOT EXISTS observed jsonb NOT NULL DEFAULT '{}';
ALTER TABLE content.run_item ADD COLUMN IF NOT EXISTS position_in_channel integer;
CREATE INDEX IF NOT EXISTS run_by_version ON content.run_item(version_id,run_id);
-- The run can be shared by callers with different limits, or by a single URL lookup.
-- One projection serves both the results page and collection-scoped snapshots.
CREATE OR REPLACE VIEW content.job_item AS
  SELECT jr.job_id,jr.source,ri.run_id,ri.version_id,ri.ordinal,ri.observed
  FROM content.job_run jr
  JOIN content.collection_job j ON j.id=jr.job_id
  LEFT JOIN content.collection_run r ON r.id=jr.run_id
  JOIN content.collection_run used ON used.id=CASE WHEN r.state='ok' THEN jr.run_id ELSE jr.fallback_id END
  JOIN content.run_item ri ON ri.run_id=used.id
  JOIN content.article_version v ON v.id=ri.version_id
  WHERE CASE WHEN j.request->>'url' IS NULL
        THEN coalesce(ri.position_in_channel,ri.ordinal+1)<=(j.request->>'limit')::int
        ELSE j.request->>'url' IN (used.url,v.payload->>'hot_url',v.payload->>'discovery_url',v.payload->>'canonical_url')
        END;
CREATE TABLE IF NOT EXISTS content.snapshot (
    id uuid PRIMARY KEY,
    name text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    since_at timestamptz NOT NULL, cutoff timestamptz NOT NULL,
    job_id uuid REFERENCES content.collection_job,
    options jsonb NOT NULL, report jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS content.snapshot_item (
    snapshot_id uuid REFERENCES content.snapshot, ordinal integer NOT NULL,
    version_id bigint NOT NULL REFERENCES content.article_version,
    PRIMARY KEY (snapshot_id,ordinal), UNIQUE (snapshot_id,version_id)
);
ALTER TABLE content.snapshot_item ADD COLUMN IF NOT EXISTS observed jsonb NOT NULL DEFAULT '{}';
-- Publisher PDF cache. Deliberately outside article, job and snapshot projections.
CREATE TABLE IF NOT EXISTS content.nature_pdf (
    doi text PRIMARY KEY, title text NOT NULL, pdf_url text NOT NULL,
    license_url text NOT NULL CHECK (license_url IN
       ('https://creativecommons.org/licenses/by/4.0','https://creativecommons.org/licenses/by-nc-nd/4.0')),
    pdf_sha256 text NOT NULL CHECK (pdf_sha256 ~ '^[a-f0-9]{64}$'),
    pdf_parser text NOT NULL, pdf_pages integer NOT NULL CHECK (pdf_pages BETWEEN 2 AND 128),
    content text NOT NULL CHECK (length(content) >= 5000),
    fetched_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
REVOKE ALL ON content.nature_pdf FROM PUBLIC;
-- Public copy review dates are independent of the RSS feed window.
CREATE TABLE IF NOT EXISTS content.nature_review (
    doi text PRIMARY KEY, url text NOT NULL, published date NOT NULL,
    next_check timestamptz, checked_at timestamptz, last_run bigint,
    status text NOT NULL, evidence jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS nature_review_due ON content.nature_review(next_check)
    WHERE next_check IS NOT NULL;
REVOKE ALL ON content.nature_review FROM PUBLIC;
COMMIT;
