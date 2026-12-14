"""Operator commands for B+C. Preview by default. Run from the project root."""
import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

import psycopg2
from psycopg2 import sql

from config import PG_HOST, PG_PORT, PG_DB, PG_USER, PG_PASSWORD
from etl.current_board import seed_current
from etl.history import backfill_batch, topic_history
from etl.incremental import get_sources
from etl.raw_day import archive_day, compact_day, read_day, restore_day


def run_source(conn, source, args):
    with conn, conn.cursor() as cur:
        cur.execute("SET LOCAL statement_timeout='60s'")
        if args.action == "seed":
            return seed_current(cur, source, apply=args.apply)
        if args.action == "verify":
            return len(read_day(cur, source, args.day))
        if args.action != "backfill":
            handler = {"seal": archive_day, "restore": restore_day, "compact": compact_day}
            return handler[args.action](cur, source, args.day, apply=args.apply)
        if not args.apply:
            cur.execute(sql.SQL("""
                SELECT count(*) FROM {} r
                JOIN public.etl_checkpoint k ON k.source=%s AND r.id<=k.last_id
                WHERE NOT EXISTS (SELECT 1 FROM rank_store.capture c
                    WHERE c.source=k.source AND c.source_row_id=r.id)
            """).format(sql.Identifier("public", source)), (source,))
            return cur.fetchone()[0]
    total = 0
    for _ in range(args.batches):
        with conn, conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='60s'")
            n = backfill_batch(cur, source).captures
        total += n
        if not n:
            break
    return total


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["seed", "backfill", "seal", "verify",
                                           "restore", "compact", "topic"])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--source")
    target.add_argument("--all", action="store_true")
    target.add_argument("--topic-id", type=int)
    parser.add_argument("--day", type=date.fromisoformat,
                        help="UTC date, YYYY-MM-DD (seal defaults to yesterday)")
    parser.add_argument("--batches", type=int, default=1, help="backfill batches of 100 per source")
    parser.add_argument("--apply", action="store_true", help="commit the selected operation")
    args = parser.parse_args(argv)
    if args.action in ("compact", "restore") and not (args.day and args.source):
        parser.error("compact/restore require one explicit --source and --day")
    if (args.action == "topic") != (args.topic_id is not None):
        parser.error("topic requires --topic-id")
    if args.day and args.action not in ("seal", "verify", "compact", "restore"):
        parser.error("--day applies only to daily operations")
    if not 1 <= args.batches <= 100:
        parser.error("choose 1 to 100 batches")
    if not args.day:
        args.day = datetime.now(timezone.utc).date() - timedelta(days=1)

    with closing(psycopg2.connect(host=PG_HOST, port=PG_PORT, dbname=PG_DB, user=PG_USER,
                                  password=PG_PASSWORD, connect_timeout=10)) as conn:
        conn.set_session(readonly=not args.apply or args.action in ("verify", "topic"))
        with conn, conn.cursor() as cur:
            if args.action == "topic":
                for row in topic_history(cur, args.topic_id):
                    print(row)
                return 0
            sources = get_sources(cur, include_primary=args.action in ("verify", "seal"))
            if args.source and args.source not in sources:
                parser.error("unknown source")
        failures = 0
        for source in [args.source] if args.source else sources:
            try:
                result = run_source(conn, source, args)
                print(source, args.action, "applied" if args.apply else "read-only", result)
            except Exception as exc:
                # Do not put database row contents in recurring task logs.
                print(source, args.action, "failed", type(exc).__name__,
                      str(exc) if type(exc) is ValueError else "")
                failures += 1
        return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
