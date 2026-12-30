"""Run offline, or use HOT_WINDOW_TEST_DSN for a disposable local pgvector cluster."""
from contextlib import closing
import io
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from psycopg2 import sql
from psycopg2.extensions import parse_dsn

from etl import window_index as window


class OfflineTests(unittest.TestCase):
    def test_cli_defaults_to_preview_and_redacts_database_errors(self):
        config = SimpleNamespace(PG_HOST="private", PG_DB="private", PG_USER="private",
                                 PG_PORT=1, PG_PASSWORD="private")
        with patch.dict(sys.modules, config=config), patch("psycopg2.connect") as connect, \
             patch("sys.stderr", new_callable=io.StringIO) as errors, \
             patch.object(window, "run", side_effect=psycopg2.OperationalError("private")) as run:
            self.assertEqual(window.main([]), 1)
            self.assertFalse(run.call_args.kwargs["apply"])
            self.assertNotIn("private", errors.getvalue())
            connect.return_value.close.assert_called_once()
            for args in (["--ap"], ["--apply", "--dry-run"], ["--activate", "1", "--retire", "1"],
                         ["--build-only", "--retire", "1"]):
                with self.assertRaises(SystemExit):
                    window.main(args)
            connect.assert_called_once()

    def test_only_canonical_names_and_paired_disk_limits(self):
        for bad in (0, -1, 2 ** 63, True, "idx_hot_topic_embedding", "1; DROP INDEX x"):
            with self.assertRaises(ValueError):
                window._name(bad)
        for mount, limit in ((None, 1), ("/", None), ("/", 0)):
            with self.assertRaises(ValueError):
                window._headroom(None, mount, limit)


DSN = os.getenv("HOT_WINDOW_TEST_DSN")
MIGRATION = Path(window.__file__).with_suffix(".sql").read_text()


@unittest.skipUnless(DSN, "set HOT_WINDOW_TEST_DSN to use a disposable local PostgreSQL cluster")
class PostgresTests(unittest.TestCase):
    def setUp(self):
        params = parse_dsn(DSN)
        if (params.keys() - {"host", "port", "user", "dbname"}
                or not params.get("host", "").startswith("/") or "," in params["host"]
                or params.get("user") != "lab" or params.get("dbname") != "windowtest"
                or os.getenv("PGHOSTADDR") or os.getenv("PGSERVICE")):
            self.fail("only lab's windowtest on a local Unix socket is allowed")
        admin = psycopg2.connect(**params)
        self.addCleanup(admin.close)
        admin.autocommit = True
        cur = admin.cursor()
        self.addCleanup(cur.close)
        cur.execute("SELECT current_database(), current_user, inet_server_addr()")
        self.assertEqual(cur.fetchone(), ("windowtest", "lab", None))
        db = "window_" + uuid4().hex
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
        self.addCleanup(cur.execute, sql.SQL("DROP DATABASE {}").format(sql.Identifier(db)))
        self.params = {**params, "dbname": db}
        self.conn = psycopg2.connect(**self.params)
        self.addCleanup(self.conn.close)
        self.conn.autocommit = True
        self.query("""
            CREATE EXTENSION vector;
            CREATE TABLE public.hot_topic (id int PRIMARY KEY, last_seen bigint NOT NULL,
                                           has_embedding boolean NOT NULL DEFAULT false);
            CREATE TABLE public.hot_topic_embedding (
                topic_id int PRIMARY KEY REFERENCES public.hot_topic(id) ON DELETE CASCADE,
                embedding vector(1536) NOT NULL,
                window_ts bigint NOT NULL
            );
            CREATE INDEX idx_hot_topic_embedding ON public.hot_topic_embedding USING hnsw
                (embedding vector_cosine_ops);
            CREATE INDEX idx_hot_topic_embedding_half_hnsw ON public.hot_topic_embedding USING hnsw
                ((embedding::halfvec(1536)) halfvec_cosine_ops);
            INSERT INTO public.hot_topic VALUES
                (1, 1, true),
                (2, extract(epoch FROM now())::bigint, true),
                (3, extract(epoch FROM now())::bigint, false);
            INSERT INTO public.hot_topic_embedding VALUES
                (1, array_fill(1.0, ARRAY[1536])::vector, 604800),
                (2, array_fill(0.2, ARRAY[1536])::vector, ((extract(epoch FROM now())::bigint / 604800) + 1) * 604800);
        """)
        self.original = self.snapshot()
        self.since = self.query("SELECT floor(extract(epoch FROM now()))::bigint")[0][0] - window.WINDOW
        self.cutoff = self.since // window.DAY * window.DAY

    def query(self, statement, args=None):
        with self.conn.cursor() as cur:
            cur.execute(statement, args)
            return cur.fetchall() if cur.description else []

    def snapshot(self):
        return (self.query("SELECT topic_id, window_ts, embedding::text FROM hot_topic_embedding ORDER BY topic_id"),
                self.query("""SELECT indexrelid, pg_get_indexdef(indexrelid) FROM pg_index
                              WHERE indrelid='hot_topic_embedding'::regclass
                                AND indexrelid::regclass::text NOT LIKE 'idx_hot_topic_window_%'
                              ORDER BY indexrelid"""))

    def run_window(self, **kwargs):
        with closing(psycopg2.connect(**self.params)) as conn:
            return window.run(conn, **kwargs)

    def rotate(self, days_ago=0, **kwargs):
        with patch.object(window, "_required", return_value=self.since - days_ago * window.DAY):
            return self.run_window(apply=True, **kwargs)["cutoff"]

    def active(self):
        return self.query("SELECT cutoff FROM rank_store.window_index WHERE active")

    def test_read_only_preview_idempotent_migration_and_candidate(self):
        with closing(psycopg2.connect(**self.params)) as conn:
            preview = window.run(conn)
            with conn.cursor() as cur:
                cur.execute("SHOW transaction_read_only")
                self.assertEqual(cur.fetchone(), ("on",))
        self.assertEqual(preview["status"], "preview")
        self.assertTrue(preview["migration_required"])
        self.assertEqual(preview["cutoff"], self.cutoff)
        self.assertEqual(self.query("SELECT to_regclass('rank_store.window_index')"), [(None,)])
        with self.assertRaisesRegex(ValueError, "apply etl"):
            self.run_window(apply=True)
        self.query(MIGRATION)
        self.query(MIGRATION)
        staged = self.run_window(apply=True, build_only=True)
        self.assertEqual(staged["action"], "build")
        self.assertEqual(self.active(), [])
        self.assertEqual(self.run_window(apply=True, build_only=True)["action"], "staged")
        self.assertEqual(self.run_window(activate=self.cutoff)["action"], "activate")
        self.assertEqual(self.active(), [])
        self.run_window(apply=True, activate=self.cutoff)
        self.assertEqual(self.active(), [(self.cutoff,)])
        self.assertEqual(self.run_window(apply=True)["action"], "current")
        self.assertEqual(self.query("SELECT count(*) FROM rank_store.window_index"), [(1,)])
        self.assertEqual(self.snapshot(), self.original)

    def test_rollback_and_retire_only_older_managed_index(self):
        self.query(MIGRATION)
        oldest, middle, latest = [self.rotate(n) for n in (14, 7, 0)]
        self.assertEqual(self.active(), [(latest,)])
        self.run_window(apply=True, activate=middle)
        self.assertEqual(self.active(), [(middle,)])
        for cutoff in (latest, middle, 1):
            with self.assertRaisesRegex(ValueError, "retirement"):
                self.run_window(apply=True, retire=cutoff)
        self.run_window(apply=True, activate=latest)
        with self.assertRaisesRegex(ValueError, "retirement"):
            self.run_window(apply=True, retire=middle)
        self.assertEqual(self.run_window(retire=oldest)["status"], "preview")
        self.assertEqual(self.query("SELECT count(*) FROM rank_store.window_index"), [(3,)])
        self.run_window(apply=True, retire=oldest)
        self.assertEqual(self.query("SELECT to_regclass(%s)", (window._name(oldest),)), [(None,)])
        self.assertEqual(self.query("SELECT cutoff FROM rank_store.window_index ORDER BY cutoff"),
                         [(middle,), (latest,)])
        self.assertEqual(self.snapshot(), self.original)

    def test_retire_does_not_drop_a_late_replacement(self):
        self.query(MIGRATION)
        oldest, middle, latest = [self.rotate(n) for n in (14, 7, 0)]
        name = window._name(oldest)
        verify = window._verify

        def swap_after_check(cur, cutoff, oid=None, *, alias=None):
            found = verify(cur, cutoff, oid, alias=alias)
            if cutoff == oldest and alias is None:
                self.query(sql.SQL("""
                    ALTER INDEX {} RENAME TO renamed_old;
                    CREATE INDEX {} ON public.hot_topic_embedding(topic_id)
                """).format(sql.Identifier(name), sql.Identifier(name)))
            return found

        with patch.object(window, "_verify", side_effect=swap_after_check):
            with self.assertRaisesRegex(ValueError, "mismatched"):
                self.run_window(apply=True, retire=oldest)
        self.assertEqual(self.query("SELECT to_regclass(%s), to_regclass('renamed_old')", (name,)),
                         [(name, "renamed_old")])
        self.assertEqual(self.active(), [(latest,)])
        self.run_window(apply=True, activate=middle)
        self.assertEqual(self.active(), [(middle,)])

    def test_wrong_predicate_replaced_oid_and_unmanaged_collision_are_never_adopted(self):
        self.query(MIGRATION)
        previous = self.rotate(7)
        name = window._name(self.cutoff)
        self.query(sql.SQL("""
            CREATE INDEX {} ON public.hot_topic_embedding USING hnsw
                ((embedding::halfvec(1536)) halfvec_cosine_ops)
                WHERE window_ts >= 1
        """).format(sql.Identifier(name)))
        with self.assertRaisesRegex(ValueError, "unmanaged"):
            self.run_window(apply=True)
        self.query("""
            INSERT INTO rank_store.window_index (index_name, cutoff, index_oid)
            VALUES (%s, %s, %s::regclass)
        """, (name, self.cutoff, name))
        with self.assertRaisesRegex(ValueError, "mismatched"):
            self.run_window(apply=True)
        self.query(sql.SQL("DROP INDEX {}").format(sql.Identifier(name)))
        with self.conn.cursor() as cur:
            window._build(cur, self.cutoff)
        with self.assertRaisesRegex(ValueError, "mismatched"):
            self.run_window(apply=True)
        self.assertEqual(self.active(), [(previous,)])
        self.assertEqual(self.snapshot(), self.original)

    def test_coverage_checked_again_at_switch_and_activation_is_atomic(self):
        self.query(MIGRATION)
        previous = self.rotate(7)
        candidate = self.rotate(build_only=True)
        with patch.object(window, "_required", return_value=candidate - 1):
            with self.assertRaisesRegex(ValueError, "omits"):
                self.run_window(apply=True, activate=candidate)
        # Force a failure between clearing the old flag and setting the new one.
        self.query(sql.SQL("""
            ALTER TABLE rank_store.window_index ADD CHECK (NOT active OR cutoff <> {})
        """).format(sql.Literal(candidate)))
        with self.assertRaises(psycopg2.errors.CheckViolation):
            self.run_window(apply=True, activate=candidate)
        self.assertEqual(self.active(), [(previous,)])
        self.query("UPDATE hot_topic_embedding SET embedding = array_fill(0, ARRAY[1536])::vector WHERE topic_id=2")
        with self.assertRaisesRegex(ValueError, "no cosine-searchable"):
            self.run_window(apply=True, activate=candidate)
        self.assertEqual(self.active(), [(previous,)])

    def test_concurrent_build_failure_never_displaces_active_or_drops_invalid_index(self):
        self.query(MIGRATION)
        previous = self.rotate(7)
        # A normal writer can remain open while the concurrent index is
        # registered. Exceeding the build lock timeout leaves it invalid.
        with closing(psycopg2.connect(**self.params)) as writer, writer.cursor() as cur:
            cur.execute("UPDATE hot_topic_embedding SET window_ts = window_ts WHERE topic_id = 2")
            with self.assertRaises(psycopg2.errors.LockNotAvailable):
                self.run_window(apply=True)
            writer.rollback()
        name = window._name(self.cutoff)
        self.assertEqual(self.query("""
            SELECT indisvalid, indisready FROM pg_index WHERE indexrelid=%s::regclass
        """, (name,)), [(False, False)])
        with self.assertRaisesRegex(ValueError, "unmanaged"):
            self.run_window(apply=True)
        self.query("""
            INSERT INTO rank_store.window_index (index_name, cutoff, index_oid)
            VALUES (%s, %s, %s::regclass)
        """, (name, self.cutoff, name))
        with self.assertRaisesRegex(ValueError, "mismatched"):
            self.run_window(apply=True, activate=self.cutoff)
        self.assertEqual(self.active(), [(previous,)])
        self.assertEqual(self.snapshot(), self.original)

    def test_lock_contention_low_disk_and_release_on_error(self):
        self.query(MIGRATION)
        self.query(f"SELECT pg_advisory_lock({window.LOCK})")
        self.assertEqual(self.run_window(apply=True), {"status": "busy"})
        self.query(f"SELECT pg_advisory_unlock({window.LOCK})")
        with closing(psycopg2.connect(**self.params)) as conn, \
             patch.object(window, "mount_usage", return_value=("host", "/", "d", 10, 1)):
            with self.assertRaisesRegex(ValueError, "insufficient"):
                window.run(conn, apply=True, db_mount="/", min_free_gib=1)
            self.assertEqual(self.query(f"SELECT pg_try_advisory_lock({window.LOCK})"), [(True,)])
            self.query(f"SELECT pg_advisory_unlock({window.LOCK})")
        self.assertEqual(self.active(), [])
        self.assertEqual(self.snapshot(), self.original)

    def weekly(self, days_ago=0, *, apply=True, **overrides):
        from etl import weekly_window as weekly

        cluster, folder = self.query(
            "SELECT system_identifier, current_setting('data_directory') FROM pg_control_system()"
        )[0]
        mount = next(p for p in Path(folder).parents if p.is_mount())
        args = dict(cluster_id=cluster, database=self.params["dbname"], data_dir=folder,
                    db_mount=str(mount), min_free_gib=1)
        args.update(overrides)
        with closing(psycopg2.connect(**self.params)) as conn, \
                patch.object(window, "_required", return_value=self.since - days_ago * window.DAY):
            return weekly.run(conn, apply=apply, **args)

    def test_weekly_preview_rollover_repeat_and_preserve_fallback(self):
        self.query(MIGRATION)
        first = self.weekly(14)["cutoff"]
        second = self.weekly(7)["cutoff"]
        self.assertEqual(second, first + 7 * window.DAY)
        preview = self.weekly(apply=False)
        self.assertEqual(preview["would_retire"], [window._name(first)])
        self.assertEqual(self.active(), [(second,)])
        applied = self.weekly()
        self.assertEqual(applied["retired"], preview["would_retire"])
        self.assertEqual(applied["retained"], [applied["index_name"], window._name(second)])
        self.assertEqual(self.weekly()["action"], "current")
        self.assertEqual(self.query("SELECT to_regclass(%s)", (window._name(first),)), [(None,)])
        self.run_window(apply=True, activate=second)
        self.assertEqual(self.active(), [(second,)])
        self.assertEqual(self.snapshot(), self.original)

    def test_weekly_refuses_wrong_host_low_disk_busy_and_unmanaged(self):
        self.query(MIGRATION)
        for override in (dict(cluster_id=1), dict(database="other"), dict(min_free_gib=10**9)):
            with self.assertRaises(ValueError):
                self.weekly(**override)
        self.query(f"SELECT pg_advisory_lock({window.LOCK})")
        with self.assertRaisesRegex(ValueError, "busy"):
            self.weekly()
        self.query(f"SELECT pg_advisory_unlock({window.LOCK})")
        self.assertEqual(self.active(), [])
        previous = self.weekly(7)["cutoff"]
        self.query("CREATE INDEX idx_hot_topic_window_1 ON public.hot_topic(id)")
        with self.assertRaisesRegex(ValueError, "unmanaged"):
            self.weekly()
        self.assertEqual(self.active(), [(previous,)])

    def test_weekly_preserves_manual_candidate_and_current_newer_than_sunday(self):
        self.query(MIGRATION)
        first = self.rotate(10)
        self.rotate(5, build_only=True)
        with self.assertRaisesRegex(ValueError, "staged"):
            self.weekly()
        self.assertEqual(self.active(), [(first,)])
        self.run_window(apply=True, activate=self.cutoff - 5 * window.DAY)
        current = self.rotate()
        self.assertEqual(self.weekly()["action"], "current")
        self.assertEqual(self.active(), [(current,)])
        self.assertEqual(self.snapshot(), self.original)

    def test_weekly_failed_probe_keeps_both_existing_windows(self):
        self.query(MIGRATION)
        previous = self.weekly(14)["cutoff"]
        active = self.weekly(7)["cutoff"]
        with patch("etl.weekly_window._probe", side_effect=ValueError("probe failed")):
            with self.assertRaisesRegex(ValueError, "probe failed"):
                self.weekly()
        self.assertEqual(self.active(), [(active,)])
        self.assertEqual(self.query("SELECT cutoff FROM rank_store.window_index ORDER BY cutoff LIMIT 2"),
                         [(previous,), (active,)])
        self.assertEqual(self.snapshot(), self.original)
