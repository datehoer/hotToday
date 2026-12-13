"""Capacity sampler checks. The optional PostgreSQL test uses only a local lab cluster."""
from contextlib import closing
import io
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import parse_dsn

from etl import capacity


class SamplerTests(unittest.TestCase):
    def test_no_implicit_filesystem_or_arbitrary_directory(self):
        with patch("shutil.disk_usage") as usage:
            self.assertEqual(capacity.mount_usage(None), (None,) * 5)
            with tempfile.TemporaryDirectory() as directory:
                for path in [".", directory, directory + "/missing"]:
                    with self.assertRaises(ValueError):
                        capacity.mount_usage(path)
            usage.assert_not_called()

    def test_explicit_mount_records_the_sampler_identity_and_available_bytes(self):
        with patch("shutil.disk_usage", return_value=SimpleNamespace(total=100, free=40)), \
             patch("socket.gethostname", return_value="db-test"):
            host, path, device, total, free = capacity.mount_usage("/")
        self.assertEqual((host, path, total, free), ("db-test", "/", 100, 40))
        self.assertTrue(device)

    def test_preview_is_read_only_and_errors_do_not_print_connection_details(self):
        config = SimpleNamespace(PG_HOST="private", PG_DB="private", PG_USER="private",
                                 PG_PORT=1, PG_PASSWORD="private")
        with patch.dict(sys.modules, config=config), patch("psycopg2.connect") as connect, \
             patch("sys.stderr", new_callable=io.StringIO) as errors, \
             patch.object(capacity, "collect", side_effect=psycopg2.OperationalError("private")):
            self.assertEqual(capacity.main([]), 1)
            connect.return_value.set_session.assert_called_once_with(readonly=True)
            connect.return_value.close.assert_called_once()
            self.assertNotIn("private", errors.getvalue())


DSN = os.getenv("HOT_CAPACITY_TEST_DSN")


@unittest.skipUnless(DSN, "set HOT_CAPACITY_TEST_DSN to use a disposable local PostgreSQL cluster")
class PostgresTests(unittest.TestCase):
    def setUp(self):
        params = parse_dsn(DSN)
        if (params.keys() - {"host", "port", "user", "dbname"}
                or not params.get("host", "").startswith("/") or "," in params["host"]
                or params.get("user") != "lab" or params.get("dbname") != "capacitytest"
                or os.getenv("PGHOSTADDR") or os.getenv("PGSERVICE")):
            self.fail("Only lab's capacitytest on a local Unix socket is allowed")
        admin = psycopg2.connect(**params)
        self.addCleanup(admin.close)
        admin.autocommit = True
        cur = admin.cursor()
        self.addCleanup(cur.close)
        cur.execute("SELECT current_database(), current_user, inet_server_addr()")
        self.assertEqual(cur.fetchone(), ("capacitytest", "lab", None))
        # Use unique names and drop only the database and role this test created.
        name = "capacity_" + uuid4().hex
        self.role = sql.Identifier(name)
        cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(self.role))
        self.addCleanup(cur.execute, sql.SQL("DROP ROLE {}").format(self.role))
        cur.execute(sql.SQL("CREATE DATABASE {}").format(self.role))
        self.addCleanup(cur.execute, sql.SQL("DROP DATABASE {}").format(self.role))
        self.params = {**params, "dbname": name}
        self.conn = psycopg2.connect(**self.params)
        self.addCleanup(self.conn.close)

    def test_vector_indexes_are_counted_once_separately_from_the_heap(self):
        with self.conn, self.conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_available_extensions WHERE name='vector'")
            if not cur.fetchone():
                self.skipTest("requires pgvector in the disposable database")
            cur.execute("""
                CREATE EXTENSION vector;
                CREATE TABLE public.hot_topic (id bigint PRIMARY KEY, embedding vector(3));
                INSERT INTO hot_topic VALUES (1,'[1,2,3]'),(2, NULL);
                CREATE INDEX vector_full ON hot_topic USING hnsw (embedding vector_cosine_ops);
                CREATE INDEX vector_recent ON hot_topic USING hnsw
                    ((embedding::halfvec(3)) halfvec_cosine_ops) WHERE id>=1;
                CREATE INDEX embedding_pending ON hot_topic(id) WHERE embedding IS NULL;
                SELECT pg_total_relation_size('hot_topic'),
                       pg_relation_size('vector_full') + pg_relation_size('vector_recent'),
                       pg_relation_size('hot_topic_pkey') + pg_relation_size('embedding_pending')
            """)
            total, vectors, other = cur.fetchone()
        with self.conn, self.conn.cursor() as cur:
            cur.execute("SET ROLE {}".format(self.role.as_string(self.conn)))
        parts = capacity.collect(self.conn)["parts"]
        self.assertEqual(parts["vector_indexes"], vectors)
        self.assertEqual(parts["topic_indexes"], other)
        self.assertEqual(sum(parts.values()), total)

    def test_metadata_grants_daily_idempotence_and_contention(self):
        migration = (Path(capacity.__file__).with_suffix(".sql")).read_text()
        self.assertEqual(capacity.collect(self.conn)["status"], "preview")
        with self.conn.cursor() as cur:
            cur.execute(migration)
            cur.execute(migration)
        with self.conn, self.conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE public.source_a (id int PRIMARY KEY, data jsonb, insert_time bigint);
                CREATE TABLE public.agent_block_log (id int PRIMARY KEY, data jsonb, insert_time bigint);
                CREATE TABLE public.hot_topic (id int PRIMARY KEY, title text);
                CREATE TABLE rank_store.raw_day (id int PRIMARY KEY, payload bytea);
                CREATE TABLE rank_store.board_history (id int PRIMARY KEY);
                CREATE TABLE rank_store.embedding_job (id int PRIMARY KEY);
                CREATE TABLE rank_store.current_board (id int PRIMARY KEY);
                CREATE SCHEMA ops;
                CREATE TABLE ops.run (id int PRIMARY KEY);
                INSERT INTO public.source_a VALUES (1, '{}', 1);
                INSERT INTO public.hot_topic VALUES (1, 'test');
                INSERT INTO rank_store.raw_day
                    SELECT 1, decode(string_agg(md5(i::text),''), 'hex') FROM generate_series(1,4000) i
            """)
            cur.execute("""SELECT pg_total_relation_size('public.source_a'),
                pg_table_size('public.hot_topic'), pg_indexes_size('public.hot_topic'),
                pg_total_relation_size('rank_store.raw_day'),
                pg_total_relation_size('rank_store.current_board')""")
            sources, topics, indexes, archives, empty = cur.fetchone()
            cur.execute(sql.SQL("""
                GRANT USAGE ON SCHEMA rank_store TO {0};
                GRANT SELECT (day_utc), INSERT (database_bytes, parts, mount_host, mount_path,
                    mount_device, total_bytes, free_bytes) ON rank_store.capacity_daily TO {0};
                SET ROLE {0}
            """).format(self.role))
            cur.execute("SELECT has_table_privilege('public.source_a', 'SELECT')")
            self.assertFalse(cur.fetchone()[0])
        with closing(psycopg2.connect(**self.params)) as other, other, other.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('rank_store.capacity_daily'), 1)")
            self.assertEqual(capacity.collect(self.conn, apply=True), {"status": "busy"})
        sample = capacity.collect(self.conn, apply=True)
        self.assertEqual(sample["status"], "sampled")
        self.assertEqual(sample["parts"], {
            "sources": sources, "topics": topics, "topic_indexes": indexes, "archives": archives,
            "current": empty, "history": empty, "queue": empty, "ops": empty,
        })
        self.assertGreater(sample["database_bytes"], sum(sample["parts"].values()))
        with patch.object(capacity, "mount_usage", side_effect=AssertionError("remeasured")):
            self.assertEqual(capacity.collect(self.conn, apply=True), {"status": "exists"})
        with self.conn, self.conn.cursor() as cur:
            cur.execute("RESET ROLE")
            cur.execute("""SELECT count(*), bool_and(day_utc = (now() AT TIME ZONE 'UTC')::date),
                                  bool_and(free_bytes IS NULL) FROM rank_store.capacity_daily""")
            self.assertEqual(cur.fetchone(), (1, True, True))
