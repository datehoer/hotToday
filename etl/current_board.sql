-- Run before enabling the crawler. This creates only the separate schema and its latest rows table.
-- No changes to existing source tables, existing topic IDs, embeddings or HNSW index.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='20s';
CREATE SCHEMA IF NOT EXISTS rank_store;
CREATE TABLE IF NOT EXISTS rank_store.current_board (
  source text PRIMARY KEY,
  source_row_id bigint NOT NULL,
  captured_at bigint NOT NULL,
  payload jsonb NOT NULL,
  CONSTRAINT current_board_source_name CHECK (source ~ '^[a-z0-9_]+$')
);
COMMIT;
