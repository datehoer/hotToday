-- Apply after current_board.sql and history.sql. No source or topic DDL.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='20s';
CREATE TABLE IF NOT EXISTS rank_store.board_inbox (
    source text NOT NULL CHECK (source ~ '^[a-z0-9_]+$'),
    source_row_id bigint NOT NULL,
    captured_at bigint NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY (source, source_row_id)
);
CREATE INDEX IF NOT EXISTS board_inbox_latest ON rank_store.board_inbox
    (source, captured_at DESC, source_row_id DESC);

-- Independent of capture time. Even late snapshots have a new sequence ID.
-- Keep this boundary after rollback so retries can verify the original range.
CREATE TABLE IF NOT EXISTS rank_store.primary_source (
    source text PRIMARY KEY,
    first_row_id bigint NOT NULL CHECK (first_row_id > 0),
    last_row_id bigint NOT NULL CHECK (last_row_id >= first_row_id),
    row_count bigint NOT NULL DEFAULT 1 CHECK (row_count > 0),
    sequence_name text NOT NULL,
    last_legacy_at bigint,
    active boolean NOT NULL DEFAULT true
);
COMMIT;
