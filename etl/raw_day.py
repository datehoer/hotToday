"""One verified, lossless JSONB text archive per source and complete UTC day."""
import hashlib
import json
from datetime import datetime, time, timedelta, timezone
from time import monotonic

import zstandard as zstd
from psycopg2 import sql
from psycopg2.extras import execute_values

from etl import primary
from etl.history import lock_source
from plugins import empty_board

MAX_BYTES = 64 * 1024 * 1024
MAX_ROWS = 10000


def _bounds(day):
    start = int(datetime.combine(day, time.min, timezone.utc).timestamp())
    return start, start + 86400


def _encode(source, day, rows):
    # JSONB::text stays text throughout. Decoding decimals through Python float
    # would lose precision, and flattening the payload would lose extra fields.
    header = ["rank_store", 1, source, day.isoformat()]
    chunks = [json.dumps(header).encode()]
    size = len(chunks[0])
    for row in sorted(rows, key=lambda r: (r[1], r[0])):
        chunk = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()
        size += 1 + len(chunk)
        if size > MAX_BYTES:
            raise ValueError("day exceeds raw size limit")
        chunks.append(chunk)
    return b"\n".join(chunks)


def _load(cur, source, day, *, require_verified=True):
    cur.execute("""
        SELECT revision,format_version,codec,row_count,raw_bytes,compressed_bytes,
               checksum,payload,verified_at FROM rank_store.raw_day
        WHERE source=%s AND day_utc=%s
    """, (source, day))
    stored = cur.fetchone()
    if not stored:
        return 0, []
    revision, version, codec, count, length, size, digest, payload, verified = stored
    if require_verified and not verified:
        raise ValueError("unverified day")
    if (version != 1 or codec != "zstd-3" or not 0 < count <= MAX_ROWS
            or not 0 < length <= MAX_BYTES or size != len(payload)
            or zstd.frame_content_size(payload) != length):
        raise ValueError("invalid archive metadata")
    raw = zstd.ZstdDecompressor().decompress(payload, max_output_size=MAX_BYTES,
                                             allow_extra_data=False)
    if len(raw) != length or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("archive checksum mismatch")
    lines = raw.split(b"\n")
    if (len(lines) != count + 1 or
            json.loads(lines[0]) != ["rank_store", 1, source, day.isoformat()]):
        raise ValueError("wrong archive header or count")
    rows = [tuple(json.loads(line)) for line in lines[1:]]
    start, end = _bounds(day)
    if (any(type(i) is not int or type(ts) is not int or not start <= ts < end
            or not isinstance(data, str) for i, ts, data in rows)
            or len({i for i, _, _ in rows}) != count
            or rows != sorted(rows, key=lambda r: (r[1], r[0]))):
        raise ValueError("invalid archived snapshot or ordering")
    return revision, rows


def read_day(cur, source, day):
    revision, rows = _load(cur, source, day)
    if not revision:
        raise ValueError("missing day archive")
    return rows


def _live(cur, source, day, *, for_update=False):
    start, end = _bounds(day)
    table = sql.Identifier("public", source)
    cur.execute(sql.SQL("""
        SELECT count(*), COALESCE(sum(octet_length(data::text)),0) FROM {}
        WHERE insert_time >= %s AND insert_time < %s
    """).format(table), (start, end))
    count, size = cur.fetchone()
    if count > MAX_ROWS or size > MAX_BYTES:
        raise ValueError("oversized day, retain source")
    query = sql.SQL("""
        SELECT id, insert_time, data::text FROM {}
        WHERE insert_time >= %s AND insert_time < %s ORDER BY insert_time,id LIMIT %s
    """).format(table)
    if for_update:
        query += sql.SQL(" FOR UPDATE")
    cur.execute(query, (start, end, MAX_ROWS + 1))
    rows = cur.fetchall()
    if (len(rows) > MAX_ROWS or len({r[0] for r in rows}) != len(rows)
            or any(data is None for _, _, data in rows)):
        raise ValueError("invalid or oversized day")
    return rows


def _staged(cur, source, day, *, for_update=False):
    start, end = _bounds(day)
    args = (source, start, end)
    cur.execute("""
        SELECT count(*),coalesce(sum(octet_length(payload::text)),0)
        FROM rank_store.board_inbox WHERE source=%s AND captured_at>=%s AND captured_at<%s
    """, args)
    count, size = cur.fetchone()
    if count > MAX_ROWS or size > MAX_BYTES:
        raise ValueError("oversized inbox day")
    cur.execute("""
        SELECT source_row_id,captured_at,payload::text FROM rank_store.board_inbox
        WHERE source=%s AND captured_at>=%s AND captured_at<%s
        ORDER BY captured_at,source_row_id LIMIT %s
    """ + (" FOR UPDATE" if for_update else ""), args + (MAX_ROWS + 1,))
    rows = cur.fetchall()
    if len(rows) > MAX_ROWS:
        raise ValueError("oversized inbox day")
    return rows


def _active_source(cur, source):
    cur.execute("SELECT to_regclass('rank_store.primary_source')")
    if not cur.fetchone()[0]:
        return None
    cur.execute("SELECT last_legacy_at FROM rank_store.primary_source WHERE source=%s AND active",
                (source,))
    return cur.fetchone()


def _check_history(cur, source, ids, target, params=()):
    cur.execute(sql.SQL("""
        SELECT count(*) FROM {} r
        JOIN public.etl_checkpoint k ON k.source=%s AND r.id<=k.last_id
        JOIN rank_store.capture c ON c.source=k.source AND c.source_row_id=r.id
                                  AND c.captured_at=r.insert_time
                                  AND c.payload_sha256=sha256(convert_to(r.data::text,'UTF8'))
        WHERE r.id=ANY(%s) AND c.item_count>0 AND c.item_count=(
            SELECT sum(cardinality(h.topic_ids)) FROM rank_store.board_history h
            WHERE h.capture_id=c.id)
          AND NOT EXISTS (
            SELECT 1 FROM rank_store.board_history h
            CROSS JOIN LATERAL unnest(h.topic_ids,h.url_ids) AS item(topic_id,url_id)
            LEFT JOIN public.hot_topic t ON t.id=item.topic_id AND t.source=c.source
            LEFT JOIN rank_store.url_dict u ON u.id=item.url_id
            WHERE h.capture_id=c.id
              AND (t.id IS NULL OR (item.url_id IS NOT NULL AND u.id IS NULL)))
    """).format(target), params + (source, ids))
    if cur.fetchone()[0] != len(ids):
        raise ValueError("incomplete ETL or history coverage")


def _release_staged(cur, source, staged):
    """Only called with locked rows after complete, verified archive readback."""
    if not staged:
        return
    # Keep the newest raw success independently of current_board. The caller
    # may need it even after several failed or empty days for this source.
    cur.execute("""
        SELECT source_row_id,payload FROM rank_store.board_inbox WHERE source=%s
        ORDER BY captured_at DESC,source_row_id DESC LIMIT 1
    """, (source,))
    latest = cur.fetchone()
    if not latest or empty_board(source, latest[1]):
        raise ValueError("no valid inbox fallback")
    ids = [i for i, _, _ in staged if i != latest[0]]
    if not ids:
        return
    _check_history(cur, source, ids, sql.SQL("""
        (SELECT source_row_id AS id, captured_at AS insert_time, payload AS data
         FROM rank_store.board_inbox WHERE source=%s)
    """), (source,))
    cur.execute("DELETE FROM rank_store.board_inbox WHERE source=%s AND source_row_id=ANY(%s)",
                (source, ids))
    if cur.rowcount != len(ids):
        raise ValueError("inbox changed during sealing")


def _merge(archived, live):
    by_id = {row[0]: row for row in archived}
    for row in live:
        if by_id.setdefault(row[0], row) != row:
            raise ValueError("raw id has changed since archiving")
    return sorted(by_id.values(), key=lambda r: (r[1], r[0]))


def archive_day(cur, source, day, *, apply=False):
    """Publish after SQL readback. Only verified primary staging rows may be released."""
    if day >= datetime.now(timezone.utc).date():
        raise ValueError("only closed UTC days can be sealed")
    if apply:
        lock_source(cur, source)
    revision, old = _load(cur, source, day)
    active = _active_source(cur, source)
    release = apply and active and primary.enabled()
    staged = _staged(cur, source, day, for_update=bool(release)) if active else []
    # Include the entire switch day, even when the final legacy row had
    # already been archived. Later days need no reads of the old table.
    legacy = []
    start, end = _bounds(day)
    if not active or (active[0] is not None and active[0] >= start):
        if not active or primary.has_legacy_table(cur, source):
            legacy = _live(cur, source, day)
        else:
            # A late arrival may reopen the mixed cutover day. Never publish
            # just the new rows if the original archive was lost or truncated.
            cur.execute("""
                SELECT c.source_row_id, c.captured_at, c.payload_sha256
                FROM rank_store.capture c JOIN rank_store.primary_source p USING(source)
                WHERE c.source=%s AND c.source_row_id<p.first_row_id
                  AND c.captured_at>=%s AND c.captured_at<%s
            """, (source, start, end))
            archived = {i: (ts, hashlib.sha256(text.encode()).digest()) for i, ts, text in old}
            if any(archived.get(i) != (ts, bytes(digest)) for i, ts, digest in cur.fetchall()):
                raise ValueError("missing archived legacy snapshots")
    live = _merge(legacy, staged)
    if live:
        # A manual edit might move an already captured ID to a different
        # UTC day. Its original block must stay authoritative.
        cur.execute("""
            SELECT source_row_id,captured_at,payload_sha256 FROM rank_store.capture
            WHERE source=%s AND source_row_id=ANY(%s)
        """, (source, [r[0] for r in live]))
        previous = {i: (ts, bytes(digest)) for i, ts, digest in cur.fetchall()}
        for i, ts, text in live:
            if i in previous and previous[i] != (ts, hashlib.sha256(text.encode()).digest()):
                raise ValueError("source row changed since ETL")
    rows = _merge(old, live)
    if apply:
        # This transaction holds the source lock. A rollback also restores
        # this marker, including on readback or checksum failure.
        cur.execute("DELETE FROM rank_store.raw_pending WHERE source=%s AND day_utc=%s",
                    (source, day))
        if cur.rowcount and not rows:
            raise ValueError("pending day has no snapshots")
    if not rows or rows == old:
        if release:
            _release_staged(cur, source, staged)
        return revision, len(rows)
    if len(rows) > MAX_ROWS:
        raise ValueError("too many snapshots")
    raw = _encode(source, day, rows)
    packed = zstd.ZstdCompressor(level=3, write_checksum=True).compress(raw)
    if not apply:
        return revision + 1, len(rows)
    cur.execute("""
        INSERT INTO rank_store.raw_day AS a
          (source,day_utc,revision,row_count,raw_bytes,compressed_bytes,checksum,payload)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (source,day_utc) DO UPDATE SET
          revision=EXCLUDED.revision, row_count=EXCLUDED.row_count,
          raw_bytes=EXCLUDED.raw_bytes, compressed_bytes=EXCLUDED.compressed_bytes,
          checksum=EXCLUDED.checksum, payload=EXCLUDED.payload, verified_at=NULL
        WHERE a.revision=EXCLUDED.revision-1
    """, (source, day, revision + 1, len(rows), len(raw), len(packed),
          hashlib.sha256(raw).hexdigest(), packed))
    if cur.rowcount != 1 or _load(cur, source, day, require_verified=False) != (revision + 1, rows):
        raise ValueError("archive readback mismatch")
    cur.execute("UPDATE rank_store.raw_day SET verified_at=clock_timestamp() "
                "WHERE source=%s AND day_utc=%s", (source, day))
    if release:
        _release_staged(cur, source, staged)
    return revision + 1, len(rows)


def _guard_table(cur, source):
    """Reject unknown columns or side effects which a three-column restore can't undo."""
    cur.execute("""
        SELECT ARRAY(SELECT a.attname FROM pg_attribute a WHERE a.attrelid=c.oid
                     AND a.attnum>0 AND NOT a.attisdropped),
               c.relkind='r' AND NOT c.relrowsecurity AND NOT c.relhassubclass
               AND NOT c.relhasrules AND NOT c.relispartition
               AND NOT EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid=c.oid)
               AND EXISTS (
                   SELECT 1 FROM pg_index i JOIN pg_attribute a
                     ON a.attrelid=c.oid AND a.attnum=i.indkey[0]
                   WHERE i.indrelid=c.oid AND i.indisprimary AND i.indnkeyatts=1
                     AND a.attname='id' AND a.atttypid IN ('integer'::regtype,'bigint'::regtype))
               AND NOT EXISTS (
                   SELECT 1 FROM pg_attribute a WHERE a.attrelid=c.oid AND a.attnum>0
                   AND NOT a.attisdropped AND (
                         a.attgenerated<>'' OR a.attidentity='a'
                      OR (a.attname='data' AND a.atttypid<>'jsonb'::regtype)
                      OR (a.attname='insert_time' AND a.atttypid NOT IN ('bigint'::regtype,'integer'::regtype))
                      OR (a.attname='embedding' AND (a.atthasdef OR a.attnotnull))))
               AND NOT EXISTS (SELECT 1 FROM pg_constraint f
                               WHERE f.conrelid=c.oid AND f.contype IN ('c','f','u','x'))
               AND NOT EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid=c.oid AND NOT t.tgisinternal)
               AND NOT EXISTS (SELECT 1 FROM pg_constraint f WHERE f.confrelid=c.oid)
        FROM pg_class c WHERE c.relnamespace='public'::regnamespace AND c.relname=%s
    """, (source,))
    found = cur.fetchone()
    if not found or not found[1] or set(found[0]) not in (
            {"id", "insert_time", "data"}, {"id", "insert_time", "data", "embedding"}):
        raise ValueError("unexpected table shape, rules or dependencies")
    return "embedding" in found[0]


def compact_day(cur, source, day, *, apply=False):
    """Keep both latest snapshots (by time and by ID) and seven full days."""
    if day >= datetime.now(timezone.utc).date() - timedelta(days=7):
        raise ValueError("inside retention window")
    lock_source(cur, source)
    if _active_source(cur, source):
        raise ValueError("legacy compaction disabled for primary source")
    target = sql.Identifier("public", source)
    if apply:
        # Exclude uncoordinated inserts and updates between coverage checks
        # and DELETE. If a crawler is already writing, leave the day alone.
        cur.execute(sql.SQL("LOCK TABLE ONLY {} IN SHARE ROW EXCLUSIVE MODE NOWAIT").format(target))
        cur.execute("SELECT 1 FROM rank_store.raw_day WHERE source=%s AND day_utc=%s FOR SHARE",
                    (source, day))
    archived = read_day(cur, source, day)
    live = _live(cur, source, day, for_update=apply)
    if not live:
        return 0
    if _merge(archived, live) != archived:
        raise ValueError("unarchived late arrival")
    cur.execute("SELECT 1 FROM rank_store.raw_pending WHERE source=%s AND day_utc=%s",
                (source, day))
    if cur.fetchone():
        raise ValueError("day is pending reseal")
    ids = [i for i, _, _ in live]
    # A partial replay may include an archived ID moved to a different day.
    # Such a row would prevent restore_day from reinstating this day.
    if len(live) < len(archived):
        cur.execute(sql.SQL("SELECT count(*) FROM {} WHERE id=ANY(%s)").format(target),
                    ([row[0] for row in archived],))
        if cur.fetchone()[0] != len(live):
            raise ValueError("archived id moved outside selected day")
    if _guard_table(cur, source):
        cur.execute(sql.SQL("SELECT 1 FROM {} WHERE id=ANY(%s) AND embedding IS NOT NULL LIMIT 1")
                    .format(target), (ids,))
        if cur.fetchone():
            raise ValueError("source rows contain embeddings")
    cur.execute(sql.SQL("""
        SELECT b.source_row_id, b.payload, (SELECT max(id) FROM {})
        FROM rank_store.current_board b
        JOIN (SELECT id,insert_time,data FROM {} ORDER BY insert_time DESC NULLS LAST,id DESC LIMIT 1) r
          ON (r.id,r.insert_time,r.data)=(b.source_row_id,b.captured_at,b.payload)
        WHERE b.source=%s
    """).format(target, target), (source,))
    current = cur.fetchone()
    if not current or current[0] in ids or empty_board(source, current[1]):
        raise ValueError("latest board is missing, empty, inconsistent or inside selected day")
    if current[2] in ids:
        raise ValueError("highest source id is inside selected day")
    _check_history(cur, source, ids, target)
    if apply:
        cur.execute(sql.SQL("DELETE FROM {} WHERE id=ANY(%s)").format(target), (ids,))
        if cur.rowcount != len(ids):
            raise ValueError("source changed during compaction")
    return len(ids)


def restore_day(cur, source, day, *, apply=False):
    """Insert missing IDs only. Never overwrite rows or rewind a live sequence."""
    lock_source(cur, source)
    if _active_source(cur, source):
        raise ValueError("use primary rollback for an active source")
    rows = read_day(cur, source, day)
    target = sql.Identifier("public", source)
    if apply:
        cur.execute(sql.SQL("LOCK TABLE ONLY {} IN ROW EXCLUSIVE MODE").format(target))
    _guard_table(cur, source)
    cur.execute(sql.SQL("SELECT id,insert_time,data::text FROM {} WHERE id=ANY(%s)").format(target),
                ([r[0] for r in rows],))
    present = cur.fetchall()
    _merge(rows, present)
    existing = {r[0] for r in present}
    missing = [row for row in rows if row[0] not in existing]
    if apply and missing:
        execute_values(cur, sql.SQL("INSERT INTO {} (id,insert_time,data) VALUES %s").format(target),
                       missing)
        restored = _live(cur, source, day)
        if _merge(rows, restored) != restored:
            raise ValueError("restore verification failed")
    return len(missing)


def seal_pending(conn, limit=12):
    """Drain a bounded batch after a crawl. Never delete legacy rows or seal today."""
    deadline = monotonic() + 20
    with conn, conn.cursor() as cur:
        cur.execute("SET LOCAL statement_timeout='5s'")
        cur.execute("""
            SELECT source,day_utc FROM rank_store.raw_pending
            WHERE day_utc < (now() AT TIME ZONE 'UTC')::date AND next_attempt_at<=now()
            ORDER BY next_attempt_at,day_utc,source LIMIT %s
        """, (limit,))
        pending = cur.fetchall()
    sealed = failed = 0
    for source, day in pending:
        if monotonic() >= deadline:
            break
        try:
            with conn, conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout='5s'")
                lock_source(cur, source)
                cur.execute("SELECT 1 FROM rank_store.raw_pending "
                            "WHERE source=%s AND day_utc=%s AND next_attempt_at<=now() FOR UPDATE",
                            (source, day))
                if not cur.fetchone():
                    continue
                archive_day(cur, source, day, apply=True)
            sealed += 1
        except Exception as exc:
            failed += 1
            print(f"seal {source} {day} failed ({type(exc).__name__})", flush=True)
            # The publication transaction has rolled back. Defer just this day.
            with conn, conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout='2s'")
                cur.execute("""
                    UPDATE rank_store.raw_pending SET attempts=attempts+1,
                       next_attempt_at=now() + interval '1 hour' * (1 << least(attempts,4))
                    WHERE source=%s AND day_utc=%s AND next_attempt_at<=now()
                """, (source, day))
    return sealed, failed
