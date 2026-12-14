"""Short transactions. Only the worker holds a connection during a crawl, for its lock."""

import os
from contextlib import closing, contextmanager
from pathlib import Path

import psycopg2
from psycopg2.extras import Json, RealDictCursor, register_uuid

register_uuid()


def connect():
    dsn = os.getenv("HOTDAY_DATABASE_URL")
    if dsn:
        return psycopg2.connect(dsn, connect_timeout=5)
    import config

    return psycopg2.connect(
        host=config.PG_HOST,
        port=config.PG_PORT,
        user=config.PG_USER,
        password=config.PG_PASSWORD,
        dbname=config.PG_DB,
        connect_timeout=5,
    )


@contextmanager
def transaction(conn=None):
    if conn is None:
        with closing(connect()) as db, transaction(db) as cur:
            yield cur
        return
    with conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SET LOCAL TIME ZONE 'UTC'")
        cur.execute("SET LOCAL lock_timeout='5s'")
        cur.execute("SET LOCAL statement_timeout='40s'")
        yield cur


def migrate():
    path = Path(__file__).resolve().parents[1] / "etl" / "content.sql"
    with closing(connect()) as conn, conn.cursor() as cur:
        conn.autocommit = True
        cur.execute(path.read_text(encoding="utf-8"))


def sync_sources(cur, catalog):
    for key, spec in sorted(catalog.items()):
        cur.execute(
            """INSERT INTO content.source(source,config) VALUES(%s,%s)
                       ON CONFLICT(source) DO UPDATE SET config=excluded.config
                       WHERE content.source.config IS DISTINCT FROM excluded.config""",
            (key, Json(spec)),
        )


if __name__ == "__main__":
    migrate()
