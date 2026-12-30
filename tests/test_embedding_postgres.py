"""Opt-in tests for a disposable local vectest database. See docs/embedding-queue.md."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import os
import time
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import psycopg2
from psycopg2.extensions import parse_dsn

from etl import embedding_backfill as backfill
from etl import embedding_queue as jobs


DSN = os.getenv("HOT_EMBED_TEST_DSN")
VECTOR = [1.0] + [0.0] * 1535
MODEL = backfill.EMBED_MODEL


def local_connection():
    params = parse_dsn(DSN)
    if (not params.get("host", "").startswith("/") or "," in params["host"]
            or params.keys() - {"host", "port", "dbname", "user"}
            or params.get("dbname") != "vectest" or params.get("user") != "lab"):
        raise RuntimeError("Only lab's disposable vectest database on a local Unix socket is allowed")
    conn = psycopg2.connect(DSN)
    with conn, conn.cursor() as cur:
        cur.execute("SELECT current_database(), current_user, inet_server_addr()")
        if cur.fetchone() != ("vectest", "lab", None):
            conn.close()
            raise RuntimeError("Not the local vectest database")
    return conn


@unittest.skipUnless(DSN, "set HOT_EMBED_TEST_DSN for isolated PostgreSQL checks")
class JobTests(unittest.TestCase):
    def setUp(self):
        self.conn = local_connection()
        self.source = "vtest_" + uuid4().hex
        self.version = "v_" + uuid4().hex
        self.ids = []

    def tearDown(self):
        with closing(self.conn), self.conn, self.conn.cursor() as cur:
            if self.ids:
                cur.execute("DELETE FROM rank_store.embedding_job WHERE topic_id = ANY(%s)", (self.ids,))
                cur.execute("DELETE FROM public.hot_topic WHERE id = ANY(%s)", (self.ids,))

    def query(self, sql, args=()):
        with self.conn, self.conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall() if cur.description else []

    def add(self, title, source=None, vector=None):
        rows = self.query("""
            INSERT INTO public.hot_topic (source, title, first_seen, last_seen, has_embedding)
            VALUES (%s, %s, 1, 1, %s) RETURNING id
        """, (source or self.source, title, vector is not None))
        tid = rows[0][0]
        if vector is not None:
            self.query("""
                INSERT INTO public.hot_topic_embedding (topic_id, embedding, window_ts)
                VALUES (%s, %s::vector, 604800)
            """, (tid, str(vector)))
        self.ids.append(tid)
        return self.ids[-1]

    def states(self):
        return self.query("""
            SELECT status, attempts, last_error FROM rank_store.embedding_job
            WHERE topic_id = ANY(%s) ORDER BY topic_id, id
        """, (self.ids,))

    def seed(self, limit=100):
        return jobs.enqueue(self.conn, MODEL, self.version, limit, self.source)

    def claim(self, limit=100, conn=None):
        cutoff = self.query("SELECT clock_timestamp()")[0][0]
        return jobs.claim(conn or self.conn, MODEL, self.version, cutoff, limit, self.source)

    def drain(self, request, limit=100, **kwargs):
        return asyncio.run(jobs.run_queue(self.conn, request, MODEL, self.version, limit,
                                          self.source, kwargs.get("batch", 128), 2))

    def expire(self):
        self.query("""
            UPDATE rank_store.embedding_job SET lease_until=now()-interval '1s'
            WHERE version=%s AND status='running'
        """, (self.version,))

    def test_exact_input_and_model_version_deduplication(self):
        self.add("  Unicode 中文  ")
        self.seed()
        self.seed()
        jobs.enqueue(self.conn, "other", self.version, 10, self.source)
        jobs.enqueue(self.conn, MODEL, self.version + "_v2", 10, self.source)
        rows = self.query("""
            SELECT model,version,encode(input_sha256,'hex')
            FROM rank_store.embedding_job WHERE topic_id=%s
        """, (self.ids[0],))
        self.assertEqual(len(rows), 3)
        expected = sha256(f"{self.source}:   Unicode 中文  ".encode()).hexdigest()
        self.assertEqual({row[2] for row in rows}, {expected})

    def test_success_reuse_requires_exact_input_and_provenance(self):
        self.add("b: title")
        self.add("b: old", vector=VECTOR)
        request = AsyncMock(return_value=([VECTOR], None))
        self.assertEqual(self.drain(request), (1, 0))
        # Artificial delimiter collision, impossible for validated crawler names.
        alias = self.source + ": b"
        matched = self.add("title", source=alias)
        unmatched = self.add("old", source=alias)
        self.assertEqual(jobs.enqueue(self.conn, MODEL, self.version, 10, alias), 1)
        self.assertEqual(self.query("""
            SELECT t.id, t.has_embedding AND e.topic_id IS NOT NULL
            FROM public.hot_topic t
            LEFT JOIN public.hot_topic_embedding e ON e.topic_id = t.id
            WHERE t.id = ANY(%s) ORDER BY t.id
        """, ([matched, unmatched],)), [(matched, True), (unmatched, False)])
        request.assert_awaited_once()

    def test_skip_locked_and_lease_fencing(self):
        self.add("first")
        self.add("second")
        self.seed()
        with closing(local_connection()) as other:
            cutoff = self.query("SELECT clock_timestamp()")[0][0]
            with self.conn, self.conn.cursor() as cur:
                cur.execute("SELECT id FROM rank_store.embedding_job WHERE topic_id=%s FOR UPDATE",
                            (self.ids[0],))
                job = jobs.claim(other, MODEL, self.version, cutoff, 2, self.source)
                self.assertEqual([text for _, text in job.items], [self.source + ": second"])
            first = self.claim(conn=other)
            self.assertEqual(len(first.items), 1)
            self.assertFalse(self.claim().items)
            self.expire()
            self.assertEqual(jobs.finish(other, first, [VECTOR], None), (0, 0))
            replacement = self.claim()
            self.assertEqual(len(replacement.items), 2)
            self.assertEqual(jobs.finish(other, job, [VECTOR], None), (0, 0))
            self.assertEqual(jobs.finish(self.conn, replacement, [VECTOR[::-1]] * 2, None), (2, 0))
        self.assertEqual(self.states(), [("succeeded", 2, None)] * 2)

    def test_lease_crashes_count_towards_attempt_limit(self):
        self.add("worker disappears")
        self.seed()
        for _ in range(jobs.MAX_ATTEMPTS):
            self.assertEqual(len(self.claim().items), 1)
            self.expire()
        self.assertEqual(self.claim().failed, 1)
        self.seed()
        self.assertFalse(self.claim().items)
        self.assertEqual(self.states(), [("failed", jobs.MAX_ATTEMPTS, "lease_expired")])

    def test_backoff_isolation_and_new_ids_beyond_failures(self):
        self.add("bad")
        self.add("good")

        async def provider(texts):
            self.assertEqual(self.conn.get_transaction_status(),
                             psycopg2.extensions.TRANSACTION_STATUS_IDLE)
            if any(text.endswith("bad") for text in texts):
                return [None] * len(texts), "http_400"
            return [VECTOR] * len(texts), None

        self.assertEqual(self.drain(provider), (0, 2))
        self.assertEqual(self.drain(provider), (0, 0))
        self.add("fresh")
        self.assertEqual(self.drain(provider, limit=1), (1, 0))
        for n in range(1, jobs.MAX_ATTEMPTS):
            delay = self.query("""
                SELECT extract(epoch FROM next_attempt_at - updated_at)::int
                FROM rank_store.embedding_job WHERE topic_id=%s
            """, (self.ids[0],))[0][0]
            self.assertEqual(delay, 60 * 2 ** (n - 1))
            self.query("UPDATE rank_store.embedding_job SET next_attempt_at=now() WHERE version=%s",
                       (self.version,))
            self.assertEqual(self.drain(provider), (int(n == 1), 1))
        self.assertEqual(self.states(), [("failed", jobs.MAX_ATTEMPTS, "http_400"),
                                         ("succeeded", 2, None), ("succeeded", 1, None)])
        self.assertEqual(self.drain(provider), (0, 0))

    def test_request_ceiling_bounds_single_title_retries(self):
        for n in range(8):
            self.add(str(n))
        self.seed()
        self.query("""
            UPDATE rank_store.embedding_job SET status='retry', attempts=1, last_error='http_400'
            WHERE version=%s
        """, (self.version,))
        request = AsyncMock(return_value=([VECTOR], None))
        with patch.object(jobs, "MAX_REQUESTS", 3):
            self.assertEqual(self.drain(request), (3, 0))
        self.assertEqual(request.await_count, 3)
        self.assertEqual(sum(status == "retry" for status, _, _ in self.states()), 5)
        with patch.object(jobs, "MAX_RUN_SECONDS", 0):
            self.assertEqual(self.drain(request), (0, 0))
        self.assertEqual(request.await_count, 3)

    def test_partial_success_commits_before_waiting_for_bad_item(self):
        self.add("ok")
        self.add("reject")
        request = AsyncMock(return_value=([VECTOR, None], "invalid_vector"))
        self.assertEqual(self.drain(request), (1, 1))
        self.assertEqual(self.states(), [("succeeded", 1, None), ("retry", 1, "invalid_vector")])
        self.assertEqual(self.drain(request), (0, 0))
        request.assert_awaited_once()

    def test_provider_outage_stops_after_current_wave(self):
        for n in range(6):
            self.add(str(n))
        request = AsyncMock(return_value=([None], "http_429"))
        self.assertEqual(self.drain(request, batch=1), (0, 2))
        self.assertEqual(request.await_count, 2)
        self.assertEqual(sum(status == "pending" for status, _, _ in self.states()), 4)

    def test_write_guard_preserves_existing_vectors_and_changed_inputs(self):
        self.add(" ")
        self.add("before", vector=VECTOR)
        race = self.add("race")
        changed = self.add("original")
        self.seed()
        batch = self.claim()
        self.assertEqual(len(batch.items), 2)
        self.query("""
            INSERT INTO public.hot_topic_embedding (topic_id, embedding, window_ts)
            VALUES (%s, %s::vector, 604800);
            UPDATE public.hot_topic SET has_embedding=true WHERE id=%s;
        """, (race, str(VECTOR), race))
        self.query("UPDATE public.hot_topic SET title='changed' WHERE id=%s", (changed,))
        self.assertEqual(jobs.finish(self.conn, batch, [VECTOR[::-1]] * 2, None), (0, 0))
        self.assertEqual(self.states(), [("skipped", 0, "empty_title"),
                                         ("skipped", 1, "topic_changed_or_filled"),
                                         ("skipped", 1, "topic_changed_or_filled")])
        self.assertEqual(self.query("""
            SELECT count(*) FROM public.hot_topic_embedding
            WHERE topic_id=ANY(%s) AND embedding=%s::vector
        """, (self.ids, str(VECTOR))), [(2,)])
        self.seed()
        self.assertEqual(self.claim().items[0][1], self.source + ": changed")

    def test_finish_rechecks_input_and_week_after_concurrent_topic_update(self):
        changed = self.add("original")
        refreshed = self.add("recent")
        self.seed()
        batch = self.claim()
        with closing(local_connection()) as worker, ThreadPoolExecutor(max_workers=1) as pool:
            with self.conn, self.conn.cursor() as writer:
                writer.execute("UPDATE hot_topic SET title='revised' WHERE id=%s", (changed,))
                writer.execute("UPDATE hot_topic SET last_seen=604801 WHERE id=%s", (refreshed,))
                worker_pid = worker.get_backend_pid()
                result = pool.submit(jobs.finish, worker, batch, [VECTOR, VECTOR], None)
                # Release the update only once the worker is waiting on our transaction.
                deadline = time.monotonic() + 5
                while True:
                    writer.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                                   (worker_pid,))
                    if writer.fetchone()[0]:
                        break
                    if result.done() or time.monotonic() >= deadline:
                        self.fail("worker did not wait for the concurrent update")
                    time.sleep(0.01)
            self.assertEqual(result.result(timeout=5), (1, 0))
        self.assertEqual(self.query("""
            SELECT t.has_embedding, e.window_ts FROM hot_topic t
            LEFT JOIN hot_topic_embedding e ON e.topic_id=t.id
            WHERE t.id=ANY(%s) ORDER BY t.id
        """, (self.ids,)), [(False, None), (True, 1209600)])

    def test_write_failure_rolls_back_vectors_and_status(self):
        self.add("a")
        self.add("b")
        self.seed()
        batch = self.claim()
        with self.assertRaises(psycopg2.DataError):
            jobs.finish(self.conn, batch, [VECTOR, [1]], None)
        self.assertEqual(self.states(), [("running", 1, None)] * 2)
        self.assertEqual(self.query("""
            SELECT count(*) FROM public.hot_topic_embedding WHERE topic_id=ANY(%s)
        """, (self.ids,)), [(0,)])
        self.assertEqual(jobs.finish(self.conn, batch, [VECTOR, VECTOR], None), (2, 0))

    def test_legacy_mixed_results_bounded_and_no_overwrite(self):
        race = self.add("race")
        self.add("failure")
        self.add("outside limit")

        async def provider(client, texts):
            self.query("""
                INSERT INTO public.hot_topic_embedding (topic_id, embedding, window_ts)
                VALUES (%s, %s::vector, 604800);
                UPDATE public.hot_topic SET has_embedding=true WHERE id=%s;
            """, (race, str(VECTOR), race))
            return [VECTOR[::-1], None]

        with patch.object(backfill, "embed_batch", side_effect=provider) as send:
            result = asyncio.run(backfill.run_legacy(self.conn, None, 2, self.source, 2, 1))
        self.assertEqual(result, (0, 1))
        send.assert_awaited_once()
        self.assertEqual(self.query("""
            SELECT e.embedding=%s::vector FROM public.hot_topic t
            LEFT JOIN public.hot_topic_embedding e ON e.topic_id = t.id
            WHERE t.id=ANY(%s) ORDER BY t.id
        """, (str(VECTOR), self.ids)), [(True,), (None,), (None,)])

    def test_no_default_full_hnsw_and_optional_half_and_pending_plans(self):
        self.add("v", vector=VECTOR)
        self.add("null")
        with self.conn, self.conn.cursor() as cur:
            cur.execute("SET LOCAL enable_seqscan = off; SET LOCAL enable_sort = off")
            cur.execute("SELECT to_regclass('public.idx_hot_topic_embedding')")
            self.assertIsNone(cur.fetchone()[0])
            cur.execute("""EXPLAIN (COSTS OFF) SELECT topic_id FROM public.hot_topic_embedding
                           ORDER BY embedding::halfvec(1536) <=> %s::halfvec(1536) LIMIT 1""",
                        (str(VECTOR),))
            self.assertIn("using idx_hot_topic_embedding_half_hnsw on",
                          " ".join(row[0] for row in cur.fetchall()))
            cur.execute("""EXPLAIN (COSTS OFF) SELECT id FROM public.hot_topic
                           WHERE NOT has_embedding ORDER BY id LIMIT 1""")
            self.assertIn("idx_hot_topic_has_embedding_pending", " ".join(row[0] for row in cur.fetchall()))
