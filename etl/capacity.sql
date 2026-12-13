-- Optional daily metadata only. Apply manually with the schema owner.
BEGIN;
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '10s';
CREATE SCHEMA IF NOT EXISTS rank_store;
CREATE TABLE IF NOT EXISTS rank_store.capacity_daily (
    sampled_at timestamptz NOT NULL DEFAULT now(),
    day_utc date GENERATED ALWAYS AS ((sampled_at AT TIME ZONE 'UTC')::date) STORED PRIMARY KEY,
    database_bytes bigint NOT NULL CHECK (database_bytes >= 0),
    parts jsonb NOT NULL CHECK (jsonb_typeof(parts) = 'object'),
    mount_host text,
    mount_path text,
    mount_device text,
    total_bytes bigint,
    free_bytes bigint,
    CHECK (num_nonnulls(mount_host, mount_path, mount_device, total_bytes, free_bytes) IN (0, 5)),
    CHECK (total_bytes > 0 AND free_bytes BETWEEN 0 AND total_bytes)
);
COMMIT;
