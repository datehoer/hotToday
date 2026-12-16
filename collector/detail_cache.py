"""Short-lived reuse of matching public articles in automatic batches only."""

# The feed is always fetched again. Avoid caching mutable datasets, boards or live coverage.
HOURS = {"dawn": 6, "science_news": 24, "qwen": 6, "deepmind": 3, "openai": 3, "anthropic": 3}
LIMITS = {"dawn": 8, "science_news": 4}


class Recent:
    def __init__(self, source, history):
        self.history = history
        self.limit = LIMITS.get(source)

    def lookup(self, record, stats):
        previous = self.history.get(record["hot_url"])
        if previous and previous["usable"]:
            article = previous["payload"]
            if (article.get("source_record") == record and article.get("content")
                    and article.get("article_kind") == "article"):
                stats["reused_details"] += 1
                return dict(article, reused_detail=True,
                            detail_checked_at=previous["finished_at"].isoformat())
        return None

    def select(self, urls):
        # A failed request must not permanently hold first place. Newly discovered or
        # previously deferred links go first, followed by the least recently attempted.
        if self.limit is None:
            return list(urls)

        def priority(url):
            previous = self.history.get(url)
            return previous["finished_at"].timestamp() if previous else 0

        return sorted(urls, key=priority)[:self.limit]


def load(cur, run):
    key = run["source"]
    if key not in HOURS or run["url"] or not run["details"]:
        return None
    cur.execute("""
        SELECT bool_and(coalesce(j.request->>'trigger' IN ('scheduled','hourly')
                                 AND j.request->>'mode'='if_stale',false)) AS automatic
        FROM content.job_run jr JOIN content.collection_job j ON j.id=jr.job_id
        WHERE jr.run_id=%s""", (run["id"],))
    if not cur.fetchone()["automatic"]:
        return None
    # Bound the history. A reuse or deferral never renews the original check time.
    # Include unsuccessful observations so a new lead invalidates an older full body.
    cur.execute("""
        WITH batches AS (
            SELECT id,finished_at FROM content.collection_run
            WHERE source=%s AND state='ok' AND details AND finished_at>now()-interval '24 hours'
            ORDER BY id DESC LIMIT 24
        ), latest AS (
            SELECT DISTINCT ON (v.article_id) v.article_id,v.id,b.finished_at,ri.observed
            FROM batches b JOIN content.run_item ri ON ri.run_id=b.id
            JOIN content.article_version v ON v.id=ri.version_id
            WHERE NOT (ri.observed ? 'reused_detail')
              AND coalesce(ri.observed->>'lead_reason','') NOT IN ('deferred','skipped_after_refusal')
            ORDER BY v.article_id,b.finished_at DESC,b.id DESC
        )
        SELECT coalesce(l.observed->>'discovery_url',l.observed->>'hot_url',
                        v.payload->>'discovery_url',v.payload->>'hot_url') AS url,
               l.finished_at, v.payload,
               (v.kind='article' AND coalesce(l.observed->>'article_kind','') <> 'lead'
                AND l.finished_at>now()-%s*interval '1 hour'
                AND NOT EXISTS (SELECT 1 FROM content.article_version newer
                                WHERE newer.article_id=v.article_id AND newer.id>v.id)) AS usable
        FROM latest l JOIN content.article_version v ON v.id=l.id
        ORDER BY l.finished_at""", (key, HOURS[key]))
    return Recent(key, {row["url"]: row for row in cur.fetchall()})
