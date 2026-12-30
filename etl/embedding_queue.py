"""Durable embedding work, enabled only after applying embedding_job.sql.

The queue stores ownership and provenance. Full vectors live in public.hot_topic_embedding.
Each transaction ends before an HTTP request is started.
"""
import asyncio
import time
import uuid
from typing import NamedTuple

from psycopg2.extras import execute_values


MAX_ATTEMPTS = 5
LEASE_SECONDS = 300
MAX_BATCH = 128
MAX_REQUESTS = 128
MAX_RUN_SECONDS = 600
SEED_PAGE = 1000
# Reject a bad batch once, then isolate individual inputs on a later round.
ISOLATE = {"http_400", "http_413", "http_422", "invalid_response", "invalid_vector"}

# Keep the exact input used in embedding_backfill.run_legacy, including whitespace.
TEXT_SQL = "(t.source || ': ' || t.title)"
HASH_SQL = f"sha256(convert_to({TEXT_SQL}, 'UTF8'))"


class Claim(NamedTuple):
    token: str
    items: list  # (job id, final input)
    consumed: int  # includes jobs closed without sending a request
    failed: int


def enqueue(conn, model, version, limit, table=None):
    """Seed only missing vectors. Existing jobs, including failures, never block later IDs."""
    with conn, conn.cursor() as cur:
        cur.execute("SELECT coalesce(max(id), 0) FROM public.hot_topic")
        end_id = cur.fetchone()[0]
    after = reused = 0
    while limit > 0 and after < end_id:
        page = min(limit, SEED_PAGE)
        with conn, conn.cursor() as cur:
            # A successful job can supply another row only if its original input
            # still matches byte-for-byte. Never borrow pre-existing untracked vectors.
            cur.execute(f"""
                WITH candidates AS MATERIALIZED (
                    SELECT t.id, t.title, t.last_seen, {HASH_SQL} AS fingerprint, prior.embedding AS reusable
                    FROM public.hot_topic t
                    -- Look up one fingerprint at a time, without hashing the job history.
                    LEFT JOIN LATERAL (
                        SELECT j.id, src_e.embedding
                        FROM rank_store.embedding_job j
                        LEFT JOIN public.hot_topic src
                          ON j.status = 'succeeded' AND j.topic_id <> t.id
                         AND src.id = j.topic_id
                         AND (src.source || ': ' || src.title) = {TEXT_SQL}
                        LEFT JOIN public.hot_topic_embedding src_e
                          ON src_e.topic_id = src.id
                        WHERE j.model = %s AND j.version = %s AND j.input_sha256 = {HASH_SQL}
                        LIMIT 1
                    ) prior ON true
                    WHERE NOT t.has_embedding AND t.id > %s AND t.id <= %s
                      AND (%s IS NULL OR t.source = %s)
                      AND (prior.id IS NULL OR prior.embedding IS NOT NULL)
                    ORDER BY t.id LIMIT %s
                ), inserted AS (
                    INSERT INTO rank_store.embedding_job
                        (topic_id, model, version, input_sha256, status, last_error)
                    SELECT id, %s, %s, fingerprint,
                           CASE WHEN title ~ '^[[:space:]]*$' THEN 'skipped' ELSE 'pending' END,
                           CASE WHEN title ~ '^[[:space:]]*$' THEN 'empty_title' END
                    FROM candidates WHERE reusable IS NULL ORDER BY id
                    ON CONFLICT (model, version, input_sha256) DO NOTHING
                ), copied AS (
                    INSERT INTO public.hot_topic_embedding (topic_id, embedding, window_ts)
                    SELECT t.id, c.reusable, ((t.last_seen / 604800) + 1) * 604800
                    FROM candidates c
                    JOIN public.hot_topic t ON t.id = c.id
                    WHERE NOT t.has_embedding AND c.reusable IS NOT NULL
                      AND {HASH_SQL} = c.fingerprint
                    ORDER BY t.id FOR NO KEY UPDATE OF t
                    ON CONFLICT (topic_id) DO NOTHING
                    RETURNING topic_id
                ), marked AS (
                    UPDATE public.hot_topic t SET has_embedding = TRUE
                    FROM copied c
                    WHERE t.id = c.topic_id AND NOT t.has_embedding
                )
                SELECT count(*), max(id), (SELECT count(*) FROM copied) FROM candidates
            """, (model, version, after, end_id, table, table, page, model, version))
            seen, after, copied = cur.fetchone()
        reused += copied
        limit -= seen
        if seen < page:
            break
    return reused


def claim(conn, model, version, cutoff, limit, table=None):
    """Lock only while assigning work. Expired attempts also count toward the cap."""
    token = str(uuid.uuid4())
    items, obsolete, exhausted = [], [], []
    with conn, conn.cursor() as cur:
        cur.execute(f"""
            SELECT j.id, j.attempts, j.last_error, {TEXT_SQL},
                   NOT t.has_embedding AND {HASH_SQL} = j.input_sha256 AS needed
            FROM rank_store.embedding_job j
            LEFT JOIN public.hot_topic t ON t.id = j.topic_id
            WHERE j.model = %s AND j.version = %s AND (%s IS NULL OR t.source = %s)
              AND j.status IN ('pending','running','retry')
              AND CASE WHEN j.status = 'running' THEN j.lease_until
                       ELSE j.next_attempt_at END <= %s
            ORDER BY j.next_attempt_at, j.id
            LIMIT %s FOR UPDATE OF j SKIP LOCKED
        """, (model, version, table, table, cutoff, limit))
        for job_id, attempts, error, text, needed in cur.fetchall():
            if not needed:
                obsolete.append(job_id)
            elif attempts >= MAX_ATTEMPTS:
                exhausted.append(job_id)
            elif error in ISOLATE:
                if not items:
                    items.append((job_id, text))
                break
            else:
                items.append((job_id, text))

        for ids, status, reason in ((obsolete, "skipped", "topic_changed_or_filled"),
                                    (exhausted, "failed", "lease_expired")):
            if ids:
                cur.execute("""
                    UPDATE rank_store.embedding_job
                    SET status = %s, last_error = %s, lease_token = NULL,
                        lease_until = NULL, updated_at = now()
                    WHERE id = ANY(%s)
                """, (status, reason, ids))
        if items:
            cur.execute("""
                UPDATE rank_store.embedding_job
                SET status = 'running', attempts = attempts + 1, lease_token = %s,
                    lease_until = now() + make_interval(secs => %s), updated_at = now()
                WHERE id = ANY(%s)
            """, (token, LEASE_SECONDS, [job_id for job_id, _ in items]))
    return Claim(token, items, len(items) + len(obsolete) + len(exhausted), len(exhausted))


def finish(conn, batch, embeddings, error):
    """Fence late responses by lease. Commit vector and success state together."""
    good, bad = [], []
    if len(embeddings) != len(batch.items):
        raise ValueError("unexpected response size")
    for (job_id, _), vector in zip(batch.items, embeddings):
        if vector is None:
            bad.append(job_id)
        else:
            good.append((job_id, str(vector), batch.token))
    done, failed = 0, batch.failed
    with conn, conn.cursor() as cur:
        if good:
            # Lock topics after the provider returns so concurrent edits are visible
            # when checking the input and computing the window boundary.
            statuses = execute_values(cur, f"""
                WITH owned AS MATERIALIZED (
                    SELECT j.id, j.topic_id, j.input_sha256, v.emb
                    FROM rank_store.embedding_job j
                    JOIN (VALUES %s) AS v(id, emb, token) ON j.id = v.id
                    WHERE j.status = 'running' AND j.lease_token = v.token::uuid
                      AND j.lease_until > clock_timestamp()
                    FOR UPDATE OF j
                ), matched AS (
                    SELECT o.id AS job_id, t.id AS topic_id, o.emb::vector AS emb,
                           ((t.last_seen / 604800) + 1) * 604800 AS window_ts
                    FROM owned o
                    JOIN public.hot_topic t ON t.id = o.topic_id
                    WHERE NOT t.has_embedding AND {HASH_SQL} = o.input_sha256
                    ORDER BY t.id FOR NO KEY UPDATE OF t
                ), inserted AS (
                    INSERT INTO public.hot_topic_embedding (topic_id, embedding, window_ts)
                    SELECT topic_id, emb, window_ts FROM matched
                    ON CONFLICT (topic_id) DO NOTHING
                    RETURNING topic_id
                ), marked AS (
                    UPDATE public.hot_topic t SET has_embedding = TRUE
                    FROM inserted i
                    WHERE t.id = i.topic_id AND NOT t.has_embedding
                ), written AS (
                    SELECT m.job_id AS id FROM matched m JOIN inserted i ON i.topic_id = m.topic_id
                )
                UPDATE rank_store.embedding_job j
                SET status = CASE WHEN w.id IS NULL THEN 'skipped' ELSE 'succeeded' END,
                    last_error = CASE WHEN w.id IS NULL THEN 'topic_changed_or_filled' END,
                    lease_until = NULL, lease_token = NULL, updated_at = now()
                FROM owned o LEFT JOIN written w ON w.id = o.id
                WHERE j.id = o.id RETURNING j.status
            """, good, page_size=MAX_BATCH, fetch=True)
            done = sum(status == "succeeded" for status, in statuses)
        if bad:
            cur.execute("""
                UPDATE rank_store.embedding_job
                SET status = CASE WHEN attempts >= %s THEN 'failed' ELSE 'retry' END,
                    next_attempt_at = now() + make_interval(
                        secs => least(3600, 60 * power(2, attempts - 1))),
                    last_error = %s, lease_until = NULL, lease_token = NULL, updated_at = now()
                WHERE id = ANY(%s) AND status = 'running'
                  AND lease_token = %s AND lease_until > clock_timestamp()
            """, (MAX_ATTEMPTS, error, bad, batch.token))
            failed += cur.rowcount
    return done, failed


async def run_queue(conn, request, model, version, limit, table, batch, concurrency):
    """One bounded pass. A failed provider cannot spin or consume the entire backlog."""
    if not version.strip():
        raise ValueError("HOT_EMBED_VERSION must be non-empty")
    # Even --all is one bounded pass in queue mode. A large set of isolated
    # retries must not turn an hourly round into thousands of individual calls.
    deadline = time.monotonic() + MAX_RUN_SECONDS
    batch = min(batch, MAX_BATCH)
    limit = min(limit, MAX_REQUESTS * batch)
    done = enqueue(conn, model, version, limit, table)
    remaining, failed, requests_left = limit - done, 0, MAX_REQUESTS
    with conn, conn.cursor() as cur:
        # No retry created in this pass can become eligible until another pass.
        cur.execute("SELECT clock_timestamp()")
        cutoff = cur.fetchone()[0]

    async def process(group):
        if not group.items:
            return 0, group.failed, False
        vectors, error = await request([text for _, text in group.items])
        ok, errors = finish(conn, group, vectors, error)
        return ok, errors, bool(error and error not in ISOLATE)

    while remaining > 0 and requests_left and time.monotonic() < deadline:
        groups = []
        for _ in range(min(concurrency, requests_left)):
            if not remaining:
                break
            group = claim(conn, model, version, cutoff, min(batch, remaining), table)
            if not group.consumed:
                break
            groups.append(group)
            requests_left -= int(bool(group.items))
            remaining -= group.consumed
        if not groups:
            break
        counts = await asyncio.gather(*(process(group) for group in groups))
        done += sum(ok for ok, _, _ in counts)
        failed += sum(errors for _, errors, _ in counts)
        if any(outage for _, _, outage in counts):
            break
    return done, failed
