-- Optional metadata only. Heavy index builds run separately, outside transactions.
BEGIN;
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '10s';
CREATE SCHEMA IF NOT EXISTS rank_store;
CREATE TABLE IF NOT EXISTS rank_store.window_index (
    index_name text PRIMARY KEY,
    cutoff bigint NOT NULL CHECK (cutoff > 0),
    active boolean NOT NULL DEFAULT false,
    index_oid oid NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_activated_at timestamptz,
    CHECK (index_name = 'idx_hot_topic_window_' || cutoff::text)
);
CREATE UNIQUE INDEX IF NOT EXISTS window_index_one_active
    ON rank_store.window_index (active) WHERE active;
COMMIT;
