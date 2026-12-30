"""Preview database usage, or save one sample per UTC day with --apply."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import shutil
import socket
import sys

import psycopg2
from psycopg2.extras import Json


# Match incremental.get_sources without requiring SELECT on source rows.
# pg_table_size includes TOAST. Count each user index separately so vector
# indexes do not also appear in the source or topic totals.
MEASURE = """
WITH tracked AS (
    SELECT c.oid,
        CASE
            WHEN n.nspname = 'ops' THEN 'ops'
            WHEN n.nspname = 'rank_store' THEN CASE
                WHEN c.relname IN ('current_board', 'board_inbox', 'primary_source') THEN 'current'
                WHEN c.relname IN ('raw_day', 'raw_pending') THEN 'archives'
                WHEN c.relname = 'embedding_job' THEN 'queue'
                WHEN c.relname IN ('capture', 'board_history', 'history_cursor',
                                   'url_dict', 'crawl_failure', 'etl_round') THEN 'history'
            END
            WHEN c.relname IN ('hot_topic', 'hot_topic_embedding', 'hot_topic_detail') THEN 'topics'
            WHEN c.relname NOT IN ('agent_block_log', 'etl_checkpoint')
                AND c.relname ~ '^[a-z0-9_]+$'
                AND (SELECT count(*) FROM pg_attribute a WHERE a.attrelid = c.oid
                     AND NOT a.attisdropped AND a.attname IN ('id', 'data', 'insert_time')) = 3
                THEN 'sources'
        END AS part
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname IN ('public', 'rank_store', 'ops') AND c.relkind = 'r'
), objects AS (
    SELECT part, oid FROM tracked WHERE part IS NOT NULL
    UNION ALL
    SELECT CASE WHEN am.amname IN ('hnsw', 'ivfflat') THEN 'vector_indexes'
                WHEN t.part = 'topics' THEN 'topic_indexes' ELSE t.part END, i.indexrelid
    FROM tracked t JOIN pg_index i ON i.indrelid = t.oid
    JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_am am ON am.oid = c.relam
    WHERE t.part IS NOT NULL
), sizes AS (
    SELECT part, sum(pg_table_size(oid)) AS bytes FROM objects GROUP BY part
)
SELECT pg_database_size(current_database()), coalesce(jsonb_object_agg(part, bytes), '{}')
FROM sizes
"""


def mount_usage(path):
    """Only sample an explicit mount in the sampler's own mount namespace."""
    if path is None:
        return (None,) * 5
    mount = Path(path)
    if not mount.is_absolute() or not mount.is_mount():
        raise ValueError("--db-mount must be an existing absolute mount point")
    mount = mount.resolve(strict=True)
    usage = shutil.disk_usage(mount)
    return socket.gethostname(), str(mount), str(mount.stat().st_dev), usage.total, usage.free


def collect(conn, *, apply=False, db_mount=None):
    """Use a dedicated connection. Only the first writer measures each UTC day."""
    with conn, conn.cursor() as cur:
        cur.execute("SET LOCAL search_path = pg_catalog")
        cur.execute("SET LOCAL statement_timeout = '5s'")
        cur.execute("SET LOCAL lock_timeout = '500ms'")
        if apply:
            cur.execute("SELECT pg_try_advisory_xact_lock(hashtext('rank_store.capacity_daily'), 1)")
            if not cur.fetchone()[0]:
                return {"status": "busy"}
            cur.execute("""SELECT 1 FROM rank_store.capacity_daily
                           WHERE day_utc = (now() AT TIME ZONE 'UTC')::date""")
            if cur.fetchone():
                return {"status": "exists"}

        mount = mount_usage(db_mount)
        cur.execute(MEASURE)
        database_bytes, parts = cur.fetchone()
        if apply:
            cur.execute("""
                INSERT INTO rank_store.capacity_daily
                    (database_bytes, parts, mount_host, mount_path, mount_device, total_bytes, free_bytes)
                VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING
            """, (database_bytes, Json(parts), *mount))
            if not cur.rowcount:
                return {"status": "exists"}
        result = {"status": "sampled" if apply else "preview",
                  "database_bytes": database_bytes, "parts": parts}
        if db_mount is not None:
            result.update(mount_host=mount[0], mount_path=mount[1],
                          total_bytes=mount[3], free_bytes=mount[4])
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the first sample of this UTC day")
    parser.add_argument("--db-mount", help="optional verified PostgreSQL filesystem mount on this host")
    args = parser.parse_args(argv)
    from config import PG_HOST, PG_PORT, PG_DB, PG_USER, PG_PASSWORD

    try:
        with closing(psycopg2.connect(host=PG_HOST, port=PG_PORT, dbname=PG_DB,
                                      user=PG_USER, password=PG_PASSWORD,
                                      connect_timeout=5)) as conn:
            conn.set_session(readonly=not args.apply)
            result = collect(conn, apply=args.apply, db_mount=args.db_mount)
    except (OSError, ValueError, psycopg2.Error) as exc:
        # Do not send database errors, connection details or file paths to cron logs.
        print("capacity failed", type(exc).__name__, getattr(exc, "pgcode", None) or "",
              file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
