# -*- coding: utf-8 -*-
"""
历史回填: 从 82 张源表(近 N 个月) 提取 title, upsert 到 hot_topic 清洗表。
用法: python etl/backfill.py [--months 3] [--table 表名(可选,只处理单表)]
"""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
from heapq import merge
import json
import os
import sys
import time

import psycopg2
from psycopg2 import sql
from psycopg2.extras import execute_values

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from config import PG_HOST, PG_PORT, PG_DB, PG_USER, PG_PASSWORD  # noqa: E402
from plugins import extract_items  # noqa: E402
from etl.incremental import get_sources  # noqa: E402
from etl.primary import has_legacy_table  # noqa: E402
from etl.raw_day import read_day  # noqa: E402

BATCH = 5000


def snapshots(cur, table, cutoff, include_archived=False, *, through_id=None):
    live = []
    if not include_archived or has_legacy_table(cur, table):
        cur.execute(sql.SQL("SELECT id,insert_time,data::text FROM {} "
                            "WHERE insert_time >= %s AND (%s IS NULL OR id<=%s) ORDER BY insert_time,id")
                    .format(sql.Identifier("public", table)), (cutoff, through_id, through_id))
        live = cur.fetchall()
    if include_archived:
        # Read the staging rows before enumerating sealed days. If sealing
        # commits in between, duplicates are verified and counted only once.
        cur.execute("SELECT to_regclass('rank_store.board_inbox') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("""
                SELECT source_row_id, captured_at, payload::text FROM rank_store.board_inbox
                WHERE source=%s AND captured_at >= %s AND (%s IS NULL OR source_row_id<=%s)
                ORDER BY captured_at,source_row_id
            """, (table, cutoff, through_id, through_id))
            live = merge(live, cur.fetchall(), key=lambda r: (r[1], r[0]))
        cur.execute("SELECT day_utc FROM rank_store.raw_day WHERE source=%s "
                    "AND day_utc >= %s ORDER BY day_utc",
                    (table, datetime.fromtimestamp(cutoff, timezone.utc).date()))
        days = [r[0] for r in cur.fetchall()]
        # Decode one day at a time. Preserve chronological order even if a late
        # raw row has not yet been merged into its archive.
        def archived():
            for day in days:
                for row in read_day(cur, table, day):
                    if row[1] >= cutoff and (through_id is None or row[0] <= through_id):
                        yield row

        live = merge(live, archived(), key=lambda r: (r[1], r[0]))
    seen = {}
    for i, ts, text in live:
        if include_archived:
            signature = (ts, sha256(text.encode()).digest() if text is not None else None)
            if i in seen:
                if seen[i] != signature:
                    raise ValueError("archived snapshot differs from live row")
                continue
            seen[i] = signature
        yield json.loads(text) if text is not None else None, ts


def collect(cur, table, cutoff, include_archived=False, *, through_id=None):
    """按 UTC 日块和仍在来源表的快照统计，每个原始行号只计一次。"""
    agg = {}
    n_rows = 0
    n_items = 0
    for data, ts in snapshots(cur, table, cutoff, include_archived, through_id=through_id):
        n_rows += 1
        try:
            items = extract_items(table, data)
        except Exception:
            items = []
        for title, url, hot in items:
            n_items += 1
            key = (table, title)
            if key in agg:
                e = agg[key]
                e['last'] = max(e['last'], ts)
                e['count'] += 1
                if not e['url'] and url:
                    e['url'] = url
            else:
                agg[key] = {'first': ts, 'last': ts, 'count': 1, 'url': url, 'hot': hot}
    return agg, n_rows, n_items


def upsert(cur, rows, *, preserve_existing=False):
    """rows: list of (source, title, url, hot, first, last, count)"""
    if not rows:
        return 0
    sql = """
        INSERT INTO hot_topic (source, title, url, hot_value, first_seen, last_seen, seen_count)
        VALUES %s
        ON CONFLICT (source, title) DO UPDATE SET
            last_seen  = GREATEST(EXCLUDED.last_seen, hot_topic.last_seen),
            seen_count = CASE WHEN EXCLUDED.last_seen > hot_topic.last_seen
                              THEN hot_topic.seen_count + EXCLUDED.seen_count
                              ELSE hot_topic.seen_count END,
            url        = COALESCE(NULLIF(hot_topic.url, ''), EXCLUDED.url)
    """
    if preserve_existing:
        # An archive replay must not increment counts for old live captures.
        sql = """INSERT INTO hot_topic
                 (source,title,url,hot_value,first_seen,last_seen,seen_count)
                 VALUES %s ON CONFLICT (source,title) DO NOTHING"""
        execute_values(cur, sql, rows, page_size=BATCH)
        return len(rows)
    upserted = execute_values(cur, sql + " RETURNING id, last_seen", rows, page_size=BATCH, fetch=True)
    if upserted:
        execute_values(cur, """
            UPDATE public.hot_topic_embedding e
            SET window_ts = ((v.last_seen / 604800) + 1) * 604800
            FROM (VALUES %s) AS v(id, last_seen)
            WHERE e.topic_id = v.id AND e.window_ts < v.last_seen
        """, upserted, page_size=BATCH)
    return len(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--months', type=int, default=3)
    ap.add_argument('--table', default=None)
    ap.add_argument('--include-archived', action='store_true',
                    help='合并校验过的压缩日块，只补缺失话题，保留已有统计和向量')
    args = ap.parse_args()
    archived = (args.include_archived or os.getenv('HOT_WRITE_HISTORY') == '1'
                or os.getenv('HOT_BOARD_PRIMARY') == '1')

    cutoff = int(time.time()) - args.months * 30 * 86400
    conn = psycopg2.connect(host=PG_HOST, port=PG_PORT, dbname=PG_DB,
                            user=PG_USER, password=PG_PASSWORD)
    conn.autocommit = False
    cur = conn.cursor()

    tables = get_sources(cur, args.table, include_primary=archived)
    t0 = time.monotonic()
    total_rows = total_items = total_new = 0
    pending = []
    for table in tables:
        # Captures newer than the checkpoint belong to incremental ETL.
        # Including them here would count an as-yet unseen title twice.
        through_id = None
        if archived:
            cur.execute("SELECT last_id FROM public.etl_checkpoint WHERE source=%s", (table,))
            through_id = (cur.fetchone() or (0,))[0]
        agg, n_rows, n_items = collect(cur, table, cutoff, archived, through_id=through_id)
        total_rows += n_rows
        total_items += n_items
        rows = [(s, t, e['url'], e['hot'], e['first'], e['last'], e['count'])
                for (s, t), e in agg.items()]
        pending.extend(rows)
        total_new += len(rows)
        print(f'{table:22s} 行{n_rows:5d} title实例{n_items:6d} 唯一{len(rows):6d} '
              f'({time.monotonic()-t0:.0f}s)', flush=True)

        if len(pending) >= BATCH:
            upsert(cur, pending, preserve_existing=archived)
            conn.commit()
            pending = []

    if pending:
        upsert(cur, pending, preserve_existing=archived)
        conn.commit()

    cur.execute('SELECT count(*) FROM hot_topic')
    db_total = cur.fetchone()[0]
    conn.close()
    print(f'\n完成: 表{len(tables)} 源行{total_rows:,} title实例{total_items:,} '
          f'本次处理标题{total_new:,} hot_topic总行数{db_total:,} '
          f'耗时{time.monotonic()-t0:.0f}s')


if __name__ == '__main__':
    main()
