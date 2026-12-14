"""Move active SERIAL allocators into rank_store without changing IDs or deleting data."""
import argparse
from collections import defaultdict
from contextlib import closing

import psycopg2
from psycopg2 import sql

from etl import primary
from etl.history import lock_source


def _plan_sequence(cur, old, sources):
    """Move each sequence once, including sequences shared by multiple sources."""
    cur.execute("""
        SELECT c.oid, c.relname, t.relname, a.attname, d.deptype,
               pg_has_role(c.relowner,'USAGE') AND has_schema_privilege('rank_store','CREATE')
        FROM pg_class c JOIN pg_depend d ON d.classid='pg_class'::regclass
            AND d.objid=c.oid AND d.refclassid='pg_class'::regclass
        JOIN pg_class t ON t.oid=d.refobjid
        JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=d.refobjsubid
        WHERE c.oid=to_regclass(%s) AND c.relkind='S'
          AND c.relnamespace='public'::regnamespace AND t.relnamespace='public'::regnamespace
    """, (old,))
    owners = cur.fetchall()
    if len(owners) != 1:
        raise ValueError("expected one SERIAL owner")
    oid, name, owner, column, kind, allowed = owners[0]
    if owner not in sources or column != 'id' or kind != 'a' or not allowed:
        raise ValueError("unsupported owner or sequence permissions")
    cur.execute("""
        SELECT n.nspname, t.relname, a.attname
        FROM pg_depend d JOIN pg_attrdef ad ON ad.oid=d.objid
        JOIN pg_class t ON t.oid=ad.adrelid JOIN pg_namespace n ON n.oid=t.relnamespace
        JOIN pg_attribute a ON a.attrelid=ad.adrelid AND a.attnum=ad.adnum
        WHERE d.classid='pg_attrdef'::regclass AND d.refclassid='pg_class'::regclass
          AND d.refobjid=%s
    """, (oid,))
    if set(cur.fetchall()) != {("public", source, "id") for source in sources}:
        raise ValueError("sequence shared with a non-migrating column")
    new = sql.Identifier("rank_store", name).as_string(cur)
    cur.execute("SELECT to_regclass(%s)", (new,))
    if cur.fetchone()[0]:
        raise ValueError("destination sequence name in use")
    return oid, name, new


def detach(cur, *, apply=False):
    """Caller commits the entire set or rolls it back. Never call nextval/setval."""
    if cur.connection.autocommit:
        raise ValueError("allocator migration requires a transaction")
    cur.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='15s'")
    primary.check_schema(cur)
    if apply:
        cur.execute("SELECT pg_try_advisory_xact_lock(hashtext('rank_store.detach'), 1)")
        if not cur.fetchone()[0]:
            raise ValueError("another allocator migration is running")
    cur.execute("SELECT source, sequence_name FROM rank_store.primary_source "
                "WHERE active ORDER BY source")
    groups = defaultdict(list)
    for source, old in cur.fetchall():
        if old.startswith('"rank_store".'):
            primary.check_independent(cur, source, old)
            continue
        if apply:
            lock_source(cur, source)
            cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                        ("rank_writer:" + source,))
        if primary.check_registered(cur, source) != old:
            raise ValueError("source registration changed")
        cur.execute("""
            SELECT 1 FROM rank_store.primary_source p
            JOIN public.etl_checkpoint k ON k.source=p.source AND k.last_id=p.last_row_id
            JOIN rank_store.history_cursor h ON h.source=p.source AND h.source_row_id=k.last_id
            JOIN rank_store.current_board b ON b.source=p.source
            JOIN rank_store.board_inbox i ON i.source=b.source AND i.source_row_id=b.source_row_id
                AND i.captured_at=b.captured_at AND i.payload=b.payload
            WHERE p.source=%s AND p.active AND p.sequence_name=%s
        """, (source, old))
        if not cur.fetchone():
            raise ValueError("unprocessed captures or missing fallback for " + source)
        groups[old].append(source)
    plans = [_plan_sequence(cur, old, names) + (old, names) for old, names in groups.items()]
    if apply:
        for oid, name, new, old, names in plans:
            seq = sql.Identifier("public", name)
            cur.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY NONE").format(seq))
            cur.execute(sql.SQL("ALTER SEQUENCE {} SET SCHEMA rank_store").format(seq))
            cur.execute("UPDATE rank_store.primary_source SET sequence_name=%s "
                        "WHERE active AND source=ANY(%s) AND sequence_name=%s "
                        "AND to_regclass(%s)::oid=%s", (new, names, old, new, oid))
            if cur.rowcount != len(names):
                raise ValueError("allocator registration changed")
            for source in names:
                primary.check_independent(cur, source, new)
                if primary.check_source(cur, source) != new:
                    raise ValueError("legacy default did not follow allocator")
    return len(plans), sum(map(len, groups.values()))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    from config import PG_HOST, PG_PORT, PG_DB, PG_USER, PG_PASSWORD
    with closing(psycopg2.connect(host=PG_HOST, port=PG_PORT, dbname=PG_DB, user=PG_USER,
                                  password=PG_PASSWORD, connect_timeout=8)) as conn:
        conn.set_session(readonly=not args.apply)
        with conn, conn.cursor() as cur:
            sequences, sources = detach(cur, apply=args.apply)
    print("moved" if args.apply else "would move", sequences, "sequences for", sources, "sources")


if __name__ == "__main__":
    main()
