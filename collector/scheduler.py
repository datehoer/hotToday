"""Schedule private feeds and any custom-frequency boards; preserve hourly ETL."""

import argparse
import logging
import time
from datetime import timedelta

from . import db, jobs, registry


def _defer_rejected_feed(cur, key, interval):
    """Delay automatic refreshes after consecutive failures of the feed itself."""
    if interval >= 21600:
        return False
    cur.execute(
        """SELECT finished_at,
                  CASE WHEN state='failed' AND stats #>> '{errors,0,stage}'='index'
                       THEN stats #>> '{errors,0,reason}' END AS reason
           FROM content.collection_run
           WHERE source=%s AND url='' AND state IN ('failed','ok')
           ORDER BY id DESC LIMIT %s""",
        (key, 6 if key == "indianexpress" else 3),
    )
    recent = cur.fetchall()
    if len(recent) < 3:
        return False
    reasons = [r["reason"] for r in recent]
    denied = {"http_403", "challenge", "access_denied"}
    if key == "indianexpress" and len(reasons) == 6 and set(reasons) <= denied:
        factor = 12
    elif set(reasons[:3]) <= denied | {"http_404"}:
        factor = 4
    elif key == "dawn" and set(reasons[:3]) <= {"http_504", "scraper_http_504"}:
        factor = 2
    else:
        return False
    # Base the next attempt on the failed run, never on the time of this tick.
    last = max((r["finished_at"] for r in recent[:3] if r["finished_at"]), default=None)
    if not last:
        return False
    retry = last + timedelta(seconds=min(interval * factor, 21600))
    cur.execute(
        "UPDATE content.source SET next_due=%s WHERE source=%s AND %s>now()",
        (retry, key, retry),
    )
    return cur.rowcount == 1


def tick():
    with db.transaction() as cur:
        cur.execute("""SELECT source,interval_override FROM content.source WHERE next_due<=now()
                    AND (config->>'enabled')::boolean
                    AND (NOT (config->>'public_board')::boolean OR interval_override IS NOT NULL)
                    ORDER BY source FOR UPDATE SKIP LOCKED""")
        due = []
        for result in cur.fetchall():
            key = result["source"]
            spec = registry.catalog().get(key)
            override = result["interval_override"]
            if not spec or not spec["enabled"] or (spec["public_board"] and not override):
                continue
            interval = override or spec["interval_seconds"]
            if not override and not spec["public_board"] and _defer_rejected_feed(cur, key, interval):
                continue
            job = jobs.submit(
                cur,
                sources=[key],
                max_age_seconds=max(60, interval - 60),
                priority="low",
                trigger="scheduled",
            )
            due.append(job)
            cur.execute(
                "UPDATE content.source SET next_due=now()+%s*interval '1 second' WHERE source=%s",
                (interval, key),
            )
    # A problem in optional public-copy checks must never roll back normal feed scheduling.
    if registry.catalog().get("nature_research", {}).get("enabled"):
        from . import nature_backfill

        with db.transaction() as cur:
            due.extend(nature_backfill.schedule(cur))
    return due


def queued_round(keys, timeout=2400):
    """Feed existing ops.round and ETL from queued board tasks in place of a second crawl."""
    with db.transaction() as cur:
        db.sync_sources(cur, registry.catalog())
        cur.execute(
            "SELECT source,interval_override FROM content.source WHERE interval_override IS NOT NULL"
        )
        custom = {r["source"]: r["interval_override"] for r in cur.fetchall()}
        groups = {}
        for key in keys:
            groups.setdefault(custom.get(key, 900), []).append(key)
        ids = [
            jobs.submit(cur, sources=group, trigger="hourly", max_age_seconds=age)
            for age, group in groups.items()
        ]
    deadline = time.monotonic() + timeout
    while ids:
        with db.transaction() as cur:
            runs = [run for job in ids for run in jobs.describe(cur, job)["runs"]]
        results = {}
        for run in runs:
            if run["state"] not in ("ok", "failed") and time.monotonic() < deadline:
                continue
            stats = run["stats"]
            ok = run["state"] == "ok"
            error = next(iter(stats.get("errors", [])), {}).get("reason", "queue_timeout")
            ms = (
                (run["finished_at"] - run["started_at"]).total_seconds() * 1000
                if run["finished_at"] and run["started_at"]
                else 0
            )
            results[run["source"]] = (
                "ok" if ok else "error",
                stats.get("board_items"),
                None if ok else error,
                int(ms),
            )
        if len(results) == len(keys):
            return results
        time.sleep(2)
    return {}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--once", action="store_true")
    args = cli.parse_args()
    with db.transaction() as cur:
        db.sync_sources(cur, registry.catalog())
    while True:
        try:
            tick()
        except Exception as error:
            if args.once:
                raise
            logging.getLogger(__name__).error("Cannot schedule collections: %s", type(error).__name__)
        if args.once:
            return
        time.sleep(30)


if __name__ == "__main__":
    main()
