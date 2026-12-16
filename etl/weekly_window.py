"""Rotate the recent HNSW once per UTC Sunday, retaining the last active fallback."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import psycopg2

from etl import window_index as wi


def _cutoff(required):
    # Align missed timer runs to the same Sunday. Never build once per retry day.
    today = datetime.fromtimestamp(required + wi.WINDOW, timezone.utc)
    return (required // wi.DAY - (today.weekday() + 1) % 7) * wi.DAY


def _check_host(cur, cluster_id, database, data_dir, db_mount, min_free_gib):
    """A pinned local Docker cluster can expose TCP instead of a Unix socket."""
    if not cluster_id or not database or min_free_gib <= 0:
        raise ValueError("missing database identity or disk threshold")
    cur.execute("""
        SELECT system_identifier::text, current_database(), pg_is_in_recovery(),
               d.dattablespace = (SELECT oid FROM pg_tablespace WHERE spcname='pg_default')
        FROM pg_control_system(), pg_database d WHERE d.datname = current_database()
    """)
    if cur.fetchone() != (str(cluster_id), database, False, True):
        raise ValueError("wrong database, cluster, tablespace or standby")
    cur.execute("SET default_tablespace = 'pg_default'")
    directory = Path(data_dir)
    if not directory.is_absolute() or not directory.is_dir():
        raise ValueError("missing local database directory")
    _, _, device, _, free = wi.mount_usage(db_mount)
    if str(directory.stat().st_dev) != device or free < min_free_gib * 2 ** 30:
        raise ValueError("database mount mismatch or insufficient space")
    return free


def _probe(cur, target):
    """Only run a small cosine lookup after confirming the candidate is the scan path."""
    wi._verify(cur, target.cutoff, target.oid)
    query = """
        SELECT 1 FROM public.hot_topic
        WHERE embedding IS NOT NULL AND last_seen >= %s
        ORDER BY embedding::halfvec(1536) <=> array_fill(0.01, ARRAY[1536])::halfvec(1536)
        LIMIT 1
    """
    with cur.connection:
        cur.execute("SET LOCAL enable_seqscan = off; SET LOCAL enable_sort = off")
        cur.execute("EXPLAIN (FORMAT JSON, COSTS OFF) " + query, (target.cutoff,))
        plan = cur.fetchone()[0][0]["Plan"]
        if not any(node.get("Index Name") == target.name for node in plan.get("Plans", [])):
            raise ValueError("candidate not selected for cosine probe")
        cur.execute(query, (target.cutoff,))
        if not cur.fetchone():
            raise ValueError("candidate returned no searchable vector")


def _weekly(cur, apply):
    if not wi._preflight(cur):
        raise ValueError("install etl/window_index.sql first")
    windows = wi._registry(cur)
    required = wi._required(cur)
    scheduled = _cutoff(required)
    if windows and not windows[0].active:
        raise ValueError("no active index, inspect staged candidates")
    cur.execute("""
        SELECT c.oid FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'i'
          AND c.relname ~ '^idx_hot_topic_(window_[0-9]+|retiring_[a-f0-9]+)$'
    """)
    if {row[0] for row in cur.fetchall()} != {w.oid for w in windows}:
        raise ValueError("unmanaged or interrupted index, inspect before rotating")
    for w in windows:
        wi._verify(cur, w.cutoff, w.oid)
        if w.cutoff > required or not w.activated:
            raise ValueError("inspect insufficient coverage or staged window before rotating")
    # An existing, newer manual activation also covers this week's window.
    target = max(scheduled, windows[0].cutoff) if windows else scheduled
    result = wi._rotate(cur, apply, None, None, apply, scheduled_cutoff=target)
    if not apply:
        keep = 1 if result["action"] != "current" else 2
        result["would_retire"] = [w.name for w in windows[keep:] if w.cutoff < target]
        return result
    candidate = next((w for w in wi._registry(cur) if w.cutoff == target), None)
    if candidate is None:
        raise ValueError("missing candidate")
    _probe(cur, candidate)
    if not candidate.active:
        result.update(wi._activate(cur, candidate), action="build-and-activate")
    current = wi._registry(cur)
    if not current or not current[0].active or current[0].cutoff != target:
        raise ValueError("unexpected active window after rotation")
    wi._verify(cur, target, current[0].oid)
    wi._coverage(cur, target)
    retired = []
    for old in reversed(current[2:]):
        if old.cutoff < target:
            wi._retire(cur, wi._registry(cur), old, True)
            retired.append(old.name)
    result["retired"] = retired
    result["retained"] = [w.name for w in wi._registry(cur)]
    return result


def run(conn, *, apply=False, **host):
    conn.set_session(autocommit=True, readonly=not apply)
    with conn.cursor() as cur:
        cur.execute("SET search_path = pg_catalog, public, pg_temp")
        cur.execute("SET lock_timeout = '3s'")
        cur.execute("SET statement_timeout = '30s'")
        cur.execute("SET max_parallel_maintenance_workers = 0")
        cur.execute("SET maintenance_work_mem = '256MB'")
        if apply:
            cur.execute(f"SELECT pg_try_advisory_lock({wi.LOCK})")
            if not cur.fetchone()[0]:
                raise ValueError("window management is busy")
        try:
            free = _check_host(cur, **host)
            return dict(status="applied" if apply else "preview", free_bytes=free,
                        **_weekly(cur, apply))
        finally:
            if apply and not conn.closed:
                cur.execute(f"SELECT pg_advisory_unlock({wi.LOCK})")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--cluster-id", required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--db-mount", required=True)
    parser.add_argument("--min-free-gib", type=int, required=True)
    args = parser.parse_args(argv)
    from config import PG_HOST, PG_PORT, PG_DB, PG_USER, PG_PASSWORD
    try:
        with closing(psycopg2.connect(host=PG_HOST, port=PG_PORT, dbname=PG_DB,
                                      user=PG_USER, password=PG_PASSWORD, connect_timeout=5,
                                      application_name="hottoday-weekly-window")) as conn:
            result = run(conn, **vars(args))
    except (ValueError, OSError, psycopg2.Error) as exc:
        print("weekly rotation stopped", str(exc) if type(exc) is ValueError else
              (getattr(exc, "pgcode", None) or type(exc).__name__), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
