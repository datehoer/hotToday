"""Durable collection fan-out. A single run may be referenced by multiple jobs."""

from datetime import UTC, datetime
from uuid import uuid4

from psycopg2.extras import Json

from . import registry

PRIORITY = {"low": 0, "normal": 1, "high": 2}


class Missing(LookupError):
    pass


def submit(
    cur,
    *,
    sources=None,
    source_group=None,
    mode="if_stale",
    max_age_seconds=900,
    priority="normal",
    include_details=True,
    limit=25,
    url=None,
    trigger="api",
):
    keys = registry.select(sources, source_group)
    if mode not in ("cached", "if_stale", "force") or priority not in PRIORITY:
        raise ValueError("Invalid mode or priority")
    if url is not None and (
        len(keys) != 1 or not include_details or not registry.permitted(keys[0], url)
    ):
        raise ValueError("Unrecognized article route")
    if url:
        # Older news publishers identify articles by path and discard tracking parameters.
        site = registry.providers()[keys[0]]
        if hasattr(site, "target"):
            url = site.target(keys[0], url)
    request = {
        "sources": keys,
        "mode": mode,
        "max_age_seconds": max_age_seconds,
        "limit": limit,
        "include_details": include_details,
        "priority": priority,
        "url": url,
        "trigger": trigger,
    }
    job = uuid4()
    cur.execute("INSERT INTO content.collection_job(id,request) VALUES(%s,%s)", (job, Json(request)))
    for key in sorted(keys):
        details = include_details and key in registry.providers()
        count = limit if key in registry.providers() and not url else 1
        # Short row locks make the decision atomic across API/scheduler processes.
        cur.execute("SELECT source FROM content.source WHERE source=%s FOR UPDATE", (key,))
        if not cur.fetchone():
            raise ValueError("Registry not synchronized")
        if url:
            # Batch fetches can also satisfy an article request. Never re-use a teaser as a full body.
            cur.execute(
                """SELECT r.id,r.finished_at,r.item_limit FROM content.collection_run r
                JOIN content.run_item ri ON ri.run_id=r.id
                JOIN content.article_version v ON v.id=ri.version_id
                WHERE r.source=%s AND r.state='ok' AND r.details AND v.kind<>'lead'
                  AND coalesce(ri.observed->>'article_kind','')<>'lead'
                  AND NOT (ri.observed ? 'reused_detail')
                  AND %s IN (r.url,v.payload->>'hot_url',v.payload->>'discovery_url',v.payload->>'canonical_url')
                ORDER BY r.finished_at DESC LIMIT 1""",
                (key, url),
            )
        else:
            cur.execute(
                """SELECT id,queued_at,finished_at,item_limit FROM content.collection_run
              WHERE source=%s AND url='' AND state='ok'
              AND (NOT %s OR (details AND coalesce((stats->>'details_ok')::boolean,true)))
              ORDER BY finished_at DESC LIMIT 1""",
                (key, details),
            )
        last = cur.fetchone()
        previous = last["id"] if last else None
        # next_due is measured from submission. A long request must not cause
        # the following scheduled batch to reuse an entire previous cycle.
        age_field = "queued_at" if trigger == "scheduled" and not url else "finished_at"
        fresh = (
            last
            and last["item_limit"] >= count
            and (datetime.now(UTC) - last[age_field]).total_seconds() <= max_age_seconds
        )
        if mode == "cached" or (mode == "if_stale" and fresh):
            run, origin = previous, "cache" if previous else "miss"
        else:
            cur.execute(
                """SELECT id, state FROM content.collection_run
                WHERE source=%s AND url=%s AND (state='queued' OR
                  (state='running' AND (details OR NOT %s) AND item_limit >= %s))
                ORDER BY id LIMIT 1 FOR UPDATE""",
                (key, url or "", details, count),
            )
            pending = cur.fetchone()
            if pending:
                run, origin = pending["id"], "shared"
                if pending["state"] == "queued":
                    cur.execute(
                        """UPDATE content.collection_run SET priority=greatest(priority,%s),
                        details=details OR %s,item_limit=greatest(item_limit,%s) WHERE id=%s""",
                        (PRIORITY[priority], details, count, run),
                    )
            else:
                cur.execute(
                    """INSERT INTO content.collection_run(source,url,details,item_limit,priority,state)
                      VALUES (%s,%s,%s,%s,%s,'queued') RETURNING id""",
                    (key, url or "", details, count, PRIORITY[priority]),
                )
                run, origin = cur.fetchone()["id"], "new"
        cur.execute(
            "INSERT INTO content.job_run(job_id,source,run_id,origin,fallback_id) VALUES(%s,%s,%s,%s,%s)",
            (job, key, run, origin, previous),
        )
    return job


def describe(cur, job):
    cur.execute("SELECT request,created_at FROM content.collection_job WHERE id=%s", (job,))
    record = cur.fetchone()
    if record is None:
        raise Missing("Collection not found")
    cur.execute(
        """SELECT jr.source,jr.origin,jr.run_id, jr.fallback_id,
        coalesce(r.state,'failed') AS state,r.started_at,r.finished_at,
        coalesce(r.stats,'{"errors":[{"stage":"cache","reason":"cache_miss"}]}'::jsonb) AS stats,
        prev.finished_at AS previous_success_at
        FROM content.job_run jr LEFT JOIN content.collection_run r ON r.id=jr.run_id
        LEFT JOIN content.collection_run prev ON prev.id=jr.fallback_id
        WHERE job_id=%s ORDER BY jr.source""",
        (job,),
    )
    runs = cur.fetchall()
    totals = {key: sum(r["state"] == key for r in runs) for key in ("ok", "failed", "queued", "running")}
    if totals["running"] or totals["queued"]:
        status = "running" if totals["running"] else "queued"
    elif totals["failed"]:
        status = "partial_success" if totals["ok"] else "failed"
    else:
        status = "succeeded"
    reused = sum(r["origin"] == "cache" for r in runs)
    return dict(
        collection_id=str(job),
        status=status,
        created_at=record["created_at"],
        request=record["request"],
        total_sources=len(runs),
        reused_sources=reused,
        failed_sources=totals["failed"],
        partial_sources=sum(r["state"] == "ok" and bool(r["stats"].get("errors")) for r in runs),
        shared_sources=sum(r["origin"] == "shared" for r in runs),
        queued_sources=totals["queued"],
        running_sources=totals["running"],
        succeeded_sources=totals["ok"] - reused,
        **{
            k: sum(r["stats"].get(k, 0) for r in runs if r["origin"] != "cache")
            for k in ("new_articles", "updated_articles")
        },
        runs=runs,
    )


def retry(cur, job):
    keys = [r["source"] for r in describe(cur, job)["runs"] if r["state"] == "failed"]
    if not keys:
        raise ValueError("No failed sources")
    cur.execute("SELECT request FROM content.collection_job WHERE id=%s", (job,))
    params = cur.fetchone()["request"]
    return submit(cur, **{**params, "sources": keys, "mode": "force", "trigger": "retry"})


def claim(cur):
    """Session advisory lock lives through IO. A lost connection releases it.
    A running row with a free lock means the worker died before committing.
    Skip locked rows instead of blocking all publishers behind the first one.
    """
    cur.execute("""SELECT id, source FROM content.collection_run WHERE state IN ('queued','running')
                   ORDER BY (state='running') DESC,priority DESC,id""")
    seen = set()
    for entry in cur.fetchall():
        key = entry["source"]
        if key in seen:
            continue
        seen.add(key)
        cur.execute(
            "SELECT pg_try_advisory_lock(hashtextextended('hotday:crawl:' || %s,0)) AS locked", (key,)
        )
        if not cur.fetchone()["locked"]:
            continue
        cur.execute(
            """UPDATE content.collection_run SET state='running',started_at=clock_timestamp(),
                        attempts=attempts+1 WHERE id=%s AND state IN ('queued','running') RETURNING *""",
            (entry["id"],),
        )
        run = cur.fetchone()
        if run:
            return run
        cur.execute("SELECT pg_advisory_unlock(hashtextextended('hotday:crawl:' || %s,0))", (key,))
    return None
