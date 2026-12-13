-- Manual migration for HOT_EMBED_QUEUE=1. No changes to public.hot_topic.
BEGIN;
SET LOCAL lock_timeout = '3s';
CREATE SCHEMA IF NOT EXISTS rank_store;

CREATE TABLE IF NOT EXISTS rank_store.embedding_job (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    topic_id        bigint NOT NULL,
    model           text NOT NULL CHECK (model <> ''),
    version         text NOT NULL CHECK (version <> ''),
    input_sha256    bytea NOT NULL CHECK (octet_length(input_sha256) = 32),
    status          text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending','running','retry','failed','succeeded','skipped')),
    attempts        integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    lease_token     uuid,
    lease_until     timestamptz,
    last_error      text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (model, version, input_sha256),
    CHECK ((status = 'running' AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
        OR (status <> 'running' AND lease_token IS NULL AND lease_until IS NULL))
);

-- Only the small active set participates in scheduling and ops polling.
CREATE INDEX IF NOT EXISTS embedding_job_due_idx
    ON rank_store.embedding_job (model, version, next_attempt_at, id)
    WHERE status IN ('pending','running','retry');
CREATE INDEX IF NOT EXISTS embedding_job_status_idx
    ON rank_store.embedding_job (status, next_attempt_at, lease_until)
    WHERE status IN ('pending','running','retry','failed');
COMMIT;
