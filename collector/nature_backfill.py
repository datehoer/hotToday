"""Preview or queue a bounded page of historical Nature Research articles."""

import argparse
import json

from . import db, jobs, nature


def plan(cur, after=0, limit=25, recheck=False):
    cur.execute("""SELECT a.id,a.url,v.payload->>'doi' AS doi,
                   v.payload->>'fulltext_status' AS status
        FROM content.article a JOIN LATERAL (
          SELECT payload FROM content.article_version WHERE article_id=a.id ORDER BY id DESC LIMIT 1
        ) v ON true
        WHERE a.source=%s AND a.id>%s
          AND (%s OR coalesce(v.payload->>'fulltext_status','') NOT IN
              ('complete','noncommercial_only','no_open_license'))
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
