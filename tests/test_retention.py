"""Offline policy tests and opt-in maintenance drills on disposable local databases."""
from contextlib import closing, contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from psycopg2 import sql
import zstandard as zstd

config = SimpleNamespace(PROXIES={}, PG_DB="", PG_HOST="", PG_PORT=0, PG_USER="", PG_PASSWORD="")
with patch.dict(sys.modules, {"config": config}):
    from etl import incremental, raw_day, retention
    from etl.current_board import save_snapshot


ROOT = Path(__file__).resolve().parents[1]
DSN = os.getenv("HOT_STORE_TEST_DSN")
RESTORE_DSN = os.getenv("HOT_RESTORE_TEST_DSN")
SOURCE = "douban_movie"
DAY = datetime.now(timezone.utc).date() - timedelta(days=19)
NEXT = DAY + timedelta(days=1)
START = raw_day._bounds(DAY)[0]
SCOPE = ["--source", SOURCE, "--start", str(DAY), "--end", str(NEXT), "--retain-days", "14"]


def options(**overrides):
    params = dict(source=SOURCE, start=DAY, end=NEXT, retain_days=14,
                  target_cluster="1", target_database="target", consumer_review="review-42",
                  backup_id="dump-42", proof=None, allowed_signers=None, apply=False,
                  max_days=1, pause_ms=0, max_seconds=20)
    return SimpleNamespace(**{**params, **overrides})


class Signing:
    def keys(self):
        if not shutil.which("ssh-keygen"):
            self.skipTest("OpenSSH required for signed retention checks")
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.key = Path(temp.name) / "authority"
        self.proof = self.key.with_name("proof.json")
        self.trust = self.key.with_name("allowed_signers")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-f", self.key, "-N", ""], check=True)
        self.trust.write_text('hotday-retention namespaces="hotday-retention-v1" '
                              + self.key.with_suffix(".pub").read_text())

    def sign(self, proof):
        self.proof.write_text(json.dumps(proof))
        Path(str(self.proof) + ".sig").unlink(missing_ok=True)
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", self.key, "-n", retention.NAMESPACE,
                        self.proof], capture_output=True, check=True)
        return options(proof=self.proof, allowed_signers=self.trust, apply=True)


class PolicyTests(Signing, unittest.TestCase):
    def test_bounded_explicit_opt_in(self):
        for argv in [["run", *SCOPE, "--apply"], ["run", *SCOPE, "--app"], ["run", "--all"],
                     ["prove", *SCOPE], ["run", *SCOPE[:-2]]]:
            with self.subTest(argv=argv), patch("sys.stderr"), patch.object(psycopg2, "connect") as db:
                with self.assertRaises(SystemExit):
                    retention.main(argv)
                db.assert_not_called()
        for fields in [dict(retain_days=6), dict(start=NEXT, end=DAY),
                       dict(end=DAY + timedelta(days=31)), dict(source="any;--"),
                       dict(source="x" * 64), dict(max_days=13), dict(max_seconds=0),
                       dict(pause_ms=-1), dict(apply=True)]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                retention.run(None, options(**fields))

    def test_seven_complete_utc_days_are_protected(self):
        for delta in (0, 7):
            with self.assertRaisesRegex(ValueError, "retention"):
                retention._window(options(end=DAY, retain_days=7), START + delta * 86400)
        retention._window(options(end=DAY, retain_days=7), START + 8 * 86400)

    def test_signature_tamper_missing_approval_or_changed_scope(self):
        self.keys()
        proof = dict(format=retention.NAMESPACE, scope=retention._scope(options()), issued_at=42,
                     backup_id="dump-42", consumer_review="review-42", restored_cluster="2",
                     coverage={str(DAY): [1, "a" * 64]})
        args = self.sign(proof)
        self.assertEqual(retention._read_signed(args), proof)
        for key, value in (("source", "other"), ("end", DAY), ("retain_days", 7)):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "policy"):
                retention._read_signed(SimpleNamespace(**{**vars(args), key: value}))
        self.proof.write_bytes(self.proof.read_bytes() + b" ")
        with self.assertRaises(subprocess.CalledProcessError):
            retention._read_signed(args)
        for key in ("backup_id", "consumer_review", "restored_cluster"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "policy"):
                retention._read_signed(self.sign({**proof, key: ""}))


@contextmanager
def disposable(dsn, name):
    settings = psycopg2.extensions.parse_dsn(dsn)
    if (not settings.get("host", "").startswith("/") or "," in settings["host"]
            or settings.keys() - {"host", "port", "dbname", "user"}
            or settings.get("dbname") != name or settings.get("user") != "lab"):
        raise ValueError("expected a private lab socket")
    database = "test_retention_" + uuid4().hex
    with closing(psycopg2.connect(dsn)) as admin, admin.cursor() as cur:
        admin.autocommit = True
        cur.execute("SELECT current_database(),current_user,inet_server_addr()")
        if cur.fetchone() != (name, "lab", None):
            raise ValueError("not the local lab")
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        try:
            yield psycopg2.extensions.make_dsn(dsn, dbname=database)
        finally:
            cur.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))


@unittest.skipUnless(DSN, "set HOT_STORE_TEST_DSN for isolated retention checks")
class MaintenanceTests(Signing, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db = disposable(DSN, "storetest")
        cls.dsn = db.__enter__()
        cls.addClassCleanup(db.__exit__, None, None, None)
        with closing(psycopg2.connect(cls.dsn)) as conn, conn.cursor() as cur:
            conn.autocommit = True
            for schema in ("schema", "current_board", "history"):
                cur.execute((ROOT / "etl" / (schema + ".sql")).read_text())
            cur.execute("CREATE TABLE douban_movie (id serial PRIMARY KEY, data jsonb, insert_time bigint)")
            cls.cluster, cls.database = retention._identity(cur)

    def setUp(self):
        self.keys()
        self.conn = psycopg2.connect(self.dsn)
        self.addCleanup(self.conn.close)
        self.cur = self.conn.cursor()
        with self.conn:
            self.cur.execute("""
                TRUNCATE douban_movie, hot_topic, hot_topic_embedding, etl_checkpoint, rank_store.capture,
                  rank_store.board_history, rank_store.current_board, rank_store.raw_pending,
                  rank_store.raw_day, rank_store.history_cursor, rank_store.url_dict RESTART IDENTITY
            """)
            for ts in (START, START + 1, START + 86400, int(time.time())):
                self.save(ts)
        self.ingest()
        with self.conn:
            for day in (DAY, NEXT):
                raw_day.archive_day(self.cur, SOURCE, day, apply=True)
        # Most tests need just one lab server. The second-cluster test below
        # uses the real pg_dump and pg_restore and leaves both identities intact.
        with closing(psycopg2.connect(self.dsn)) as restored:
            with patch.object(retention, "_identity", return_value=("2", "restored")):
                self.manifest = retention.prove(restored, options(target_cluster=self.cluster,
                                                                 target_database=self.database))
        self.args = self.sign(self.manifest)

    def save(self, ts):
        save_snapshot(self.cur, SOURCE, '[{"data":[{"title":"测试","n":1.1234567890123456789}]}]',
                      ts, mirror=True)

    def ingest(self):
        incremental.process_table(self.conn, SOURCE, 0, history=True)

    def count(self):
        with self.conn:
            self.cur.execute("SELECT count(*) FROM douban_movie")
            return self.cur.fetchone()[0]

    def maintain(self, args=None):
        with closing(psycopg2.connect(self.dsn)) as conn, redirect_stdout(io.StringIO()):
            return retention.run(conn, args or self.args)

    def test_preview_limited_rerun_and_restore(self):
        self.assertEqual(self.maintain(options()), 2)
        self.args.apply = False
        self.assertEqual(self.maintain(), 2)
        self.assertEqual(self.count(), 4)
        self.args.apply = True
        self.assertEqual(self.maintain(), 2)
        self.assertEqual(self.maintain(), 1)
        self.assertEqual(self.maintain(), 0)
        self.assertEqual(self.count(), 1)
        with self.conn:
            self.assertEqual(raw_day.restore_day(self.cur, SOURCE, DAY, apply=True), 2)
            self.assertEqual(raw_day.restore_day(self.cur, SOURCE, NEXT, apply=True), 1)
        self.assertEqual(self.count(), 4)

    def test_reject_same_cluster_wrong_target_expired_and_missing_coverage(self):
        with closing(psycopg2.connect(self.dsn)) as restored, self.assertRaisesRegex(ValueError, "independent"):
            retention.prove(restored, options(target_cluster=self.cluster))
        for changes in [dict(target_database="wrong"), dict(restored_cluster=self.cluster),
                        dict(target_cluster="12345"), dict(issued_at=int(time.time()) - 86400),
                        dict(issued_at=int(time.time()) + 300), dict(coverage={}),
                        dict(coverage={str(DAY): [2, "a" * 64]})]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.maintain(self.sign({**self.manifest, **changes}))
            self.assertEqual(self.count(), 4)

    def test_block_conflicting_writer_and_pending_day(self):
        with self.conn:
            self.cur.execute("LOCK TABLE douban_movie IN ROW EXCLUSIVE MODE")
            with self.assertRaises(psycopg2.errors.LockNotAvailable):
                self.maintain()
            self.cur.execute("INSERT INTO rank_store.raw_pending (source, day_utc) VALUES (%s,%s)",
                             (SOURCE, DAY))
        with self.assertRaisesRegex(ValueError, "pending"):
            self.maintain()
        self.assertEqual(self.count(), 4)

    def test_late_arrival_reseal_requires_new_proof_and_protects_highest_id(self):
        self.save(START + 2)
        self.ingest()
        with self.assertRaisesRegex(ValueError, "late arrival"):
            self.maintain()
        with self.conn:
            raw_day.archive_day(self.cur, SOURCE, DAY, apply=True)
        with self.assertRaisesRegex(ValueError, "exact archive"):
            self.maintain()
        with self.conn, self.assertRaisesRegex(ValueError, "highest source id"):
            raw_day.compact_day(self.cur, SOURCE, DAY, apply=True)
        self.assertEqual(self.count(), 5)

    def test_moved_id_empty_current_and_corrupt_payload(self):
        for change, error in [
            ("UPDATE douban_movie SET insert_time=insert_time+86400 WHERE id=1", ValueError),
            ("UPDATE douban_movie SET data='[]' WHERE id=4", ValueError),
            ("UPDATE rank_store.raw_day SET payload=set_byte(payload,0,0)", zstd.ZstdError)
        ]:
            with self.subTest(change=change), self.assertRaises(error), self.conn:
                self.cur.execute(change)
                if "data='[]'" in change:
                    self.cur.execute("UPDATE rank_store.current_board SET payload='[]'")
                raw_day.compact_day(self.cur, SOURCE, DAY, apply=True)
        self.assertEqual(self.count(), 4)

    def test_arrival_between_backup_check_and_write_lock_is_preserved(self):
        check = retention._check_backup

        def admit_writer(*args):
            check(*args)
            with self.conn:
                self.save(START + 2)

        with patch.object(retention, "_check_backup", admit_writer), self.assertRaisesRegex(
                ValueError, "late arrival"):
            self.maintain()
        self.assertEqual(self.count(), 5)

    def test_writer_cannot_insert_between_validation_and_delete(self):
        guard = raw_day._guard_table

        def contend(*args):
            with self.assertRaises(psycopg2.errors.LockNotAvailable), self.conn:
                self.cur.execute("SET LOCAL lock_timeout='100ms'")
                self.save(START + 2)
            return guard(*args)

        with patch.object(raw_day, "_guard_table", contend):
            self.assertEqual(self.maintain(), 2)
        with self.conn:
            self.save(START + 2)
        with self.assertRaisesRegex(ValueError, "late arrival"):
            self.maintain()
        self.assertEqual(self.count(), 3)

    def test_proof_expiry_after_second_delete_rolls_back_only_that_day(self):
        self.args.max_days = 2
        issued = self.manifest["issued_at"]
        times = [issued] * 4 + [issued + retention.MAX_PROOF_AGE]
        with patch.object(retention, "_now", side_effect=times), self.assertRaisesRegex(
                ValueError, "expired"):
            self.maintain()
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.maintain(), 1)

    def test_budget_rolls_back_current_day_and_rerun_resumes(self):
        self.args.max_days = 2
        self.args.pause_ms = 25
        with patch.object(retention.time, "monotonic", side_effect=[0, 1, 2, 3, 4, 21]), \
                patch.object(retention.time, "sleep") as pause, self.assertRaises(TimeoutError):
            self.maintain()
        pause.assert_called_once_with(0.025)
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.maintain(), 1)

    @unittest.skipUnless(RESTORE_DSN, "set HOT_RESTORE_TEST_DSN to another disposable lab cluster")
    def test_legacy_dump_restore_signed_cli_and_rollback(self):
        with disposable(RESTORE_DSN, "restoretest") as restored:
            dump = subprocess.check_output(["pg_dump", "-Fc", "--table=public.douban_movie*",
                                            "--dbname", self.dsn])
            subprocess.run(["pg_restore", "--exit-on-error", "--dbname", restored], input=dump, check=True)
            out = io.StringIO()
            with patch.object(psycopg2, "connect", return_value=psycopg2.connect(restored)), redirect_stdout(out):
                self.assertEqual(retention.main(["prove", *SCOPE, "--backup-id", "dump-42",
                                                 "--consumer-review", "review-42",
                                                 "--target-cluster", self.cluster,
                                                 "--target-database", self.database]), 0)
            proof = json.loads(out.getvalue())
            self.assertNotEqual(proof["restored_cluster"], self.cluster)
            self.assertEqual(proof["coverage"], self.manifest["coverage"])
            self.sign(proof)
            argv = ["run", *SCOPE, "--proof", str(self.proof), "--allowed-signers", str(self.trust)]
            for extra, count in [([], 4), (["--apply"], 2)]:
                with patch.object(psycopg2, "connect", return_value=psycopg2.connect(self.dsn)):
                    self.assertEqual(retention.main(argv + extra), 0)
                self.assertEqual(self.count(), count)
            with self.conn:
                raw_day.restore_day(self.cur, SOURCE, DAY, apply=True)
                self.cur.execute("SELECT id,insert_time,data::text FROM douban_movie ORDER BY id")
                original = self.cur.fetchall()
            with closing(psycopg2.connect(restored)) as other, other.cursor() as cur:
                cur.execute("SELECT id,insert_time,data::text FROM douban_movie ORDER BY id")
                self.assertEqual(cur.fetchall(), original)
