# -*- coding: utf-8 -*-
"""Generate missing hot_topic vectors. See docs/embedding-queue.md for opt-in jobs."""
import argparse
import asyncio
from contextlib import closing
import math
import os
import sys

import httpx
import psycopg2
from psycopg2.extras import execute_values

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

EMBED_URL = "https://api.hotday.uk/v1/embeddings"
EMBED_MODEL = "text-embedding-3-small"
BATCH = 2048
CONCURRENCY = 2
MAX_RETRIES = 3  # legacy only, durable jobs retry on a later scheduled run
REQUEST_TIMEOUT = 120
DIMENSIONS = 1536


def _load_embed_key():
    key = os.environ.get("HOT_EMBED_KEY", "").strip()
    if key:
        return key

    # Direct CLI runs use the scraper repository's local .env file.
    env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
    try:
        with open(env_path, encoding="utf-8") as env_file:
            for line in env_file:
                name, separator, value = line.partition("=")
                if separator and name.strip() == "HOT_EMBED_KEY":
                    return value.strip().strip('"\'')
    except FileNotFoundError:
        pass
    return ""


EMBED_KEY = _load_embed_key()


def get_conn():
    from config import PG_HOST, PG_PORT, PG_DB, PG_USER, PG_PASSWORD
    return psycopg2.connect(host=PG_HOST, port=PG_PORT, dbname=PG_DB,
                            user=PG_USER, password=PG_PASSWORD,
                            connect_timeout=int(os.getenv("HOT_PG_CONNECT_TIMEOUT", "10")),
                            options="-c lock_timeout=3s -c statement_timeout=60s")


def parse_embeddings(data, count):
    """Align by provider index. Never shift a vector onto a different title."""
    items = data["data"]
    if not isinstance(items, list) or data.get("model", EMBED_MODEL) != EMBED_MODEL:
        raise ValueError("invalid response")
    indexed = any("index" in item for item in items)
    if not indexed and len(items) != count:
        raise ValueError("missing indices")
    seen, vectors = set(), [None] * count
    for position, item in enumerate(items):
        index = item["index"] if indexed else position
        if type(index) is not int or not 0 <= index < count or index in seen:
            raise ValueError("invalid index")
        seen.add(index)
        vector = item.get("embedding")
        if (isinstance(vector, list) and len(vector) == DIMENSIONS
                and all(type(n) in (int, float) and abs(n) <= 65504 and math.isfinite(n)
                        for n in vector) and any(vector)):
            vectors[index] = vector
    return vectors


async def request_embeddings(client, texts):
    """One attempt. Only fixed error codes reach logs or the durable queue."""
    payload = {"model": EMBED_MODEL, "input": texts}
    headers = {"Authorization": f"Bearer {EMBED_KEY}", "Content-Type": "application/json"}
    failed = [None] * len(texts)
    try:
        response = await asyncio.wait_for(
            client.post(EMBED_URL, json=payload, headers=headers, timeout=REQUEST_TIMEOUT),
            timeout=REQUEST_TIMEOUT)
    except (httpx.HTTPError, asyncio.TimeoutError):
        return failed, "transport_error"
    if response.status_code != 200:
        return failed, f"http_{response.status_code}"
    try:
        vectors = parse_embeddings(response.json(), len(texts))
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return failed, "invalid_response"
    return vectors, "invalid_vector" if None in vectors else None


async def embed_batch(client, texts):
    """Legacy mode only. The queue counts each outbound attempt separately."""
    for attempt in range(MAX_RETRIES):
        vectors, error = await request_embeddings(client, texts)
        if error not in ("transport_error", "http_429", "http_500", "http_502",
                         "http_503", "http_504", "invalid_response"):
            break
        if attempt + 1 < MAX_RETRIES:
            await asyncio.sleep(2 ** attempt)
    if error:
        print(f"embedding request: {error}", flush=True)
    return vectors


async def run_legacy(conn, client, limit, table, batch, concurrency):
    # Use a fixed ID range and charge failures against the limit. Each title can be
    # selected at most once per run even when every provider request fails.
    with conn, conn.cursor() as cur:
        cur.execute("SELECT coalesce(max(id), 0) FROM public.hot_topic")
        end_id = cur.fetchone()[0]
    after = done = failed = 0
    while limit > 0 and after < end_id:
        with conn, conn.cursor() as cur:
            cur.execute("""
                SELECT id, source, title FROM public.hot_topic
                WHERE NOT has_embedding AND id > %s AND id <= %s
                  AND (%s IS NULL OR source = %s)
                ORDER BY id LIMIT %s
            """, (after, end_id, table, table, min(limit, batch * concurrency)))
            rows = cur.fetchall()
        if not rows:
            break
        limit -= len(rows)
        after = rows[-1][0]

        async def process(chunk):
            vectors = await embed_batch(client, [f"{s}: {t}" for _, s, t in chunk])
            values = [(i, s, t, str(vector)) for (i, s, t), vector in zip(chunk, vectors or [])
                      if vector is not None]
            if not values:
                return 0, len(chunk)
            with conn, conn.cursor() as cur:
                written = execute_values(cur, """
                    WITH matched AS (
                        SELECT t.id, v.emb::vector AS emb,
                               ((t.last_seen / 604800) + 1) * 604800 AS window_ts
                        FROM public.hot_topic t
                        JOIN (VALUES %s) AS v(id, source, title, emb) ON t.id = v.id
                        WHERE NOT t.has_embedding
                          AND t.source = v.source AND t.title = v.title
                        ORDER BY t.id FOR NO KEY UPDATE OF t
                    ), inserted AS (
                        INSERT INTO public.hot_topic_embedding (topic_id, embedding, window_ts)
                        SELECT id, emb, window_ts FROM matched
                        ON CONFLICT (topic_id) DO NOTHING
                        RETURNING topic_id
                    )
                    UPDATE public.hot_topic t SET has_embedding = TRUE
                    FROM inserted i
                    WHERE t.id = i.topic_id AND NOT t.has_embedding
                    RETURNING t.id
                """, values, page_size=100, fetch=True)
            return len(written), len(chunk) - len(values)

        counts = await asyncio.gather(*(process(rows[i:i + batch])
                                        for i in range(0, len(rows), batch)))
        done += sum(ok for ok, _ in counts)
        failed += sum(errors for _, errors in counts)
        if all(not ok and errors for ok, errors in counts):
            break
    return done, failed


async def run(limit, table, batch, concurrency):
    if limit < 0 or not 1 <= batch <= BATCH or not 1 <= concurrency <= 16:
        raise ValueError("expected limit >= 0, batch 1..2048, concurrency 1..16")
    if not limit:
        return 0, 0
    if not EMBED_KEY:
        raise RuntimeError("HOT_EMBED_KEY is not configured")
    with closing(get_conn()) as conn:
        async with httpx.AsyncClient(limits=httpx.Limits(max_connections=concurrency)) as client:
            if os.getenv("HOT_EMBED_QUEUE") == "1":
                from etl.embedding_queue import run_queue
                done, failed = await run_queue(
                    conn, lambda texts: request_embeddings(client, texts), EMBED_MODEL,
                    os.getenv("HOT_EMBED_VERSION", "v1"), limit, table, batch, concurrency)
            else:
                done, failed = await run_legacy(conn, client, limit, table, batch, concurrency)
    print(f'全部完成: 成功 {done} 失败 {failed}', flush=True)
    return done, failed


def run_embedding_incremental(limit=5000, batch=BATCH, concurrency=CONCURRENCY):
    """同步入口，保持 task.py 使用的 (成功, 失败) 返回值。"""
    return asyncio.run(run(limit, None, batch, concurrency))


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=2000)
    ap.add_argument('--table', default=None)
    ap.add_argument('--batch', type=int, default=BATCH)
    ap.add_argument('--concurrency', type=int, default=CONCURRENCY)
    ap.add_argument('--all', action='store_true', help='遍历当前待回填范围')
    args = ap.parse_args()
    if args.all:
        args.limit = 10 ** 9
    asyncio.run(run(args.limit, args.table, args.batch, args.concurrency))
