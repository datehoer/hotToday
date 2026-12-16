"""Offline checks for the two worker-only public news readers."""

import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from collector import expansion, network, news_reader, press, transport
from collector.expansion.sources import endpoints
from collector.press.sources import PUBLISHERS

DAWN_FEED = PUBLISHERS["dawn"].indexes["business"]
DAWN = "https://www.dawn.com/news/2051368/market-update"
SCIENCE_FEED, = endpoints("science_news")
SCIENCE = "https://www.science.org/content/article/research-report"
KEY = "worker-only-test-value"
PROSE = "".join(f"<p>Paragraph {i}. {'A public report with detailed findings. ' * 4}</p>" for i in range(4))
STORY = f'<html><h1>Story</h1><div class="story__content">{PROSE}</div></html>'
SCIENCE_PAGE = f'''<html><h1>Report</h1><span class="news-article__hero__date">14 Dec 2026</span>
<a href="/content/author/test" class="news-article__hero__bottom-meta-link">Author</a>
<div class="bodySection">{PROSE}</div></html>'''


def rss(*urls):
    items = "".join(f"""<item><title>Headline</title><link>{url}</link>
        <pubDate>Mon, 14 Dec 2026 03:10:00 GMT</pubDate><description>Only a teaser</description>
        <doi>10.1126/test</doi></item>""" for url in urls)
    return f"<rss><channel>{items}</channel></rss>"


def page(url, content):
    return transport.Response(content.encode(), content, url, 200, {})


def challenge(url):
    return transport._http_error(url, 403, {"cf-mitigated": "challenge"})


def envelope(url, content, **options):
    return {"code": 200, "status": 200, "source": content, "finalUrl": url, **options}


class NewsReaderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, HOTDAY_CF_SCRAPER_KEY=KEY, HOTDAY_SOURCE_TIMEOUT="240"))
        self.enterContext(patch.object(news_reader, "INTERVAL", 0))

    async def test_scheduled_batches_rotate_and_keep_feed_order(self):
        from datetime import UTC, datetime
        from collector.detail_cache import Recent
        for key, site, feed, prefix, story, limit in (
            ("dawn", press, DAWN_FEED, "https://www.dawn.com/news/20513", STORY, 8),
            ("science_news", expansion, SCIENCE_FEED, SCIENCE + "-", SCIENCE_PAGE, 4),
        ):
            links = [prefix + str(10 + i) for i in range(limit + 2)]
            async def read(url, **kwargs):
                return page(url, rss(*links) if url == feed else story)
            with patch.object(transport, "fetch", side_effect=read) as http:
                rows, stats = await site.collect(key, recent=Recent(key, {}))
                self.assertEqual((stats["article"], stats["deferred"]), (limit, 2))
                self.assertEqual(http.await_count, limit + 1)
                history = {r["hot_url"]: {"finished_at": datetime.now(UTC), "usable": True, "payload": r}
                           for r in rows[:limit]}
                http.reset_mock()
                more, stats = await site.collect(key, recent=Recent(key, history))
                self.assertEqual((stats["article"], stats["reused_details"]), (len(links), limit))
                self.assertEqual(http.await_count, 3)
                self.assertEqual([r["hot_url"] for r in more], links)
                self.assertNotIn("reused_detail", rows[0])
                history[links[0]]["usable"] = False
                self.assertEqual(Recent(key, history).select(links)[:2], links[-2:])

    async def test_dawn_index_redirect_and_following_details_are_serial(self):
        second = "https://www.dawn.com/news/2051347"
        final = "https://www.dawn.com/news/2051346"
        pending = False

        async def post(url, key, limit):
            nonlocal pending
            self.assertEqual(key, KEY)
            self.assertFalse(pending)
            pending = True
            await asyncio.sleep(0)
            pending = False
            return {DAWN_FEED: envelope(DAWN_FEED, rss(DAWN, second)),
                    DAWN: envelope(final, STORY), second: envelope(second, STORY)}[url]

        with (
            network.using(network.Policy()) as activity,
            patch.object(transport, "_read", side_effect=[challenge(DAWN_FEED), challenge(DAWN)]) as direct,
            patch.object(news_reader, "_post", side_effect=post) as service,
        ):
            rows, stats = await press.collect("dawn", limit=2)
        self.assertEqual([r["hot_url"] for r in rows], [final, second])
        self.assertEqual(rows[0]["discovery_url"], DAWN)
        self.assertEqual((stats["article"], stats["errors"]), (2, []))
        self.assertEqual((direct.await_count, service.await_count, activity.requests), (2, 3, 5))
        self.assertEqual(activity.status, 200)
        self.assertIsNone(activity.reason)
        self.assertNotIn(KEY, repr((rows, stats, activity.summary(), direct.await_args_list)))

    async def test_science_feed_direct_preserves_doi_and_timestamp_and_excludes_paywall(self):
        second = SCIENCE + "-two"
        with (
            patch.object(transport, "_read", side_effect=[
                page(SCIENCE_FEED, rss(SCIENCE, second)), challenge(SCIENCE)
            ]) as direct,
            patch.object(news_reader, "_post", side_effect=[
                envelope(SCIENCE, SCIENCE_PAGE),
                envelope(second, SCIENCE_PAGE.replace("<h1>", '<h1 class="paywall">')),
            ]) as service,
        ):
            rows, stats = await expansion.collect("science_news", limit=2)
        self.assertEqual([c.args[0] for c in direct.await_args_list], [SCIENCE_FEED, SCIENCE])
        self.assertEqual([c.args[0] for c in service.await_args_list], [SCIENCE, second])
        self.assertEqual((stats["article"], stats["lead"], stats["restricted"]), (1, 1, 1))
        self.assertEqual(rows[0]["article_published_at"], "2026-12-14T03:10:00+00:00")
        self.assertEqual((rows[0]["doi"], rows[0]["article_credit"]), ("10.1126/test", "Author"))
        self.assertNotIn("Only a teaser", rows[0]["content"])
        self.assertEqual(rows[1]["content"], "")

    async def test_no_service_for_other_sites_probes_explicit_routes_or_ordinary_denials(self):
        other = "https://www.nature.com/articles/d41586-026-04090-z"
        for source, url, key, probe, route, failure in (
            ("nature_news", other, KEY, False, "default", challenge(other)),
            ("science_news", SCIENCE_FEED, KEY, False, "default", challenge(SCIENCE_FEED)),
            ("dawn", DAWN_FEED, "", False, "default", challenge(DAWN_FEED)),
            ("dawn", DAWN_FEED, KEY, True, "default", challenge(DAWN_FEED)),
            ("dawn", DAWN_FEED, KEY, False, "direct", challenge(DAWN_FEED)),
            ("dawn", DAWN, KEY, False, "default", transport._http_error(DAWN, 403, {})),
            ("dawn", DAWN, KEY, False, "default", transport._http_error(DAWN, 429, {})),
            ("dawn", DAWN, KEY, False, "default", challenge("https://www.dawn.com/account")),
        ):
            with (
                self.subTest(url=url, probe=probe, route=route),
                patch.dict(os.environ, HOTDAY_CF_SCRAPER_KEY=key),
                network.using(network.Policy(route=route), probe=probe) as activity,
                patch.object(transport, "_read", side_effect=failure),
                patch.object(news_reader, "_post") as post,
                self.assertRaises(transport.FetchError),
            ):
                await news_reader.NewsReader(source).fetch(url, allowed=lambda _: True)
            post.assert_not_awaited()
            self.assertEqual(activity.requests, 1)

    async def test_failed_service_stops_batch_and_keeps_only_leads(self):
        for failure, reason in (
            (TimeoutError(), "scraper_timeout"),
            (transport.FetchError("scraper_http_524", DAWN, 524), "scraper_http_524"),
            (ValueError(KEY), "scraper_invalid_response"),
            (envelope(DAWN, STORY, status=429), "http_429"),
            (envelope("https://example.org/login?token=private", STORY), "route_rejected"),
            (envelope(DAWN, "<html><title>Just a moment...</title></html>"), "challenge"),
        ):
            with (
                self.subTest(reason=reason),
                patch.object(transport, "_read", side_effect=[
                    page(DAWN_FEED, rss(DAWN, DAWN + "-two")), challenge(DAWN)
                ]) as direct,
                patch.object(news_reader, "_post", side_effect=[failure]) as post,
            ):
                rows, stats = await press.collect("dawn", limit=2)
            self.assertEqual((direct.await_count, post.await_count), (2, 1))
            self.assertEqual((stats[reason], stats["skipped_after_refusal"], stats["lead"]), (1, 1, 2))
            self.assertFalse(any(r.get("content") for r in rows))
            self.assertNotIn(KEY, repr(stats))
            self.assertNotIn("private", repr(stats))

    async def test_direct_success_and_pacing_before_each_following_request(self):
        with (
            patch.object(news_reader, "INTERVAL", 5),
            patch.object(asyncio, "sleep", AsyncMock()) as sleep,
            patch.object(transport, "_read", side_effect=[
                page(SCIENCE_FEED, rss(SCIENCE, SCIENCE + "-two")), page(SCIENCE, SCIENCE_PAGE),
                challenge(SCIENCE + "-two"),
            ]),
            patch.object(news_reader, "_post", side_effect=TimeoutError) as post,
        ):
            rows, stats = await expansion.collect("science_news", limit=2)
        self.assertEqual(post.await_count, 1)
        self.assertEqual(sleep.await_count, 3)
        self.assertTrue(all(4 < c.args[0] <= 5 for c in sleep.await_args_list))
        self.assertEqual((stats["article"], stats["lead"]), (1, 1))
        self.assertEqual(rows[0]["article_kind"], "article")

    async def test_source_deadline_preserves_earlier_articles_and_stops_requests(self):
        async def slow_service(*args):
            await asyncio.sleep(5)

        with (
            patch.object(transport, "_read", side_effect=[
                page(SCIENCE_FEED, rss(SCIENCE, SCIENCE + "-two", SCIENCE + "-three")),
                page(SCIENCE, SCIENCE_PAGE), challenge(SCIENCE + "-two"),
            ]) as direct,
            patch.object(news_reader, "_post", side_effect=slow_service) as post,
            network.using(network.Policy()) as activity,
        ):
            run = expansion._Run("science_news", 3, True)
            run.reader.deadline = asyncio.get_running_loop().time() + 0.15
            await expansion._articles(run, None)
        self.assertEqual((direct.await_count, post.await_count), (3, 1))
        self.assertEqual([row["article_kind"] for row in run.rows], ["article", "lead", "lead"])
        self.assertEqual((run.stats["source_timeout"], run.stats["skipped_after_refusal"]), (1, 1))
        self.assertEqual(activity.reason, "source_timeout")

    async def test_service_cannot_turn_an_html_landing_page_into_a_feed(self):
        with (
            patch.object(transport, "_read", side_effect=challenge(DAWN_FEED)),
            patch.object(news_reader, "_post", return_value=envelope(DAWN_FEED, STORY)),
        ):
            rows, stats = await press.collect("dawn")
        self.assertFalse(rows)
        self.assertEqual(stats["errors"][0]["reason"], "scraper_content_type")

    async def test_service_endpoint_headers_and_response_size(self):
        payload = envelope(DAWN_FEED, rss(DAWN))
        reply = MagicMock(status=200, content_type="application/json", content_length=None)
        reply.content.iter_chunked.return_value.__aiter__.return_value = [json.dumps(payload).encode()]
        with (
            patch.object(transport, "_addresses", return_value={("8.8.8.8", 2)}),
            patch.object(transport, "_Connector"),
            patch.object(news_reader.aiohttp, "ClientSession") as session,
        ):
            post = MagicMock()
            session.return_value.__aenter__.return_value.post = post
            post.return_value.__aenter__.return_value = reply
            self.assertEqual(await news_reader._post(DAWN_FEED, KEY, 2048), payload)
            self.assertFalse(session.call_args.kwargs["trust_env"])
            post.assert_called_once_with(
                "https://cf-scraper.765418.xyz/cf-clearance-scraper",
                headers={"x-client-key": KEY}, allow_redirects=False,
                json={"mode": "source", "engine": "cfsolve", "url": DAWN_FEED},
            )
            reply.content_length = 100000
            with self.assertRaisesRegex(transport.FetchError, "too_large"):
                await news_reader._post(DAWN_FEED, KEY, 2048)
        with self.assertRaisesRegex(transport.FetchError, "too_large"):
            news_reader._document(payload, DAWN_FEED, DAWN_FEED.__eq__, True, 20)
