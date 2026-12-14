"""Immutable version references. Cutoffs compare instants and publisher dates separately."""

import json
from datetime import UTC, datetime
from uuid import uuid4

from psycopg2.extras import Json

from . import articles, db, jobs, registry


def create(
    cur,
    *,
    name,
    since,
    cutoff=None,
    sources=None,
    source_group=None,
    collection_id=None,
    include_content=True,
    include_tables=True,
    include_datasets=False,
    channels=None,
    scope="window",
):
    now = datetime.now(UTC)
    cutoff = cutoff or now
    if since >= cutoff or cutoff > now:
        raise ValueError("Invalid or future publication window")
    stats = {}
    if collection_id:
        job = jobs.describe(cur, collection_id)
        if job["status"] in ("running", "queued"):
            raise ValueError("Collection is still running")
        if scope == "collection" and not job["request"]["include_details"]:
            include_content = include_tables = False
        if sources is None and source_group is None:
            sources = [r["source"] for r in job["runs"]]
        for r in job["runs"]:
            stats[r["source"]] = {**r["stats"], "state": r["state"], "origin": r["origin"]}
    elif scope == "collection":
        raise ValueError("Collection scope needs collection_id")
    if sources is None and source_group is None:
        source_group = "press_global"
    keys = registry.select(sources, source_group, enabled=False)
    if collection_id and set(keys) - set(stats):
        raise ValueError("Sources outside the specified collection")
    if channels and not set(channels) <= {
        c for k in keys for c in registry.catalog()[k].get("channels", [])
    }:
        raise ValueError("Unknown feed channel")
    identifier = uuid4()
    options = {
        "sources": keys,
        "include_content": include_content,
        "include_tables": include_tables,
        "include_datasets": include_datasets,
        "channels": channels,
        "scope": scope,
    }
    cur.execute(
        """INSERT INTO content.snapshot(id,name,since_at,cutoff,job_id,options,report)
                VALUES(%s,%s,%s,%s,%s,%s,'{}')""",
        (identifier, name, since, cutoff, collection_id, Json(options)),
    )
    # A later revision, including a backdated correction, must never change a frozen issue.
    cur.execute(
        """WITH candidates AS (
       SELECT DISTINCT ON (a.id) v.id,v.kind,v.published_at,v.published_day,a.source,
              coalesce(ji.observed->>'feed_channel',v.payload->>'feed_channel') AS channel,
              coalesce(ji.observed,'{}'::jsonb) AS observed
       FROM content.article a JOIN content.article_version v ON v.article_id=a.id
       LEFT JOIN content.job_item ji ON ji.job_id=%s AND ji.version_id=v.id
       WHERE a.source=ANY(%s) AND v.fetched_at<=%s
         AND (%s OR (ji.version_id IS NOT NULL AND coalesce(ji.observed->>'article_kind','')<>'lead'))
       ORDER BY a.id,v.id DESC
    )
    INSERT INTO content.snapshot_item(snapshot_id,ordinal,version_id,observed)
      SELECT %s,row_number() OVER (ORDER BY source,id),id,observed FROM candidates
      WHERE kind=ANY(%s) AND ((published_at >= %s AND published_at < %s)
                 OR (published_day >= %s AND published_day <= %s))
        AND (%s OR channel=ANY(%s))
      RETURNING version_id""",
        (
            collection_id if scope == "collection" else None,
            keys,
            cutoff,
            scope == "window",
            identifier,
            ["article", "abstract"] + (["dataset"] if include_datasets else []),
            since,
            cutoff,
            since.date(),
            cutoff.date(),
            not channels,
            channels or [],
        ),
    )
    written = cur.rowcount
    cur.execute(
        """SELECT source,count(*) AS n FROM content.snapshot_item si
        JOIN content.article_version av ON av.id=si.version_id JOIN content.article a ON a.id=av.article_id
        WHERE snapshot_id=%s GROUP BY source""",
        (identifier,),
    )
    by_source = {r["source"]: r["n"] for r in cur.fetchall()}
    report = {
        "since": since.isoformat(),
        "cutoff": cutoff.isoformat(),
        "written": written,
        "collected": written,
        "retained": 0,
        "sources": {key: {**stats.get(key, {}), "snapshot_items": by_source.get(key, 0)} for key in keys},
    }
    cur.execute("UPDATE content.snapshot SET report=%s WHERE id=%s", (Json(report), identifier))
    return info(cur, identifier)


def info(cur, identifier):
    cur.execute("SELECT * FROM content.snapshot WHERE id=%s", (identifier,))
    result = cur.fetchone()
    if not result:
        raise jobs.Missing("Snapshot not found")
    return result


def export(identifier, options):
    # Release the database connection between pages even for a slow reader.
    after = 0
    while True:
        with db.transaction() as cur:
            cur.execute(
                """SELECT av.*,si.ordinal,si.observed FROM content.snapshot_item si
                JOIN content.article_version av ON av.id=si.version_id
                WHERE si.snapshot_id=%s AND si.ordinal>%s ORDER BY si.ordinal LIMIT 100""",
                (identifier, after),
            )
            page = cur.fetchall()
        if not page:
            return
        for version in page:
            row = articles.present(version, options["include_content"], options["include_tables"])
            after = version["ordinal"]
            yield json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
