"""Offline provider and legacy-loop checks. No credentials, server or config.py needed."""
import asyncio
from contextlib import nullcontext
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from etl import embedding_backfill as backfill
from etl import embedding_queue as jobs


VECTOR = [1.0] + [0.0] * 1535


class ResponseTests(unittest.TestCase):
    def test_preserves_index_order_and_isolates_missing_vectors(self):
        data = {"data": [{"index": 2, "embedding": VECTOR}, {"index": 0, "embedding": VECTOR[::-1]}]}
        self.assertEqual(backfill.parse_embeddings(data, 3), [VECTOR[::-1], None, VECTOR])
        self.assertEqual(backfill.parse_embeddings({"data": [{"embedding": VECTOR}]}, 1), [VECTOR])

    def test_ambiguous_results_and_wrong_model_rejected(self):
        item = {"index": 0, "embedding": VECTOR}
        for malformed in ({"data": [item, item]}, {"data": [{**item, "index": -1}]},
                          {"data": [item, {"embedding": VECTOR}]},
                          {"data": [{"embedding": VECTOR}]},
                          {"model": "different", "data": [item]}):
            with self.subTest(malformed=list(malformed)):
                with self.assertRaises((KeyError, ValueError)):
                    backfill.parse_embeddings(malformed, 2)

    def test_bad_dimensions_nonfinite_or_zero_vectors_never_written(self):
        for value in (VECTOR[:-1], [0] * 1536, [True] * 1536, ["3"] * 1536,
                      [1e15] * 1536, [float("nan")] * 1536, [float("inf")] * 1536):
            self.assertEqual(backfill.parse_embeddings({"data": [{"embedding": value}]}, 1), [None])

    def test_provider_error_does_not_persist_response_or_key(self):
        client = AsyncMock()
        client.post.return_value = httpx.Response(400, text="sensitive provider payload")
        with patch.object(backfill, "EMBED_KEY", "sensitive bearer"):
            self.assertEqual(asyncio.run(backfill.request_embeddings(client, ["a: b"])),
                             ([None], "http_400"))
        client.post.assert_awaited_once()

    def test_bounded_provider_retries(self):
        client = AsyncMock()
        client.post.side_effect = httpx.ReadTimeout("sensitive transport details")
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            self.assertEqual(asyncio.run(backfill.embed_batch(client, ["a: b"])), [None])
        self.assertEqual(client.post.await_count, backfill.MAX_RETRIES)


class RunnerTests(unittest.TestCase):
    def test_legacy_is_default_and_all_failed_does_not_spin(self):
        conn, cursor = MagicMock(), MagicMock()
        conn.cursor.return_value = nullcontext(cursor)
        cursor.fetchone.return_value = (100,)
        cursor.fetchall.side_effect = [[(1, "source", "title")], AssertionError("reselected failures")]
        with patch.dict(os.environ, {"HOT_EMBED_QUEUE": ""}), \
                patch.object(backfill, "get_conn", return_value=conn), \
                patch.object(backfill, "EMBED_KEY", "test"), \
                patch.object(backfill, "embed_batch", AsyncMock(return_value=None)) as send, \
                patch.object(jobs, "run_queue", AsyncMock()) as queued:
            self.assertEqual(backfill.run_embedding_incremental(limit=100, batch=1), (0, 1))
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[-1], ["source: title"])
        queued.assert_not_awaited()
        conn.close.assert_called_once()

    def test_queue_opt_in_no_implicit_legacy_retry(self):
        conn = MagicMock()
        with patch.dict(os.environ, {"HOT_EMBED_QUEUE": "1", "HOT_EMBED_VERSION": "v2"}), \
                patch.object(backfill, "get_conn", return_value=conn), \
                patch.object(backfill, "EMBED_KEY", "test"), \
                patch.object(backfill, "run_legacy", AsyncMock()) as legacy, \
                patch.object(jobs, "run_queue", AsyncMock(side_effect=RuntimeError("no table"))) as queued:
            with self.assertRaisesRegex(RuntimeError, "no table"):
                backfill.run_embedding_incremental(limit=7)
        queued.assert_awaited_once()
        self.assertEqual(queued.await_args.args[2:5], (backfill.EMBED_MODEL, "v2", 7))
        legacy.assert_not_awaited()
        conn.close.assert_called_once()

    def test_invalid_limits_do_not_connect(self):
        with patch.object(backfill, "get_conn") as connect:
            for limit, batch, concurrency in ((1, 0, 1), (1, 2049, 1), (1, 1, 0), (-1, 1, 1)):
                with self.assertRaises(ValueError):
                    asyncio.run(backfill.run(limit, None, batch, concurrency))
            self.assertEqual(asyncio.run(backfill.run(0, None, 1, 1)), (0, 0))
            connect.assert_not_called()
