"""Bounded maintenance for one source. Preview by default, separate from the crawler."""
import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
import time

import psycopg2
from psycopg2 import sql

from config import PG_DB, PG_HOST, PG_PASSWORD, PG_PORT, PG_USER
from etl import raw_day
from etl.history import lock_source

NAMESPACE = "hotday-retention-v1"
PRINCIPAL = "hotday-retention"
MAX_PROOF_AGE = 86400


def _scope(args):
    if not re.fullmatch(r"[a-z0-9_]{1,63}", args.source):
        raise ValueError("invalid source")
    if not 0 <= (args.end - args.start).days < 31:
        raise ValueError("choose 1 to 31 consecutive UTC dates")
    if not 7 <= args.retain_days <= 36500:
        raise ValueError("retain at least seven complete UTC days")
    return dict(source=args.source, start=str(args.start), end=str(args.end),
                retain_days=args.retain_days)


def _identity(cur):
    cur.execute("SELECT system_identifier::text, current_database() FROM pg_control_system()")
    return cur.fetchone()


def _now(cur):
    cur.execute("SELECT floor(extract(epoch FROM clock_timestamp()))::bigint")
    return cur.fetchone()[0]


def _window(args, now):
    today = datetime.fromtimestamp(now, timezone.utc).date()
    if args.end >= today - timedelta(days=args.retain_days):
        raise ValueError("selected range overlaps retention window")


def _reference(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,159}", value)


def prove(conn, args):
    """On a separate pg_dump restore, rebuild the exact archive digest from recovered data."""
    scope = _scope(args)
    if not (_reference(args.backup_id) and _reference(args.consumer_review)
            and re.fullmatch("[1-9][0-9]{0,19}", args.target_cluster)
            and args.target_database.strip()):
        raise ValueError("invalid backup, review or target reference")
    conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
    with conn, conn.cursor() as cur:
        cur.execute("SET LOCAL statement_timeout = '5s'")
        cluster, _ = _identity(cur)
        if cluster == args.target_cluster:
            raise ValueError("use a restore on an independent PostgreSQL cluster")
        issued = _now(cur)
        _window(args, issued)
        cur.execute("SELECT to_regclass('rank_store.raw_day') IS NOT NULL")
        archived = cur.fetchone()[0]
        coverage = {}
        for offset in range((args.end - args.start).days + 1):
            day = args.start + timedelta(days=offset)
            live = raw_day._live(cur, args.source, day)
            # Old backups may predate rank_store. Newer ones can contain
            # just a previously compacted archive and late arrivals.
            old = raw_day._load(cur, args.source, day)[1] if archived else []
            rows = raw_day._merge(old, live)
            if not rows:
                continue
            if len(rows) > raw_day.MAX_ROWS:
                raise ValueError("too many recovered rows")
            digest = sha256(raw_day._encode(args.source, day, rows)).hexdigest()
            coverage[str(day)] = [len(rows), digest]
    if not coverage:
        raise ValueError("no recoverable snapshots in backup")
    return dict(format=NAMESPACE, scope=scope, issued_at=issued, backup_id=args.backup_id,
                restored_cluster=cluster, target_cluster=args.target_cluster,
                target_database=args.target_database, consumer_review=args.consumer_review,
                coverage=coverage)


def _read_signed(args):
    if not args.proof and not args.allowed_signers and not args.apply:
        return None
    if not args.proof or not args.allowed_signers:
        raise ValueError("signed proof and trusted allowed_signers are both required")
    with args.proof.open("rb") as fp:
        data = fp.read(65537)
    if len(data) > 65536:
        raise ValueError("proof too large")
    # Verify the same bytes that will be parsed. Only the backup authority
    # holds the private key. No application secret or env toggle can sign.
    subprocess.run(["ssh-keygen", "-Y", "verify", "-I", PRINCIPAL, "-n", NAMESPACE,
                    "-f", str(args.allowed_signers), "-s", str(args.proof) + ".sig"],
                   input=data, capture_output=True, timeout=5, check=True)
    proof = json.loads(data)
    if (not isinstance(proof, dict) or proof.get("format") != NAMESPACE
            or proof.get("scope") != _scope(args)
            or not _reference(proof.get("backup_id"))
            or not _reference(proof.get("consumer_review"))
            or type(proof.get("issued_at")) is not int
            or not isinstance(proof.get("coverage"), dict)
            or not isinstance(proof.get("restored_cluster"), str)
            or not re.fullmatch("[1-9][0-9]{0,19}", proof["restored_cluster"])):
        raise ValueError("invalid proof or different policy")
    return proof


def _check_time(cur, args, proof):
    now = _now(cur)
    _window(args, now)
    if proof is not None and not 0 <= now - proof["issued_at"] < MAX_PROOF_AGE:
        raise ValueError("expired or future proof")


def _candidates(conn, args, proof):
    with conn, conn.cursor() as cur:
        cur.execute("SET LOCAL statement_timeout = '5s'")
        _check_time(cur, args, proof)
        if proof is not None:
            cluster, database = _identity(cur)
            if (proof.get("target_cluster") != cluster or proof.get("target_database") != database
                    or proof["restored_cluster"] == cluster):
                raise ValueError("wrong target or same-cluster restore")
        # Start from live rows, so a repeated limited invocation advances
        # past committed days and still sees an unsealed late arrival.
        cur.execute(sql.SQL("""
            SELECT DISTINCT (to_timestamp(insert_time) AT TIME ZONE 'UTC')::date AS day
            FROM {} WHERE insert_time >= %s AND insert_time < %s ORDER BY day LIMIT %s
        """).format(sql.Identifier("public", args.source)),
                    (raw_day._bounds(args.start)[0], raw_day._bounds(args.end)[1], args.max_days))
        return [row[0] for row in cur.fetchall()]


def _check_backup(cur, args, day, proof):
    lock_source(cur, args.source)
    query = ("SELECT row_count,checksum FROM rank_store.raw_day "
             "WHERE source=%s AND day_utc=%s AND verified_at IS NOT NULL")
    cur.execute(query + (" FOR SHARE NOWAIT" if args.apply else ""), (args.source, day))
    info = cur.fetchone()
    if not info or proof["coverage"].get(str(day)) != list(info):
        raise ValueError("restored backup does not cover this exact archive")
    # compact_day re-reads and decompresses the locked archive and checks
    # its computed digest, every still-live row, ETL history and both heads.


def run(conn, args):
    _scope(args)
    if not (1 <= args.max_days <= 12 and 0 <= args.pause_ms <= 10000
            and 1 <= args.max_seconds <= 120):
        raise ValueError("invalid maintenance limits")
    proof = _read_signed(args)
    conn.set_session(readonly=not args.apply)
    deadline = time.monotonic() + args.max_seconds
    days = _candidates(conn, args, proof)
    label = "applied" if args.apply else ("preview" if proof else "preview-without-proof")
    total = 0
    for index, day in enumerate(days):
        if index:
            time.sleep(min(args.pause_ms / 1000, max(0, deadline - time.monotonic())))
        if time.monotonic() >= deadline:
            print(args.source, "time limit reached", flush=True)
            break
        print(args.source, day, "checking", flush=True)
        with conn, conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '5s'")
            cur.execute("SET LOCAL idle_in_transaction_session_timeout = '10s'")
            if proof is not None:
                _check_time(cur, args, proof)
                _check_backup(cur, args, day, proof)
            n = raw_day.compact_day(cur, args.source, day, apply=args.apply)
            # A timeout or expiry here rolls back the entire day, including DELETE.
            _check_time(cur, args, proof)
            if time.monotonic() >= deadline:
                raise TimeoutError("day exceeded maintenance budget")
        print(args.source, day, label, n, flush=True)
        total += n
    print(args.source, label, "total", total, flush=True)
    return total


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    generate = actions.add_parser("prove", allow_abbrev=False, help="read an independent restore")
    maintain = actions.add_parser("run", allow_abbrev=False, help="preview or apply a limited batch")
    for action in (generate, maintain):
        action.add_argument("--source", required=True)
        action.add_argument("--start", type=date.fromisoformat, required=True, help="inclusive UTC day")
        action.add_argument("--end", type=date.fromisoformat, required=True, help="inclusive UTC day")
        action.add_argument("--retain-days", type=int, required=True)
    for name in ("backup-id", "consumer-review", "target-cluster", "target-database"):
        generate.add_argument("--" + name, required=True)
    maintain.add_argument("--proof", type=Path, help="manifest with adjoining .sig file")
    maintain.add_argument("--allowed-signers", type=Path)
    maintain.add_argument("--max-days", type=int, default=1)
    maintain.add_argument("--pause-ms", type=int, default=250)
    maintain.add_argument("--max-seconds", type=int, default=20)
    maintain.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        _scope(args)
        if args.action == "run" and args.apply and not (args.proof and args.allowed_signers):
            parser.error("--apply requires --proof and --allowed-signers")
        with closing(psycopg2.connect(host=PG_HOST, port=PG_PORT, dbname=PG_DB, user=PG_USER,
                                      password=PG_PASSWORD, connect_timeout=5)) as conn:
            if args.action == "prove":
                print(json.dumps(prove(conn, args), sort_keys=True, indent=2))
            else:
                run(conn, args)
    except Exception as exc:
        # Never print database details, payloads, signature output or credentials.
        print(args.source, "stopped", type(exc).__name__,
              str(exc) if type(exc) is ValueError else "", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
