"""Worker-only, read-only comparisons. Never save a probe as a crawl."""

import asyncio
from dataclasses import asdict

from psycopg2.extras import Json

from . import board_http, boards, db, jobs, network, registry, transport

# Credentialed/licensed providers keep their own access requirements.
PRIVATE = {"sec_edgar", "artificial_analysis", "cna"}
TEST_TIMEOUT = 10


def capabilities(source):
    spec = registry.catalog().get(source)
    if not spec:
        raise jobs.Missing("Source not found")
    route = "direct"
    if source == "bls_data" and network.subpool():
        route = "subpool"
    default_client = "curl_cffi" if source in transport.CURL_NEWS_HOSTS else "aiohttp"
    if source == "bls":
        default_client = "curl_cffi + aiohttp"
    scope = "index"
    if spec["public_board"] and spec["enabled"]:
        import plugins

        definition = plugins._load(plugins.SOURCES_DIR / source, False)
        route = "direct" if definition["proxy"] == "none" else definition["proxy"]
        default_client = "plugin"
        scope = "board" if board_http.supported(definition) else "homepage"
    if (
        source in PRIVATE
        or not spec["enabled"]
        or (scope == "homepage" and source not in board_http.HOME_HOSTS)
    ):
        scope = "unavailable"
    return {
        "scope": scope,
        "switchable": scope in ("index", "board"),
        "default_client": default_client,
        "default_route": route,
        "subpool_configured": network.subpool() is not None,
    }


def read(cur, source):
    options = capabilities(source)
    cur.execute(
        """SELECT network_override, (SELECT to_jsonb(t) FROM content.network_test t WHERE t.source=s.source) AS test
                 FROM content.source s WHERE source=%s""",
        (source,),
    )
    row = cur.fetchone()
    if not row:
        raise jobs.Missing("Source not found")
    # Use observed production requests, excluding comparisons, manual article lookups
    # and older runs without per-request evidence. A redirect is not a completed request here.
    cur.execute(
        """SELECT a->>'route' AS route, count(*) AS requests,
                  count(*) FILTER (WHERE a->>'status' IN ('200','304') AND a->>'reason' IS NULL) AS ok,
                  count(*) FILTER (WHERE a->>'reason' IN ('timeout','subpool_connect','network',
                      'dns_temporary','dns','subpool_auth')) AS connection_errors,
                  round(avg((a->>'ms')::numeric))::int AS avg_ms
           FROM content.collection_run r
           CROSS JOIN LATERAL jsonb_array_elements(r.stats #> '{network,attempts}') AS a
           WHERE r.source=%s AND r.url='' AND r.state IN ('ok','failed')
             AND r.finished_at >= now()-interval '168 hours' AND a->>'route' IN ('direct','subpool')
             AND a->>'reason' IS DISTINCT FROM 'redirect' GROUP BY 1 ORDER BY 1""",
        (source,),
    )
    return {
        "source": source,
        "policy": asdict(network.Policy(**row["network_override"])),
        **options,
        "test": row["test"],
        "test_timeout": TEST_TIMEOUT,
        "routes_7d": cur.fetchall(),
    }


def save(cur, source, policy):
    options = capabilities(source)
    if not options["switchable"] and (policy.client != "default" or policy.route != "default"):
        raise ValueError("This source requires its own HTTP client and route")
    if policy.route == "subpool" and not options["subpool_configured"]:
        raise ValueError("Subpool is not configured")
    values = {k: v for k, v in asdict(policy).items() if v is not None and v != "default"}
    cur.execute("UPDATE content.source SET network_override=%s WHERE source=%s", (Json(values), source))
    return read(cur, source)


def enqueue(cur, source):
    if capabilities(source)["scope"] == "unavailable":
        raise ValueError("Source not eligible for network testing")
    cur.execute(
        """INSERT INTO content.network_test (source,state)
                   VALUES (%s,'queued') ON CONFLICT(source) DO UPDATE
                   SET state='queued',queued_at=clock_timestamp(),started_at=NULL,finished_at=NULL,results='[]'
                   WHERE network_test.state IN ('done','failed') AND
                         network_test.finished_at <= clock_timestamp() - interval '30 seconds'""",
        (source,),
    )
    accepted = bool(cur.rowcount)
    return {**read(cur, source), "accepted": accepted}


def claim(cur):
    # Use the same per-source lock as production runs. A previously running
    # probe whose lock was released is abandoned, never replay its requests.
    cur.execute(
        "SELECT source FROM content.network_test WHERE state IN ('queued','running') ORDER BY queued_at"
    )
    for row in cur.fetchall():
        key = row["source"]
        cur.execute(
            "SELECT pg_try_advisory_lock(hashtextextended('hotday:crawl:' || %s,0)) AS locked", (key,)
        )
        if not cur.fetchone()["locked"]:
            continue
        cur.execute(
            """UPDATE content.network_test
               SET state=CASE WHEN state='queued' THEN 'running' ELSE 'failed' END,
                   started_at=coalesce(started_at,clock_timestamp()),
                   finished_at=CASE WHEN state='running' THEN clock_timestamp() END
               WHERE source=%s AND state IN ('queued','running') RETURNING source,state""",
            (key,),
        )
        if test := cur.fetchone():
            return test
        cur.execute("SELECT pg_advisory_unlock(hashtextextended('hotday:crawl:' || %s,0))", (key,))


def sample(source, scope):
    if scope == "homepage":
        url = "https://" + board_http.HOME_HOSTS[source] + "/"
        asyncio.run(transport.fetch(url, allowed=lambda u: u == url))
        return None
    if scope == "board":
        import plugins

        spec = plugins._load(plugins.SOURCES_DIR / source, False)
        raw = boards.fetch(spec)
        return len(boards.normalize(source, raw))

    async def load():
        async with asyncio.timeout(TEST_TIMEOUT + 2):
            return await registry.providers()[source].collect(
                source, limit=5, url=None, board=None, include_details=False
            )

    rows, _ = asyncio.run(load())
    return len(rows)


def compare(source):
    options = capabilities(source)
    scope = options["scope"]
    if scope == "unavailable":
        raise ValueError("Test no longer permitted")
    results = []
    stop = False
    for route in ("direct", "subpool"):
        for client in ("aiohttp", "curl_cffi"):
            entry = {"client": client, "route": route}
            results.append(entry)
            if stop or (route == "subpool" and not options["subpool_configured"]):
                entry.update(outcome="skipped", reason="stopped" if stop else "subpool_unconfigured")
                continue
            with network.using(network.Policy(client, route, TEST_TIMEOUT, 0), probe=True) as activity:
                count = None
                try:
                    count = sample(source, scope)
                except Exception as exc:  # noqa: BLE001 - only persist sanitized failures.
                    if not activity.reason:
                        activity.reason = (
                            "timeout"
                            if isinstance(exc, TimeoutError)
                            else "parse"
                            if activity.status == 200
                            else "request"
                        )
                if not activity.requests:
                    activity.reason = activity.reason or "no_request"
                if not activity.reason and activity.status != 200:
                    activity.reason = "redirect"
                if not activity.reason and not count and scope != "homepage":
                    activity.reason = "no_items"
                if activity.status in (401, 403, 429, 451) or activity.reason in (
                    "challenge", "access_denied", "login_required", "maintenance"
                ):
                    stop = True
                outcome = (
                    "failed" if activity.reason else "reachable" if scope == "homepage" else "parsed"
                )
                entry.update(
                    activity.summary(),
                    outcome=outcome,
                    items=count,
                )
            entry["ms"] = entry.pop("elapsed_ms")
    return results


def run_test(conn, test):
    if test["state"] != "running":
        return
    try:
        results = compare(test["source"])
        state = "done"
    except Exception:  # noqa: BLE001 - isolate the failed comparison from crawl processing.
        state, results = "failed", []
    with db.transaction(conn) as cur:
        cur.execute(
            """UPDATE content.network_test SET results=%s, state=%s,finished_at=clock_timestamp()
                       WHERE source=%s AND state='running'""",
            (Json(results), state, test["source"]),
        )
