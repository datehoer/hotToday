-- Apply after current_board.sql. No ALTER on a crawler table or hot_topic.
BEGIN;
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '20s';
CREATE SCHEMA IF NOT EXISTS rank_store;

CREATE TABLE IF NOT EXISTS rank_store.capture (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source text NOT NULL,
    source_row_id bigint NOT NULL,
    captured_at bigint NOT NULL,
    item_count integer NOT NULL CHECK (item_count >= 0),
    payload_sha256 bytea NOT NULL CHECK (octet_length(payload_sha256) = 32),
    UNIQUE (source, source_row_id)
);
CREATE INDEX IF NOT EXISTS capture_time ON rank_store.capture
    (source, captured_at DESC, source_row_id DESC);

-- Index the digest so that even very long URLs fit in the btree. The writer
-- compares the complete value on lookup and refuses a collision.
CREATE TABLE IF NOT EXISTS rank_store.url_dict (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    digest bytea NOT NULL UNIQUE CHECK (digest = sha256(convert_to(url, 'UTF8'))),
    url text NOT NULL
);

CREATE TABLE IF NOT EXISTS rank_store.board_history (
    capture_id bigint REFERENCES rank_store.capture(id) ON DELETE RESTRICT,
    board_no integer NOT NULL CHECK (board_no >= 0),
    board_name text,
    topic_ids bigint[] NOT NULL,
    url_ids bigint[] NOT NULL,
    heats text[] NOT NULL,
    -- One-based position in the original list before cleaning, NULL for
    -- generic recursive extraction. Published rank may differ or be absent.
    positions integer[] NOT NULL,
    ranks integer[] NOT NULL,
    PRIMARY KEY (capture_id, board_no),
    CHECK (cardinality(topic_ids) > 0 AND array_position(topic_ids, NULL) IS NULL
        AND cardinality(topic_ids) = cardinality(url_ids)
        AND cardinality(topic_ids) = cardinality(heats)
        AND cardinality(topic_ids) = cardinality(positions)
        AND cardinality(topic_ids) = cardinality(ranks))
);
CREATE INDEX IF NOT EXISTS history_topics ON rank_store.board_history USING gin (topic_ids);

CREATE TABLE IF NOT EXISTS rank_store.history_cursor (
    source text PRIMARY KEY,
    source_row_id bigint NOT NULL,
    captured_at bigint NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS rank_store.etl_round (
    round_at bigint PRIMARY KEY,
    inserted_titles integer NOT NULL,
    updated_titles integer NOT NULL,
    captures integer NOT NULL,
    failed_sources integer NOT NULL
);
-- A failed crawl is not evidence that a topic left a board. Keep only the
-- outcome, without URLs, exceptions or any credentials from ops.run.
CREATE TABLE IF NOT EXISTS rank_store.crawl_failure (
    source text NOT NULL,
    round_at bigint NOT NULL,
    status text NOT NULL CHECK (status IN ('error','empty')),
    PRIMARY KEY (source, round_at)
);

-- A late capture reopens just its own day. Publication and removal of the
-- pending marker are atomic. Failed days retry independently.
CREATE TABLE IF NOT EXISTS rank_store.raw_pending (
    source text NOT NULL,
    day_utc date NOT NULL,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source,day_utc)
);
CREATE INDEX IF NOT EXISTS raw_pending_due ON rank_store.raw_pending(next_attempt_at, day_utc);
CREATE TABLE IF NOT EXISTS rank_store.raw_day (
    source text NOT NULL,
    day_utc date NOT NULL,
    revision integer NOT NULL CHECK (revision >= 1),
    format_version smallint NOT NULL DEFAULT 1 CHECK (format_version = 1),
    codec text NOT NULL DEFAULT 'zstd-3' CHECK (codec = 'zstd-3'),
    row_count integer NOT NULL CHECK (row_count > 0),
    raw_bytes bigint NOT NULL CHECK (raw_bytes > 0),
    compressed_bytes bigint NOT NULL CHECK (compressed_bytes = octet_length(payload)),
    checksum text NOT NULL CHECK (checksum ~ '^[0-9a-f]{64}$'),
    payload bytea NOT NULL,
    verified_at timestamptz,
    PRIMARY KEY (source, day_utc)
);
ALTER TABLE rank_store.raw_day ALTER COLUMN payload SET STORAGE EXTERNAL;
CREATE INDEX IF NOT EXISTS raw_day_date ON rank_store.raw_day(day_utc);
COMMIT;
