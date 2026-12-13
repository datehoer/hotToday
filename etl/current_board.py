"""One statement publishes a snapshot and current board from the selected raw store."""
import json

from psycopg2 import sql

from etl import primary
from plugins import empty_board


def save_snapshot(cur, source, serialized, captured_at, *, mirror=False, ordered=False):
    target = sql.Identifier("public", source)
    write = sql.SQL("INSERT INTO {} (data, insert_time) ").format(target)
    args = (serialized, captured_at)
    if primary.enabled():
        if not mirror or not ordered:
            raise ValueError("primary writes require current board and ordered history")
        if empty_board(source, json.loads(serialized)):
            raise ValueError("empty primary snapshot")
        cur.execute("SELECT sequence_name, last_legacy_at FROM rank_store.primary_source "
                    "WHERE source=%s AND active", (source,))
        registered = cur.fetchone()
        if registered:
            sequence, last_legacy = registered
        else:
            # This is the only legacy-table access for a new source/cutover.
            cur.execute(sql.SQL("CREATE TABLE IF NOT EXISTS {} "
                                "(id SERIAL PRIMARY KEY, data JSONB, insert_time BIGINT)").format(target))
            sequence = primary.check_source(cur, source)
            cur.execute(sql.SQL("SELECT max(insert_time) FROM {}").format(target))
            last_legacy = cur.fetchone()[0]
        # Admission must precede nextval. The marker, raw payload and latest
        # pointer commit together, even on the scheduler's autocommit connection.
        cur.execute("""
            WITH admitted AS MATERIALIZED (
                SELECT pg_advisory_xact_lock(hashtextextended(%s,0))
            ), added AS (
                INSERT INTO rank_store.board_inbox (source, source_row_id, captured_at, payload)
                SELECT %s, nextval(%s::regclass), %s, %s::jsonb FROM admitted
                RETURNING source, source_row_id, captured_at, payload
            ), boundary AS (
                INSERT INTO rank_store.primary_source AS p
                  (source, first_row_id, last_row_id, sequence_name, last_legacy_at)
                SELECT source, source_row_id, source_row_id, %s, %s FROM added
                ON CONFLICT (source) DO UPDATE SET
                    first_row_id=CASE WHEN p.active THEN p.first_row_id ELSE EXCLUDED.first_row_id END,
                    -- A rewind must abort the whole write, including the inbox row.
                    last_row_id=CASE WHEN EXCLUDED.last_row_id > p.last_row_id THEN EXCLUDED.last_row_id END,
                    row_count=CASE WHEN p.active THEN p.row_count + 1 ELSE 1 END,
                    sequence_name=EXCLUDED.sequence_name, last_legacy_at=EXCLUDED.last_legacy_at, active=true
            )
            INSERT INTO rank_store.current_board AS previous
                (source, source_row_id, captured_at, payload)
            SELECT source, source_row_id, captured_at, payload FROM added
            ON CONFLICT(source) DO UPDATE SET
                source_row_id=EXCLUDED.source_row_id, captured_at=EXCLUDED.captured_at,
                payload=EXCLUDED.payload
            WHERE (EXCLUDED.captured_at,EXCLUDED.source_row_id)
                > (previous.captured_at,previous.source_row_id)
        """, ("rank_writer:" + source, source, sequence, captured_at, serialized, sequence, last_legacy))
        return
    primary.require_legacy(cur, source)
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
