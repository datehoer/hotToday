"""Check a board-inbox cutover or rehydrate the old tables. Read-only by default."""
import argparse
from contextlib import closing
from datetime import date, datetime, timezone
import hashlib
import os
import re
import sys

import psycopg2
from psycopg2 import sql
from psycopg2.extras import execute_values


def enabled():
    flag = os.getenv("HOT_BOARD_PRIMARY", "0")
    if flag not in ("", "0", "1"):
        raise ValueError("invalid HOT_BOARD_PRIMARY")
    if flag != "1":
        return False
    if not all(os.getenv(k) == "1" for k in ("HOT_WRITE_CURRENT", "HOT_WRITE_HISTORY", "HOT_SEAL_RAW")):
        raise ValueError("HOT_BOARD_PRIMARY requires HOT_WRITE_CURRENT, HOT_WRITE_HISTORY and HOT_SEAL_RAW")
    return True


def require_legacy(cur, source=None):
    """A flag reset alone must not jump a checkpoint over outstanding inbox IDs."""
    cur.execute("SELECT to_regclass('rank_store.primary_source')")
    if cur.fetchone()[0]:
        cur.execute("SELECT 1 FROM rank_store.primary_source WHERE active "
                    "AND (%s::text IS NULL OR source=%s) LIMIT 1", (source, source))
        if cur.fetchone():
            raise ValueError("primary source still active, run verified rollback first")


def check_schema(cur):
    """Run before a round starts. A missing dependency must never trigger a legacy write."""
    required = {
        "rank_store.board_inbox": ("SELECT", "INSERT", "DELETE", "UPDATE"),
        "rank_store.primary_source": ("SELECT", "INSERT", "UPDATE"),
        "rank_store.current_board": ("SELECT", "INSERT", "UPDATE"),
        "rank_store.capture": ("SELECT", "INSERT"),
        "rank_store.board_history": ("SELECT", "INSERT"),
        "rank_store.url_dict": ("SELECT", "INSERT"),
        "rank_store.history_cursor": ("SELECT", "INSERT", "UPDATE"),
        "rank_store.raw_pending": ("SELECT", "INSERT", "UPDATE", "DELETE"),
        "rank_store.raw_day": ("SELECT", "INSERT", "UPDATE"),
        "rank_store.crawl_failure": ("INSERT",),
        "rank_store.etl_round": ("INSERT",),
        "public.hot_topic": ("SELECT", "INSERT", "UPDATE"),
        "public.hot_topic_embedding": ("SELECT", "INSERT", "UPDATE"),
        "public.etl_checkpoint": ("SELECT", "INSERT", "UPDATE"),
    }
    pairs = [(table, privilege) for table, privs in required.items() for privilege in privs]
    cur.execute("""
        SELECT name, privilege FROM unnest(%s::text[], %s::text[]) AS required(name, privilege)
        WHERE has_table_privilege(to_regclass(name), privilege) IS NOT TRUE LIMIT 1
    """, ([name for name, _ in pairs], [priv for _, priv in pairs]))
    failure = cur.fetchone()
    if failure:
        raise ValueError("missing relation or privilege: " + " ".join(failure))
    cur.execute("""
        SELECT p.first_row_id, p.last_row_id, p.row_count, p.sequence_name,
               p.last_legacy_at, p.active, i.source_row_id, i.captured_at, i.payload
        FROM rank_store.primary_source p JOIN rank_store.board_inbox i USING(source) LIMIT 0
    """)


def has_legacy_table(cur, source):
    if not re.fullmatch(r"[a-z0-9_]{1,63}", source):
        raise ValueError("invalid source identifier")
    cur.execute("SELECT to_regclass(%s) IS NOT NULL",
                (sql.Identifier("public", source).as_string(cur),))
    return cur.fetchone()[0]


def _check_position(cur, source, sequence, maximum, *, legacy):
    old_max = (sql.SQL("(SELECT max(id) FROM {})").format(sql.Identifier("public", source))
               if legacy else sql.SQL("0"))
    cur.execute(sql.SQL("""
        SELECT last_value::numeric + is_called::int,
               greatest(0, {},
                        (SELECT last_id FROM public.etl_checkpoint WHERE source=%s),
                        (SELECT max(source_row_id) FROM rank_store.board_inbox WHERE source=%s),
                        (SELECT max(source_row_id) FROM rank_store.capture WHERE source=%s),
                        (SELECT source_row_id FROM rank_store.current_board WHERE source=%s),
                        (SELECT last_row_id FROM rank_store.primary_source WHERE source=%s))
        FROM {}
    """).format(old_max, sequence), (source,) * 5)
    next_id, high = cur.fetchone()
    if not high < next_id <= maximum:
        raise ValueError("unsafe source sequence position")


def check_independent(cur, source, sequence):
    """An allocator must survive removal of any old table, including shared SERIALs."""
    cur.execute("""
        SELECT c.relname, s.seqmax
        FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid
        WHERE c.oid=to_regclass(%s) AND c.relnamespace='rank_store'::regnamespace
          AND s.seqincrement=1 AND s.seqcache=1 AND NOT s.seqcycle
          AND has_sequence_privilege(s.seqrelid, 'SELECT')
          AND has_sequence_privilege(s.seqrelid, 'USAGE,UPDATE')
          AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid='pg_class'::regclass
                          AND d.objid=c.oid AND d.deptype IN ('a','i','e'))
    """, (sequence,))
    row = cur.fetchone()
    if not row:
        raise ValueError("missing or dependent snapshot sequence")
    identity = sql.Identifier("rank_store", row[0])
    if identity.as_string(cur) != sequence:
        raise ValueError("noncanonical snapshot sequence")
    _check_position(cur, source, identity, row[1], legacy=False)
    return sequence


def new_sequence(cur, source):
    """Only a genuinely new source may start with a fresh ID range."""
    cur.execute("""
        SELECT EXISTS (SELECT FROM rank_store.primary_source WHERE source=%s
            UNION ALL SELECT FROM rank_store.capture WHERE source=%s
            UNION ALL SELECT FROM rank_store.board_inbox WHERE source=%s
            UNION ALL SELECT FROM rank_store.current_board WHERE source=%s
            UNION ALL SELECT FROM rank_store.raw_day WHERE source=%s
            UNION ALL SELECT FROM public.etl_checkpoint WHERE source=%s)
    """, (source,) * 6)
    if cur.fetchone()[0]:
        raise ValueError("existing history without registered allocator")
    # Fixed-length name for keys up to PostgreSQL's 63-byte identifier limit.
    name = "board_" + hashlib.sha256(source.encode()).hexdigest()[:40]
    sequence = sql.Identifier("rank_store", name)
    cur.execute(sql.SQL("CREATE SEQUENCE IF NOT EXISTS {} AS bigint").format(sequence))
    return check_independent(cur, source, sequence.as_string(cur))


def check_source(cur, source):
    """Verify rollback shape and sequence head without allocating or repairing IDs."""
    from etl.raw_day import _guard_table

    _guard_table(cur, source)
    target = sql.Identifier("public", source)
    cur.execute("""
        SELECT n.nspname, c.relname, s.seqmax
        FROM pg_sequence s JOIN pg_class c ON c.oid=s.seqrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_attribute a ON a.attrelid=%s::regclass AND a.attname='id'
        LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
        WHERE n.nspname IN ('public','rank_store')
          AND (c.oid=pg_get_serial_sequence(%s,'id')::regclass OR EXISTS (
               SELECT 1 FROM pg_depend dep WHERE dep.classid='pg_attrdef'::regclass
               AND dep.objid=d.oid AND dep.refclassid='pg_class'::regclass AND dep.refobjid=c.oid))
          AND s.seqincrement=1 AND s.seqcache=1 AND NOT s.seqcycle
          AND has_sequence_privilege(s.seqrelid, 'SELECT')
          AND has_sequence_privilege(s.seqrelid, 'USAGE,UPDATE')
          AND (a.attidentity='d' OR pg_get_expr(d.adbin,d.adrelid)=
               format('nextval(%%L::regclass)', c.oid::regclass::text))
    """, (target.as_string(cur), target.as_string(cur)))
    found = cur.fetchone()
    if not found:
        raise ValueError("missing or unsupported source sequence")
    namespace, name, maximum = found
    _check_position(cur, source, sql.Identifier(namespace, name), maximum, legacy=True)
    # A legacy table may use another table's sequence via an exact nextval
    # default. Keep its original allocator. Gaps between local IDs are valid.
    return sql.Identifier(namespace, name).as_string(cur)


def check_registered(cur, source):
    cur.execute("SELECT sequence_name FROM rank_store.primary_source "
                "WHERE active AND source=%s", (source,))
    row = cur.fetchone()
    if row and row[0].startswith('"rank_store".'):
        return check_independent(cur, source, row[0])
    sequence = check_source(cur, source)
    if row and row[0] != sequence:
        raise ValueError("registered sequence differs from legacy default")
    return sequence


def _restore_rows(cur, source, rows, apply):
    """Compare PostgreSQL's exact JSONB text, including arbitrarily precise numbers."""
    target = sql.Identifier("public", source)
    select = sql.SQL("SELECT id,insert_time,data::text FROM {} WHERE id=ANY(%s)").format(target)
    ids = [i for i, _, _ in rows]
    cur.execute(select, (ids,))
    existing = {i: (ts, value) for i, ts, value in cur.fetchall()}
    missing = []
    for i, ts, text in rows:
        if i not in existing:
            missing.append((i, ts, text))
        elif existing[i] != (ts, text):
            raise ValueError("legacy row conflicts with rollback")
    if apply and missing:
        execute_values(cur, sql.SQL("INSERT INTO {} (id,insert_time,data) VALUES %s").format(target),
                       missing)
        cur.execute(select, (ids,))
        if sorted(cur.fetchall()) != sorted(rows):
            raise ValueError("rollback readback mismatch")
    return len(missing)


def rollback(cur, source, since, *, apply=False):
    """One source per transaction. Include unprocessed inbox rows and every sealed day."""
    from etl.history import lock_source
    from etl.raw_day import _bounds, _merge, _staged, read_day

    lock_source(cur, source)
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("rank_writer:" + source,))
    exists = has_legacy_table(cur, source)
    registered = check_registered(cur, source)
    if not exists:
        # Recreate an empty compatibility target only during an explicit rollback.
        if apply:
            cur.execute(sql.SQL("""
                CREATE TABLE {} (id bigint PRIMARY KEY DEFAULT nextval({}::regclass),
                                 data jsonb, insert_time bigint)
            """).format(sql.Identifier("public", source), sql.Literal(registered)))
            exists = True
    if apply:
        cur.execute(sql.SQL("LOCK TABLE ONLY {} IN SHARE ROW EXCLUSIVE MODE NOWAIT")
                    .format(sql.Identifier("public", source)))
    if exists and check_source(cur, source) != registered:
        raise ValueError("rollback target has a different sequence")
    cur.execute("SELECT first_row_id,last_row_id,row_count FROM rank_store.primary_source "
                "WHERE source=%s", (source,))
    boundary = cur.fetchone()
    if not boundary:
        cur.execute("SELECT 1 FROM rank_store.board_inbox WHERE source=%s LIMIT 1", (source,))
        if cur.fetchone():
            raise ValueError("missing primary source boundary")
        return 0
    first, last, count = boundary
    # Check unsealed rows as well as history. Never declare success if the
    # chosen date silently excludes a late write from an earlier UTC day.
    cur.execute("""
        SELECT (to_timestamp(captured_at) AT TIME ZONE 'UTC')::date AS day, count(*)
        FROM (SELECT captured_at, source_row_id FROM rank_store.capture
              WHERE source=%s AND source_row_id BETWEEN %s AND %s
              UNION SELECT captured_at, source_row_id FROM rank_store.board_inbox
              WHERE source=%s AND source_row_id BETWEEN %s AND %s) a GROUP BY day ORDER BY day
    """, (source, first, last, source, first, last))
    days = cur.fetchall()
    if not days or sum(n for _, n in days) != count:
        raise ValueError("incomplete primary source coverage")
    if days[0][0] < since:
        raise ValueError("rollback date excludes primary snapshots")
    restored = 0
    for day, day_count in days:
        start, end = _bounds(day)
        cur.execute("""
            SELECT source_row_id,captured_at,payload_sha256 FROM rank_store.capture
            WHERE source=%s AND source_row_id BETWEEN %s AND %s
              AND captured_at >= %s AND captured_at < %s
        """, (source, first, last, start, end))
        expected = {i: (ts, bytes(digest)) for i, ts, digest in cur.fetchall()}
        cur.execute("SELECT 1 FROM rank_store.raw_day WHERE source=%s AND day_utc=%s", (source, day))
        archived = read_day(cur, source, day) if cur.fetchone() else []
        staged = _staged(cur, source, day)
        rows = [row for row in _merge(archived, staged) if first <= row[0] <= last]
        by_id = {i: (ts, hashlib.sha256(text.encode()).digest()) for i, ts, text in rows}
        if len(rows) != day_count or any(by_id.get(i) != signature for i, signature in expected.items()):
            raise ValueError("missing or changed primary snapshots")
        restored += _restore_rows(cur, source, rows, apply) if exists else len(rows)
    if apply:
        cur.execute("UPDATE rank_store.primary_source SET active=false WHERE source=%s", (source,))
    return restored


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "rollback"))
    parser.add_argument("--source")
    parser.add_argument("--since", type=date.fromisoformat, help="inclusive first UTC date")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "check" and (args.apply or args.since):
        parser.error("check is read-only and takes no date")
    if args.action == "rollback" and (not args.since or args.since > datetime.now(timezone.utc).date()):
        parser.error("rollback requires --since YYYY-MM-DD (UTC, not in the future)")

    from config import PG_HOST, PG_PORT, PG_DB, PG_USER, PG_PASSWORD
    from etl.incremental import get_sources

    source = "schema"
    try:
        with closing(psycopg2.connect(host=PG_HOST, port=PG_PORT, dbname=PG_DB, user=PG_USER,
                                      password=PG_PASSWORD, connect_timeout=10)) as conn:
            conn.set_session(readonly=not args.apply)
            with conn, conn.cursor() as cur:
                check_schema(cur)
                sources = get_sources(cur, include_primary=True)
                cur.execute("SELECT source FROM rank_store.primary_source "
                            "UNION SELECT source FROM rank_store.board_inbox")
                tracked = {row[0] for row in cur.fetchall()}
                if tracked.difference(sources):
                    raise ValueError("missing source registration")
                if args.source and args.source not in sources:
                    raise ValueError("unknown source")
            total = 0
            for source in [args.source] if args.source else sources:
                with conn, conn.cursor() as cur:
                    cur.execute("SET LOCAL statement_timeout='60s'")
                    if args.action == "check":
                        check_registered(cur, source)
                    else:
                        count = rollback(cur, source, args.since, apply=args.apply)
                        total += count
                        print(source, "restored" if args.apply else "would restore", count)
            print(args.action, "ok", "sources", 1 if args.source else len(sources), "rows", total)
            return 0
    except Exception as exc:
        print(source, args.action, "failed", type(exc).__name__,
              str(exc) if type(exc) is ValueError else "", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
