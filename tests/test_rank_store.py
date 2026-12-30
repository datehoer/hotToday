"""Parser contracts and real PostgreSQL tests. No server is used unless explicitly requested."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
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

config = SimpleNamespace(PROXIES={}, PG_DB="", PG_HOST="", PG_PORT=0, PG_USER="", PG_PASSWORD="")
with patch.dict(sys.modules, {"config": config}):
    import plugins
    import repair
    import task
    from etl import backfill, history, incremental, raw_day, storage
    from etl.current_board import save_snapshot, seed_current


SPEC = plugins._compile_extract({
    "list": "$[*].data", "fields": {"title": "title", "url": "url", "heat": "hotScore"},
})
PAYLOAD = [
    {"name": "首映", "data": [{}, {"title": "主  题", "rank": 8, "hotScore": 0, "url": "a"}]},
    {"name": "本周", "data": [{"title": "主 题", "hotScore": 13, "url": "b"},
                             {"title": "第二个", "rank": "2"}]},
]
SOURCE = "douban_movie"
ROOT = Path(__file__).resolve().parents[1]
DSN = os.getenv("HOT_STORE_TEST_DSN")
DAY = datetime.now(timezone.utc).date() - timedelta(days=12)
START = int(datetime.combine(DAY, datetime.min.time(), timezone.utc).timestamp())


class ParserTests(unittest.TestCase):
    def test_pre_filter_positions_rank_and_subboards(self):
        result = plugins.extract_ranked(SPEC, PAYLOAD)
        self.assertEqual([(i.board_no, i.board_name, i.position, i.rank) for i in result],
                         [(0, "首映", 2, 8), (1, "本周", 1, None), (1, "本周", 2, 2)])
        self.assertEqual(plugins.extract_with(SPEC, PAYLOAD),
                         [("主 题", "a", "0"), ("第二个", None, None)])

    def test_generic_fallback_does_not_invent_rank(self):
        [item] = plugins.extract_ranked(SPEC, {"name": "generic", "link": "a"})
        self.assertIsNone(item.position)
        self.assertIsNone(item.rank)
        self.assertEqual(item.url, "a")

    def test_refuse_broad_or_implicit_deletion(self):
        for argv in (["compact", "--all", "--day", str(DAY), "--apply"],
                     ["compact", "--source", SOURCE, "--apply"],
                     ["restore", "--all", "--apply"]):
            with self.assertRaises(SystemExit), patch("sys.stderr"):
                storage.main(argv)


@unittest.skipUnless(DSN, "set HOT_STORE_TEST_DSN to a private local PostgreSQL test instance")
class StoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        opts = psycopg2.extensions.parse_dsn(DSN)
        if (not opts.get("host", "").startswith("/") or "," in opts["host"]
                or opts.keys() - {"host", "port", "dbname", "user"}
                or opts.get("dbname") != "storetest" or opts.get("user") != "lab"):
            raise ValueError("expected a private Unix socket and a lab-owned storetest database")
        cls.database = "test_rank_" + uuid4().hex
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
            for name in ("schema", "current_board", "history", "current_board", "history"):
                cur.execute((ROOT / "etl" / (name + ".sql")).read_text())
            cur.execute(task.TABLE_SQL.format(SOURCE))
            cur.execute("ALTER TABLE douban_movie ADD COLUMN embedding vector(1536)")

    @classmethod
    def drop_database(cls, admin):
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(cls.database)))

    def setUp(self):
        self.conn = psycopg2.connect(self.dsn)
        self.addCleanup(self.conn.close)
        self.cur = self.conn.cursor()
        with self.conn:
            self.cur.execute("""
                TRUNCATE public.douban_movie, public.hot_topic, public.hot_topic_embedding, public.etl_checkpoint,
                  rank_store.capture,rank_store.board_history,rank_store.history_cursor,
                  rank_store.url_dict,rank_store.current_board,rank_store.raw_day,rank_store.raw_pending,
                  rank_store.crawl_failure,rank_store.etl_round RESTART IDENTITY
            """)

    def value(self, query, args=()):
        self.cur.execute(query, args)
        return self.cur.fetchone()[0]

    def save(self, ts=START, data=PAYLOAD, mirror=True):
        save_snapshot(self.cur, SOURCE, json.dumps(data), ts, mirror=mirror)

    def ingest(self):
        metrics = history.Metrics()
        incremental.process_table(self.conn, SOURCE, 0, history=True, metrics=metrics)
        return metrics

    def ready(self):
        self.save()
        self.save(START + 60)
        self.save(int(time.time()))
        self.ingest()
        with self.conn:
            self.assertEqual(raw_day.archive_day(self.cur, SOURCE, DAY, apply=True), (1, 2))

    def test_same_second_late_replay_empty_and_failed_dual_write(self):
        self.conn.autocommit = True
        self.save()
        self.save(data=[{"title": "newer"}])
        self.save(START - 1)
        self.assertEqual(self.value("SELECT source_row_id FROM rank_store.current_board"), 2)
        with patch.object(task.plugins, "fetch", return_value={"data": []}):
            self.assertEqual(task.crawl(self.cur, {"key": SOURCE})[0], "empty")
        self.cur.execute('CREATE TABLE public."BadSource" (id serial, data jsonb, insert_time bigint)')
        try:
            with self.assertRaises(psycopg2.errors.CheckViolation):
                save_snapshot(self.cur, "BadSource", "[]", START, mirror=True)
            self.assertEqual(self.value('SELECT count(*) FROM public."BadSource"'), 0)
        finally:
            self.cur.execute('DROP TABLE public."BadSource"')
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 3)

    def test_seed_and_repair_fallback(self):
        now = int(time.time())
        self.save(now, mirror=False)
        self.assertEqual(seed_current(self.cur, SOURCE), 1)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.current_board"), 0)
        self.assertEqual(seed_current(self.cur, SOURCE, apply=True), 1)
        self.assertIsNone(seed_current(self.cur, SOURCE, apply=True))
        with patch.dict(os.environ, {"HOT_WRITE_CURRENT": "1"}):
            self.assertEqual(repair.last_success(self.cur, SOURCE), (now, PAYLOAD))
            self.cur.execute("UPDATE rank_store.current_board SET captured_at=1, payload='[]'")
            self.assertEqual(repair.last_success(self.cur, SOURCE), (now, PAYLOAD))

    def test_primary_repair_and_historical_backfill_preserve_staged_data(self):
        self.save(START)
        self.cur.execute("""CREATE TABLE rank_store.board_inbox (
            source text, source_row_id bigint, captured_at bigint, payload jsonb)""")
        self.cur.execute("""INSERT INTO rank_store.board_inbox VALUES
            (%s,2,%s,%s),(%s,3,%s,'[]'),(%s,4,%s,'[{}]')""",
                         (SOURCE, START+1, json.dumps(PAYLOAD), SOURCE, START+2,
                          SOURCE, int(time.time()) + 999))
        with patch.dict(os.environ, HOT_BOARD_PRIMARY="1"):
            self.assertEqual(repair.last_success(self.cur, SOURCE), (START, PAYLOAD))
            self.cur.execute("DELETE FROM rank_store.current_board")
            self.assertEqual(repair.last_success(self.cur, SOURCE), (START+1, PAYLOAD))
        snapshots = list(backfill.snapshots(self.cur, SOURCE, START, True, through_id=2))
        self.assertEqual(snapshots, [(PAYLOAD, START), (PAYLOAD, START+1)])
        self.cur.execute("""INSERT INTO rank_store.board_inbox
                            SELECT %s,id,insert_time,data FROM douban_movie""", (SOURCE,))
        self.assertEqual(list(backfill.snapshots(self.cur, SOURCE, START, True, through_id=2)),
                         snapshots)
        self.cur.execute("UPDATE rank_store.board_inbox SET payload='[]' WHERE source_row_id=1")
        with self.assertRaisesRegex(ValueError, "differs"):
            list(backfill.snapshots(self.cur, SOURCE, START, True, through_id=2))

    def test_history_replays_multiple_positions_without_duplicate_counts(self):
        self.save()
        self.assertEqual(self.ingest(), history.Metrics(2, 0, 1))
        topic = self.value("SELECT id FROM hot_topic WHERE title='主 题'")
        self.cur.execute("""
            INSERT INTO hot_topic_embedding (topic_id, embedding, window_ts)
            VALUES (%s, %s::vector, ((%s / 604800) + 1) * 604800);
            UPDATE hot_topic SET has_embedding=true WHERE id=%s;
        """, (topic, str([1.0] * 1536), START, topic))
        self.save(START + 120)
        self.save(START + 60)
        self.save(START + 60)
        self.assertEqual(self.ingest(), history.Metrics(0, 2, 3))
        self.assertEqual(self.ingest(), history.Metrics())
        self.assertEqual(self.value("""
            SELECT t.seen_count FROM hot_topic t
            JOIN hot_topic_embedding e ON e.topic_id = t.id
            WHERE t.id=%s
        """, (topic,)), 4)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.url_dict"), 2)
        hits = history.topic_history(self.cur, topic)
        self.assertEqual(len(hits), 8)
        self.assertEqual([row[4:] for row in hits[:2]],
                         [("首映", 2, 8, "0", "a"), ("本周", 1, None, "13", "b")])
        self.assertEqual(self.value("SELECT source_row_id FROM rank_store.current_board"), 2)
        self.assertEqual(self.value("SELECT source_row_id FROM rank_store.history_cursor"), 4)
        self.cur.execute("UPDATE etl_checkpoint SET last_id=0")
        self.assertEqual(self.ingest(), history.Metrics())
        self.assertEqual(self.value("SELECT max(seen_count) FROM hot_topic"), 4)
        with self.assertRaises(psycopg2.errors.CheckViolation):
            self.cur.execute("UPDATE rank_store.board_history SET heats='{}'")
        self.conn.rollback()

    def test_failed_history_rolls_back_checkpoint_and_topics(self):
        with self.conn:
            self.save()
        with patch.object(history, "_urls", side_effect=ValueError("injected")), \
                self.assertRaises(ValueError):
            self.ingest()
        for table in ["rank_store.capture", "rank_store.board_history", "hot_topic",
                      "rank_store.history_cursor", "etl_checkpoint"]:
            self.assertEqual(self.value("SELECT count(*) FROM " + table), 0)
        self.assertEqual(self.ingest().captures, 1)

    def test_legacy_backfill_does_not_recount_or_advance_past_checkpoint(self):
        self.save()
        self.save(START + 10)
        incremental.process_table(self.conn, SOURCE, 0)
        self.save(START + 20)
        self.assertEqual(history.backfill_batch(self.cur, SOURCE, limit=1).captures, 1)
        self.assertEqual(history.backfill_batch(self.cur, SOURCE).captures, 1)
        self.assertEqual(history.backfill_batch(self.cur, SOURCE).captures, 0)
        self.assertEqual(self.value("SELECT max(seen_count) FROM hot_topic"), 2)
        self.assertEqual(self.ingest().captures, 1)
        self.assertEqual(self.value("SELECT max(seen_count) FROM hot_topic"), 3)

    def test_roundtrip_compaction_late_arrival_and_restore(self):
        self.ready()
        original = raw_day.read_day(self.cur, SOURCE, DAY)
        self.assertEqual(raw_day.compact_day(self.cur, SOURCE, DAY), 2)
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 3)
        with self.conn:
            self.assertEqual(raw_day.compact_day(self.cur, SOURCE, DAY, apply=True), 2)
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 1)
        self.assertEqual(backfill.collect(self.cur, SOURCE, 0, True)[1:], (3, 6))
        self.save(START + 10)
        self.ingest()
        with self.assertRaisesRegex(ValueError, "late arrival"):
            raw_day.compact_day(self.cur, SOURCE, DAY, apply=True)
        with self.conn:
            self.assertEqual(raw_day.archive_day(self.cur, SOURCE, DAY, apply=True), (2, 3))
            self.assertEqual(raw_day.archive_day(self.cur, SOURCE, DAY, apply=True), (2, 3))
        self.assertEqual(raw_day.read_day(self.cur, SOURCE, DAY)[::2], original)
        self.assertEqual(raw_day.restore_day(self.cur, SOURCE, DAY, apply=True), 2)
        self.assertEqual(raw_day.restore_day(self.cur, SOURCE, DAY, apply=True), 0)
        self.assertEqual(backfill.collect(self.cur, SOURCE, 0, True)[1:], (4, 8))
        self.assertEqual(self.ingest().captures, 0)

    def test_corrupt_archive_is_never_used_or_replaced(self):
        self.ready()
        self.cur.execute("UPDATE rank_store.raw_day SET checksum=repeat('0',64)")
        for action in [raw_day.archive_day, raw_day.compact_day, raw_day.restore_day]:
            with self.assertRaisesRegex(ValueError, "checksum"):
                action(self.cur, SOURCE, DAY, apply=True)
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 3)

    def test_readback_failure_preserves_prior_revision(self):
        self.ready()
        with self.conn:
            self.save(START + 30)
        read = raw_day._load

        def fail_check(*args, **kwargs):
            if not kwargs.get("require_verified", True):
                raise ValueError("injected readback failure")
            return read(*args, **kwargs)

        with patch.object(raw_day, "_load", fail_check), self.assertRaises(ValueError), self.conn:
            raw_day.archive_day(self.cur, SOURCE, DAY, apply=True)
        self.assertEqual(len(raw_day.read_day(self.cur, SOURCE, DAY)), 2)
        self.assertEqual(self.value("SELECT revision FROM rank_store.raw_day"), 1)
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 4)

    def test_retention_refuses_extra_columns_embeddings_and_missing_history(self):
        self.ready()
        for statement in [
            "ALTER TABLE douban_movie ADD COLUMN notes text",
            "ALTER TABLE douban_movie DROP CONSTRAINT douban_movie_pkey",
            "ALTER TABLE douban_movie ALTER COLUMN id DROP DEFAULT, "
            "ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY",
            "ALTER TABLE douban_movie ALTER COLUMN embedding SET DEFAULT array_fill(1.0::real,ARRAY[1536])::vector",
            "UPDATE douban_movie SET embedding=array_fill(1.0::real,ARRAY[1536])::vector",
            "DELETE FROM rank_store.board_history",
            "DELETE FROM rank_store.url_dict",
            "DELETE FROM hot_topic",
            "DELETE FROM etl_checkpoint",
            "UPDATE rank_store.current_board SET payload='[]'",
            "UPDATE douban_movie SET data='[]' WHERE id=1",
        ]:
            with self.subTest(statement=statement), self.assertRaises(ValueError), self.conn:
                self.cur.execute(statement)
                raw_day.compact_day(self.cur, SOURCE, DAY, apply=True)
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 3)
        with self.assertRaisesRegex(ValueError, "retention"):
            raw_day.compact_day(self.cur, SOURCE, datetime.now(timezone.utc).date(), apply=True)

    def test_jsonb_precision_and_long_url(self):
        raw = '[{"data":[{"title":"超长链接","url":"' + 'a' * 6000 + '","n":1.1234567890123456789}]}]'
        save_snapshot(self.cur, SOURCE, raw, START, mirror=True)
        self.ingest()
        self.assertEqual(self.value("SELECT length(url) FROM rank_store.url_dict"), 6000)
        raw_day.archive_day(self.cur, SOURCE, DAY, apply=True)
        self.assertIn("1.1234567890123456789", raw_day.read_day(self.cur, SOURCE, DAY)[0][2])
        with self.assertRaisesRegex(ValueError, "closed UTC"):
            raw_day.archive_day(self.cur, SOURCE, datetime.now(timezone.utc).date(), apply=True)

    def test_pending_queue_waits_for_closed_days_and_retries_only_failures(self):
        yesterday = DAY + timedelta(days=1)
        self.save(START)
        self.save(START + 86400)
        self.save(int(time.time()))
        self.ingest()
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.raw_pending"), 3)
        original = raw_day.archive_day

        def inject(cur, source, day, *, apply):
            if day == DAY:
                raise ValueError("injected failure")
            return original(cur, source, day, apply=apply)

        with patch.object(raw_day, "archive_day", inject):
            self.assertEqual(raw_day.seal_pending(self.conn), (1, 1))
        self.assertEqual(self.value("SELECT day_utc FROM rank_store.raw_day"), yesterday)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.raw_pending "
                                    "WHERE attempts=1 AND next_attempt_at>now()"), 1)
        self.assertEqual(raw_day.seal_pending(self.conn), (0, 0))
        self.cur.execute("UPDATE rank_store.raw_pending SET next_attempt_at=now()")
        self.assertEqual(raw_day.seal_pending(self.conn), (1, 0))
        self.save(START + 5)
        self.ingest()
        self.assertEqual(raw_day.seal_pending(self.conn), (1, 0))
        self.assertEqual(len(raw_day.read_day(self.cur, SOURCE, DAY)), 2)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.raw_pending"), 1)

    def test_utc_rollover_drains_103_sources_and_reopens_only_the_late_day(self):
        """Exercise a production-sized rollover with the actual scheduler batch size."""
        today = self.value("SELECT (now() AT TIME ZONE 'UTC')::date")
        previous = today - timedelta(days=1)
        midnight, _ = raw_day._bounds(today)
        names = [f"rollover_{i:03d}" for i in range(103)]
        for name in names:
            self.cur.execute(task.TABLE_SQL.format(name))
            self.cur.execute(sql.SQL("""
                INSERT INTO {} (data,insert_time)
                SELECT jsonb_build_object('slot',i), %s + i*3600
                FROM generate_series(-24,0) i
            """).format(sql.Identifier(name)), (midnight,))
            self.cur.execute("INSERT INTO rank_store.raw_pending (source,day_utc) "
                             "VALUES (%s,%s),(%s,%s)", (name, previous, name, today))
        self.conn.commit()
        for expected in [12] * 8 + [7, 0]:
            self.assertEqual(raw_day.seal_pending(self.conn), (expected, 0))
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.raw_pending"), 103)
        self.assertEqual(self.value("SELECT sum(row_count) FROM rank_store.raw_day "
                                    "WHERE verified_at IS NOT NULL"), 103 * 24)
        for name in names:
            self.assertEqual(raw_day.read_day(self.cur, name, previous),
                             raw_day._live(self.cur, name, previous))
        self.cur.execute("INSERT INTO rollover_000(data,insert_time) "
                         "VALUES ('[1]'::jsonb,%s)", (midnight - 1,))
        self.cur.execute("INSERT INTO rank_store.raw_pending (source,day_utc) "
                         "VALUES (%s,%s)", (names[0], previous))
        self.conn.commit()
        self.assertEqual(raw_day.seal_pending(self.conn), (1, 0))
        self.assertEqual(raw_day._load(self.cur, names[0], previous),
                         (2, raw_day._live(self.cur, names[0], previous)))
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.raw_day "
                                    "WHERE revision=1 AND row_count=24"), 102)
        self.assertEqual(self.value("SELECT count(*) FROM rollover_000"), 26)

    def test_mutation_between_etl_and_first_seal_refuses_compaction(self):
        self.save()
        self.save(int(time.time()))
        self.ingest()
        self.cur.execute("UPDATE douban_movie SET data='[1]' WHERE id=1")
        with self.assertRaisesRegex(ValueError, "changed since ETL"):
            raw_day.archive_day(self.cur, SOURCE, DAY, apply=True)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.raw_day"), 0)
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 2)

    def test_two_workers_use_committed_checkpoint(self):
        self.save()
        self.conn.commit()
        with closing(psycopg2.connect(self.dsn)) as other:
            history.lock_source(self.cur, SOURCE)
            with other, other.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_xact_lock("
                            "hashtextextended('rank_store:douban_movie',0))")
                self.assertFalse(cur.fetchone()[0])
            self.conn.commit()
            self.assertEqual(self.ingest().captures, 1)
            self.assertEqual(incremental.process_table(other, SOURCE, 0, history=True), (0, 0, 1))
            self.assertEqual(self.value("SELECT max(seen_count) FROM hot_topic"), 1)

    def test_scheduled_round_tracks_real_inserts_updates_and_failure(self):
        self.save()
        self.ingest()
        self.cur.execute("CREATE SCHEMA IF NOT EXISTS ops")
        self.conn.commit()
        # Only the local database is real. No external scraper, repair agent or
        # embedding provider can be contacted by this round.
        connection = psycopg2.connect
        specs = [{"key": key, "name": key, "enabled": True} for key in (SOURCE, "empty_test")]
        modules = {"etl.incremental": incremental, "etl.raw_day": raw_day,
                   "etl.embedding_backfill": SimpleNamespace(run_embedding_incremental=lambda **k: (0, 0)),
                   "repair": SimpleNamespace(after_round=lambda *a: None)}
        flags = dict(HOT_WRITE_CURRENT="1", HOT_WRITE_HISTORY="1", HOT_SEAL_RAW="1")
        live = [{"name": "本周", "data": [{"title": "主 题"}, {"title": "新增"}]}]
        with patch.dict(os.environ, flags), patch.dict(sys.modules, modules), \
                patch.object(task, "open_log_file"), \
                patch.object(task.plugins, "load_sources", return_value=(specs, {})), \
                patch.object(task.plugins, "fetch", side_effect=[{"data": live}, {"data": []}]), \
                patch.object(psycopg2, "connect", side_effect=lambda **k: connection(self.dsn)):
            task.run_round()
        self.cur.execute("SELECT new_titles,inserted_titles,updated_titles,captures,failed_sources,error "
                         "FROM ops.round o JOIN rank_store.etl_round e ON e.round_at=o.started_at")
        self.assertEqual(self.cur.fetchone(), (2, 1, 1, 1, 0, None))
        self.assertEqual(self.value("SELECT status FROM rank_store.crawl_failure"), "empty")
        self.assertEqual(self.value("SELECT row_count FROM rank_store.raw_day"), 1)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.current_board"), 1)

    def test_writer_admission_precedes_serial_assignment(self):
        save_snapshot(self.cur, SOURCE, json.dumps(PAYLOAD), START, ordered=True, mirror=True)
        with closing(psycopg2.connect(self.dsn)) as other:
            with self.assertRaises(psycopg2.errors.LockNotAvailable), other, other.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout='100ms'")
                save_snapshot(cur, SOURCE, json.dumps(PAYLOAD), START + 1, ordered=True)
        self.assertEqual(self.value("SELECT last_value FROM douban_movie_id_seq"), 1)
        self.conn.commit()
        self.assertEqual(self.ingest().captures, 1)

    def test_operator_commands_dry_run_verify_and_restore(self):
        self.save(mirror=False)
        self.save(int(time.time()), mirror=False)
        incremental.process_table(self.conn, SOURCE, 0)
        connection = psycopg2.connect

        def command(action, *, apply=False):
            argv = [action, "--source", SOURCE]
            if action not in ("backfill", "seed"):
                argv.extend(["--day", DAY.isoformat()])
            if apply:
                argv.append("--apply")
            with patch.object(psycopg2, "connect", side_effect=lambda **k: connection(self.dsn)):
                self.assertEqual(storage.main(argv), 0)

        for action in ["seed", "backfill", "seal"]:
            command(action)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.capture"), 0)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.current_board"), 0)
        self.assertEqual(self.value("SELECT count(*) FROM rank_store.raw_day"), 0)
        for action in ["seed", "backfill", "seal"]:
            command(action, apply=True)
        command("verify")
        command("compact")
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 2)
        command("compact", apply=True)
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 1)
        command("restore")
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 1)
        command("restore", apply=True)
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 2)

    def test_empty_named_subboards_do_not_replace_last_success(self):
        self.save(mirror=False)
        empty = [{"name": "周榜", "data": []}, {"name": "日榜", "data": []}]
        # Simulate an envelope saved by the old crawler.
        self.save(START + 5, empty, mirror=False)
        self.assertEqual(seed_current(self.cur, SOURCE, apply=True), 1)
        with patch.object(task.plugins, "fetch", return_value={"data": empty}), \
                patch.dict(os.environ, HOT_WRITE_CURRENT="1"):
            self.assertEqual(task.crawl(self.cur, {"key": SOURCE})[:2], ("empty", 0))
        self.assertEqual(self.value("SELECT count(*) FROM douban_movie"), 2)
        self.assertEqual(self.value("SELECT source_row_id FROM rank_store.current_board"), 1)

    def test_same_id_moved_to_another_utc_day_is_a_conflict(self):
        self.ready()
        self.cur.execute("UPDATE douban_movie SET insert_time=insert_time+86400 WHERE id=1")
        with self.assertRaisesRegex(ValueError, "differs"):
            backfill.collect(self.cur, SOURCE, 0, True)
        with self.assertRaisesRegex(ValueError, "changed since ETL"):
            raw_day.archive_day(self.cur, SOURCE, DAY + timedelta(days=1), apply=True)

    def test_archive_backfill_only_counts_committed_rows(self):
        self.save()
        self.ingest()
        self.save(START + 1, [{"data": [{"title": "未清洗"}]}])
        with self.conn:
            raw_day.archive_day(self.cur, SOURCE, DAY, apply=True)
        checkpoint = self.value("SELECT last_id FROM etl_checkpoint")
        agg, rows, _ = backfill.collect(self.cur, SOURCE, 0, True, through_id=checkpoint)
        self.assertEqual(rows, 1)
        self.assertNotIn((SOURCE, "未清洗"), agg)
        self.assertEqual(self.ingest().inserted, 1)
        self.assertEqual(self.value("SELECT seen_count FROM hot_topic WHERE title='未清洗'"), 1)

    def test_legacy_mode_needs_no_rank_store_and_rereads_checkpoint(self):
        # Test a pre-migration deployment without touching any shared objects.
        with self.conn:
            self.cur.execute("ALTER SCHEMA rank_store RENAME TO rank_store_disabled")
        try:
            self.save(mirror=False)
            self.assertEqual(incremental.process_table(self.conn, SOURCE, 0), (2, 1, 1))
            self.assertEqual(incremental.process_table(self.conn, SOURCE, 0), (0, 0, 1))
        finally:
            self.conn.rollback()
            with self.conn:
                self.cur.execute("ALTER SCHEMA rank_store_disabled RENAME TO rank_store")

    def test_reused_id_never_advances_rewound_checkpoint(self):
        self.save()
        self.ingest()
        with self.conn:
            self.cur.execute("UPDATE etl_checkpoint SET last_id=0")
            self.cur.execute("UPDATE douban_movie SET insert_time=insert_time+1 WHERE id=1")
        with self.assertRaisesRegex(ValueError, "replayed id"):
            self.ingest()
        self.assertEqual(self.value("SELECT last_id FROM etl_checkpoint"), 0)
        self.assertEqual(self.value("SELECT max(seen_count) FROM hot_topic"), 1)
