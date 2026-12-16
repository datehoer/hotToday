"""Offline publisher layouts, fixed entry points and regressions from the 004/005 audit."""

import asyncio
import json
import unittest
from unittest.mock import patch

from collector import press, transport
from collector.press.detail import extract
from collector.press.discovery import feed_items, html_items
from collector.press.sources import BOARD, PRESS, PUBLISHERS

PAGES = {
    "openai": ("/index/new-model/", '<main><article><div class="col-span-full">{}</div></article></main>'),
    "anthropic": ("/news/ai-update", '<article><div class="abc_body">{}</div></article>'),
    "deepmind": ("/blog/news/", '<main id="page-content"><div class="rich-text">{}</div></main>'),
    "huggingface": ("/blog/labs/small", '<main><div class="blog-content"><div>{}</div></div></main>'),
    "techcrunch": ("/2026/12/13/mobile/", '<main><div class="entry-content wp-block-post-content">{}</div></main>'),
    "ieeespectrum": ("/chip-report", '<article><div class="body-description">{}</div></article>'),
    "worldbank": ("/en/opendata/latest", '<main><div class="cmp-text">{}</div></main>'),
    "federalreserve": ("/newsevents/pressreleases/bcreg20261210a.htm", '<div id="article"><div class="col-sm-8">{}</div></div>'),
    "eurostat": ("/eurostat/web/products-eurostat-news/w/ddn-20261211-1", '<div class="publication-web-content">{}</div>'),
    "destatis": ("/EN/Press/2026/12/PE26_429_611.html", '<main><div id="content" class="richtext">{}</div></main>'),
    "stats_cn": ("/sj/zxfb/202612/t20261214_1966062.html", '<div class="txt-content"><div class="trs_editor_view"><div>{}</div></div></div>'),
    "ons": ("/economy/gdp/bulletins/gdp/october2026", '<article><div class="section__content--markdown"><section>{}</section></div></article>'),
    "abs_au": ("/statistics/labour/jobs/multiple-jobs/sep-2026", '<main><div class="abs-section-content"><div class="abs-content">{}</div></div></main>'),
    "arxiv": ("/abs/2612.12345v2", '<blockquote class="abstract">Abstract: {}</blockquote>'),
}
BOARDS = {
    "yna": ("/view/AEN20261214003600320", '<article class="story-news">{}</article>'),
    "heise": (
        "/news/Neu-123.html?wt_mc=rss",
        '<article id="meldung"><div class="article-content">{}</div></article>',
    ),
    "diyicaijing": ("/news/101.html", '<div id="multi-text">{}</div>'),
    "ifanr": ("/12345", '<article class="c-article-content">{}</article>'),
    "bizwatch": (
        "/article/consumer/2026/12/13/0123",
        '<article><div class="news_body">{}</div></article>',
    ),
    "globalnews": ("/news/123/city-news/", '<article class="l-article__text">{}</article>'),
}
FEEDS = {
    "bbc": ("/news/articles/c0abcd123456", '<article><div data-component="text-block">{}</div></article>'),
    "guardian": ("/world/2026/dec/11/market-update", '<div class="article-body-commercial-selector">{}</div>'),
    "aljazeera": ("/economy/2026/12/8/opening-prices", '<div class="wysiwyg--all-content">{}</div>'),
    "unnews": ("/en/story/2026/12/1234567", '<article><div class="field--name-body">{}</div></article>'),
    "indianexpress": ("/article/business/market-news/item-1234567/", '<div id="pcl-full-content">{}</div>'),
    "dawn": ("/news/1234567/trade-rises", '<div class="story__content">{}</div>'),
    "techcabal": ("/2026/12/10/tech-launch/", '<div class="article-content">{}</div>'),
    "disruptafrica": ("/2026/12/10/tech-launch/", '<div class="entry-content">{}</div>'),
    "restofworld": ("/2026/local-story/", '<div class="entry-content">{}</div>'),
    "techeu": ("/2026/12/10/tech-launch/", '<div class="post-content">{}</div>'),
    "tecnoblog": ("/noticias/local-story/", '<article class="article-content"><div class="entry">{}</div></article>'),
    "agenciabrasil": ("/economia/noticia/2026-12/opening-prices", '<div class="field--name-body">{}</div>'),
    "mercopress": ("/2026/12/10/tech-launch", '<section class="content-page"><div class="cnt">{}</div></section>'),
}


TEXT = [
    f"Paragraph {i} in a local news report summarises the public findings of an annual survey "
    "of residents across several cities and surrounding districts."
    for i in range(4)
]
BODY = "".join(f'<p class="ecl-u-type-paragraph">{v}</p>' for v in TEXT)
TITLE = '<meta property="og:title" content="Sample report">'
FREE = '<script type="application/ld+json">{"@type":"NewsArticle","isAccessibleForFree":true}</script>'


def rss(url, extra=""):
    return (f'<rss><channel><item><title>Original title</title><link>{url}</link>'
            f'<description>{"Summary " * 120}</description>{extra}</item></channel></rss>').encode()


def page(url, markup, mime="text/html"):
    raw = markup if isinstance(markup, bytes) else markup.encode()
    return transport.Response(raw, raw.decode(), url, 200, {"content-type": mime})


class Layouts(unittest.IsolatedAsyncioTestCase):
    async def test_direct_detail_for_all_33_sites(self):
        self.assertEqual(set(PAGES), set(PRESS))
        self.assertEqual(set(BOARDS), set(BOARD))
        self.assertEqual(set(FEEDS), set(PUBLISHERS))
        self.assertEqual(len(press.SOURCES), 33)
        for key, (path, template) in {**PAGES, **FEEDS, **BOARDS}.items():
            with self.subTest(key=key):
                site = PRESS.get(key) or BOARD.get(key)
                host = site.host if site else PUBLISHERS[key].hosts[0]
                url = f"https://{host}{path}"
                content = " ".join(TEXT) if key == "arxiv" else BODY
                html = TITLE + FREE + template.format(content + '<p hidden>hidden</p>')
                html += "<aside><p>other</p></aside><p>footer</p>"

                async def fetch(address, *, allowed, path=path, html=html, **kw):
                    self.assertTrue(allowed(address))
                    self.assertFalse(allowed("https://example.org" + path))
                    return page(address, html)

                with patch.object(transport, "fetch", side_effect=fetch) as request:
                    rows, stats = await press.collect(key, url=url)
                self.assertEqual(request.await_count, 1)
                self.assertEqual(stats["errors"], [])
                [row] = rows
                self.assertEqual(row["article_kind"], "abstract" if key == "arxiv" else "article")
                self.assertEqual(row["content"], (" " if key == "arxiv" else "\n\n").join(TEXT))
                self.assertEqual(row["source"], key)
                self.assertNotIn("?", row["hot_url"])
                self.assertEqual(stats["missing_date"], 1)

    def test_public_routes_only(self):
        for src, url in (
            ("deepmind", "https://blog.google/"),
            ("deepmind", "https://blog.google/innovation-and-ai/models-and-research/gemini-models/"),
            ("deepmind", "https://deepmind.google:445/blog/name/"),
            ("heise", "https://www.heise.de/plus/Research-123.html"),
            ("heise", "https://www.heise.de/news/%2Fprivate-123.html"),
            ("bbc", "https://www.bbc.com.evil.test/news/articles/c0abcd123456"),
            ("bbc", "https://user@www.bbc.com/news/articles/c0abcd123456"),
            ("bbc", "http://www.bbc.com/news/articles/c0abcd123456"),
            ("bbc", "https://[malformed"),
            ("unnews", "https://news.un.org/feed/view/en/story/2026/12/1169002"),
            ("federalreserve", "https://www.federalreserve.gov/monetarypolicy/fomcprojtabl20261209.htm"),
        ):
            self.assertFalse(press.accepts(src, url), url)

    async def test_board_metadata_is_untrusted_and_index_only_never_fetches(self):
        row = {"hot_url": "https://en.yna.co.kr/view/AEN20261214003600320",
               "hot_label": "  A title ", "source": "fake", "board_rank": 7,
               "content": "fake", "article_published_at": "2026-01-01T13:00:00Z"}
        with patch.object(transport, "fetch") as request:
            [lead], stats = await press.collect("yna", board=[dict(row, hot_url="https://evil.test/"), row],
                                               include_details=False)
        request.assert_not_awaited()
        self.assertEqual(lead["source"], "yna")
        self.assertEqual(lead["article_kind"], "lead")
        self.assertEqual(lead["board_rank"], 7)
        self.assertNotIn("content", lead)
        self.assertNotIn("article_published_at", lead)
        self.assertEqual(stats["lead"], 1)

    def test_no_external_entities_or_updated_as_published(self):
        url = "https://www.bbc.com/news/articles/c0abcd123456"
        atom = f"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>A</title>
        <link href="{url}?utm_campaign=test"/><updated>2026-12-11T08:00:00Z</updated></entry></feed>"""
        [entry] = feed_items("bbc", atom.encode())
        self.assertEqual(entry["hot_url"], url)
        self.assertNotIn("feed_published_at", entry)
        with self.assertRaises(ValueError):
            list(feed_items("bbc", b'<!DOCTYPE rss [<!ENTITY entity "bad">]><rss/>'))

    def test_verified_layouts_and_editorial_leads(self):
        heise = ('<body data-ad-unit="site"><article id="meldung"><div class="article-content">'
                 + BODY + '<div data-ad-unit="slot"><p>Sponsored</p></div></div></article></body>')
        article = extract("heise", heise, "https://www.heise.de/news/test-123.html")
        self.assertEqual(article["content"], "\n\n".join(TEXT))
        qa = ('<div class="article-body-commercial-selector"><figure data-spacefinder-type='
              '"model.dotcomrendering.pageElements.QAndAExplainerBlockElement">'
              '<div data-spacefinder-role="nested"><h2>What happened?</h2>' + BODY +
              '<figure><p>Caption</p></figure></div></figure></div>')
        story = extract("guardian", qa, "https://www.theguardian.com/world/2026/dec/14/example")
        self.assertTrue(story["content"].startswith("What happened?"))
        self.assertNotIn("Caption", story["content"])
        self.assertFalse(press.accepts("anthropic", "https://www.anthropic.com/news/safeguards"))
        self.assertTrue(press.accepts("anthropic", "https://www.anthropic.com/news/safeguards-update"))
        google = "https://blog.google/innovation-and-ai/technology/developers-tools/"
        self.assertTrue(press.accepts("deepmind", google + "model-release/"))
        self.assertFalse(press.accepts("deepmind", google + "model-release/more/"))
        self.assertFalse(press.accepts("deepmind", google.replace("developers-tools", "misc") + "release/"))
        self.assertEqual(extract("unnews", "<main/>", "", index_title="Security Council LIVE: debate")
                         ["lead_reason"], "live_page")
        self.assertEqual(extract("yna", "<main/>", "", index_title="(URGENT) Headline")
                         ["lead_reason"], "breaking_news")
        self.assertEqual(extract("techcabal", '<div class="entry-content"><div id="tc-newsletter-embed">'
                                 + BODY + "</div></div>", "")["lead_reason"], "newsletter")

    def test_short_official_statements_require_source_evidence(self):
        joint = "https://openai.com/index/joint-statement-example"
        markup = '<main><h1>Joint statement on research</h1>' + PAGES["openai"][1].format(
            "<p>" + " ".join(TEXT[:3]) + "</p>") + "</main>"
        self.assertEqual(extract("openai", markup, joint)["release_type"], "short_statement")
        self.assertEqual(extract("openai", markup, joint.replace("joint-statement-", ""))
                         ["article_kind"], "lead")
        self.assertEqual(extract("openai", markup + '<div class="paywall"></div>', joint)
                         ["lead_reason"], "restricted")
        fed = "https://www.federalreserve.gov/newsevents/pressreleases/other20261120a.htm"
        link = "/data/sfos/files/senior-financial-officer-survey-202609.pdf"
        content = f'<div id="article"><div class="col-sm-8"><p>{TEXT[0]}</p><a href="{link}">PDF</a></div></div>'
        self.assertEqual(extract("federalreserve", content, fed)["article_kind"], "article")
        self.assertEqual(extract("federalreserve", content.replace("202609", "202613"), fed)
                         ["article_kind"], "lead")

    async def test_brasil_printed_clock_is_independent_of_metadata_and_feed(self):
        url = "https://agenciabrasil.ebc.com.br/economia/noticia/2026-12/opening-prices"
        index = rss(url, "<pubDate>Tue, 15 Dec 2026 17:07:00 -0300</pubDate>")
        byline = '<div>Publicado em <span>15/12/2026</span> - 17:07</div>'
        updated = '<div>Atualizado em 15/12/2026 - 17:36</div>'
        meta = '<meta property="article:published_time" content="2026-12-15T20:07:00-03:00">'
        html = (TITLE + meta + '<main><aside>Publicado em 14/12/2026 - 11:30</aside>' + byline + updated
                + FEEDS["agenciabrasil"][1].format(BODY) + '</main>')
        with patch.object(transport, "fetch", side_effect=[
            page(PUBLISHERS["agenciabrasil"].indexes["news"], index), page(url, html)
        ]):
            [row], _ = await press.collect("agenciabrasil")
        self.assertEqual(row["visible_published_at"], "2026-12-15T17:07-03:00")
        self.assertEqual(row["article_published_at"], "2026-12-15T20:07:00-03:00")
        self.assertEqual(row["feed_published_at"], "2026-12-15T17:07:00-03:00")
        self.assertEqual(row["source_record"]["hot_url"], url)
        self.assertEqual(row["content"], "\n\n".join(TEXT))
        for replacement in ("", byline.replace("15/12", "32/12"), byline.replace("<div>", "<div hidden>"),
                            byline + '<div>Publicado em 15/12/2026 às 17:08</div>'):
            item = extract("agenciabrasil", html.replace(byline, replacement), url)
            self.assertIsNone(item["visible_published_at"])

    async def test_unnews_guid_and_new_body_container(self):
        url = "https://news.un.org/en/story/2026/12/1169002"
        index = rss(url.replace("/en/", "/feed/view/en/"), f"<guid>{url}</guid>")
        body = f'<main><div class="field--name-field-text-column">{BODY}</div></main>'
        with patch.object(transport, "fetch", side_effect=[
            page(PUBLISHERS["unnews"].indexes["world"], index), page(url, body)
        ]):
            [row], stats = await press.collect("unnews")
        self.assertEqual(row["feed_channel"], "unnews_world")
        self.assertEqual(stats["article"], 1)
        self.assertEqual(row["content"], "\n\n".join(TEXT))
        self.assertEqual(list(feed_items("unnews", index.replace(b"<guid>https://news.un.org",
                                                                  b"<guid>https://wrong.org"))), [])
        self.assertEqual(extract("unnews", '<main class="live-blog">' + body + "</main>", url)["lead_reason"],
                         "live_page")

    async def test_deepmind_redirect_to_verified_google_article(self):
        start = "https://deepmind.google/blog/accurate-robust-transcription-for-real-world-audio/"
        end = "https://blog.google/innovation-and-ai/models-and-research/gemini-models/gemini-transcribe-1/"
        html = (TITLE + '<article><section class="article-container"><div class="uni-article-paragraph">'
                '<div class="rich-text">' + BODY + '</div></div><div class="uni-ai-summary"><p>Summary</p>'
                '</div><div class="uni-article-newsletter"><p>Subscribe</p></div></section></article>')

        async def fetch(url, *, allowed, **kw):
            self.assertTrue(allowed(end))
            self.assertFalse(allowed("https://blog.google/account/settings"))
            return page(end + "?utm_source=deepmind", html)

        with patch.object(transport, "fetch", side_effect=fetch):
            [row], _ = await press.collect("deepmind", url=start)
        self.assertEqual((row["discovery_url"], row["hot_url"]), (start, end))
        self.assertEqual(row["content"], "\n\n".join(TEXT))

    def test_anthropic_categories_short_statement_and_product_day(self):
        base = "https://www.anthropic.com"
        for category in ("features", "announcements", "policy", "security", "partnerships", "product"):
            self.assertFalse(press.accepts("anthropic", f"{base}/news/{category}/"))
        html = PAGES["anthropic"][1].format("".join(f"<p>{t}</p>" for t in TEXT[:2]))
        row = extract("anthropic", html, base + "/news/joint-statement-post-quantum-cryptography")
        self.assertEqual(row["release_type"], "short_statement")
        self.assertEqual(row["article_kind"], "article")
        self.assertEqual(extract("anthropic", html, base + "/news/new-model")["article_kind"], "lead")
        html = ('<main><section><p class="eyebrow">September 22, 2026</p></section>'
                + PAGES["anthropic"][1].format(BODY) + "</main>")
        row = extract("anthropic", html, base + "/claude-opus-5-5")
        self.assertEqual(row["article_date"], "2026-09-22")
        self.assertNotIn("article_published_at", row)

    async def test_fed_release_read_only_same_day_web_table(self):
        base = "https://www.federalreserve.gov"
        url = base + "/newsevents/pressreleases/monetary20261209b.htm"
        table_url = base + "/monetarypolicy/fomcprojtabl20261209.htm"
        html = TITLE + PAGES["federalreserve"][1].format(
            '<p>' + TEXT[0] + '</p><p>For media inquiries, ...</p>'
            '<p><a href="/monetarypolicy/files/fomcprojtabl20261209.pdf">PDF</a> | '
            '<a href="/monetarypolicy/fomcprojtabl20261209.htm">Accessible Materials</a></p>'
            '<a href="/monetarypolicy/fomcprojtabl20261210.htm">Other day</a><a href="https://bad.test/">offsite</a>'
        )
        table = ('<div id="content"><h4 id="t">Projections</h4><p id="u" class="tableunit">Percent</p>'
                 '<table aria-labelledby="t u"><tr><th colspan="2">Median</th></tr><tr><td>2026</td>'
                 '<td>3.5</td></tr></table><div class="footnotes">Fourth quarter</div></div>')
        with patch.object(transport, "fetch", side_effect=[page(url, html), page(table_url, table)]) as fetch:
            [row], stats = await press.collect("federalreserve", url=url)
        self.assertEqual([a.args[0] for a in fetch.await_args_list], [url, table_url])
        self.assertEqual(stats["article"], 1)
        self.assertEqual(row["content"], TEXT[0])
        self.assertEqual(len(row["attachments"]), 2)
        [data] = row["tables"]
        self.assertEqual((data["caption"], data["units"], data["footnotes"]),
                         ("Projections", "Percent", "Fourth quarter"))
        self.assertEqual(data["rows"][-1], ["2026", "3.5"])
        self.assertEqual(data["spans"], [[0, 0, "1", "2"]])

    async def test_indianexpress_channels_are_independent_and_paywall_wins(self):
        site = PUBLISHERS["indianexpress"]
        url = "https://indianexpress.com/article/technology/news/item-11005057/"
        body = ('<div id="pcl-full-content"><div class="translation-content-en">'
                '<div id="translation-content-body-11005057">' + BODY + "</div></div></div>")
        with patch.object(transport, "fetch", side_effect=[
            transport.FetchError("timeout", site.indexes["business"]),
            page(site.indexes["technology"], rss(url)),
            page(url, FREE + body + '<div class="paywall"></div>')
        ]):
            [lead], stats = await press.collect("indianexpress", limit=1)
        self.assertEqual((stats["timeout"], stats["restricted"], stats["article"]), (1, 1, 0))
        self.assertEqual(stats["errors"][0]["channel"], "indianexpress_business")
        self.assertNotIn("content", lead)
        self.assertEqual(lead["article_kind"], "lead")
        self.assertEqual(extract("indianexpress", FREE + body, url)["article_kind"], "article")
        self.assertEqual(extract("indianexpress", body, url)["article_kind"], "lead")

    async def test_dawn_403_and_malformed_index_are_not_empty_successes(self):
        url = PUBLISHERS["dawn"].indexes["business"]
        for bad, reason in ((transport.FetchError("http_403", url, 403), "http_403"),
                            (page(url, "<html>no feed"), "malformed_index")):
            with patch.object(transport, "fetch", side_effect=[bad]):
                rows, stats = await press.collect("dawn")
            self.assertEqual(rows, [])
            [error] = stats["errors"]
            self.assertEqual((error["reason"], error["url"]), (reason, url))
            self.assertEqual(error["status"], 403 if reason == "http_403" else 200)
            self.assertEqual(stats["attempted"], 0)

    def test_indianexpress_ad_slots_are_removed_after_checking_access(self):
        url = "https://indianexpress.com/article/technology/news/item-11005057/"
        ads = ('<p class="ad-slot">Buy something</p><p id="gpt_ad_IE_ROS_1">Brand</p>'
               '<p id="taboola-mid-article-personalisation">Partners</p>'
               '<p>Story continues below advertisement</p>'
               '<p class="ie-mobile-ad-carousel-wrapper">Carousel</p>')
        story = (FREE + '<div id="pcl-full-content">' + BODY.replace("</p>", "</p>" + ads, 1)
                 + '<p>Advertisements are one source of revenue for publishers.</p></div>')
        clean = extract("indianexpress", story, url)
        self.assertEqual(clean["content"].split("\n\n"),
                         TEXT + ["Advertisements are one source of revenue for publishers."])
        gated = story.replace('class="ad-slot"', 'class="ad-slot paywall"')
        self.assertEqual(extract("indianexpress", gated, url)["lead_reason"], "restricted")
        self.assertEqual(clean["access"], "free")
        for marker in ('<div class="ie-premium-content-block"></div>',
                       '<div class="subscription-popup">Subscribe to continue</div>',
                       '<p class="container-wall-exclusive">Hidden body</p>', '<p>Subscribe to continue</p>'):
            gated = story.replace("</div>", marker + "</div>")
            self.assertEqual(extract("indianexpress", gated, url)["lead_reason"], "restricted")

    async def test_indianexpress_alternates_channels_and_keeps_free_technology_after_business_timeout(self):
        indexes = PUBLISHERS["indianexpress"].indexes
        first = "https://indianexpress.com/article/business/report-11005050/"
        second = "https://indianexpress.com/article/business/report-11005051/"
        tech = "https://indianexpress.com/article/technology/news/report-11005052/"
        raw = rss(first).replace(b"</channel>", f"<item><title>Next</title><link>{second}</link></item></channel>".encode())
        with patch.object(transport, "fetch", side_effect=[
            page(indexes["business"], raw), page(indexes["technology"], rss(tech)),
            transport.FetchError("timeout", first),
            page(tech, FREE + '<div id="pcl-full-content">' + BODY + '</div>'),
        ]) as fetch:
            rows, stats = await press.collect("indianexpress", limit=2)
        self.assertEqual([row["hot_url"] for row in rows], [first, tech, second])
        self.assertEqual((stats["lead"], stats["article"], fetch.await_count), (2, 1, 4))
        self.assertEqual(rows[1]["access"], "free")

    async def test_indianexpress_slow_details_keep_byline_and_stop_the_batch(self):
        feed = PUBLISHERS["indianexpress"].indexes
        urls = [f"https://indianexpress.com/article/business/market-report-1100505{i}/" for i in range(2)]
        items = "".join(f"""<item><title>Report {n}</title><link>{url}</link>
            <dc:creator>Staff Reporter</dc:creator><description>Teaser</description>
            <pubDate>Mon, 14 Dec 2026 03:10:00 GMT</pubDate></item>""" for n, url in enumerate(urls))
        xml = f'<rss xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>{items}</channel></rss>'
        for reason, status in (("timeout", None), ("http_403", 403), ("http_429", 429)):
            with (
                self.subTest(reason=reason),
                patch.object(transport, "fetch", side_effect=[
                    page(feed["business"], xml), transport.FetchError("timeout", feed["technology"]),
                    transport.FetchError(reason, urls[0], status)
                ]) as fetch,
            ):
                rows, stats = await press.collect("indianexpress", limit=2)
            self.assertEqual([r["hot_url"] for r in rows], urls)
            self.assertTrue(all(r["article_credit"] == "Staff Reporter" and r["feed_published_at"]
                                and "content" not in r and r["article_kind"] == "lead" for r in rows))
            self.assertEqual((stats["skipped_after_refusal"], fetch.await_count), (1, 3))
            self.assertEqual([call.kwargs["retries"] for call in fetch.await_args_list], [2, 2, 2])
            self.assertTrue(all(r["summary"] == "Teaser" for r in rows))
            self.assertEqual(fetch.await_args_list[0].kwargs["before_request"].seconds, 5)

    async def test_stats_cn_partial_batch_isolated_failure(self):
        base = "https://www.stats.gov.cn/sj/zxfb/"
        first, second = [base + f"202612/t20261214_196606{i}.html" for i in (1, 2)]
        html = '<div class="detail-title-des"><p>2026/12/14 09:30</p></div>' + PAGES["stats_cn"][1].format(BODY)
        index = f'<a href="{first}?key=secret">First</a><a href="{second}">Second</a>'
        with patch.object(transport, "fetch", side_effect=[
            page(base, index), transport.FetchError("route_rejected", "https://evil.test/?key=secret"),
            page(second, html),
        ]):
            [row], stats = await press.collect("stats_cn")
        self.assertNotIn("secret", json.dumps(stats))
        self.assertEqual(row["article_published_at"], "2026-12-14T09:30:00+08:00")
        [error] = stats["errors"]
        self.assertEqual((error["stage"], error["url"], error["host"]), ("detail", first, "evil.test"))

    def test_worldbank_old_nested_articles_and_duplicate_cards(self):
        url = "https://blogs.worldbank.org/en/opendata/new-world-bank-country-classifications-income-level-2020-2021"
        [row] = html_items("worldbank", f'<a href="{url}"></a><a href="{url}">Named</a>', url)
        self.assertEqual(row["hot_label"], "Named")
        body = '<div class="field--name-field-html-area">' + BODY + '</div><time>July 01, 2020</time>'
        fields = extract("worldbank", PAGES["worldbank"][1].format(body), url)
        self.assertEqual((fields["article_date"], fields["content"]), ("2020-07-01", "\n\n".join(TEXT)))


    async def test_slow_url_does_not_discard_completed_details(self):
        links = [f"https://en.yna.co.kr/view/AEN2026121400360032{i}" for i in (0, 1)]
        board = [{"hot_url": url, "hot_label": "News"} for url in links]

        async def fetch(url, **kw):
            if url == links[1]:
                await asyncio.sleep(10)
            return page(url, BOARDS["yna"][1].format(BODY))

        with patch.dict("os.environ", HOTDAY_SOURCE_TIMEOUT="1"), patch.object(transport, "fetch", side_effect=fetch):
            [row], stats = await press.collect("yna", board=board)
        self.assertEqual(row["hot_url"], links[0])
        self.assertEqual(stats["source_timeout"], 1)
        self.assertEqual(stats["errors"][0]["url"], links[1])
