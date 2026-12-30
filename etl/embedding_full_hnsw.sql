-- Optional recovery only. Run with psql in autocommit mode after checking disk and WAL.
-- Never adopt an existing/invalid object with the same name.
\set ON_ERROR_STOP on
SET search_path = pg_catalog, public;
SET lock_timeout = '3s';
CREATE INDEX CONCURRENTLY idx_hot_topic_embedding
    ON public.hot_topic_embedding USING hnsw (embedding public.vector_cosine_ops);
RESET lock_timeout;
RESET search_path;
