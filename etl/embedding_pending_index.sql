-- Optional. Use psql in autocommit mode, separately from all other migrations.
\set ON_ERROR_STOP on
SET lock_timeout = '3s';
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_hot_topic_has_embedding_pending
    ON public.hot_topic (id) WHERE NOT has_embedding;
DO $check$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_index i
        WHERE i.indexrelid = 'public.idx_hot_topic_has_embedding_pending'::regclass
          AND i.indrelid = 'public.hot_topic'::regclass
          AND i.indisready AND i.indisvalid
          AND pg_get_indexdef(i.indexrelid, 1, true) = 'id'
          AND pg_get_expr(i.indpred, i.indrelid) = '(NOT has_embedding)'
    ) THEN
        RAISE EXCEPTION 'Pending index missing, invalid or mismatched. Inspect before retrying.';
    END IF;
END
$check$;
RESET lock_timeout;
