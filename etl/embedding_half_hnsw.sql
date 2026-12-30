-- Optional, expensive. Use psql in autocommit mode on an approved host with headroom.
-- Keeps the full vector column and existing HNSW. Never run from application startup.
\set ON_ERROR_STOP on
SET lock_timeout = '3s';
DO $check$
DECLARE
    installed text;
BEGIN
    SELECT extversion INTO installed FROM pg_extension WHERE extname = 'vector';
    IF installed IS NULL OR installed !~ '^[0-9]+[.][0-9]+[.][0-9]+$'
       OR string_to_array(installed, '.')::int[] < ARRAY[0,8,0] THEN
        RAISE EXCEPTION 'pgvector >= 0.8.0 required, found %', COALESCE(installed, 'none');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'public.hot_topic_embedding'::regclass AND attname = 'embedding'
          AND atttypid = 'vector'::regtype AND atttypmod = 1536 AND NOT attisdropped
    ) THEN
        RAISE EXCEPTION 'Expected public.hot_topic_embedding.embedding vector(1536)';
    END IF;
END
$check$;

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_hot_topic_embedding_half_hnsw
    ON public.hot_topic_embedding USING hnsw ((embedding::halfvec(1536)) halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- IF NOT EXISTS alone also accepts a previous interrupted build.
DO $check$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_am a ON a.oid = c.relam
        JOIN pg_opclass op ON op.oid = i.indclass[0]
        WHERE i.indexrelid = 'public.idx_hot_topic_embedding_half_hnsw'::regclass
          AND i.indrelid = 'public.hot_topic_embedding'::regclass
          AND a.amname = 'hnsw' AND op.opcname = 'halfvec_cosine_ops'
          AND i.indisvalid AND i.indisready AND i.indpred IS NULL
          AND pg_get_expr(i.indexprs, i.indrelid) = '(embedding)::halfvec(1536)'
    ) THEN
        RAISE EXCEPTION 'Half HNSW missing, invalid or mismatched. Inspect before retrying.';
    END IF;
END
$check$;
RESET lock_timeout;
