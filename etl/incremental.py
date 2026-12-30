# -*- coding: utf-8 -*-
"""
增量 ETL: 只处理源表新增的行 (id > checkpoint.last_id), upsert 到 hot_topic。

设计要点:
- checkpoint 表 (etl_checkpoint) 记录每张源表已处理到的最大 id, 逐表维护
- 每批 500 行一个事务: 提取 -> upsert hot_topic -> 更新 checkpoint, 原子提交
- HOT_WRITE_HISTORY=1 时按快照登记上榜历史和计数，和 checkpoint 在同一事务提交
- 默认保留原清洗路径，不依赖 rank_store

用法:
    python etl/incremental.py              # 处理全部源表
    python etl/incremental.py --table 表名 # 只处理一张
"""
import argparse
import os
import sys
import time

import psycopg2
from psycopg2 import sql
from psycopg2.extras import execute_values

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from config import PG_HOST, PG_PORT, PG_DB, PG_USER, PG_PASSWORD  # noqa: E402
from plugins import extract_items  # noqa: E402
from etl.history import Metrics, lock_source, write_batch  # noqa: E402
from etl import primary  # noqa: E402

BATCH = 500
EXCLUDE = {'hot_topic', 'hot_topic_embedding', 'hot_topic_detail', 'etl_checkpoint', 'agent_block_log'}  # agent_block_log 是 hot-rank-web 的表

# 幂等 upsert: 重复处理同批不重复累加 seen_count
UPSERT_SQL = """
    INSERT INTO hot_topic (source, title, url, hot_value, first_seen, last_seen, seen_count)
    VALUES %s
    ON CONFLICT (source, title) DO UPDATE SET
        last_seen  = GREATEST(hot_topic.last_seen, EXCLUDED.last_seen),
        seen_count = CASE WHEN EXCLUDED.last_seen > hot_topic.last_seen
                          THEN hot_topic.seen_count + 1
                          ELSE hot_topic.seen_count END,
        url        = COALESCE(NULLIF(hot_topic.url, ''), EXCLUDED.url),
        hot_value  = COALESCE(NULLIF(hot_topic.hot_value, ''), EXCLUDED.hot_value)
    RETURNING id, last_seen
"""

CHECKPOINT_SQL = """
    INSERT INTO etl_checkpoint (source, last_id, last_run_at, last_new, last_items)
    VALUES (%s, %s, %s, %s, %s)
    ON CONFLICT (source) DO UPDATE SET
        last_id     = EXCLUDED.last_id,
        last_run_at = EXCLUDED.last_run_at,
        last_new    = EXCLUDED.last_new,
        last_items  = EXCLUDED.last_items
"""


def get_sources(cur, only=None, *, include_primary=False):
    if only:
        return [only]
    cur.execute("""
        SELECT table_name FROM information_schema.columns WHERE table_schema='public'
            AND table_name IN (SELECT tablename FROM pg_tables WHERE schemaname='public')
            AND column_name IN ('id','data','insert_time')
            AND table_name ~ '^[a-z0-9_]+$'
        GROUP BY table_name HAVING count(*)=3 ORDER BY table_name
    """)
    sources = {r[0] for r in cur.fetchall() if r[0] not in EXCLUDE}
    if include_primary:
        cur.execute("SELECT to_regclass('rank_store.primary_source')")
        if cur.fetchone()[0]:
            cur.execute("SELECT source FROM rank_store.primary_source WHERE active")
            sources.update(row[0] for row in cur.fetchall())
    return sorted(sources)


def get_checkpoints(cur):
    cur.execute("SELECT source, last_id FROM etl_checkpoint")
    return dict(cur.fetchall())


def process_batch(conn, cur, table, rows):
    """rows: list of (id, data, insert_time)"""
    items_by_title = {}
    for _, data, ts in rows:
        try:
            items = extract_items(table, data)
        except Exception:
            items = []
        for title, url, hot in items:
            key = title
            if key in items_by_title:
                e = items_by_title[key]
                e['last'] = max(e['last'], ts)
                e['count'] += 1
                if not e['url'] and url:
                    e['url'] = url
            else:
                items_by_title[key] = {'first': ts, 'last': ts, 'count': 1,
                                       'url': url, 'hot': hot}
    if not items_by_title:
        return 0
    vals = [(table, t, e['url'], e['hot'], e['first'], e['last'], e['count'])
            for t, e in items_by_title.items()]
    upserted = execute_values(cur, UPSERT_SQL, vals, page_size=BATCH, fetch=True)
    if upserted:
        execute_values(cur, """
            UPDATE public.hot_topic_embedding e
            SET window_ts = ((v.last_seen / 604800) + 1) * 604800
            FROM (VALUES %s) AS v(id, last_seen)
            WHERE e.topic_id = v.id AND e.window_ts < v.last_seen
        """, upserted, page_size=BATCH)
    return len(vals)


def process_table(conn, table, last_id, *, history=False, metrics=None):
    """Return upsert inputs, snapshot count and last processed raw id."""
    use_inbox = primary.enabled()
    if use_inbox and not history:
        raise ValueError("primary ETL requires history")
    target = sql.Identifier("public", table)
    processed = items = 0
    cursor_id = last_id
    while True:
        with conn, conn.cursor() as cur:
            # Both modes coordinate during a rolling switch. An overlapping
            # worker may already have committed since get_checkpoints().
            lock_source(cur, table)
            cur.execute("SELECT last_id FROM public.etl_checkpoint WHERE source=%s", (table,))
            cursor_id = (cur.fetchone() or (0,))[0]
            boundary = None
            if use_inbox:
                cur.execute("SELECT first_row_id, last_legacy_at FROM rank_store.primary_source "
                            "WHERE source=%s AND active", (table,))
                boundary = cur.fetchone()
            digest = sql.SQL(",sha256(convert_to(data::text,'UTF8'))" if history else "")
            if boundary:
                # A source may still have unprocessed legacy rows on the first
                # pass. Its original sequence places all of them before this ID.
                tail = sql.SQL("")
                params = ()
                if cursor_id < boundary[0] and boundary[1] is not None:
                    tail = sql.SQL("SELECT id,data,insert_time FROM {} "
                                   "WHERE id>%s AND id<%s UNION ALL ").format(target)
                    params = (cursor_id, boundary[0])
                cur.execute(sql.SQL("""
                    SELECT id,data,insert_time{} FROM (
                       {} SELECT source_row_id AS id,payload AS data,captured_at AS insert_time
                       FROM rank_store.board_inbox WHERE source=%s AND source_row_id>%s
                           AND source_row_id >= %s
                    ) snapshots ORDER BY id LIMIT %s
                """).format(digest, tail), params + (table, cursor_id, boundary[0], BATCH))
            else:
                cur.execute(sql.SQL("SELECT id, data, insert_time{} FROM {} "
                                    "WHERE id > %s ORDER BY id LIMIT %s").format(digest, target),
                            (cursor_id, BATCH))
            rows = cur.fetchall()
            if not rows:
                break
            if history:
                batch = write_batch(cur, table, rows)
                n = batch.inserted + batch.updated
            else:
                n = process_batch(conn, cur, table, rows)
            cursor_id = rows[-1][0]
            cur.execute(CHECKPOINT_SQL, (table, cursor_id, int(time.time()), n, len(rows)))
            if boundary:
                # A formerly latest raw row may now be eligible for release.
                # Revisit its verified day once a newer snapshot has arrived.
                cur.execute("""
                    INSERT INTO rank_store.raw_pending (source, day_utc)
                    SELECT DISTINCT source,(to_timestamp(captured_at) AT TIME ZONE 'UTC')::date
                    FROM rank_store.board_inbox WHERE source=%s AND source_row_id<=%s
                      AND captured_at < (SELECT max(captured_at) FROM rank_store.board_inbox
                                         WHERE source=%s)
                    ON CONFLICT DO NOTHING
                """, (table, cursor_id, table))
        # Only count committed work. A later failed batch is independently retryable.
        processed += n
        items += len(rows)
        if history and metrics is not None:
            metrics.add(batch)
        if len(rows) < BATCH:
            break
    return processed, items, cursor_id


def run_incremental(only=None, *, metrics=None):
    history = os.getenv("HOT_WRITE_HISTORY") == "1"
    metrics = metrics or Metrics()
    conn = psycopg2.connect(host=PG_HOST, port=PG_PORT, dbname=PG_DB,
                            user=PG_USER, password=PG_PASSWORD)
    conn.autocommit = False
    cur = conn.cursor()
    try:
        use_inbox = primary.enabled()
        if use_inbox:
            primary.check_schema(cur)
        else:
            primary.require_legacy(cur, only)
        sources = get_sources(cur, only, include_primary=use_inbox)
        checkpoints = get_checkpoints(cur)
    except Exception:
        conn.close()
        raise
    t0 = time.monotonic()
    total_new = total_items = 0
    skipped = 0
    for table in sources:
        last_id = checkpoints.get(table, 0)
        st = time.monotonic()
        try:
            new_unique, items, cursor_id = process_table(
                conn, table, last_id, history=history, metrics=metrics)
        except Exception as exc:
            metrics.failed_sources += 1
            print(f'{table:22s} ERROR: {type(exc).__name__}', flush=True)
            continue
        if items == 0:
            skipped += 1
            if only:
                print(f'{table:22s} 无新增 (last_id={last_id})', flush=True)
            continue
        total_new += new_unique
        total_items += items
        print(f'{table:22s} 新行{items:4d} 处理标题{new_unique:5d} '
              f'last_id {last_id}->{cursor_id} ({time.monotonic()-st:.1f}s)', flush=True)
    conn.close()
    print(f'\n完成: 表{len(sources)} (跳过{skipped}) 源行{total_items:,} '
          f'处理标题{total_new:,} 耗时{time.monotonic()-t0:.0f}s', flush=True)
    return metrics.inserted + metrics.updated if history else total_new


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--table', default=None)
    args = ap.parse_args()
    run_incremental(only=args.table)
