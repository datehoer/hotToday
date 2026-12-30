"""Ordered board history. A batch, topic updates and checkpoints share one transaction."""
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256

from psycopg2 import sql
from psycopg2.extras import execute_values

from plugins import ranked_items


@dataclass
class Metrics:
    inserted: int = 0
    updated: int = 0
    captures: int = 0
    failed_sources: int = 0

    def add(self, other):
        self.inserted += other.inserted
        self.updated += other.updated
        self.captures += other.captures


def lock_source(cur, source):
    # Serializes this source's live ETL, historical backfill and compaction.
    # The crawler inserting a new raw snapshot never waits for this lock.
    if cur.connection.autocommit:
        raise ValueError("rank_store operations require a transaction")
    cur.execute("SET LOCAL lock_timeout = '2s'")
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ("rank_store:" + source,))


def _urls(cur, urls):
    if not urls:
        return {}
    rows = sorted((sha256(url.encode()).digest(), url) for url in urls)
    execute_values(cur, """
        INSERT INTO rank_store.url_dict (digest, url) VALUES %s
        ON CONFLICT (digest) DO NOTHING
    """, rows, page_size=500)
    cur.execute("SELECT url, id FROM rank_store.url_dict WHERE digest = ANY(%s)",
                ([digest for digest, _ in rows],))
    ids = dict(cur.fetchall())
    if ids.keys() != urls:
        raise ValueError("URL digest mismatch")
    return ids


def _topics(cur, source, topics, backfill):
    """Only newly claimed live captures count towards existing topic totals.

    The old checkpoint already accounts for backfilled captures. Preserve the
    existing aggregates and embeddings on replay, even if history has gaps.
    """
    if not topics:
        return {}, Metrics()
    values = [(source, title, *topics[title]) for title in sorted(topics)]
    inserted = execute_values(cur, """
        INSERT INTO public.hot_topic (source,title,url,hot_value,first_seen,last_seen,seen_count)
        VALUES %s ON CONFLICT (source,title) DO NOTHING RETURNING title, id
    """, values, page_size=500, fetch=True)
    ids = dict(inserted)
    existing = [v for v in values if v[1] not in ids]
    if existing and not backfill:
        updated = execute_values(cur, """
            UPDATE public.hot_topic t SET
                first_seen = LEAST(t.first_seen, v.first_seen),
                last_seen = GREATEST(t.last_seen, v.last_seen),
                seen_count = COALESCE(t.seen_count, 0) + v.n,
                url = COALESCE(NULLIF(t.url,''), v.url),
                hot_value = COALESCE(NULLIF(t.hot_value,''), v.heat)
            FROM (VALUES %s) AS v(source,title,url,heat,first_seen,last_seen,n)
            WHERE t.source = v.source AND t.title = v.title
            RETURNING t.title, t.id, t.last_seen
        """, existing, page_size=500, fetch=True)
        ids.update((title, tid) for title, tid, _ in updated)
        # Advance the 7-day ceiling bucket on hot_topic_embedding only when
        # last_seen crosses into a new week, avoiding hourly HNSW re-inserts.
        if updated:
            execute_values(cur, """
                UPDATE public.hot_topic_embedding e
                SET window_ts = ((v.last_seen / 604800) + 1) * 604800
                FROM (VALUES %s) AS v(id, last_seen)
                WHERE e.topic_id = v.id AND e.window_ts < v.last_seen
            """, [(tid, last_seen) for _, tid, last_seen in updated], page_size=500)
    elif existing:
        cur.execute("SELECT title, id FROM public.hot_topic WHERE source=%s AND title=ANY(%s)",
                    (source, [v[1] for v in existing]))
        ids.update(cur.fetchall())
    if ids.keys() != topics.keys():
        raise ValueError("incomplete topic mapping")
    return ids, Metrics(len(inserted), 0 if backfill else len(existing))


def write_batch(cur, source, rows, *, backfill=False):
    """Caller owns the transaction and source lock. Rows are (id, jsonb, epoch, digest)."""
    if not rows:
        return Metrics()
    parsed = {i: (ts, ranked_items(source, data)) for i, data, ts, _ in rows}
    if len(parsed) != len(rows):
        raise ValueError("duplicate raw id within batch")
    # Compute a fingerprint from the stored JSONB representation. Never use
    # json.dumps of a Python float to identify the original payload.
    claimed = execute_values(cur, """
        INSERT INTO rank_store.capture
          (source,source_row_id,captured_at,item_count,payload_sha256)
        VALUES %s ON CONFLICT (source,source_row_id) DO NOTHING RETURNING source_row_id,id
    """, [(source, i, ts, len(parsed[i][1]), digest) for i, _, ts, digest in rows], fetch=True)
    if len(claimed) != len(rows):
        # Do not silently advance a rewound checkpoint over reused or edited
        # row IDs. A normal crash replay has byte-identical committed rows.
        cur.execute("""
            SELECT source_row_id,captured_at,payload_sha256 FROM rank_store.capture
            WHERE source=%s AND source_row_id=ANY(%s)
        """, (source, list(parsed)))
        known = {i: (ts, bytes(digest)) for i, ts, digest in cur.fetchall()}
        if any(known.get(i) != (ts, bytes(digest)) for i, _, ts, digest in rows):
            raise ValueError("replayed id has different timestamp or payload")
    if not claimed:
        return Metrics()

    topics, urls, boards = {}, set(), defaultdict(list)
    for row_id, capture_id in sorted(claimed):
        ts, items = parsed[row_id]
        seen = set()
        for item in items:
            boards[capture_id, item.board_no].append(item)
            if item.url is not None:
                urls.add(item.url)
            if item.title in seen:
                continue
            seen.add(item.title)
            entry = topics.setdefault(item.title, [item.url, item.heat, ts, ts, 0])
            entry[0] = entry[0] or item.url
            entry[2] = min(entry[2], ts)
            entry[3] = max(entry[3], ts)
            entry[4] += 1

    topic_ids, metrics = _topics(cur, source, topics, backfill)
    url_ids = _urls(cur, urls)
    if boards:
        execute_values(cur, """
            INSERT INTO rank_store.board_history
              (capture_id,board_no,board_name,topic_ids,url_ids,heats,positions,ranks) VALUES %s
        """, [(cid, board, items[0].board_name, [topic_ids[i.title] for i in items],
               [url_ids.get(i.url) for i in items], [i.heat for i in items],
               [i.position for i in items], [i.rank for i in items])
              for (cid, board), items in boards.items()])
    cur.execute("""
        INSERT INTO rank_store.raw_pending (source,day_utc)
        SELECT DISTINCT source, (to_timestamp(captured_at) AT TIME ZONE 'UTC')::date
        FROM rank_store.capture WHERE id=ANY(%s)
        ON CONFLICT (source,day_utc) DO NOTHING
    """, ([cid for _, cid in claimed],))
    metrics.captures = len(claimed)
    latest_id = max(i for i, _ in claimed)
    cur.execute("""
        INSERT INTO rank_store.history_cursor AS h (source,source_row_id,captured_at)
        VALUES (%s,%s,%s)
        ON CONFLICT (source) DO UPDATE SET source_row_id=EXCLUDED.source_row_id,
            captured_at=EXCLUDED.captured_at, updated_at=now()
        WHERE EXCLUDED.source_row_id > h.source_row_id
    """, (source, latest_id, parsed[latest_id][0]))
    return metrics


def backfill_batch(cur, source, limit=100):
    """Fill gaps behind the legacy checkpoint. Can resume after any commit."""
    lock_source(cur, source)
    cur.execute(sql.SQL("""
        SELECT r.id,r.data,r.insert_time,sha256(convert_to(r.data::text,'UTF8'))
        FROM {} r
        JOIN public.etl_checkpoint k ON k.source=%s AND r.id <= k.last_id
        WHERE NOT EXISTS (SELECT 1 FROM rank_store.capture c
                          WHERE c.source=k.source AND c.source_row_id=r.id)
        ORDER BY r.id LIMIT %s
    """).format(sql.Identifier("public", source)), (source, limit))
    return write_batch(cur, source, cur.fetchall(), backfill=True)


def topic_history(cur, topic_id, since=0, limit=100):
    """One row per occurrence. Use the GIN index before expanding the arrays."""
    cur.execute("""
        SELECT c.source,c.source_row_id,c.captured_at,h.board_no,h.board_name,
               h.positions[n],h.ranks[n],h.heats[n],u.url
        FROM rank_store.board_history h JOIN rank_store.capture c ON c.id=h.capture_id
        CROSS JOIN LATERAL unnest(array_positions(h.topic_ids, %s::bigint)) AS pos(n)
        LEFT JOIN rank_store.url_dict u ON u.id=h.url_ids[n]
        WHERE h.topic_ids @> ARRAY[%s::bigint] AND c.captured_at >= %s
        ORDER BY c.captured_at DESC,c.source_row_id DESC,h.board_no,n LIMIT %s
    """, (topic_id, topic_id, since, limit))
    return cur.fetchall()
