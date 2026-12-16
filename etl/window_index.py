"""Preview a weekly 30-day halfvec HNSW rotation. Use --apply to change anything."""
import argparse
from contextlib import closing
import json
import re
import sys
from typing import NamedTuple
from uuid import uuid4

import psycopg2
from psycopg2 import sql

from etl.capacity import mount_usage


DAY = 86400
WINDOW = 30 * DAY
PREFIX = "idx_hot_topic_window_"
LOCK = "hashtext('rank_store.window_index'), 1"


class Window(NamedTuple):
    name: str
    cutoff: int
    active: bool
    oid: int
    activated: bool


def _name(cutoff):
    if type(cutoff) is not int or not 0 < cutoff < 2 ** 63:
        raise ValueError("expected a positive bigint epoch in seconds")
    return PREFIX + str(cutoff)


def _required(cur):
    cur.execute("SELECT floor(extract(epoch FROM clock_timestamp()))::bigint")
    return cur.fetchone()[0] - WINDOW


def _preflight(cur):
    cur.execute("""
        SELECT extversion FROM pg_extension
        WHERE extname = 'vector' AND extnamespace = 'public'::regnamespace
    """)
    row = cur.fetchone()
    if (not row or not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", row[0])
            or tuple(map(int, row[0].split("."))) < (0, 8, 0)):
        raise ValueError("requires pgvector >= 0.8.0 in public")
    cur.execute("""
        SELECT count(*) FROM pg_attribute
        WHERE attrelid = 'public.hot_topic'::regclass AND NOT attisdropped AND
          ((attname = 'embedding' AND atttypid = 'public.vector'::regtype AND atttypmod = 1536)
           OR (attname = 'last_seen' AND atttypid = 'bigint'::regtype))
    """)
    if cur.fetchone()[0] != 2:
        raise ValueError("expected hot_topic.embedding vector(1536) and last_seen bigint")
    cur.execute("SELECT to_regclass('rank_store.window_index') IS NOT NULL")
    return cur.fetchone()[0]


def _registry(cur):
    # The most recently deactivated window is reserved for rollback, even if a
    # previous invocation switched back to a smaller cutoff.
    cur.execute("""
        SELECT index_name, cutoff, active, index_oid, last_activated_at IS NOT NULL
        FROM rank_store.window_index
        ORDER BY active DESC, last_activated_at DESC NULLS LAST, cutoff DESC
    """)
    rows = [Window(*row) for row in cur.fetchall()]
    if any(row.name != _name(row.cutoff) for row in rows) or sum(r.active for r in rows) > 1:
        raise ValueError("unexpected window registry")
    return rows


def _verify(cur, cutoff, oid=None, *, alias=None):
    """Validate the actual public relation, including its OID when already managed."""
    cur.execute("""
        SELECT i.indexrelid, pg_get_expr(i.indpred, i.indrelid)
        FROM pg_class c JOIN pg_index i ON c.oid = i.indexrelid
        JOIN pg_am am ON am.oid = c.relam
        JOIN pg_opclass op ON op.oid = i.indclass[0]
        WHERE c.relnamespace = 'public'::regnamespace AND c.relname = %s
          AND i.indrelid = 'public.hot_topic'::regclass
          AND i.indisvalid AND i.indisready AND i.indislive
          AND i.indnatts = 1 AND i.indkey[0] = 0 AND am.amname = 'hnsw'
          AND op.opcnamespace = 'public'::regnamespace AND op.opcname = 'halfvec_cosine_ops'
          AND pg_get_expr(i.indexprs, i.indrelid) = '(embedding)::halfvec(1536)'
    """, (alias or _name(cutoff),))
    row = cur.fetchone()
    # PostgreSQL prints a typed constant once the epoch no longer fits in int4.
    literal = str(cutoff) if cutoff < 2 ** 31 else f"'{cutoff}'::bigint"
    if not row or (oid is not None and row[0] != oid) or row[1] != (
            f"((embedding IS NOT NULL) AND (last_seen >= {literal}))"):
        raise ValueError("window index missing, replaced, invalid or mismatched")
    return row[0]


def _coverage(cur, cutoff):
    required = _required(cur)
    if cutoff > required:
        raise ValueError("window omits part of the last 30 days")
    cur.execute("""
        SELECT EXISTS (
            SELECT 1 FROM public.hot_topic
            WHERE last_seen >= %s AND embedding IS NOT NULL
              AND public.l2_norm(embedding::halfvec(1536)) > 0
        )
    """, (required,))
    if not cur.fetchone()[0]:
        raise ValueError("no cosine-searchable topics in the last 30 days")
    return {"required_since": required}


def _build(cur, cutoff):
    # A name collision must fail. Never adopt an index left by another tool or
    # by an interrupted concurrent build, even when its name looks familiar.
    cur.execute("SET statement_timeout = '2h'")
    cur.execute(sql.SQL("""
        CREATE INDEX CONCURRENTLY {} ON public.hot_topic USING hnsw
            ((embedding::halfvec(1536)) halfvec_cosine_ops)
            WITH (m = 16, ef_construction = 64)
            WHERE embedding IS NOT NULL AND last_seen >= {}
    """).format(sql.Identifier(_name(cutoff)), sql.Literal(cutoff)))
    cur.execute("SET statement_timeout = '30s'")


def _register(cur, cutoff):
    with cur.connection:
        cur.execute("LOCK TABLE public.hot_topic IN SHARE UPDATE EXCLUSIVE MODE")
        oid = _verify(cur, cutoff)
        cur.execute("""
            INSERT INTO rank_store.window_index (index_name, cutoff, index_oid)
            VALUES (%s, %s, %s)
        """, (_name(cutoff), cutoff, oid))
    return Window(_name(cutoff), cutoff, False, oid, False)


def _activate(cur, target):
    # psycopg2 2.9 opens an explicit transaction here despite autocommit.
    # Readers see either the old row or the new row, never an empty interval.
    with cur.connection:
        cur.execute("LOCK TABLE public.hot_topic IN SHARE UPDATE EXCLUSIVE MODE")
        _verify(cur, target.cutoff, target.oid)
        coverage = _coverage(cur, target.cutoff)
        cur.execute("UPDATE rank_store.window_index SET active = false WHERE active")
        cur.execute("""
            UPDATE rank_store.window_index SET active = true, last_activated_at = clock_timestamp()
            WHERE index_name = %s AND index_oid = %s AND cutoff = %s
        """, (target.name, target.oid, target.cutoff))
        if cur.rowcount != 1:
            raise ValueError("window registry changed during activation")
    return coverage


def _retire(cur, windows, target, apply):
    if (not target or len(windows) < 3 or not windows[0].active
            or not windows[1].activated or target in windows[:2]
            or target.cutoff >= windows[0].cutoff):
        raise ValueError("retirement requires an older managed window and a retained rollback")
    for window in (*windows[:2], target):
        _verify(cur, window.cutoff, window.oid)
        if window.cutoff > _required(cur):
            raise ValueError("window omits part of the last 30 days")
    if apply:
        # Concurrent DROP is name-based and cannot share a transaction with
        # verification. Rename to a private one-use name, then recheck the OID
        # under the rename lock. A last-moment replacement rolls back the rename.
        alias = "idx_hot_topic_retiring_" + uuid4().hex
        with cur.connection:
            cur.execute("LOCK TABLE rank_store.window_index IN SHARE ROW EXCLUSIVE MODE")
            current = _registry(cur)
            if current[:2] != windows[:2] or target not in current:
                raise ValueError("window registry changed before retirement")
            cur.execute(sql.SQL("ALTER INDEX {} RENAME TO {}").format(
                sql.Identifier("public", target.name), sql.Identifier(alias)))
            _verify(cur, target.cutoff, target.oid, alias=alias)
        cur.execute(sql.SQL("DROP INDEX CONCURRENTLY {}").format(sql.Identifier("public", alias)))
        cur.execute("""
            DELETE FROM rank_store.window_index
            WHERE index_name = %s AND cutoff = %s AND index_oid = %s AND NOT active
        """, (target.name, target.cutoff, target.oid))
        if cur.rowcount != 1:
            raise ValueError("window registry changed during retirement")
    return {"action": "retire", "index_name": target.name, "cutoff": target.cutoff}


def _rotate(cur, apply, activate, retire, build_only, *, scheduled_cutoff=None):
    installed = _preflight(cur)
    if not installed and (apply or activate is not None or retire is not None):
        raise ValueError("apply etl/window_index.sql first")
    windows = _registry(cur) if installed else []
    cutoff = retire if retire is not None else activate
    if cutoff is None:
        cutoff = scheduled_cutoff if scheduled_cutoff is not None else _required(cur) // DAY * DAY
    name = _name(cutoff)
    existing = next((w for w in windows if w.cutoff == cutoff), None)
    if retire is not None:
        return _retire(cur, windows, existing, apply)
    if activate is not None and not existing:
        raise ValueError("only registered windows can be activated explicitly")
    if existing:
        _verify(cur, cutoff, existing.oid)
        action = "current" if existing.active else ("staged" if build_only else "activate")
    else:
        cur.execute("SELECT to_regclass(%s)", ("public." + name,))
        if cur.fetchone()[0] is not None:
            raise ValueError("unmanaged name collision, inspect before retrying")
        action = "build" if build_only else "build-and-activate"
    coverage = _coverage(cur, cutoff)
    if apply and action != "current":
        if not existing:
            _build(cur, cutoff)
            existing = _register(cur, cutoff)
        if not build_only:
            coverage = _activate(cur, existing)
    return dict(action=action, index_name=name, cutoff=cutoff,
                migration_required=not installed, **coverage)


def _headroom(cur, db_mount, min_free_gib):
    if db_mount is None and min_free_gib is None:
        return {}
    if db_mount is None or type(min_free_gib) is not int or min_free_gib <= 0:
        raise ValueError("supply --db-mount and a positive --min-free-gib together")
    cur.execute("SELECT inet_server_addr() IS NULL")
    if not cur.fetchone()[0]:
        raise ValueError("a disk guard requires a local PostgreSQL Unix socket")
    free = mount_usage(db_mount)[-1]
    if free < min_free_gib * 2 ** 30:
        raise ValueError("insufficient space on the specified mount")
    return {"free_bytes": free}


def run(conn, *, apply=False, activate=None, retire=None, build_only=False,
        db_mount=None, min_free_gib=None):
    """Use an idle, dedicated, direct connection. Session lock spans concurrent DDL."""
    if sum((activate is not None, retire is not None, build_only)) > 1:
        raise ValueError("choose one window action")
    conn.set_session(autocommit=True, readonly=not apply)
    with conn.cursor() as cur:
        cur.execute("SET search_path = pg_catalog, public, pg_temp")
        cur.execute("SET lock_timeout = '3s'")
        cur.execute("SET statement_timeout = '30s'")
        if apply:
            cur.execute(f"SELECT pg_try_advisory_lock({LOCK})")
            if not cur.fetchone()[0]:
                return {"status": "busy"}
        try:
            disk = _headroom(cur, db_mount, min_free_gib)
            result = _rotate(cur, apply, activate, retire, build_only)
            return {"status": "applied" if apply else "preview", **disk, **result}
        finally:
            if apply and not conn.closed:
                cur.execute(f"SELECT pg_advisory_unlock({LOCK})")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="perform the requested change")
    mode.add_argument("--dry-run", action="store_true", help="read-only preview (default)")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--build-only", action="store_true", help="register an inactive candidate")
    action.add_argument("--activate", type=int, metavar="CUTOFF", help="switch to a managed window")
    action.add_argument("--retire", type=int, metavar="CUTOFF", help="retire one older managed index")
    parser.add_argument("--db-mount", help="verified local database filesystem mount")
    parser.add_argument("--min-free-gib", type=int, help="refuse to proceed below this free space")
    args = parser.parse_args(argv)
    from config import PG_HOST, PG_PORT, PG_DB, PG_USER, PG_PASSWORD

    try:
        with closing(psycopg2.connect(host=PG_HOST, port=PG_PORT, dbname=PG_DB, user=PG_USER,
                                      password=PG_PASSWORD, connect_timeout=5)) as conn:
            result = run(conn, apply=args.apply, activate=args.activate, retire=args.retire,
                         build_only=args.build_only, db_mount=args.db_mount,
                         min_free_gib=args.min_free_gib)
    except (ValueError, OSError, psycopg2.Error) as exc:
        # Keep driver errors and connection details out of scheduler logs.
        print("window rotation stopped", str(exc) if type(exc) is ValueError else
              (getattr(exc, "pgcode", None) or type(exc).__name__), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
