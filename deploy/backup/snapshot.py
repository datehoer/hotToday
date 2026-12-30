"""Capture one consistent snapshot. The caller provides a bounded encrypted sink."""

import hashlib
import json
import os
import shutil
import subprocess as sp
import time
from contextlib import closing
from pathlib import Path

import psycopg2
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg2 import sql

from restore import OAEP, digest, require, sign

HOME = Path("/opt/hotday-backup")
STATE = Path("/var/lib/hotday-backup")
PG = dict(
    host="127.0.0.1",
    port="5432",
    dbname="hotday",
    user="hotday_archiver",
    passfile=str(STATE / "pgpass"),
    connect_timeout=6,
)
SIZE = 128 * 1024**2


def write(path, m):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(m, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def encrypt(source, identity, meta, sink, key):
    pub = serialization.load_pem_public_key((HOME / "recovery-v2.pub").read_bytes())
    wrapped = pub.encrypt(key, OAEP)
    sink.wrap(identity + ".wrap", wrapped)
    parts = []
    h = hashlib.sha256()
    n = 0
    while True:
        b = source.read(SIZE)
        if not b:
            break
        name = f"{identity}.{len(parts):05d}.aes"
        nonce = os.urandom(12)
        h.update(b)
        n += len(b)
        data = nonce + AESGCM(key).encrypt(nonce, b, name.encode())
        del b
        p = dict(name=name, size=len(data), sha256=digest(data))
        sink.part(p, data)
        del data
        parts.append(p)
    require(n > 0, "empty stream")
    m = dict(
        format=2,
        id=identity,
        bytes=n,
        sha256=h.hexdigest(),
        parts=parts,
        wrap_sha256=digest(wrapped),
        metadata=meta,
    )
    m["mac"] = sign(key, m)
    return m


def db_snapshot(sink, key):
    require(shutil.disk_usage("/").free >= 16 * 2**30, "disk floor")
    require(
        os.stat("/srv/dbs/postgres-main/data").st_dev == os.stat("/").st_dev, "mount"
    )
    with (
        closing(psycopg2.connect(**PG, application_name="hotday-archive")) as c,
        c.cursor() as x,
    ):
        c.set_session(readonly=True, isolation_level="REPEATABLE READ")
        x.execute(
            "SET LOCAL lock_timeout='3s'; SET LOCAL statement_timeout='90s'; SET LOCAL max_parallel_workers_per_gather=0"
        )
        x.execute(
            "SELECT system_identifier::text,current_database(),pg_is_in_recovery(),pg_try_advisory_lock(hashtext('rank_store.window_index'),1) FROM pg_control_system()"
        )
        require(
            x.fetchone() == (os.environ["WINDOW_CLUSTER_ID"], "hotday", False, True),
            "identity or maintenance lock",
        )
        x.execute(
            "select pg_export_snapshot(),extract(epoch from transaction_timestamp())::bigint,current_setting('server_version')"
        )
        snap, ts, version = x.fetchone()
        identity = time.strftime("hotday-%Y%m%dT%H%M%SZ", time.gmtime(ts))
        sink.begin(identity)
        x.execute("select schemaname,relname from pg_stat_user_tables order by 1,2")
        tables = x.fetchall()
        rows = {}
        for schema, table in tables:
            x.execute(
                sql.SQL("SELECT count(*) FROM {}.{}").format(
                    sql.Identifier(schema), sql.Identifier(table)
                )
            )
            rows[schema + "." + table] = x.fetchone()[0]
        require(
            all(
                i in rows
                for i in [
                    "content.article_version",
                    "content.dataset",
                    "public.hot_topic",
                    "public.hot_topic_embedding",
                    "rank_store.raw_day",
                    "ops.run",
                ]
            ),
            "missing tables",
        )
        x.execute(
            "select index_name, cutoff, active from rank_store.window_index order by index_name"
        )
        windows = x.fetchall()
        require(
            sum(w[2] for w in windows) == 1 and len(windows) <= 2, "window registry"
        )
        x.execute(
            "select count(*) from pg_indexes where schemaname not in ('pg_catalog','information_schema')"
        )
        count = x.fetchone()[0]
        meta = dict(epoch=ts, server=version, rows=rows, windows=windows, indexes=count)
        print("snapshot", identity, len(rows), sum(rows.values()), "rows", flush=True)
        cmd = [
            str(HOME / "bin/pg_dump"),
            "-h",
            "127.0.0.1",
            "-U",
            PG["user"],
            "-w",
            "-d",
            "hotday",
            "-Fc",
            "--compress=zstd:3",
            "--lock-wait-timeout=5s",
            "--snapshot=" + snap,
        ]
        with sp.Popen(
            cmd, stdout=sp.PIPE, env=dict(os.environ, PGPASSFILE=PG["passfile"])
        ) as proc:
            try:
                m = encrypt(proc.stdout, identity, meta, sink, key)
                require(proc.wait() == 0, "pg_dump failed")
                return m
            finally:
                if proc.poll() is None:
                    proc.kill()


class Spool:
    def begin(self, identity):
        self.base = STATE / identity
        self.base.mkdir(mode=0o700)

    def wrap(self, name, data):
        (self.base / name).write_bytes(data)

    def part(self, p, data):
        require(shutil.disk_usage("/").free > 17 * 2**30, "spool space")
        (self.base / p["name"]).write_bytes(data)


if __name__ == "__main__":
    os.umask(0o077)
    s = Spool()
    m = db_snapshot(s, os.urandom(32))
    write(s.base / "manifest.json", m)
    print("sealed", m["id"], m["bytes"], m["sha256"], flush=True)
