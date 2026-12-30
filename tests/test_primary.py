"""New-only writer and rollback. Uses a disposable database on an explicit local lab socket."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from psycopg2 import sql

CONFIG = SimpleNamespace(PROXIES={}, PG_DB="", PG_HOST="", PG_PORT=0, PG_USER="", PG_PASSWORD="")
with patch.dict(sys.modules, {"config": CONFIG}):
    import task
    from etl import backfill, detach, history, incremental, primary, raw_day
    from etl.current_board import save_snapshot


ROOT = Path(__file__).resolve().parents[1]
DSN = os.getenv("HOT_STORE_TEST_DSN")
SOURCE = "douban_movie"
DAY = datetime.now(timezone.utc).date() - timedelta(days=3)
START = raw_day._bounds(DAY)[0]
NOW = int(time.time())
FLAGS = dict(HOT_BOARD_PRIMARY="1", HOT_WRITE_CURRENT="1", HOT_WRITE_HISTORY="1", HOT_SEAL_RAW="1")
TEXT = '[{"name":"榜单","data":[{"title":"示例话题","url":"a","n":1.1234567890123456789}]}]'


class PrimaryFlags(unittest.TestCase):
    def test_defaults_and_invalid_combinations(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(primary.enabled())
            for key in FLAGS:
                with patch.dict(os.environ, dict(FLAGS, **{key: "invalid" if key == "HOT_BOARD_PRIMARY" else "0"})):
                    with self.assertRaises(ValueError):
                        primary.enabled()

    def test_cli_requires_explicit_rollback_date(self):
        for argv in (["rollback", "--apply"], ["check", "--apply"], ["rollback", "--since", "9999-12-31"]):
            with self.assertRaises(SystemExit), patch("sys.stderr"):
                primary.main(argv)
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            detach.main(["--app"])


@unittest.skipUnless(DSN, "set HOT_STORE_TEST_DSN to a private local PostgreSQL test instance")
class PrimaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        opts = psycopg2.extensions.parse_dsn(DSN)
        if (not opts.get("host", "").startswith("/") or "," in opts["host"]
                or opts.keys() - {"host", "port", "dbname", "user"}
                or opts.get("dbname") != "storetest" or opts.get("user") != "lab"):
            raise ValueError("expected local storetest socket owned by lab")
        cls.database = "test_primary_" + uuid4().hex
        admin = psycopg2.connect(DSN)
        cls.addClassCleanup(admin.close)
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute("SELECT current_database(), current_user, inet_server_addr()")
            if cur.fetchone() != ("storetest", "lab", None):
                raise ValueError("not the isolated storetest instance")
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(cls.database)))
        cls.addClassCleanup(cls.drop_database, admin)
        cls.dsn = psycopg2.extensions.make_dsn(DSN, dbname=cls.database)
        with closing(psycopg2.connect(cls.dsn)) as conn, conn.cursor() as cur:
            conn.autocommit = True
            for name in ("schema", "current_board", "history", "primary", "primary"):
                cur.execute((ROOT / "etl" / (name + ".sql")).read_text())
            cur.execute(task.TABLE_SQL.format(SOURCE))
            cur.execute("ALTER TABLE douban_movie ADD COLUMN embedding vector(1536)")

    @classmethod
    def drop_database(cls, admin):
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(cls.database)))

    def setUp(self):
        modules = patch.dict(sys.modules, {"config": CONFIG, "etl.raw_day": raw_day, "etl.history": history})
        modules.start()
        self.addCleanup(modules.stop)
        flags = patch.dict(os.environ, FLAGS)
        flags.start()
        self.addCleanup(flags.stop)
        self.conn = psycopg2.connect(self.dsn)
        self.addCleanup(self.conn.close)
        self.cur = self.conn.cursor()
        with self.conn:
            self.cur.execute("""
                TRUNCATE public.douban_movie, public.hot_topic, public.hot_topic_embedding, public.etl_checkpoint,
                    rank_store.capture, rank_store.board_history, rank_store.history_cursor,
                    rank_store.url_dict, rank_store.current_board, rank_store.raw_day,
                    rank_store.raw_pending, rank_store.board_inbox, rank_store.primary_source
                    RESTART IDENTITY
            """)

    def value(self, query, args=()):
        self.cur.execute(query, args)
        return self.cur.fetchone()[0]

    def save(self, ts=START, text=TEXT):
        save_snapshot(self.cur, SOURCE, text, ts, mirror=True, ordered=True)

    def ingest(self):
        return incremental.process_table(self.conn, SOURCE, 0, history=True)

    def legacy(self):
        with patch.dict(os.environ, HOT_BOARD_PRIMARY="0"):
            self.save()

    def sealed(self):
        self.legacy()
        self.save(START + 5)
        self.save(NOW)
        self.assertEqual(self.ingest(), (1, 3, 3))
        self.assertEqual(raw_day.seal_pending(self.conn), (1, 0))

    def test_switch_tail_history_late_reseal_and_old_rows_untouched(self):
        primary.check_schema(self.cur)
        self.sealed()
        self.assertEqual(self.value("SELECT array_agg(id) FROM douban_movie"), [1])
        self.assertEqual(self.value("SELECT array_agg(source_row_id) FROM rank_store.board_inbox"), [3])
        self.assertEqual(self.value("SELECT seen_count FROM hot_topic"), 3)
        old = raw_day.read_day(self.cur, SOURCE, DAY)
        self.assertEqual([row[0] for row in old], [1, 2])
        self.assertIn("1.1234567890123456789", old[1][2])
        self.save(START + 1)
        self.assertEqual(self.ingest(), (1, 1, 4))
        self.assertEqual(raw_day.seal_pending(self.conn), (1, 0))
        self.assertEqual(self.value("SELECT revision FROM rank_store.raw_day"), 2)
        self.assertEqual(raw_day.read_day(self.cur, SOURCE, DAY)[::2], old)
        self.assertEqual(self.value("SELECT array_agg(source_row_id) FROM rank_store.board_inbox"), [3])
        self.assertEqual(self.value("SELECT source_row_id FROM rank_store.current_board"), 3)
        self.assertEqual(self.ingest(), (0, 0, 4))
        self.assertEqual(self.value("SELECT seen_count FROM hot_topic"), 4)
        for action in (raw_day.compact_day, raw_day.restore_day):
            with self.assertRaises(ValueError):
                action(self.cur, SOURCE, DAY, apply=True)

    def test_stale_fallback_survives_empty_then_released_after_next_success(self):
        self.save()
        self.save(START + 1)
        self.ingest()
        self.assertEqual(raw_day.seal_pending(self.conn), (1, 0))
        self.cur.execute("UPDATE rank_store.current_board SET payload='[]',captured_at=0")
        with patch.object(task.plugins, "fetch", return_value={"data": []}):
            self.assertEqual(task.crawl(self.cur, {"key": SOURCE})[0], "empty")
        self.assertEqual(self.value("SELECT array_agg(source_row_id) FROM rank_store.board_inbox"), [2])
        self.save(NOW)
        self.ingest()
        self.assertEqual(raw_day.seal_pending(self.conn), (1, 0))
        self.assertEqual(self.value("SELECT array_agg(source_row_id) FROM rank_store.board_inbox"), [3])
        self.assertEqual(self.value("SELECT revision FROM rank_store.raw_day"), 1)

    def test_rollback_preview_conflict_idempotence_and_checkpoint(self):
        self.sealed()
        self.save(NOW + 1)  # Live row not yet processed by ETL.
        self.conn.commit()
        with self.assertRaisesRegex(ValueError, "excludes"):
            primary.rollback(self.cur, SOURCE, DAY + timedelta(days=1))
        with self.conn:
            self.assertEqual(primary.rollback(self.cur, SOURCE, DAY), 3)
            self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 1)
            self.cur.execute("INSERT INTO douban_movie VALUES (4,'[]',0)")
        with self.assertRaisesRegex(ValueError, "conflicts"), self.conn:
            primary.rollback(self.cur, SOURCE, DAY, apply=True)
        self.assertEqual(self.value("SELECT array_agg(id ORDER BY id) FROM douban_movie"), [1, 4])
        self.cur.execute("DELETE FROM douban_movie WHERE id=4")
        with self.conn:
            self.assertEqual(primary.rollback(self.cur, SOURCE, DAY, apply=True), 3)
            self.assertEqual(primary.rollback(self.cur, SOURCE, DAY, apply=True), 0)
            self.assertEqual(self.value("SELECT array_agg(id ORDER BY id) FROM douban_movie"), [1, 2, 3, 4])
            self.assertEqual(self.value("SELECT count(DISTINCT data::text) FROM douban_movie"), 1)
            self.assertEqual(self.value("SELECT last_value FROM douban_movie_id_seq"), 4)
        with patch.dict(os.environ, HOT_BOARD_PRIMARY="0"):
            self.assertEqual(self.ingest(), (1, 1, 4))
            self.save(NOW + 2)
            self.assertEqual(self.ingest(), (1, 1, 5))
        self.save(NOW + 3)
        self.assertEqual(self.ingest(), (1, 1, 6))
        self.assertEqual(self.value("SELECT seen_count FROM hot_topic"), 6)
        self.assertEqual(self.value("SELECT first_row_id FROM rank_store.primary_source"), 6)

    def test_readback_or_history_failure_never_removes_staging(self):
        self.save()
        self.save(NOW)
        self.ingest()
        verify = raw_day._load

        def bad(*args, **kwargs):
            if kwargs.get("require_verified", True):
                return verify(*args, **kwargs)
            raise ValueError("readback")

        with patch.object(raw_day, "_load", bad), self.assertRaisesRegex(ValueError, "readback"), self.conn:
            raw_day.archive_day(self.cur, SOURCE, DAY, apply=True)
        for statement in ("DELETE FROM rank_store.board_history", "DELETE FROM etl_checkpoint",
                          "DELETE FROM hot_topic", "DELETE FROM rank_store.url_dict"):
            with self.subTest(statement=statement), self.assertRaisesRegex(ValueError, "coverage"), self.conn:
                self.cur.execute(statement)
                raw_day.archive_day(self.cur, SOURCE, DAY, apply=True)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.board_inbox"), 2)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.raw_day"), 0)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.raw_pending"), 2)

    def test_missing_or_corrupt_archive_prevents_rollback(self):
        self.sealed()
        for statement in ("DELETE FROM rank_store.raw_day",
                          "UPDATE rank_store.raw_day SET checksum=repeat('0',64)"):
            with self.subTest(statement=statement), self.assertRaises(ValueError), self.conn:
                self.cur.execute(statement)
                primary.rollback(self.cur, SOURCE, DAY, apply=True)
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 1)

    def test_ordered_workers_and_atomic_failure(self):
        self.save()
        with closing(psycopg2.connect(self.dsn)) as other:
            with self.assertRaises(psycopg2.errors.LockNotAvailable), other, other.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout='100ms'")
                save_snapshot(cur, SOURCE, TEXT, NOW, mirror=True, ordered=True)
        self.assertEqual(self.value("SELECT last_value FROM douban_movie_id_seq"), 1)
        self.conn.commit()
        self.conn.autocommit = True
        self.cur.execute("ALTER TABLE rank_store.current_board ADD CONSTRAINT injected "
                         "CHECK (source_row_id < 2)")
        try:
            with self.assertRaises(psycopg2.errors.CheckViolation):
                self.save(NOW)
            self.assertEqual(self.value("SELECT count(*) FROM rank_store.board_inbox"), 1)
            self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 0)
        finally:
            self.cur.execute("ALTER TABLE rank_store.current_board DROP CONSTRAINT injected")
        self.save(NOW)
        self.assertEqual(self.value("SELECT source_row_id FROM rank_store.current_board"), 3)

    def test_registered_source_uses_only_inbox_after_cutover(self):
        self.save()
        self.ingest()
        self.cur.execute("ALTER TABLE douban_movie RENAME TO unavailable_old_table")
        try:
            self.save(NOW)
            self.assertEqual(self.ingest(), (1, 1, 2))
            self.assertEqual(raw_day.seal_pending(self.conn), (1, 0))
            self.assertIsNone(self.value("SELECT to_regclass('public.douban_movie')"))
        finally:
            self.conn.rollback()
            with self.conn:
                if self.value("SELECT to_regclass('public.unavailable_old_table')"):
                    self.cur.execute("ALTER TABLE unavailable_old_table RENAME TO douban_movie")

    def test_fresh_source_needs_no_source_table_even_on_first_etl_or_rollback_preview(self):
        data = '[{"title":"Native","url":"a","rank":1}]'
        def save(ts):
            save_snapshot(self.cur, "v2ex", data, ts, mirror=True, ordered=True)

        save(START)
        save(NOW)
        self.assertFalse(primary.has_legacy_table(self.cur, "v2ex"))
        self.assertIn("v2ex", incremental.get_sources(self.cur, include_primary=True))
        self.assertTrue(primary.check_registered(self.cur, "v2ex").startswith('"rank_store".'))
        self.assertEqual(incremental.process_table(self.conn, "v2ex", 0, history=True), (1, 2, 2))
        self.assertEqual(raw_day.seal_pending(self.conn), (1, 0))
        self.assertEqual(len(list(backfill.snapshots(self.cur, "v2ex", START, True))), 2)
        topic = self.value("SELECT id FROM hot_topic WHERE title='Native'")
        self.assertEqual(len(history.topic_history(self.cur, topic)), 2)
        self.assertEqual(primary.rollback(self.cur, "v2ex", DAY), 2)
        self.assertFalse(primary.has_legacy_table(self.cur, "v2ex"))
        self.assertEqual(primary.rollback(self.cur, "v2ex", DAY, apply=True), 2)
        with patch.dict(os.environ, HOT_BOARD_PRIMARY="0"):
            save(NOW + 1)
        self.assertEqual(self.value("SELECT array_agg(id ORDER BY id) FROM v2ex"), [1, 2, 3])
        self.conn.rollback()

    def test_missing_registration_must_not_restart_existing_history(self):
        self.cur.execute("INSERT INTO etl_checkpoint(source,last_id) VALUES ('v2ex',900)")
        with self.assertRaisesRegex(ValueError, "existing history"):
            save_snapshot(self.cur, "v2ex", '[{"title":"New"}]', NOW, mirror=True, ordered=True)
        self.assertFalse(primary.has_legacy_table(self.cur, "v2ex"))

    def test_detach_shared_sequence_and_drop_both_legacy_tables(self):
        self.cur.execute(task.TABLE_SQL.format("linuxdo"))
        self.cur.execute("""
            CREATE TABLE mcpmarket (id integer PRIMARY KEY DEFAULT nextval('linuxdo_id_seq'),
                                    data jsonb, insert_time bigint)
        """)
        def save(source):
            save_snapshot(self.cur, source, '[{"title":"a","name":"b"}]', NOW,
                          mirror=True, ordered=True)

        for name in ("linuxdo", "mcpmarket"):
            save(name)
        with self.assertRaisesRegex(ValueError, "unprocessed"):
            detach.detach(self.cur)
        # Keep the test transactional, including the simulated removal.
        self.cur.execute("""
            INSERT INTO etl_checkpoint(source,last_id)
                SELECT source,last_row_id FROM rank_store.primary_source;
            INSERT INTO rank_store.history_cursor(source,source_row_id,captured_at)
                SELECT source,source_row_id,captured_at FROM rank_store.board_inbox
        """)
        self.assertEqual(detach.detach(self.cur), (1, 2))
        self.assertEqual(self.value("SELECT last_value FROM linuxdo_id_seq"), 2)
        self.assertEqual(detach.detach(self.cur, apply=True), (1, 2))
        self.assertEqual(detach.detach(self.cur, apply=True), (0, 0))
        self.cur.execute("DROP TABLE linuxdo, mcpmarket")
        for name in ("mcpmarket", "linuxdo"):
            self.assertEqual(primary.check_registered(self.cur, name), '"rank_store"."linuxdo_id_seq"')
            save(name)
        self.assertEqual(self.value("SELECT array_agg(source_row_id ORDER BY source_row_id) "
                                    "FROM rank_store.board_inbox"), [1, 2, 3, 4])

    def test_detach_rejects_unrelated_defaults_or_name_collision(self):
        self.sealed()
        self.cur.execute("CREATE TABLE outside (id bigint DEFAULT nextval('douban_movie_id_seq'))")
        with self.assertRaisesRegex(ValueError, "non-migrating"):
            detach.detach(self.cur, apply=True)
        self.cur.execute("DROP TABLE outside")
        self.cur.execute("CREATE SEQUENCE rank_store.douban_movie_id_seq")
        with self.assertRaisesRegex(ValueError, "in use"):
            detach.detach(self.cur, apply=True)
        self.assertEqual(primary.check_registered(self.cur, SOURCE), '"public"."douban_movie_id_seq"')

    def test_detach_readonly_preview_and_failed_postcheck_rolls_back_ddl(self):
        self.sealed()
        self.cur.execute("SET TRANSACTION READ ONLY")
        self.assertEqual(detach.detach(self.cur), (1, 1))
        self.conn.commit()
        with patch.object(detach.primary, "check_independent", side_effect=ValueError("postcheck")), \
                self.assertRaisesRegex(ValueError, "postcheck"), self.conn:
            detach.detach(self.cur, apply=True)
        self.assertEqual(primary.check_registered(self.cur, SOURCE), '"public"."douban_movie_id_seq"')
        self.assertEqual(self.value("SELECT pg_get_serial_sequence('douban_movie','id')"),
                         "public.douban_movie_id_seq")
        self.assertEqual(self.value("SELECT last_value FROM douban_movie_id_seq"), 3)

    def test_mixed_day_reseal_after_detach_requires_old_history(self):
        self.sealed()
        original = raw_day.read_day(self.cur, SOURCE, DAY)
        self.assertEqual(detach.detach(self.cur, apply=True), (1, 1))
        self.cur.execute("DROP TABLE douban_movie")
        self.save(START + 7)
        self.cur.execute("""
            SELECT source_row_id,payload,captured_at,sha256(convert_to(payload::text,'UTF8'))
            FROM rank_store.board_inbox WHERE source=%s AND source_row_id=4
        """, (SOURCE,))
        history.write_batch(self.cur, SOURCE, self.cur.fetchall())
        self.cur.execute("UPDATE etl_checkpoint SET last_id=4 WHERE source=%s", (SOURCE,))
        self.assertEqual(raw_day.archive_day(self.cur, SOURCE, DAY, apply=True), (2, 3))
        self.assertEqual(raw_day.read_day(self.cur, SOURCE, DAY)[:2], original)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.board_inbox"), 1)
        self.assertEqual(primary.rollback(self.cur, SOURCE, DAY), 3)
        self.assertEqual(len(list(backfill.snapshots(self.cur, SOURCE, START, True))), 4)
        self.cur.execute("DELETE FROM rank_store.raw_day")
        with self.assertRaisesRegex(ValueError, "missing archived"):
            raw_day.archive_day(self.cur, SOURCE, DAY, apply=True)
        self.conn.rollback()

    def test_sequence_privileges_only_probe_sequences_during_catalog_scan(self):
        # With catalog index scans disabled the planner may evaluate pg_class
        # filters on every relation, including non-sequence TOAST tables.
        self.cur.execute(task.TABLE_SQL.format("36demo"))
        self.cur.execute("SET LOCAL enable_nestloop=off")
        self.cur.execute("SET LOCAL enable_indexscan=off")
        self.cur.execute("SET LOCAL enable_bitmapscan=off")
        self.cur.execute("SET LOCAL jit=off")
        self.assertEqual(primary.check_source(self.cur, "36demo"), '"public"."36demo_id_seq"')

    def test_shared_sequence_and_unsafe_allocator(self):
        self.cur.execute(task.TABLE_SQL.format("linuxdo"))
        self.cur.execute("""
            CREATE TABLE mcpmarket (id integer PRIMARY KEY DEFAULT nextval('linuxdo_id_seq'::regclass),
                                    data jsonb, insert_time bigint)
        """)
        for name in ("mcpmarket", "linuxdo", "mcpmarket"):
            save_snapshot(self.cur, name, TEXT, NOW, mirror=True, ordered=True)
        self.assertEqual(self.value("SELECT array_agg(source_row_id ORDER BY source_row_id) "
                                    "FROM rank_store.board_inbox WHERE source='mcpmarket'"), [1, 3])
        self.assertEqual(primary.rollback(self.cur, "mcpmarket", DAY, apply=True), 2)
        self.assertEqual(self.value("SELECT max(id) FROM mcpmarket"), 3)
        self.cur.execute("ALTER SEQUENCE linuxdo_id_seq CACHE 5")
        with self.assertRaisesRegex(ValueError, "sequence"):
            primary.check_source(self.cur, "mcpmarket")
        self.conn.rollback()
        self.cur.execute("INSERT INTO douban_movie VALUES (100,'[]',0)")
        with self.assertRaisesRegex(ValueError, "position"):
            self.save()
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.board_inbox"), 0)

    def test_scheduled_round_uses_new_store_for_crawl_etl_and_sealing(self):
        self.legacy()
        self.conn.commit()
        connect = psycopg2.connect
        modules = {"etl.incremental": incremental, "repair": SimpleNamespace(after_round=lambda *a: None),
                   "etl.embedding_backfill": SimpleNamespace(run_embedding_incremental=lambda **kw: (0, 0))}
        specs = [{"key": SOURCE, "name": SOURCE, "enabled": True}]
        data = [{"name": "榜单", "data": [{"title": "示例话题", "url": "a"}]}]
        with patch.dict(sys.modules, modules), patch.object(task, "open_log_file"), \
                patch.object(task.plugins, "load_sources", return_value=(specs, {})), \
                patch.object(task.plugins, "fetch", return_value={"data": data}), \
                patch.object(psycopg2, "connect", side_effect=lambda **kw: connect(self.dsn)):
            task.run_round()
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 1)
        self.assertEqual(self.value("SELECT source_row_id FROM rank_store.board_inbox"), 2)
        self.assertEqual(self.value("SELECT source_row_id FROM rank_store.current_board"), 2)
        self.assertEqual(self.value("SELECT last_id FROM etl_checkpoint"), 2)
        self.assertEqual(self.value("SELECT row_count FROM rank_store.raw_day"), 1)
        self.assertEqual(self.value("SELECT seen_count FROM hot_topic"), 2)
        self.assertIsNone(self.value("SELECT error FROM ops.round"))

    def test_unavailable_dependency_and_flag_reset_fail_closed(self):
        self.save()
        self.conn.commit()
        with patch.dict(os.environ, HOT_BOARD_PRIMARY="0"):
            with self.assertRaisesRegex(ValueError, "verified rollback"):
                primary.require_legacy(self.cur)
            with self.assertRaisesRegex(ValueError, "verified rollback"):
                self.save(NOW)
            connect = psycopg2.connect
            with patch.object(psycopg2, "connect", side_effect=lambda **k: connect(self.dsn)), \
                    self.assertRaisesRegex(ValueError, "verified rollback"):
                incremental.run_incremental()
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 0)
        self.cur.execute("ALTER TABLE rank_store.raw_day RENAME TO unavailable")
        with self.assertRaisesRegex(ValueError, "missing relation"):
            primary.check_schema(self.cur)
        self.conn.rollback()

    def test_missing_unprocessed_row_and_rewound_allocator(self):
        self.sealed()
        self.save(NOW + 1)
        self.conn.commit()
        with self.assertRaisesRegex(ValueError, "coverage"), self.conn:
            self.cur.execute("DELETE FROM rank_store.board_inbox WHERE source_row_id=4")
            primary.rollback(self.cur, SOURCE, DAY, apply=True)
        self.cur.execute("SELECT setval('douban_movie_id_seq',1)")
        with self.assertRaises(psycopg2.errors.NotNullViolation), self.conn:
            self.save(NOW + 2)  # Row 2 is archived and no longer protected by the inbox PK.
        self.assertEqual(self.value("SELECT row_count FROM rank_store.primary_source"), 3)
        self.assertEqual(self.value("SELECT array_agg(source_row_id ORDER BY source_row_id) "
                                    "FROM rank_store.board_inbox"), [3, 4])

    def test_tail_larger_than_batch_and_two_etl_workers(self):
        for _ in range(5):
            self.legacy()
        self.save(START + 5)
        self.save(START + 6)
        with patch.object(incremental, "BATCH", 2):
            self.assertEqual(self.ingest(), (4, 7, 7))
        with closing(psycopg2.connect(self.dsn)) as other:
            self.assertEqual(incremental.process_table(other, SOURCE, 0, history=True), (0, 0, 7))
        self.assertEqual(self.value("SELECT seen_count FROM hot_topic"), 7)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.capture"), 7)

    def test_cli_on_readonly_connection_and_real_restore(self):
        self.sealed()
        connect = psycopg2.connect
        with patch.dict(sys.modules, {"config": CONFIG, "etl.incremental": incremental}), \
                patch.object(psycopg2, "connect", side_effect=lambda **k: connect(self.dsn)):
            argv = ["rollback", "--since", str(DAY)]
            self.assertEqual(primary.main(["check"]), 0)
            self.assertEqual(primary.main(argv), 0)
            self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 1)
            self.assertEqual(primary.main(argv + ["--apply"]), 0)
            self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 3)
