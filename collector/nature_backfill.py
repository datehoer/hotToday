"""Preview or queue a bounded page of historical Nature Research articles."""

import argparse
import json
from datetime import UTC, date, datetime, timedelta

from psycopg2.extras import Json

from . import db, europe_pmc, jobs, nature


DAYS = (3, 7, 14, 30, 90, 180, 365)
DONE = {"complete", "noncommercial_only", "retracted"}


def next_review(published, now):
    for days in DAYS:
        day = published + timedelta(days=days)
        if day > now.date():
            return datetime.combine(day, datetime.min.time(), UTC)


def retry_europe(cur, doi, evidence, now, due):
    # A successful PMID lookup does not complete a failed preprint search.
    checks = evidence.get("checks", {})
    failures = {checks.get("Europe PMC"), checks.get("Europe PMC discovery")}
    if not failures.intersection(europe_pmc.TRANSIENT | {"http_429", "epmc_cooldown"}):
        return due
    cur.execute("SELECT evidence FROM content.nature_review WHERE doi=%s", (doi,))
    last = cur.fetchone()
    count = last["evidence"].get("epmc_failures", 0) if last else 0
    evidence["epmc_failures"] = min(count + 1, 4)
    delays = (30, 120, 360)
    if count < len(delays):
        retry = now + timedelta(minutes=delays[count])
        due = min(due, retry) if due else retry
    if due and evidence.get("epmc_retry_after"):
        due = max(due, now + timedelta(seconds=evidence["epmc_retry_after"]))
    return due


def record(cur, run, row, stats):
    doi = nature.identifier(row)
    if not doi or not run["details"]:
        return
    status = row["fulltext_status"]
    evidence = stats.get("public_lookup", {})
    now = datetime.now(UTC)
    try:
        published = date.fromisoformat((row.get("article_date") or row.get("article_published_at") or "")[:10])
    except ValueError:
        published = now.date()
    checked = bool(run["url"])
    if status in DONE:
        due = None
    elif not checked:
        # A new unresolved article gets an immediate first lookup, even outside today's feed.
        due = now
    else:
        due = next_review(published, now)
        checks = evidence.get("checks", {})
        if not any(v in ("checked", "verified") for v in checks.values()):
            due = now + timedelta(hours=6)
        elif due and any(v not in ("checked", "verified") for v in checks.values()):
            due = min(due, now + timedelta(days=1))
        due = retry_europe(cur, doi, evidence, now, due)
    cur.execute("""INSERT INTO content.nature_review AS old
        (doi,url,published,next_check,checked_at,last_run,status,evidence)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (doi) DO UPDATE SET status=excluded.status,
            next_check=CASE WHEN %s OR excluded.next_check IS NULL THEN excluded.next_check
                            ELSE old.next_check END,
            checked_at=coalesce(excluded.checked_at,old.checked_at),
            last_run=coalesce(excluded.last_run,old.last_run),
            evidence=CASE WHEN %s THEN excluded.evidence ELSE old.evidence END""",
                (doi, row["hot_url"], published, due, now if checked else None,
                 run["id"] if checked else None, status, Json(evidence), checked, checked))


def schedule(cur):
    spec = nature.SOURCE
    cur.execute("""SELECT doi,url FROM content.nature_review n
        WHERE next_check <= now() AND NOT EXISTS
          (SELECT 1 FROM content.collection_run r WHERE r.source=%s
           AND r.state IN ('queued','running') AND r.url IN ('',n.url))
        ORDER BY next_check,doi LIMIT 3 FOR UPDATE SKIP LOCKED""", (spec,))
    rows = cur.fetchall()
    if not rows:
        return []
    cur.execute("""SELECT source FROM content.source WHERE source=%s
                 AND (config->>'enabled')::boolean FOR UPDATE SKIP LOCKED""", (spec,))
    if not cur.fetchone():
        return []
    submitted = []
    for row in rows:
        if nature.identifier({"hot_url": row["url"], "doi": row["doi"]}):
            submitted.append(jobs.submit(cur, sources=[spec], mode="force", priority="low",
                                         url=row["url"], trigger="nature_review"))
        # Atomic with the durable queue insert. Lost/failed tasks can be retried later.
        cur.execute("UPDATE content.nature_review SET next_check=now()+interval '6 hours' WHERE doi=%s",
                    (row["doi"],))
    return submitted


def plan(cur, after=0, limit=25, recheck=False):
    cur.execute("""SELECT a.id,a.url,v.payload->>'doi' AS doi,
                   v.payload->>'fulltext_status' AS status
        FROM content.article a JOIN LATERAL (
          SELECT payload FROM content.article_version WHERE article_id=a.id ORDER BY id DESC LIMIT 1
        ) v ON true
        WHERE a.source=%s AND a.id>%s
          AND (%s OR coalesce(v.payload->>'fulltext_status','') NOT IN
              ('complete','noncommercial_only','no_open_license','preprint','accepted_manuscript','retracted'))
          AND NOT EXISTS (SELECT 1 FROM content.collection_run r WHERE r.source=a.source
                          AND r.url=a.url AND r.state IN ('queued','running'))
        ORDER BY a.id LIMIT %s""", (nature.SOURCE, after, recheck, limit))
    return [dict(r) for r in cur.fetchall()]


def enqueue(cur, rows):
    for row in rows:
        item = {"hot_url": row["url"]}
        if row["doi"]:
            item["doi"] = row["doi"]
        if not nature.identifier(item):
            row["skipped"] = "invalid_identifier"
            continue
        job = jobs.submit(cur, sources=[nature.SOURCE], mode="force", priority="low",
                          url=row["url"], trigger="nature_backfill")
        row["run_id"] = jobs.describe(cur, job)["runs"][0]["run_id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="submit single-article jobs")
    parser.add_argument("--after", type=int, default=0, help="exclusive article id cursor")
    parser.add_argument("--limit", type=int, choices=range(1, 101), default=25, metavar="1..100")
    parser.add_argument("--recheck", action="store_true", help="also revalidate previously checked licenses")
    args = parser.parse_args()
    with db.transaction() as cur:
        rows = plan(cur, args.after, args.limit, args.recheck)
        if args.apply:
            enqueue(cur, rows)
    print(json.dumps({"apply": args.apply, "items": rows, "after": rows[-1]["id"] if rows else None}))


if __name__ == "__main__":
    main()
