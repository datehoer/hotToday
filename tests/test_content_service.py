"""Transport, queue, snapshot and API integration. No publisher requests.
Use HOTDAY_TEST_DSN with a disposable Unix socket cluster owned by lab.
"""

import asyncio
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import psycopg2
from fastapi.testclient import TestClient
from psycopg2 import sql

from api.main import app
from collector import articles, db, jobs, news_reader, quality, registry, scheduler, snapshots, transport, worker

URI = "https://example.org/news/one"
PREFIX = "/internal/v1"
DSN = os.getenv("HOTDAY_TEST_DSN")
NOW = datetime.now(UTC)


def brasil_item():
    url = "https://agenciabrasil.ebc.com.br/economia/noticia/2024-01/example"
    record = dict(hot_url=url, feed_channel="agenciabrasil_news",
                  feed_published_at="2024-01-01T21:17:26-03:00")
    return dict(record, source="agenciabrasil", source_record=record,
                visible_published_at="2024-01-01T21:17-03:00",
                article_published_at="2024-01-02T00:17:26-03:00")


class Boundaries(unittest.TestCase):
    def test_brasil_timing_requires_the_same_article_and_minute(self):
        row = brasil_item()
        stamp, day = articles.publication(row)
        self.assertEqual(stamp.isoformat(), row["feed_published_at"])
        self.assertIsNone(day)
        self.assertEqual(row, brasil_item())
        original = datetime.fromisoformat(row["article_published_at"])
        future = (datetime.now(UTC) + timedelta(days=1)).replace(second=0, microsecond=0).isoformat()
        for changes in (
            dict(visible_published_at=None), dict(visible_published_at="invalid"),
            dict(visible_published_at="2024-01-01T21:17"),
            dict(visible_published_at="2024-01-01T21:18-03:00"),
            dict(source="other"), dict(feed_channel="other"), dict(source_record=None),
            dict(source_record=dict(row["source_record"], hot_url=row["hot_url"] + "-different")),
            dict(source_record=dict(row["source_record"], feed_published_at="2023-01-01T21:17Z")),
            dict(visible_published_at=future, feed_published_at=future,
                 source_record=dict(row["source_record"], feed_published_at=future)),
        ):
            with self.subTest(changes=changes):
                self.assertEqual(articles.publication(dict(row, **changes)), (original, None))
        del row["source"]
        q = quality.describe(dict(source="agenciabrasil", url="", details=True), [row], None, [])
        self.assertEqual(q["latest_publication"], "2024-01-01")

    def test_openai_large_documents_have_a_local_bounded_allowance(self):
        async def check():
            url = "https://openai.com/index/example/"
            with patch.object(transport, "fetch", new_callable=AsyncMock) as fetch:
                for source, stage, explicit, expected in (
                    ("openai", "detail", {}, 5 * 1024 * 1024),
                    ("openai", "index", {}, None),
                    ("openai", "detail", {"max_bytes": 800}, 800),
                    ("other", "detail", {}, None),
                ):
                    reader = news_reader.NewsReader(source)
                    await reader.fetch(url, stage=stage, allowed=lambda u: u == url, **explicit)
                    self.assertEqual(fetch.await_args.kwargs.get("max_bytes"), expected)
        asyncio.run(check())

    def test_quality_recognizes_clean_partial_and_stale_publications(self):
        run = dict(source="nature_news", url="", details=True)
        lead = example(article_kind="lead", content="", summary="Teaser", lead_reason="restricted")
        errors = [{"stage": "detail", "reason": "restricted"}]
        q = quality.describe(run, [lead, example()], None, errors)
        self.assertEqual((q["detail"], q["restricted"], q["issues"], q["summaries"]), ("ok", 1, 0, 1))
        self.assertEqual(quality.describe(run, [lead], None, errors)["detail"], "restricted")
        old = (NOW.date() - timedelta(days=15)).isoformat()
        q = quality.describe({**run, "source": "meti"},
                             [example(article_published_at=None, article_date=old)], None, [])
        self.assertTrue(quality.stale(q))
        self.assertEqual(q["latest_publication"], old)
        self.assertFalse(quality.stale({"review_days": 1, "latest_publication": None}))
        ars = {**run, "source": "ars_ai"}
        self.assertEqual(quality.describe(ars, [lead], None, [])["detail"], "restricted")
        self.assertEqual(quality.describe(ars, [example()], None, [])["detail"], "ok")
        q = quality.describe(ars, [{**lead, "lead_reason": "rss_only"}], None, [])
        self.assertEqual((q["content"], q["detail"]), ("summary", "not_requested"))

    def test_strict_address_and_routes(self):
        for ip in ("::ffff:127.0.0.1", "127.0.0.1", "192.168.1.1", "::1", "224.0.0.1", "0.0.0.0"):
            self.assertFalse(transport._public(ip))
        for u in (
            "http://a.com/",
            "https://user@a.com/",
            "https://a.com:444/x",
            "https://a.com/../",
            "https://a.com/\n",
        ):
            with self.assertRaises(transport.FetchError):
                transport.checked_url(u, lambda _: True)
        self.assertNotEqual(articles.canonical(URI + "?id=123"), articles.canonical(URI + "?id=456"))
        self.assertEqual(articles.canonical(URI + "?utm_source=abc"), URI)

    def test_every_redirect_is_checked(self):
        with patch.object(
            transport, "_read", AsyncMock(return_value="https://elsewhere.net/path")
        ) as mock:
            with self.assertRaisesRegex(transport.FetchError, "route_rejected"):
                asyncio.run(transport.fetch(URI, allowed=lambda u: u == URI))
            mock.assert_awaited_once()
        with patch.object(
            transport,
            "_read",
            AsyncMock(side_effect=["https://another.com/a", transport.Response(b"", "", URI, 200, {})]),
        ) as mock:
            asyncio.run(
                transport.fetch(URI, allowed=lambda _: True, headers={"Authorization": "not-forwarded"})
            )
            self.assertNotIn("Authorization", mock.await_args_list[1].args[1])

    def test_bounded_transport_retry_only_for_transient_errors(self):
        fixture = transport.Response(b"ok", "ok", URI, 200, {})
        with (
            patch.object(transport, "_read", AsyncMock(side_effect=[TimeoutError(), fixture])) as read,
            patch.object(asyncio, "sleep", AsyncMock()),
        ):
            self.assertEqual(
                asyncio.run(transport.fetch(URI, allowed=lambda _: True, retries=1)), fixture
            )
            self.assertEqual(read.await_count, 2)
        with (
            patch.object(
                transport, "_read", AsyncMock(side_effect=transport.FetchError("http_403", URI, 403))
            ) as read,
            self.assertRaises(transport.FetchError),
        ):
            asyncio.run(transport.fetch(URI, allowed=lambda _: True, retries=1))
        read.assert_awaited_once()

    def test_all_addresses_checked_before_connect(self):
        async def test():
            info = [(2, 1, 6, "", (ip, 443)) for ip in ("8.8.8.8", "127.0.0.1")]
            with (
                patch.object(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=info)),
                self.assertRaisesRegex(transport.FetchError, "non_public"),
            ):
                await transport.fetch(URI, allowed=lambda _: True)

        asyncio.run(test())


def example(**extra):
    return {
        "source": "demo",
        "hot_url": URI,
        "hot_label": "Example",
        "article_kind": "article",
        "original_publisher": "Example",
        "article_published_at": (NOW - timedelta(hours=1)).isoformat(),
        "content": "Sample paragraph. " * 20,
        "tables": [{"unit": "million", "rows": [[1, 2]]}],
        "attachments": [{"url": "https://example.org/report.pdf"}],
        **extra,
    }


@unittest.skipUnless(DSN, "needs local disposable PostgreSQL cluster")
class Database(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        opts = psycopg2.extensions.parse_dsn(DSN)
        if (
            opts.keys() - {"user", "dbname", "host", "port"}
            or opts.get("dbname") != "storetest"
            or opts.get("user") != "lab"
            or not opts["host"].startswith("/")
            or "," in opts["host"]
        ):
            raise ValueError("use a local lab Unix socket DSN")
        cls.admin = psycopg2.connect(DSN)
        cls.admin.autocommit = True
        cls.addClassCleanup(cls.admin.close)
        cls.name = "contenttest_" + uuid4().hex
        with cls.admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(cls.name)))
        cls.addClassCleanup(cls.drop)
        cls.env = patch.dict(
            os.environ,
            HOTDAY_DATABASE_URL=psycopg2.extensions.make_dsn(DSN, dbname=cls.name),
            HOTDAY_READ_TOKEN="demo-read",
            HOTDAY_WRITE_TOKEN="demo-write",
            HOT_BOARD_PRIMARY="0",
            HOT_WRITE_CURRENT="0",
            HOT_WRITE_HISTORY="0",
        )
        cls.env.start()
        cls.addClassCleanup(cls.env.stop)
        db.migrate()
        db.migrate()

    @classmethod
    def drop(cls):
        with cls.admin.cursor() as cur:
            cur.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(cls.name)))

    def setUp(self):
        import plugins

        self.site = SimpleNamespace(
            accepts=lambda key, url: url == URI,
            collect=AsyncMock(return_value=([example()], {"article": 1, "attempted": 1})),
        )
        self.catalog = {
            key: {
                "source": key,
                "name": key,
                "enabled": key != "off",
                "public_board": key == "yna",
                "category": "ai",
                "type": "feed",
                "country": "GB",
                "language": "en",
                "interval_seconds": 1800,
                "consumers": ["press"],
            }
            for key in ("demo", "other", "off", "yna")
        }
        self.enterContext(patch.object(registry, "catalog", return_value=self.catalog))
        self.enterContext(
            patch.object(
                registry, "providers", return_value={k: self.site for k in ["demo", "other", "off"]}
            )
        )
        self.plugins = plugins
        with db.transaction() as cur:
            cur.execute("TRUNCATE content.source,content.collection_job CASCADE")
            cur.execute("DROP TABLE IF EXISTS public.yna")
        self.client = self.enterContext(TestClient(app))
        self.client.headers["Authorization"] = "Bearer demo-write"

    def call(self, method, path, code=200, **data):
        result = self.client.request(method, PREFIX + path, json=data or None)
        self.assertEqual(result.status_code, code, result.text[:700])
        return result.json()

    def submit(self, **kw):
        return self.call("POST", "/collections", 202, **{"sources": ["demo"], **kw})

    def test_brasil_snapshot_filters_on_confirmed_time_and_preserves_metadata(self):
        key = "agenciabrasil"
        self.catalog[key] = dict(self.catalog["demo"], name=key, source=key)
        registry.providers()[key] = self.site
        # The metadata would push the article past the current cutoff.
        stamp = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(hours=1)
        row = example(**brasil_item())
        row["article_published_at"] = (stamp + timedelta(hours=3)).isoformat()
        row["visible_published_at"] = stamp.isoformat(timespec="minutes")
        row["feed_published_at"] = row["source_record"]["feed_published_at"] = stamp.isoformat()
        with db.transaction() as cur:
            db.sync_sources(cur, self.catalog)
            version, _ = articles.store(cur, key, row)
            self.assertEqual(articles.store(cur, key, row), (version, "unchanged"))
            cur.execute("SELECT published_at, payload FROM content.article_version WHERE id=%s", (version,))
            stored = cur.fetchone()
            self.assertEqual(stored["published_at"], stamp)
            for field in ("article_published_at", "visible_published_at", "feed_published_at"):
                self.assertEqual(stored["payload"][field], row[field])
            for start, count in ((stamp, 1), (stamp + timedelta(seconds=1), 0)):
                snap = snapshots.create(cur, name="brasil", since=start, sources=[key])
                self.assertEqual(snap["report"]["written"], count)

    def test_nature_scheduled_review_preserves_publisher_and_deduplicates(self):
        from collector import nature, nature_backfill, nature_public

        key = nature.SOURCE
        self.catalog[key] = dict(self.catalog["demo"], name=key, source=key)
        registry.providers()[key] = SimpleNamespace(accepts=lambda k, u: True)
        url = "https://www.nature.com/articles/s41586-026-12345-z"
        doi = "10.1038/s41586-026-12345-z"
        row = nature.lead(dict(hot_url=url, hot_label="Published", doi=doi, summary="Published summary",
                               article_date=(NOW.date()-timedelta(days=7)).isoformat()), {})
        row.update(fulltext_status="no_open_license", lead_reason="restricted")
        with db.transaction() as cur:
            db.sync_sources(cur, self.catalog)
            cur.execute("UPDATE content.source SET next_due=now()+interval '2 days'")
            cur.execute("DELETE FROM content.nature_review")
            articles.store(cur, key, row)
            nature_backfill.record(cur, dict(details=True, url=""), row, {})
        self.assertEqual(len(scheduler.tick()), 1)
        self.assertEqual(scheduler.tick(), [])
        copy = nature_public.result("arXiv", "submittedVersion", "https://arxiv.org/abs/2612.12345v1",
                                    "Draft title", "2612.12345v1", "DOI", content="draft text")
        async def discover(row, work, audit, previous):
            audit["checks"] = {"arXiv": "verified"}
            return copy
        with (patch.object(nature, "locations", return_value={"https://doi.org/" + doi: {
                "open_access": {"is_oa": False}}}), patch.object(nature_public, "discover", discover)):
            self.assertTrue(worker.once())
        self.assertEqual(scheduler.tick(), [])
        item, = self.call("GET", "/articles?sources=nature_research&include=content&content_status=preprint")["items"]
        self.assertEqual((item["summary"], item["content"]), ("Published summary", "draft text"))
        self.assertEqual(item["fulltext_title"], "Draft title")
        self.assertNotIn("license", item)
        self.assertFalse(self.call("GET", "/articles?sources=nature_research&content_status=complete")["items"])
        with db.transaction() as cur:
            cur.execute("SELECT next_check FROM content.nature_review WHERE doi=%s", (doi,))
            self.assertEqual(cur.fetchone()["next_check"].date(), NOW.date()+timedelta(days=7))
            # A normal RSS refresh must re-use the exact manuscript and not reset the milestone.
            refreshed = dict(row)
            asyncio.run(nature_public.supplement(refreshed, {}, item, {"url": ""}, {}))
            self.assertEqual(refreshed["content"], "draft text")
            nature_backfill.record(cur, dict(details=True, url=""), refreshed, {})
            self.assertEqual(articles.store(cur, key, refreshed)[1], "unchanged")
            cur.execute("SELECT next_check FROM content.nature_review WHERE doi=%s", (doi,))
            self.assertEqual(cur.fetchone()["next_check"].date(), NOW.date()+timedelta(days=7))
            nature_backfill.record(cur, dict(details=True, url=""), dict(row, fulltext_status="complete"), {})
            cur.execute("SELECT next_check FROM content.nature_review WHERE doi=%s", (doi,))
            self.assertIsNone(cur.fetchone()["next_check"])

    def test_nature_backfill_separates_nc_body_and_reuses_pdf(self):
        from collector import nature, nature_backfill

        key = nature.SOURCE
        self.catalog[key] = dict(self.catalog["demo"], name=key, source=key)
        registry.providers()[key] = SimpleNamespace(accepts=lambda k, u: True)
        url = "https://www.nature.com/articles/s41586-026-12345-x"
        doi, title = "10.1038/s41586-026-12345-x", "Example title"
        with db.transaction() as cur:
            db.sync_sources(cur, self.catalog)
            articles.store(cur, key, dict(hot_url=url, hot_label=title, doi=doi, summary="Public",
                                          article_kind="lead", content=""))
            rows = nature_backfill.plan(cur)
            self.assertEqual(len(rows), 1)
            nature_backfill.enqueue(cur, rows)
            self.assertEqual(nature_backfill.plan(cur), [])
        pdf = dict(content="private-body " * 500, pdf_pages=2, pdf_parser="pypdfium2", pdf_sha256="a"*64)
        work = {"doi": "https://doi.org/" + doi, "open_access": {"is_oa": True}}
        with (patch.object(nature, "locations", return_value={work["doi"]: work}),
              patch.object(nature, "metadata", return_value={"message": {}}),
              patch.object(nature, "permission", return_value="cc-by-nc-nd"),
              patch.object(nature, "download", return_value=pdf) as download):
            self.assertTrue(worker.once())
            with db.transaction() as cur:
                self.assertEqual(nature_backfill.plan(cur), [])
                nature_backfill.enqueue(cur, nature_backfill.plan(cur, recheck=True))
            self.assertTrue(worker.once())
            download.assert_awaited_once()
        with db.transaction() as cur:
            cur.execute("SELECT content FROM content.nature_pdf WHERE doi=%s", (doi,))
            self.assertEqual(cur.fetchone()["content"], pdf["content"])
            cur.execute("""SELECT v.payload,ri.observed,r.stats FROM content.article_version v
                JOIN content.run_item ri ON v.id=ri.version_id
                JOIN content.collection_run r ON ri.run_id=r.id ORDER BY r.id""")
            outputs = cur.fetchall()
            self.assertEqual(len(outputs), 2)
            self.assertNotIn("private-body", json.dumps(outputs))
            self.assertEqual(outputs[1]["stats"]["pdf_cached"], 1)
            self.assertEqual(outputs[1]["stats"]["unchanged"], 1)
        item, = self.call("GET", "/articles?sources=nature_research&include=content")["items"]
        self.assertEqual((item["fulltext_status"], item["content"], item["summary"]),
                         ("noncommercial_only", "", "Public"))

    def test_network_permissions_persistence_and_override_at_execution(self):
        from collector import network

        path = "/sources/demo/network"
        self.client.headers["Authorization"] = "Bearer demo-read"
        original = self.call("GET", path)["policy"]
        self.call("PATCH", path, 403, client="aiohttp")
        self.call("POST", path + "/compare", 403)
        self.client.headers["Authorization"] = "Bearer demo-write"
        self.call("GET", "/sources/not_there/network", 404)
        for invalid in (
            {"route": "http://evil.example/"},
            {"proxy": "bad"},
            {"client": "browser"},
            {"timeout_seconds": 1},
            {"retries": 3},
            {"retries": False},
        ):
            self.call("PATCH", path, 422, **invalid)
        self.call("POST", path + "/compare", 422, url=URI)
        self.call("POST", "/sources/off/network/compare", 422)
        with patch.object(network, "subpool", return_value=None):
            self.call("PATCH", path, 422, route="subpool")
        self.submit(mode="force")
        self.call("PATCH", path, client="curl_cffi", route="direct", timeout_seconds=9, retries=0)
        saved = self.call("PATCH", path, timeout_seconds=11)
        self.assertEqual(
            saved["policy"],
            {"client": "curl_cffi", "route": "direct", "timeout_seconds": 11, "retries": 0},
        )
        with db.transaction() as cur:
            db.sync_sources(cur, self.catalog)
        seen = []

        async def collect(*args, **kwargs):
            seen.append(network.current().policy)
            return [example()], {}

        self.site.collect.side_effect = collect
        self.assertTrue(worker.once())
        self.assertEqual(seen, [network.Policy("curl_cffi", "direct", 11, 0)])
        self.assertEqual(self.call("GET", "/sources/other/network")["policy"], original)
        self.assertEqual(self.call("PATCH", path, **original)["policy"], original)

    def test_probe_queue_shares_source_lock_without_creating_crawl_data(self):
        from collector import network

        path = "/sources/demo/network"

        async def collect(*args, **kwargs):
            await transport.fetch(URI, allowed=lambda u: u == URI)
            return [example()], {}

        self.site.collect.side_effect = collect
        response = transport.Response(
            b"secret-body", "secret-body", URI, 200, {"Set-Cookie": "secret-cookie"}
        )
        with (
            patch.object(network, "subpool", return_value=True),
            patch.object(transport, "_read", AsyncMock(return_value=response)) as read,
        ):
            self.assertTrue(self.call("POST", path + "/compare", 202)["accepted"])
            self.assertFalse(self.call("POST", path + "/compare", 202)["accepted"])
            with closing(db.connect()) as conn:
                with db.transaction(conn) as cur:
                    cur.execute("SELECT pg_advisory_lock(hashtextextended('hotday:crawl:demo',0))")
                self.assertFalse(worker.once())
            self.assertTrue(worker.once())
            self.assertFalse(worker.once())
            self.assertEqual(read.await_count, 4)
            self.assertFalse(self.call("POST", path + "/compare", 202)["accepted"])
        result = self.call("GET", path)
        self.assertEqual(result["test"]["state"], "done")
        self.assertEqual([x["items"] for x in result["test"]["results"]], [1] * 4)
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(self.call("GET", "/sources/demo/history")["items"], [])
        with db.transaction() as cur:
            cur.execute("SELECT count(*) AS n FROM content.article")
            self.assertEqual(cur.fetchone()["n"], 0)

    def test_roles_and_validation(self):
        self.client.headers.clear()
        self.call("GET", "/sources", 401)
        self.client.headers["Authorization"] = "Bearer demo-read"
        self.assertEqual(len(self.call("GET", "/sources")["items"]), 4)
        self.call("POST", "/collections", 403, sources=["demo"])
        self.client.headers["Authorization"] = "Bearer demo-write"
        for bad in (
            {"sources": ["off"]},
            {"sources": ["other", "unregistered"]},
            {"limit": 30, "sources": ["demo"]},
            {"sources": ["other"], "source_group": "boards"},
        ):
            self.call("POST", "/collections", 422, **bad)
        self.call("POST", "/articles/resolve", 422, source="demo", url="https://example.org/private")
        self.call("GET", "/sources/foo", 404)
        self.call("GET", "/articles/9999", 404)
        self.call("GET", "/collections/" + str(uuid4()), 404)
        self.assertEqual(self.submit(mode="cached")["status"], "failed")

    def test_sharing_fallback_and_retry(self):
        one = self.submit()
        two = self.submit(mode="force")
        self.assertEqual(one["runs"][0]["run_id"], two["runs"][0]["run_id"])
        self.assertEqual(two["shared_sources"], 1)
        self.assertTrue(worker.once())
        self.assertFalse(worker.once())
        self.assertEqual(self.submit()["reused_sources"], 1)
        a = self.submit(mode="force", sources=["demo", "other"])
        self.site.collect.side_effect = [
            transport.FetchError("http_403", URI + "?key=private", 403),
            ([example()], {}),
        ]
        worker.once()
        worker.once()
        path = "/collections/" + a["collection_id"]
        result = self.call("GET", path + "/results")
        self.assertEqual(result["status"], "partial_success")
        self.assertNotIn("private", str(result))
        self.assertEqual(result["runs"][0]["data_status"], "stale")
        self.assertEqual(result["runs"][0]["result"]["items"][0]["hot_url"], URI)
        self.assertEqual(self.call("GET", "/sources/demo/latest")["data_status"], "stale")
        self.assertEqual(self.call("POST", path + "/retry", 202)["total_sources"], 1)
        self.assertEqual(
            self.call("GET", "/sources/demo/history")["items"][1]["stats"]["errors"][0]["status"], 403
        )
        self.assertTrue(self.call("GET", "/quality?days=3")["items"])

    def test_success_windows_route_history_and_saved_summary(self):
        # Count completed source refreshes by finish time. Exclude single URLs,
        # work in progress and all runs older than seven days.
        with db.transaction() as cur:
            cur.execute("""INSERT INTO content.collection_run(source,url,details,item_limit,state,finished_at)
                         VALUES ('demo','',true,1,'failed',now()-interval '1 hour'),
                                ('demo','',true,1,'ok',now()-interval '25 hours'),
                                ('demo','',true,1,'failed',now()-interval '8 days'),
                                ('demo',%s,true,1,'failed',now())""", (URI,))
        self.submit(mode="force")
        queued = self.call("GET", "/sources/demo")
        self.assertEqual(queued["reliability"], dict(runs_24h=1, ok_24h=0, runs_7d=2, ok_7d=1))

        async def collect(*args, **kwargs):
            await transport.fetch(URI, allowed=lambda u: u == URI, stage="index", retries=1)
            return [example(article_kind="lead", content="", summary="Public summary",
                            lead_reason="restricted")], {"errors": [{"stage": "detail", "reason": "restricted"}]}

        self.site.collect.side_effect = collect
        with (patch.object(transport, "_read", side_effect=[
                transport.FetchError("timeout", URI), transport.Response(b"body", "body", URI, 200, {})]),
              patch.object(asyncio, "sleep", AsyncMock())):
            self.assertTrue(worker.once())
        latest = self.call("GET", "/sources/demo/latest?include=metadata")
        self.assertEqual(latest["reliability"], dict(runs_24h=2, ok_24h=1, runs_7d=3, ok_7d=2))
        self.assertEqual(latest["status"], "partial")
        self.assertEqual(latest["full_text_24h"], {"articles": 0, "leads": 1})
        self.assertEqual(latest["items"][0]["summary"], "Public summary")
        self.assertNotIn("content", latest["items"][0])
        self.assertEqual(latest["stats"]["quality"]["content"], "summary")
        self.assertEqual(latest["stats"]["quality"]["summaries"], 1)
        self.assertNotIn("attempts", latest["stats"]["network"])
        history = self.call("GET", "/sources/demo/history")["items"][0]["stats"]
        self.assertEqual(history["network"]["attempts"][0]["reason"], "timeout")
        route, = self.call("GET", "/sources/demo/network")["routes_7d"]
        self.assertEqual((route["route"], route["requests"], route["ok"], route["connection_errors"]),
                         ("direct", 2, 1, 1))
        self.assertEqual(self.call("GET", "/quality?sources=demo")["items"][0]["summaries"], 1)

    def test_versioned_freeze_and_filters(self):
        job = self.submit()
        params = {
            "name": "edition",
            "since": (NOW - timedelta(days=2)).isoformat(),
            "collection_id": job["collection_id"],
            "scope": "collection",
        }
        self.call("POST", "/snapshots", 422, **params)
        worker.once()
        snap = self.call("POST", "/snapshots", 201, **params)
        self.assertEqual(snap["report"]["written"], 1)
        link = PREFIX + "/snapshots/" + snap["id"] + "/export?format=jsonl"
        initial = self.client.get(link).content
        row = json.loads(initial)
        self.assertEqual(row["content"], example()["content"])
        item = "/articles/" + str(row["id"])
        self.call("POST", item + "/refresh", 202)
        worker.once()
        self.assertEqual(len(self.call("GET", item + "/versions")["items"]), 1)
        self.site.collect.return_value = (
            [
                example(content="Revision"),
                example(hot_url=URI + "?id=b", article_kind="lead", content=""),
                example(hot_url=URI + "?id=c", article_kind="dataset"),
                example(
                    hot_url=URI + "?id=d", article_published_at=(NOW + timedelta(days=2)).isoformat()
                ),
            ],
            {},
        )
        self.submit(mode="force")
        worker.once()
        self.assertEqual(self.call("GET", item)["content"], "Revision")
        self.assertEqual(len(self.call("GET", item + "/versions")["items"]), 2)
        self.assertEqual(self.client.get(link).content, initial)
        filtered = self.call(
            "GET", "/articles?category=ai&country=GB&language=en&content_status=lead&limit=1"
        )
        self.assertEqual(len(filtered["items"]), 1)
        self.assertNotIn("content", filtered["items"][0])
        self.assertEqual(filtered["items"][0]["language"], "en")
        self.assertEqual(filtered["items"][0]["country"], "GB")
        self.assertTrue(filtered["items"][0]["canonical_url"].endswith("?id=b"))
        self.assertTrue(self.call("GET", "/datasets?sources=demo")["items"][0]["tables"])
        later = self.call(
            "POST", "/snapshots", 201, **{**params, "scope": "window", "include_datasets": True}
        )
        self.assertEqual(later["report"]["written"], 2)
        rows = self.client.get(PREFIX + "/snapshots/" + later["id"] + "/export").text.splitlines()
        self.assertEqual({json.loads(r)["article_kind"] for r in rows}, {"article", "dataset"})
        self.assertEqual(self.call("GET", "/snapshots/" + later["id"])["name"], "edition")

    def test_concurrent_and_dead_workers(self):
        def create(_):
            with db.transaction() as cur:
                return jobs.submit(cur, sources=["demo"], mode="force")

        with ThreadPoolExecutor(5) as pool:
            list(pool.map(create, range(10)))
        with closing(db.connect()) as locked:
            with db.transaction(locked) as cur:
                first = jobs.claim(cur)
            self.assertFalse(worker.once())
            self.submit(sources=["other"])
            self.assertTrue(worker.once())
        self.assertTrue(worker.once())
        self.assertFalse(worker.once())
        last = self.call("GET", "/sources/demo/history")["items"]
        self.assertEqual([(v["id"], v["attempts"]) for v in last], [(first["id"], 2)])

    def test_scheduled_reuse_never_renews_check_time_or_creates_versions(self):
        from collections import Counter
        from collector import detail_cache
        record = {"hot_url": URI, "title": "Example"}
        async def collect(*args, recent=None, **kwargs):
            stats = Counter()
            row = recent.lookup(record, stats) if recent else None
            return [row or example(source_record=record)], dict(stats)

        self.site.collect.side_effect = collect
        with patch.dict(detail_cache.HOURS, demo=3):
            self.submit(mode="force")
            self.assertTrue(worker.once())
            for i in range(2):
                with db.transaction() as cur:
                    jobs.submit(cur, sources=["demo"], trigger="scheduled", max_age_seconds=0)
                self.assertTrue(worker.once())
                with db.transaction() as cur:
                    cur.execute("""SELECT ri.observed, v.payload, r.stats FROM content.run_item ri
                                   JOIN content.article_version v ON v.id=ri.version_id
                                   JOIN content.collection_run r ON r.id=ri.run_id ORDER BY r.id DESC LIMIT 1""")
                    row = cur.fetchone()
                    self.assertEqual(row["stats"]["reused_details"], 1)
                    self.assertNotIn("reused_detail", row["payload"])
                    if not i:
                        checked = row["observed"]["detail_checked_at"]
                    self.assertEqual(row["observed"]["detail_checked_at"], checked)
                    cur.execute("SELECT count(*) AS n FROM content.article_version")
                    self.assertEqual(cur.fetchone()["n"], 1)
            with db.transaction() as cur:
                cur.execute("UPDATE content.collection_run SET finished_at=now()-interval '5 hours' "
                            "WHERE id=(SELECT min(id) FROM content.collection_run)")
                jobs.submit(cur, sources=["demo"], trigger="scheduled", max_age_seconds=0)
            self.assertTrue(worker.once())
            with db.transaction() as cur:
                cur.execute("SELECT stats FROM content.collection_run ORDER BY id DESC LIMIT 1")
                self.assertNotIn("reused_details", cur.fetchone()["stats"])
            self.submit(mode="force")
            self.assertTrue(worker.once())
            self.assertNotIn("recent", self.site.collect.await_args.kwargs)

    def test_scheduled_batches_measure_cache_age_from_submission(self):
        self.submit(mode="force")
        self.assertTrue(worker.once())
        with db.transaction() as cur:
            cur.execute("""UPDATE content.collection_run SET queued_at=now()-interval '30 minutes',
                        started_at=now()-interval '30 minutes',finished_at=now()-interval '28 minutes'
                        WHERE source='demo'""")
            for trigger, expected in [("api", "cache"), ("scheduled", "new")]:
                job = jobs.submit(cur, sources=["demo"], max_age_seconds=1740, trigger=trigger)
                self.assertEqual(jobs.describe(cur, job)["runs"][0]["origin"], expected)

    def test_repeated_index_refusals_defer_only_automatic_feed_runs(self):
        with db.transaction() as cur:
            for source in ("demo", "other"):
                for n in range(3):
                    cur.execute("""INSERT INTO content.collection_run
                                (source,details,item_limit,state,finished_at,stats)
                                VALUES (%s,true,1,'failed',now()-%s*interval '30 minutes',
                                        '{"errors":[{"stage":"index","reason":"http_403"}]}')""",
                                (source, 3-n))
        self.call("PATCH", "/sources/other/schedule", 200, interval_seconds=600)
        self.assertEqual(len(scheduler.tick()), 1)
        with db.transaction() as cur:
            cur.execute("SELECT next_due>now()+interval '85 minutes' AS delayed FROM content.source WHERE source='demo'")
            self.assertTrue(cur.fetchone()["delayed"])
        self.submit(mode="force", priority="high")
        self.assertTrue(worker.once())
        with db.transaction() as cur:
            cur.execute("UPDATE content.source SET next_due=now() WHERE source='demo'")
        self.assertEqual(len(scheduler.tick()), 1)

    def test_schedule_and_boards(self):
        self.call("PATCH", "/sources/other/schedule", 200, interval_seconds=600)
        self.assertEqual(len(scheduler.tick()), 2)
        self.assertEqual(scheduler.tick(), [])
        self.submit(sources=["yna"], priority="high")
        with patch.object(self.plugins, "fetch", return_value=[{"title": "Test", "url": URI}]):
            worker.once()
        board = self.call("GET", "/boards?sources=yna")["items"][0]
        self.assertEqual(board["board"][0]["hot_label"], "Test")
        self.assertEqual(scheduler.queued_round(["yna"], timeout=1)["yna"][0], "ok")
        with db.transaction() as cur:
            cur.execute("SELECT count(*) AS n FROM public.yna")
            self.assertEqual(cur.fetchone()["n"], 1)

    def test_shared_limits_lookup_and_metadata(self):
        self.site.collect.return_value = (
            [
                example(feed_channel="first"),
                example(feed_channel="first", hot_url=URI + "/2"),
                example(feed_channel="second", hot_url=URI + "/3"),
            ],
            {},
        )
        small = self.submit(limit=1, include_details=False)
        compact = self.submit(limit=1)
        big = self.submit(limit=3)
        self.assertEqual(big["shared_sources"], 1)
        worker.once()

        def results(job):
            return self.call("GET", "/collections/" + job["collection_id"] + "/results")["runs"][0][
                "result"
            ]["items"]

        self.assertEqual(len(results(big)), 3)
        self.assertEqual(len(results(compact)), 2)
        self.assertTrue(all("content" not in row for row in results(small)))
        self.catalog["demo"]["channels"] = ["first", "second"]
        snap = self.call(
            "POST",
            "/snapshots",
            201,
            name="narrow",
            since=(NOW - timedelta(days=2)).isoformat(),
            collection_id=compact["collection_id"],
            scope="collection",
            channels=["first"],
        )
        self.assertEqual(snap["report"]["written"], 1)
        direct = self.call("POST", "/articles/resolve", 202, source="demo", url=URI, mode="if_stale")
        self.assertEqual(direct["reused_sources"], 1)
        self.assertEqual([a["hot_url"] for a in results(direct)], [URI])
        self.assertFalse(worker.once())
        self.assertEqual(
            len(
                self.call("GET", "/articles?since=" + (NOW - timedelta(days=2)).date().isoformat())[
                    "items"
                ]
            ),
            3,
        )
        self.call("GET", "/articles?since=bad", 422)

    def test_store_bad_row_and_keep_real_article(self):
        self.site.collect.return_value = (
            [example(hot_url=URI + "/2", content="bad\x00value"), example()],
            {},
        )
        job = self.submit()
        worker.once()
        run = self.call("GET", "/collections/" + job["collection_id"])["runs"][0]
        self.assertEqual(run["state"], "ok")
        self.assertEqual(run["stats"]["stored"], 1)
        self.assertEqual(run["stats"]["errors"][0]["stage"], "store")
        self.site.collect.return_value = (
            [example(content="", article_kind="lead", lead_reason="restricted", summary="Only a preview")],
            {},
        )
        later = self.submit(mode="force")
        worker.once()
        observation = self.call("GET", "/collections/" + later["collection_id"] + "/results")["runs"][0][
            "result"
        ]["items"][0]
        self.assertEqual(observation["article_kind"], "lead")
        self.assertEqual(observation["summary"], "Only a preview")
        self.assertFalse(observation.get("content"))
        self.assertEqual(
            self.call("GET", "/articles?include=content")["items"][0]["content"], example()["content"]
        )
        snap = self.call(
            "POST",
            "/snapshots",
            201,
            name="leads",
            since=(NOW - timedelta(days=2)).isoformat(),
            collection_id=later["collection_id"],
            scope="collection",
        )
        self.assertEqual(snap["report"]["written"], 0)

    def test_ars_failed_details_keep_previous_body_and_new_feed_observation(self):
        self.catalog["ars_ai"] = dict(self.catalog["demo"], source="ars_ai")
        registry.providers.return_value["ars_ai"] = self.site
        with db.transaction() as cur:
            db.sync_sources(cur, self.catalog)
        self.submit(sources=["ars_ai"])
        worker.once()
        self.site.collect.return_value = (
            [example(article_kind="lead", summary="Only a preview", content="", lead_reason="challenge")],
            {"errors": [{"stage": "detail", "reason": "challenge", "status": 405}]},
        )
        later = self.submit(sources=["ars_ai"], mode="force")
        worker.once()
        latest = self.call("GET", "/sources/ars_ai/latest")
        self.assertFalse(latest["stats"]["details_ok"])
        self.assertEqual(latest["stats"]["quality"]["detail"], "failed")
        self.assertEqual(latest["items"][0]["article_kind"], "article")
        run = self.call("GET", "/collections/" + later["collection_id"] + "/results")["runs"][0]
        self.assertEqual(run["result"]["items"][0]["article_kind"], "lead")
        self.assertEqual(run["result"]["items"][0]["summary"], "Only a preview")

    def test_board_only_and_details_are_independent(self):
        registry.providers.return_value["yna"] = self.site
        with patch.object(self.plugins, "fetch", return_value=[{"title": "Test", "url": URI}]):
            self.submit(sources=["yna"])
            worker.once()
            self.submit(sources=["yna"], mode="force", include_details=False)
            worker.once()
            self.site.collect.side_effect = TimeoutError()
            self.submit(sources=["yna"], mode="force")
            worker.once()
        latest = self.call("GET", "/sources/yna/latest")
        self.assertEqual(latest["board"][0]["hot_label"], "Test")
        self.assertEqual(len(latest["items"]), 1)
        self.assertIsNotNone(latest["details_at"])
        self.assertFalse(latest["stats"]["details_ok"])
        full = self.submit(sources=["yna"], mode="cached")
        self.assertTrue(full["runs"][0]["stats"]["details_ok"])

    def test_events_on_one_page_never_collapse(self):
        self.site.collect.return_value = (
            [example(event_key="2026-11"), example(event_key="2026-12")],
            {},
        )
        self.submit()
        worker.once()
        items = self.call("GET", "/articles")["items"]
        self.assertEqual(len({a["id"] for a in items}), 2)
        self.call("POST", "/articles/" + str(items[0]["id"]) + "/refresh", 422)

    def test_index_only_update_does_not_evict_available_details(self):
        self.submit()
        worker.once()
        self.site.collect.return_value = ([example(article_kind="lead", content="")], {})
        index = self.submit(mode="force", include_details=False)
        worker.once()
        result = self.call("GET", "/collections/" + index["collection_id"] + "/results")
        self.assertNotIn("content", result["runs"][0]["result"]["items"][0])
        self.assertEqual(
            self.call("GET", "/sources/demo/latest")["items"][0]["content"], example()["content"]
        )
        self.assertEqual(self.call("GET", "/boards?sources=demo,off")["items"], [])
        self.assertIsNone(self.call("GET", "/boards?sources=yna")["items"][0]["board"])

    def test_board_read_before_first_queued_round(self):
        with db.transaction() as cur:
            cur.execute("CREATE TABLE public.yna(id serial,data jsonb,insert_time bigint)")
            cur.execute(
                "INSERT INTO public.yna(data,insert_time) VALUES(%s,EXTRACT(EPOCH FROM now())::bigint)",
                (json.dumps([{"title": "Old board", "url": URI}]),),
            )
        item = self.call("GET", "/boards?sources=yna,demo")["items"][0]
        self.assertEqual(item["source"], "yna")
        self.assertEqual(item["board"][0]["hot_label"], "Old board")
        self.assertEqual(item["data_status"], "fresh")

    def test_expired_cache_and_fail_closed_tokens(self):
        self.submit()
        worker.once()
        with db.transaction() as cur:
            cur.execute("UPDATE content.collection_run SET finished_at=now()-interval '4 hours'")
        cached = self.submit(mode="cached")
        status = self.call("GET", "/collections/" + cached["collection_id"] + "/results")
        self.assertEqual(status["runs"][0]["data_status"], "stale")
        self.assertFalse(worker.once())
        self.assertEqual(self.submit()["status"], "queued")
        with patch.dict(os.environ, HOTDAY_READ_TOKEN="demo-write"):
            self.call("GET", "/sources", 503)
        with patch.dict(os.environ, HOTDAY_WRITE_TOKEN=""):
            self.call("GET", "/sources", 503)


class CatalogTest(unittest.TestCase):
    def test_source_membership_and_visibility(self):
        from collector import expansion, press, priority

        self.assertEqual([len(m.SOURCES) for m in (press, priority, expansion)], [33, 10, 20])
        providers = registry.providers()
        self.assertEqual(len(providers), 63)
        self.assertTrue(registry.permitted("bls_data", "https://api.bls.gov/publicAPI/v2/timeseries/data/LNS14000000"))
        self.assertIn("nature_research", registry.select(group="feeds"))
        specs = registry.catalog()
        self.assertNotIn("deepmind", registry.select(group="boards"))
        self.assertIn("deepmind", registry.select(group="press_global"))
        self.assertIn("nature_news", registry.select(group="feeds"))
        self.assertEqual(len([k for k in providers if specs[k]["public_board"]]), 6)
        self.assertTrue(all("press" in specs[k]["consumers"] for k in providers))
        self.assertTrue(registry.permitted("qwen", "https://qwen.ai/blog?id=qwen3"))
        self.assertFalse(registry.permitted("qwen", "https://qwen.ai/blog?id=qwen3&token=test"))
        self.assertFalse(registry.permitted("deepmind", "https://deepmind.google/blog/abc/?key=private"))


class PublicFeedTransport(unittest.TestCase):
    def read_response(
        self, *, ip="8.8.8.8", mime="application/atom+xml", code=200, body=b"<feed/>", limit=32
    ):
        from curl_cffi import CurlOpt

        url = "https://www.bls.gov/feed/cpi.rss"

        def reply(address, **kwargs):
            self.assertEqual(address, url)
            self.assertTrue(kwargs["verify"])
            self.assertFalse(kwargs["allow_redirects"])
            kwargs["content_callback"](body)
            return SimpleNamespace(status_code=code, headers={"content-type": mime}, primary_ip=ip)

        with patch("curl_cffi.requests.Session") as session:
            session.return_value.__enter__.return_value.get.side_effect = reply
            data = transport._read_bls_index(url, {("8.8.8.8", 2)}, transport.DEFAULT_TYPES, limit, 5)
            args = session.call_args.kwargs
            self.assertFalse(args["trust_env"])
            self.assertEqual(args["curl_options"][CurlOpt.PROXY], b"")
            self.assertEqual(args["curl_options"][CurlOpt.RESOLVE], [b"www.bls.gov:443:8.8.8.8"])
            return data

    def test_fixed_official_feed_only(self):
        self.assertEqual(self.read_response().text, "<feed/>")
        with self.assertRaisesRegex(transport.FetchError, "route_rejected"):
            transport._read_bls_index(
                "https://www.bls.gov/news.release/cpi.nr0.htm", set(), set(), 128, 2
            )

    def test_unexpected_peer_redirect_wrong_content_and_size(self):
        for reason, opts in [
            ("unexpected_peer", {"ip": "127.0.0.1"}),
            ("http_302", {"code": 302}),
            ("content_type", {"mime": "text/html"}),
            ("too_large", {"limit": 4}),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(transport.FetchError, reason):
                self.read_response(**opts)
