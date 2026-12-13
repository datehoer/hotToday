"""Optional dual write. One statement commits the legacy snapshot and latest board together."""
import json

from psycopg2 import sql

from plugins import empty_board


def save_snapshot(cur, source, serialized, captured_at, *, mirror=False, ordered=False):
    target = sql.Identifier("public", source)
    write = sql.SQL("INSERT INTO {} (data, insert_time) ").format(target)
    args = (serialized, captured_at)
    if ordered:
        # Allocate SERIAL after per-source writer admission. Concurrent crawls
        # must not commit a higher ID first and strand a lower ID behind the
        # ETL checkpoint. This lock is independent of long-running backfills.
        write += sql.SQL("SELECT %s::jsonb, %s FROM pg_advisory_xact_lock(hashtextextended(%s,0))")
        args += ("rank_writer:" + source,)
    else:
        write += sql.SQL("VALUES (%s, %s)")
    if not mirror:
        cur.execute(write, args)
        return
    query = sql.SQL("""
        WITH added AS (
            {} RETURNING id, insert_time, data
        )
        INSERT INTO rank_store.current_board AS previous
            (source, source_row_id, captured_at, payload)
        SELECT %s, id, insert_time, data FROM added
        ON CONFLICT(source) DO UPDATE SET
            source_row_id = EXCLUDED.source_row_id,
            captured_at = EXCLUDED.captured_at,
            payload = EXCLUDED.payload
        WHERE (EXCLUDED.captured_at, EXCLUDED.source_row_id)
            > (previous.captured_at, previous.source_row_id)
    """).format(write)
    cur.execute(query, args + (source,))


def seed_current(cur, source, *, apply=False):
    """Catch up from the last successful legacy snapshot without regressing time."""
    table = sql.Identifier("public", source)
    before = sql.SQL("")
    args = ()
    while True:
        cur.execute(sql.SQL("""
            SELECT id,insert_time,data::text FROM {}
            WHERE insert_time IS NOT NULL AND data IS NOT NULL {}
            ORDER BY insert_time DESC,id DESC LIMIT 1
        """).format(table, before), args)
        row = cur.fetchone()
        if not row:
            return None
        row_id, captured_at, payload = row
        if not empty_board(source, json.loads(payload)):
            break
        # Older versions could save a nonempty envelope with empty sub-boards.
        before = sql.SQL("AND (insert_time,id) < (%s,%s)")
        args = (captured_at, row_id)
    if not apply:
        return row_id
    cur.execute("""
        INSERT INTO rank_store.current_board AS b (source,source_row_id,captured_at,payload)
        VALUES (%s,%s,%s,%s) ON CONFLICT (source) DO UPDATE SET
           source_row_id=EXCLUDED.source_row_id, captured_at=EXCLUDED.captured_at,
           payload=EXCLUDED.payload
        WHERE (EXCLUDED.captured_at,EXCLUDED.source_row_id) > (b.captured_at,b.source_row_id)
        RETURNING source_row_id
    """, (source, row_id, captured_at, payload))
    return (cur.fetchone() or (None,))[0]
