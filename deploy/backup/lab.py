"""Restore a verified dump on this Mac in an ephemeral Unix-socket-only database."""

import hashlib
import json
import os
import shutil
import subprocess as sp
import sys
import tempfile
from pathlib import Path

from restore import require

ROOT = Path(__file__).resolve().parent


def exercise(folder):
    source = folder / "hotday.dump"
    meta = json.loads((folder / "manifest.json").read_bytes())
    with source.open("rb") as f:
        require(
            hashlib.file_digest(f, "sha256").hexdigest() == meta["sha256"],
            "dump digest",
        )
    require(
        shutil.disk_usage(ROOT).free > max(34 * 2**30, source.stat().st_size * 4),
        "lab free space",
    )
    env = dict(PATH="/usr/bin:/bin", LC_ALL="C", DYLD_LIBRARY_PATH=str(ROOT / "pg/lib"))

    def run(cmd, *args, **kw):
        sp.run([ROOT / "pg/bin" / cmd, *args], env=env, check=True, **kw)

    with tempfile.TemporaryDirectory(dir=ROOT, prefix="trial-") as td:
        data = Path(td) / "data"
        env.update(PGHOST=td, PGPORT="58642", PGUSER="lab", PGDATABASE="hotday_lab")
        run(
            "initdb",
            "-D",
            data,
            "-U",
            "lab",
            "-A",
            "trust",
            "-E",
            "UTF8",
            "--no-locale",
            stdout=sp.DEVNULL,
        )
        with (data / "postgresql.conf").open("a") as f:
            f.write(f"""
listen_addresses=''
unix_socket_directories='{td}'
unix_socket_permissions=0700
port=58642
max_connections=12
shared_buffers='256MB'
maintenance_work_mem='768MB'
max_parallel_maintenance_workers=0
max_wal_size='4GB'
fsync=off
synchronous_commit=off
full_page_writes=off
autovacuum=off
jit=off
""")
        try:
            run("pg_ctl", "-D", data, "-l", Path(td) / "lab.log", "-w", "start")
            run("createdb", "-T", "template0", "hotday_lab")
            run(
                "pg_restore",
                "--exit-on-error",
                "--no-owner",
                "--no-acl",
                "-j",
                "2",
                "-d",
                "hotday_lab",
                source,
                timeout=5400,
            )
            run("psql", "-X", "-v", "ON_ERROR_STOP=1", "-c", "ANALYZE")
            out = sp.check_output(
                [
                    sys.executable,
                    "-B",
                    ROOT / "verify.py",
                    folder / "manifest.json",
                    td,
                ],
                timeout=1200,
            )
            print(out.decode(), flush=True)
            return json.loads(out.splitlines()[-1])
        finally:
            if (data / "postmaster.pid").exists():
                run("pg_ctl", "-D", data, "-m", "fast", "-w", "stop")
            require(not (data / "postmaster.pid").exists(), "lab stop")


if __name__ == "__main__":
    os.umask(0o077)
    report = exercise(Path(sys.argv[1]).resolve())
    Path(sys.argv[2]).write_text(json.dumps(report, indent=2) + "\n")
