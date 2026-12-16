"""Internal projections. Show failures separately from the last usable result."""

from datetime import UTC, datetime

from . import articles, boards, jobs, registry
from .quality import stale as publication_stale


def sources(cur, keys):
    cur.execute(
        """SELECT s.source,coalesce(s.interval_override,(config->>'interval_seconds')::int) AS interval_seconds,
      s.next_due,s.interval_override,latest.id AS run_id,latest.state AS last_state,latest.queued_at AS last_attempt_at,
      latest.stats #- '{network,attempts}' AS stats,ok.finished_at AS last_success_at,ok.id AS last_success_id,
      to_jsonb(windows) - 'article_24h' - 'lead_24h' AS reliability,
      jsonb_build_object('articles',windows.article_24h,'leads',windows.lead_24h) AS full_text_24h
      FROM content.source s
      LEFT JOIN LATERAL (SELECT * FROM content.collection_run r WHERE r.source=s.source AND url=''
             ORDER BY id DESC LIMIT 1) latest ON true
      LEFT JOIN LATERAL (SELECT id,finished_at FROM content.collection_run r WHERE r.source=s.source
             AND url='' AND state='ok' ORDER BY finished_at DESC LIMIT 1) ok ON true
      LEFT JOIN LATERAL (
          SELECT count(*) AS runs_7d, count(*) FILTER (WHERE state='ok') AS ok_7d,
                 count(*) FILTER (WHERE finished_at >= now()-interval '24 hours') AS runs_24h,
                 count(*) FILTER (WHERE state='ok' AND finished_at >= now()-interval '24 hours') AS ok_24h,
                 coalesce(sum((stats->>'article')::int) FILTER
                    (WHERE details AND finished_at >= now()-interval '24 hours'),0) AS article_24h,
                 coalesce(sum((stats->>'lead')::int) FILTER
                    (WHERE details AND finished_at >= now()-interval '24 hours'),0) AS lead_24h
          FROM content.collection_run r WHERE r.source=s.source AND url='' AND state IN ('ok','failed')
          AND finished_at >= now()-interval '168 hours'
      ) windows ON true
      WHERE s.source=ANY(%s) ORDER BY s.source""",
        (keys,),
    )
    results = []
    for row in cur.fetchall():
        spec = registry.catalog()[row["source"]]
        ok = row["last_success_at"]
        fresh = ok and (datetime.now(UTC) - ok).total_seconds() <= row["interval_seconds"]
        last = row["last_state"]
        stats = row.get("stats") or {}
        row["stats"] = {k: v for k, v in stats.items() if k != "errors"}
        row["error_count"] = len(stats.get("errors", []))
        quality = stats.get("quality") or {}
        row["publication_stale"] = publication_stale(quality)
        row["status"] = (
            "disabled"
            if not spec["enabled"]
            else last
            if last in ("queued", "running")
            else "failed"
            if last == "failed"
            else "unseen"
            if not ok
            else "stale"
            if not fresh or row["publication_stale"]
            else "partial"
            if quality.get("issues", row["error_count"]) or quality.get("detail") in ("restricted", "failed", "partial")
            else "healthy"
        )
        row["data_status"] = (
            "missing" if not ok else "stale" if last == "failed" or not fresh or row["publication_stale"] else "fresh"
        )
        row["last_item_count"] = stats.get("board_items", stats.get("stored"))
        row["last_error"] = next(iter(stats.get("errors", [])), {}).get("reason")
        row["schedule_overridden"] = row.pop("interval_override") is not None
        results.append({**spec, **row})
    return results


def source(cur, key):
    if key not in registry.catalog():
        raise jobs.Missing("Unknown source")
    rows = sources(cur, [key])
    if not rows:
        raise jobs.Missing("Unknown source")
    return rows[0]


def history(cur, key, limit=24, offset=0):
    if key not in registry.catalog():
        raise jobs.Missing("Unknown source")
    cur.execute(
        """SELECT id,source,url,state,queued_at,started_at,finished_at,attempts,stats,details
        FROM content.collection_run WHERE source=%s ORDER BY id DESC LIMIT %s OFFSET %s""",
        (key, limit, offset),
    )
    return cur.fetchall()


def result(cur, run_id, include=True, job=None, source=None):
    if not run_id:
        return {"board": None, "items": []}
    cur.execute("SELECT board,finished_at FROM content.collection_run WHERE id=%s", (run_id,))
    run = cur.fetchone()
    if job:
        cur.execute(
            """SELECT v.*,ri.observed FROM content.job_item ri
                    JOIN content.article_version v ON ri.version_id=v.id
                    WHERE ri.job_id=%s AND ri.source=%s ORDER BY ri.ordinal""",
            (job, source),
        )
    else:
        cur.execute(
            """SELECT v.*,ri.observed FROM content.run_item ri JOIN content.article_version v ON ri.version_id=v.id
                    WHERE ri.run_id=%s ORDER BY ri.ordinal""",
            (run_id,),
        )
    return dict(run, items=[articles.present(v, include) for v in cur.fetchall()])


def board_list(cur, keys):
    catalog = registry.catalog()
    public = [k for k in keys if catalog[k]["public_board"] and catalog[k]["enabled"]]
    if not public:
        return []
    rows = sources(cur, public)
    cur.execute(
        "SELECT id,board FROM content.collection_run WHERE id=ANY(%s)",
        ([s["last_success_id"] for s in rows if s["last_success_id"]],),
    )
    payloads = {r["id"]: r["board"] for r in cur.fetchall()}
    result = []
    for source_info in rows:
        board = payloads.get(source_info["last_success_id"])
        if board is None:
            board = prior_board(cur, source_info)
        result.append(
            {
                "source": source_info["source"],
                "name": source_info["name"],
                "board": board,
                "last_success_at": source_info["last_success_at"],
                "data_status": source_info["data_status"],
            }
        )
    return result


def prior_board(cur, s):
    ts, board = boards.previous(cur, s["source"])
    if not ts:
        return None
    s["last_success_at"] = datetime.fromtimestamp(ts, UTC)
    stale = s["last_state"] == "failed" or datetime.now(UTC).timestamp() - ts > s["interval_seconds"]
    s["data_status"] = "stale" if stale else "fresh"
    return board


def latest(cur, key, include=True):
    s = source(cur, key)
    data = result(cur, s["last_success_id"], include)
    if key in registry.providers():
        # A successful index-only update must not erase available details.
        cur.execute(
            """SELECT id,finished_at FROM content.collection_run WHERE source=%s AND url=''
                     AND state='ok' AND details AND coalesce((stats->>'details_ok')::boolean,true)
                     ORDER BY finished_at DESC LIMIT 1""",
            (key,),
        )
        details = cur.fetchone()
        if details and details["id"] != s["last_success_id"]:
            data["items"] = result(cur, details["id"], include)["items"]
        data["details_at"] = details["finished_at"] if details else None
    if s["public_board"] and data["board"] is None:
        data["board"] = prior_board(cur, s)
    return {**s, **data}


def results(cur, job, include=True):
    status = jobs.describe(cur, job)
    for r in status["runs"]:
        ok = r["state"] == "ok"
        rid = r["run_id"] if ok else r["fallback_id"]
        expired = (
            r["origin"] == "cache"
            and r["finished_at"]
            and (datetime.now(UTC) - r["finished_at"]).total_seconds()
            > status["request"]["max_age_seconds"]
        )
        r["data_status"] = "current" if ok and not expired else "stale" if rid else "missing"
        r["result"] = result(cur, rid, include and status["request"]["include_details"], job, r["source"])
        if status["request"].get("url"):
            r["result"]["board"] = None
    return status


def quality(cur, keys, days):
    cur.execute(
        """SELECT source,(queued_at AT TIME ZONE 'UTC')::date AS day,
        count(*) AS runs,count(*) FILTER(WHERE state='failed') AS failures,
        sum(coalesce((stats->>'attempted')::int,0)) AS attempted,
        sum(coalesce((stats->>'article')::int,0)) AS articles,
        sum(coalesce((stats->>'abstract')::int,0)) AS abstracts,
        sum(coalesce((stats->>'new_articles')::int,0)) AS new_articles,
        sum(coalesce((stats->>'updated_articles')::int,0)) AS updated_articles,
        sum(coalesce((stats->>'lead')::int,0)) AS leads,
        sum(coalesce((stats #>> '{quality,summaries}')::int,0)) AS summaries,
        sum(coalesce((stats->>'dataset')::int,0)) AS datasets,
        sum(coalesce((stats->>'missing_text')::int,0)+coalesce((stats->>'missing_text_or_title')::int,0)) AS missing_text,
        sum(coalesce((stats #>> '{quality,issues}')::int,
                     jsonb_array_length(coalesce(stats->'errors','[]')))) AS errors
        FROM content.collection_run WHERE source=ANY(%s) AND state IN ('failed','ok')
        AND queued_at >= CURRENT_DATE-(%s-1) GROUP BY source,day ORDER BY day DESC,source""",
        (keys, days),
    )
    return cur.fetchall()
