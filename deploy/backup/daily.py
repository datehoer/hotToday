"""New encrypted archives only. Never removes any existing snapshot."""

import fcntl
import hashlib
import io
import json
import os
import subprocess as sp
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from cloud import fetch, folder, media, private, put, putbytes, upload
from notify import settings
from restore import decrypt, digest, require, verify
from snapshot import HOME, STATE, db_snapshot, encrypt, write


class DriveSink:
    def __init__(self, key, reader=None):
        self.cfg = json.loads((STATE / "dest.json").read_text())
        self.key = key
        self.reader = reader
        self.h = hashlib.sha256()
        self.n = 0

    def begin(self, identity):
        self.name = identity
        private(self.cfg["keys"])
        self.folder = folder(self.cfg["root"], identity)
        self.parent = self.folder["id"]
        print("uploading", identity, flush=True)

    def wrap(self, name, data):
        putbytes(self.cfg["keys"], name, data)

    def part(self, p, data):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / p["name"]
            path.write_bytes(data)
            row = upload(self.parent, path)
            path.unlink()
            b = decrypt(self.key, p, media(row))
            self.h.update(b)
            self.n += len(b)
            if self.reader:
                self.reader.write(b)

    def finish(self, m):
        verify(m, self.key)
        require(
            m["sha256"] == self.h.hexdigest() and m["bytes"] == self.n,
            "whole readback failed",
        )
        require(
            m["wrap_sha256"] == digest(fetch(self.cfg["keys"], m["id"] + ".wrap")),
            "wrapped key",
        )
        putbytes(
            self.parent,
            "manifest.json",
            json.dumps(m, indent=2, sort_keys=True).encode(),
        )
        for name in ["restore.py", "verify.py", "RESTORE-zh.md"]:
            put(self.parent, HOME / name)
        private(self.parent, self.cfg["root"])
        receipt = dict(
            id=self.name,
            epoch=m["metadata"]["epoch"],
            verified=int(time.time()),
            sha256=m["sha256"],
            size=m["bytes"],
            folder=self.parent,
            manifest=digest(fetch(self.parent, "manifest.json")),
        )
        putbytes(self.parent, "READBACK.json", json.dumps(receipt).encode())
        write(
            STATE / ("site.json" if self.name.endswith("-site") else "latest.json"),
            receipt,
        )
        print("verified", self.name, flush=True)


def database():
    key = os.urandom(32)
    # Validate the entire returned pg_dump stream, including compressed data blocks.
    with sp.Popen(
        [str(HOME / "bin/pg_restore"), "-f", "/dev/null"], stdin=sp.PIPE
    ) as check:
        try:
            sink = DriveSink(key, check.stdin)
            m = db_snapshot(sink, key)
            check.stdin.close()
            require(check.wait() == 0, "pg_restore parse")
            sink.finish(m)
        finally:
            if check.poll() is None:
                check.kill()


def site():
    import redis

    c = settings()
    require(c["REDIS_HOST"] in ("localhost", "127.0.0.1"), "local Redis required")
    r = redis.Redis(
        host=c["REDIS_HOST"],
        port=c["REDIS_PORT"],
        db=c["REDIS_DB"],
        password=c["REDIS_PASSWORD"],
        socket_timeout=8,
        socket_connect_timeout=5,
    )
    names = ["card_table", "agent:query:sources"]
    pipe = r.pipeline()
    for name in names:
        pipe.get(name).pttl(name)
    values = pipe.execute()
    data = {
        n: dict(
            value=values[i * 2].decode() if values[i * 2] is not None else None,
            ttl_ms=values[i * 2 + 1],
        )
        for i, n in enumerate(names)
    }
    require(
        isinstance(json.loads(data["card_table"]["value"]), list), "catalog missing"
    )
    epoch = int(time.time())
    identity = time.strftime("hotday-%Y%m%dT%H%M%SZ-site", time.gmtime(epoch))
    versions = {}

    def add(t, name, body):
        info = tarfile.TarInfo(name)
        info.size = len(body)
        info.mode = 0o600
        t.addfile(info, io.BytesIO(body))

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        add(t, "redis.json", json.dumps(data).encode())
        for repo in ["hotToday", "hot-rank-web"]:
            root = Path("/srv/projects") / repo
            sha = sp.check_output(
                ["git", "-C", root, "rev-parse", "HEAD"], text=True
            ).strip()
            versions[repo] = sha
            add(
                t,
                repo + ".tar.gz",
                sp.check_output(["git", "-C", root, "archive", "--format=tar.gz", sha]),
            )
            for n in (
                ["config.py", ".env", "ops/.env.local"]
                if repo == "hotToday"
                else [
                    "config.py",
                    "tools/config.py",
                    ".env",
                    ".env.hotday.local",
                    ".env.scraper.local",
                    ".env.hotrank-readonly.local",
                    ".env.today-news.local",
                    "docker-compose.yml",
                    "docker-compose.collector.yml",
                ]
            ):
                p = root / n
                if p.is_file() and not p.is_symlink():
                    add(t, repo + "/" + n, p.read_bytes())
        for pattern in [
            "hottoday-*.service",
            "hottoday-*.timer",
            "hotday-*.service",
            "hotday-*.timer",
        ]:
            for p in Path("/etc/systemd/system").glob(pattern):
                if p.is_file() and not p.is_symlink():
                    add(t, "systemd/" + p.name, p.read_bytes())
        for p in [
            *HOME.glob("*.py"),
            HOME / "recovery-v2.pub",
            HOME / "RESTORE-zh.md",
            STATE / "dest.json",
            STATE / "smtp-host",
            STATE / "recipient",
        ]:
            if p.name not in ("first.py", "stage.py"):
                add(t, "backup/" + p.name, p.read_bytes())
        from contextlib import closing

        import psycopg2

        from snapshot import PG

        with closing(psycopg2.connect(**PG)) as conn, conn.cursor() as x:
            x.execute("""select n.nspname,c.relname,pg_get_userbyid(c.relowner),c.relacl::text
                from pg_class c join pg_namespace n on c.relnamespace=n.oid
                where n.nspname in ('public','ops','rank_store','content') and c.relkind in ('r','S','v')
                order by 1,2""")
            grants = {"objects": x.fetchall()}
            x.execute("""select nspname,pg_get_userbyid(nspowner),nspacl::text from pg_namespace
                where nspname in ('public','ops','rank_store','content')""")
            grants["schemas"] = x.fetchall()
            x.execute("select extname,extversion from pg_extension")
            grants["extensions"] = x.fetchall()
            x.execute(
                "select datacl::text from pg_database where datname=current_database()"
            )
            grants["database"] = x.fetchone()[0]
            add(t, "permissions.json", json.dumps(grants).encode())
        add(t, "versions.json", json.dumps(versions).encode())
    key = os.urandom(32)
    sink = DriveSink(key)
    sink.begin(identity)
    buf.seek(0)
    m = encrypt(buf, identity, dict(epoch=epoch, versions=versions), sink, key)
    sink.finish(m)


def main():
    os.umask(0o077)
    with (STATE / "backup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if sys.argv[1:] == ["--site"]:
            site()
        elif sys.argv[1:] == ["--daily"]:
            # A retry of a partial run must not produce another successful DB dump.
            path = STATE / "latest.json"
            if (
                not path.exists()
                or time.time() - json.loads(path.read_text())["epoch"] > 12 * 3600
            ):
                database()
            site()
        else:
            raise ValueError("specify --daily or --site")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(
            "backup stopped", type(e).__name__, getattr(e, "pgcode", None), flush=True
        )
        sys.exit(1)
