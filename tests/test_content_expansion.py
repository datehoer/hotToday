"""Offline coverage of expansion sources. No live API keys or publisher calls."""

import json
import os
import unittest
from io import BytesIO
from unittest.mock import patch

from collector import expansion, transport
from collector.expansion import articles, pdf_sample
from collector.expansion.sources import SITES, endpoints

HTML = {
    "anthropic_research": ("/research/a-new-discovery", '<article><div data-article-body>{}</div></article>'),
    "google_research": ("/blog/testing-river-models/", '<div class="blog-detail-wrapper">{}</div>'),
    "mistral": ("/news/model-3", '<main><article><div class="prose">{}</div></article></main>'),
    "meta_ai": ("/blog/model-report/", '<article itemprop="articleBody">{}</article>'),
    "nvidia_news": ("/news/new-platform", '<div class="article-body">{}</div>'),
    "bea": ("/news/2026/gdp-second-estimate", '<div class="release-body">{}</div>'),
    "meti": ("/english/press/2026/1203_001.html", '<div id="mainContents">{}</div>'),
    "rbi": ("/Scripts/AnnualReportPublications.aspx?Id=1512", '<div id="divContent">{}</div>'),
    "mas": ("/news/media-releases/2026/new-order", '<div class="mas-rich-text">{}</div>'),
    "uk_cma": ("/cma-cases/provider-merger-inquiry", '<div class="gem-c-govspeak">{}</div>'),
    "uk_nao": ("/reports/digital-patient-records/", '<article><div class="entry content">{}</div></article>'),
    "esa": ("/media-advisories/agency-meeting", '<div class="article__block">{}</div>'),
}
FEED = {
    "tomshardware": "/tech-industry/semiconductors/new-test",
    "science_news": "/content/article/new-study",
    "nature_news": "/articles/d41586-026-04090-z",
    "nature_research": "/articles/s41586-026-11131-0",
    "cna": "/business/banking-rules-123456",
}
HK_PATH = "/listedco/listconews/sehk/2026/1215/2026121500021.pdf"
HK_URL = "https://www.hkexnews.hk" + HK_PATH
HK_ITEM = {"webPath": HK_PATH, "title": "Disclosure", "newsId": 42, "lTxt": "Annual report",
           "stock": [{"sc": "01234", "sn": "Example"}], "relTime": "15/12/2026 08:00"}
PARAGRAPHS = "".join(f"<p>Evidence {i} has a specific number and a provenance statement about the source.</p>"
                     for i in range(4))


def address(key, path):
    return "https://" + SITES[key].host + path


def feed(url, extra=""):
    return f'''<rss xmlns:dc="http://purl.org/dc/elements/1.1/"
                   xmlns:content="http://purl.org/rss/1.0/modules/content/"
                   xmlns:cf="https://www.futureplc.com/rss/content-flags">
    <channel><item><link>{url}</link><title>Headline</title>
    <description>Unverified teaser</description><dc:creator>Author</dc:creator>
    <dc:date>2026-12-14
T03:10:00
Z</dc:date>{extra}</item></channel></rss>'''


class SourceTests(unittest.IsolatedAsyncioTestCase):
    async def run_source(self, key, fixtures, **kwargs):
        self.requests = []

        async def get(url, *, allowed, **options):
            self.assertTrue(allowed(url), url)
            self.assertFalse(allowed("https://attacker.example/"))
            self.requests.append((url, options))
            result = fixtures[url]
            if isinstance(result, Exception):
                raise result
            if isinstance(result, dict):
                result = json.dumps(result)
            if isinstance(result, str):
                result = result.encode()
            return transport.Response(result, result.decode(errors="replace"), url, 200, {})

        with patch.object(transport, "fetch", get):
            return await expansion.collect(key, **kwargs)

    def test_exact_routes_and_metadata(self):
        keys = set(HTML) | set(FEED) | {"artificial_analysis", "hkexnews", "bcb"}
        self.assertEqual(set(expansion.SOURCES), keys)
        for key in keys:
            self.assertTrue({"name", "type", "country", "language", "category", "interval_seconds"}
                            <= expansion.SOURCES[key].keys())
            for endpoint in endpoints(key):
                self.assertFalse(expansion.accepts(key, endpoint), endpoint)
        paths = {k: v[0] for k, v in HTML.items()} | FEED | {
            "artificial_analysis": "/models/one-model", "hkexnews": HK_PATH,
            "bcb": "/controleinflacao/comunicadoscopom",
        }
        for key, path in paths.items():
            url = address(key, path)
            self.assertTrue(expansion.accepts(key, url), url)
            for invalid in (url + "#x", url + "?url=https://example.com", url + "&q=x",
                            url.replace("https://", "http://"), url.replace("https://", "https://me@"),
                            address(key, "/admin"), address(key, "/../" + path.lstrip("/"))):
                self.assertFalse(expansion.accepts(key, invalid), invalid)
        self.assertFalse(expansion.accepts("anthropic_research", "https://www.anthropic.com/news/update"))
        self.assertFalse(expansion.accepts("uk_cma", "https://www.gov.uk/cma-cases/email-signup"))
        self.assertFalse(expansion.accepts("nature_news", "https://www.nature.com/articles/s41586-026-11527-y"))
        self.assertFalse(expansion.accepts("google_research", "https://research.google/blog/2026"))
        self.assertTrue(expansion.accepts("rbi", "https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx?prid=61234"))

    async def test_html_discovery_details_dedup_dates_tables_and_links(self):
        for key, (path, template) in HTML.items():
            with self.subTest(key=key):
                index = f'<li><time datetime="2026-12-08"></time><a href="{path}">Public report</a></li>'
                detail = template.format(
                    PARAGRAPHS + '<a href="https://doi.org/10.1000/abc">Paper</a>'
                    '<a href="javascript:bad()">bad</a><aside><p>Ad copy</p></aside>'
                    '<table><caption>Table 1 (millions)</caption>'
                    '<tr><th>Year</th><th>INR</th></tr><tr><td>2026</td><td>42</td></tr></table>'
                )
                url = address(key, path)
                fixtures = {u: index * 2 for u in endpoints(key)}
                if key == "mas":
                    fixtures[endpoints(key)[0]] = f'<main><div class="mas-card-news__body">{index*2}</div></main>'
                if key == "mistral":
                    fixtures[endpoints(key)[0]] = ("<rss><channel><item><title>Public report</title>"
                        f"<link>{url}</link><pubDate>2026-12-08</pubDate></item></channel></rss>")
                elif key == "esa":
                    fixtures[endpoints(key)[0]] = {"hits":{"mediaAdvisory":{"results":[{
                        "category":"media", "contentType":"media-advisory", "title":"Public report",
                        "date":"08 Dec. 2026", "cta":[{"url":path}]
                    }]}}}
                fixtures[url] = detail
                rows, stats = await self.run_source(key, fixtures)
                self.assertEqual(stats["article"], 1)
                row, = rows
                self.assertEqual(row["hot_url"], url)
                self.assertEqual(row["article_date"], "2026-12-08")
                self.assertNotIn("article_published_at", row)
                self.assertEqual(row["original_publisher"], "Anthropic" if key == "anthropic_research" else key)
                self.assertNotIn("Ad copy", row["content"])
                self.assertIn("Table 1 (millions)\nYear | INR\n2026 | 42", row["content"])
                self.assertEqual(row["tables"][0]["rows"][-1], ["2026", "42"])
                self.assertEqual([a["type"] for a in row["attachments"]], ["doi"])
                self.assertEqual(len(self.requests), len(endpoints(key)) + 1)

    async def test_meti_dated_indexes_merge_before_limit_and_skip_contacts(self):
        jpn, eng = endpoints("meti")
        self.assertTrue(jpn.endswith("/press/index.html"))
        recent = address("meti", "/english/press/2026/12/20261211002.html")
        newest = address("meti", "/press/2026/12/20261215005.html")
        self.assertTrue(expansion.accepts("meti", address("meti", "/english/press/2026/1101-001.html")))
        for path in ("/press/2026/12/20261115005.html", "/press/2026/13/20261315005.html",
                     "/press/2026/12/20251215005.html", "/press/2026/12/index.html"):
            self.assertFalse(expansion.accepts("meti", address("meti", path)))
        article = ('<div id="main"><div class="main"><div class="border_box">Intro</div>'
                   f'<div class="textArea">{PARAGRAPHS}</div><p>Contact information</p></div></div>')
        fixtures = {
            eng: ('<dl><dt>Nov 21, 2026</dt><dd><a href="/english/press/2026/1121_001.html">Old</a></dd>'
                  f'<dt>Dec 11, 2026</dt><dd><a href="{recent}">Recent</a></dd></dl>'),
            jpn: f'<div class="txt_box"><p>2026年12月15日</p><a href="{newest}">New</a></div>',
            recent: article, newest: article,
        }
        rows, stats = await self.run_source("meti", fixtures, limit=2)
        self.assertEqual(stats["article"], 2)
        self.assertEqual([(r["hot_url"], r["article_date"]) for r in rows],
                         [(newest, "2026-12-15"), (recent, "2026-12-11")])
        self.assertEqual(rows[0]["language"], "ja")
        self.assertTrue(rows[0]["content"].startswith("Intro"))
        self.assertIn("Evidence 3", rows[0]["content"])
        self.assertNotIn("Contact information", rows[0]["content"])
        self.assertIsInstance(self.requests[0][1]["before_request"], transport.RequestPacer)
        self.assertTrue(all(opts["before_request"] is self.requests[0][1]["before_request"]
                            for _, opts in self.requests))

    async def test_meti_stops_on_empty_202_or_rate_limit_and_keeps_existing_leads(self):
        jpn, eng = endpoints("meti")
        rows, stats = await self.run_source("meti", {jpn: transport.FetchError("http_202", jpn, 202)})
        self.assertEqual((rows, stats["http_202"], len(self.requests)), ([], 1, 1))
        rows, stats = await self.run_source("meti", {
            jpn: '<a href="/press/2026/12/20261211002.html">Report</a>',
            eng: transport.FetchError("http_429", eng, 429),
        })
        self.assertEqual((stats["lead"], stats["http_429"], len(self.requests)), (1, 1, 2))
        self.assertEqual(rows[0]["hot_label"], "Report")

    async def test_mas_uses_only_homepage_news_cards_and_main_article(self):
        index, = endpoints("mas")
        self.assertEqual(index, "https://www.mas.gov.sg/")
        url = address("mas", HTML["mas"][0])
        nav = '<a href="/news/media-releases/2024/stale">Old navigation link</a>'
        card = ('<div class="mas-card-news__body"><div class="mas-ancillaries">'
                f'<div>14 December 2026</div></div><a href="{url}">Card title</a></div>')
        page = ('<h1>MAS logo</h1><main><h1>New release</h1><div class="mas-ancillaries">'
                '<span>Published Date: 14 December 2026</span></div>'
                f'<div class="_mas-typeset mas-rte-content">{PARAGRAPHS}<p>*****</p></div></main>')
        rows, stats = await self.run_source("mas", {index: f'<main>{nav}{card}</main>', url: page})
        self.assertEqual(stats["article"], 1)
        self.assertEqual(rows[0]["hot_label"], "New release")
        self.assertEqual(rows[0]["source_record"]["article_date"], "2026-12-14")
        self.assertEqual(rows[0]["article_date"], "2026-12-14")
        self.assertNotIn("***", rows[0]["content"])

    async def test_rbi_current_releases_not_starved_by_annual_chapters(self):
        annual, notices = endpoints("rbi")
        pages = {
            annual: "".join(f'<a href="AnnualReportPublications.aspx?Id={i}">Annual {i}</a>' for i in range(1, 26)),
            notices: "".join(f'<a href="BS_PressReleaseDisplay.aspx?prid={i}">Notice {i}</a>' for i in range(1, 7))
        }
        rows, _ = await self.run_source("rbi", pages, limit=4, include_details=False)
        self.assertEqual([r["hot_label"] for r in rows], ["Notice 1", "Notice 2", "Notice 3", "Annual 1"])

    async def test_direct_detail_only_and_release_fields(self):
        url = address("bea", HTML["bea"][0])
        html = '''<article><h1>News Release</h1><h1>GDP (Second Estimate)</h1>
          <div class="field--name-field-release-date">
          EMBARGOED UNTIL RELEASE AT 8:30 a.m. EST, Wednesday, November 25, 2026</div>
          <div class="release-body"><p>Real GDP was revised up 0.9 percentage point.</p></div>
          <a href="/data/original.xlsx">Original data</a></article>'''
        rows, stats = await self.run_source("bea", {url: html}, url=url)
        self.assertEqual(stats["article"], 1)
        self.assertEqual(rows[0]["hot_label"], "GDP (Second Estimate)")
        self.assertEqual(rows[0]["article_published_at"], "2026-11-25T08:30:00-05:00")
        self.assertEqual(rows[0]["attachments"][0]["type"], "xlsx")
        self.assertEqual(len(self.requests), 1)
        rows, stats = await self.run_source("bea", {}, url=url + "?test=1")
        self.assertEqual((rows, stats["route_rejected"], self.requests), ([], 1, []))

    async def test_unavailable_index_fails_not_success(self):
        url, = endpoints("mas")
        for response, reason in [
            (transport.FetchError("http_403", url, 403), "http_403"),
            ("<title>Maintenance</title>", "maintenance"), ("<h1>Empty</h1>", "empty_index"),
        ]:
            rows, stats = await self.run_source("mas", {url: response})
            self.assertEqual(rows, [])
            self.assertEqual(stats["errors"][0]["reason"], reason)
            self.assertEqual(stats["errors"][0]["stage"], "index")

    async def test_restricted_and_refused_details_keep_only_feed_metadata(self):
        for source in ("science_news", "nature_news"):
            url = address(source, FEED[source])
            index, = endpoints(source)
            for response in (transport.FetchError("http_403", url, 403),
                             ('<script type="application/ld+json">{"@type":"Article",'
                             '"isAccessibleForFree":false}</script>'
                             f'<div class="article-body">{PARAGRAPHS}</div>')):
                rows, stats = await self.run_source(source, {index: feed(url), url: response})
                self.assertEqual(stats["lead"], 1)
                self.assertEqual(rows[0]["content"], "")
                self.assertEqual(rows[0]["article_credit"], "Author")
                if source == "nature_news":
                    self.assertEqual(rows[0]["summary"], "Unverified teaser")
                self.assertEqual(rows[0]["article_published_at"], "2026-12-14T03:10:00+00:00")
                self.assertEqual(stats["errors"][0]["stage"], "detail")
        rows, stats = await self.run_source("science_news", {
            endpoints("science_news")[0]: '<!DOCTYPE rss [<!ENTITY x "unsafe">]><rss/>',
        })
        self.assertEqual((rows, stats["invalid_index"]), ([], 1))

    async def test_toms_public_full_text_only(self):
        url = address("tomshardware", FEED["tomshardware"])
        index, = endpoints("tomshardware")
        for paid, details, kind in (("true", True, "lead"), ("false", True, "article"), ("false", False, "lead")):
            markup = feed(url, f'''<cf:isPaid>{paid}</cf:isPaid><cf:isSponsored>false</cf:isSponsored>
                <content:encoded><![CDATA[{PARAGRAPHS}]]></content:encoded>''')
            rows, _ = await self.run_source("tomshardware", {index: markup}, include_details=details)
            self.assertEqual(rows[0]["article_kind"], kind)
            self.assertEqual(len(self.requests), 1)
            self.assertNotIn("teaser", rows[0]["content"])
            self.assertEqual(bool(rows[0]["content"]), kind == "article")

    async def test_google_credit_and_anthropic_calendar_day(self):
        google = address("google_research", HTML["google_research"][0])
        page = ('<div class="basic-hero--blog-detail__description"><p>December 8, 2026</p>'
                '<p>Research team</p></div><div class="blog-detail-wrapper">' + PARAGRAPHS + '</div>')
        details, reason = articles.extract("google_research", google, page)
        self.assertIsNone(reason)
        self.assertEqual((details["article_credit"], details["article_date"]), ("Research team", "2026-12-08"))
        article = ('<meta property="article:published_time" content="2026-12-08T00:00:00.000Z">'
                   '<article><time datetime="2026-12-08"></time><div data-article-body>'
                   '<blockquote>Research summary.</blockquote>' + PARAGRAPHS + '</div></article>')
        details, reason = articles.extract("anthropic_research", address("anthropic_research", HTML["anthropic_research"][0]), article)
        self.assertIsNone(reason)
        self.assertIn("Research summary.", details["content"])
        self.assertNotIn("article_published_at", details)
        self.assertEqual(details["article_date"], "2026-12-08")

    async def test_news_section_and_public_body_are_required(self):
        for source, css in (("science_news", "article-body"), ("nature_news", "c-article-body")):
            target = address(source, FEED[source])
            markup = (f'<meta name="dc.type" content="News"><meta name="access" content="Yes">'
                      f'<div class="{css}">{PARAGRAPHS}</div>')
            rows, stats = await self.run_source(source, {endpoints(source)[0]: feed(target), target: markup})
            self.assertEqual(stats["article"], 1)
            self.assertIn("Evidence 1", rows[0]["content"])
            restricted = markup.replace('content="News"', 'content="Opinion"')
            if source == "nature_news":
                self.assertEqual(articles.extract(source, target, restricted)[1], "unconfirmed_section")
            hidden = markup.replace("<p>", '<p aria-hidden="true">')
            self.assertNotIn("content", articles.extract(source, target, hidden)[0])

    async def test_nature_guest_navigation_is_independent_of_access_and_challenge(self):
        url = address("nature_news", FEED["nature_news"])
        markup = ('<meta name="access" content="Yes"><meta name="dc.type" content="News">'
                  f'<nav>Log in</nav><div class="c-article-body">{PARAGRAPHS}'
                  '<div data-ad-slot="inline"><p>Promoted product</p>'
                  '<a href="https://doi.org/10.1234/marketing">Sponsor</a></div></div>')
        fields, reason = articles.extract("nature_news", url, markup)
        self.assertIsNone(reason)
        self.assertIn("Evidence 1", fields["content"])
        self.assertNotIn("Promoted product", fields["content"])
        self.assertEqual(fields["attachments"], [])
        self.assertEqual(articles.extract("nature_news", url, "<title>Client Challenge</title>"),
                         ({}, "unavailable"))

    async def test_nature_long_access_preview_is_never_full_text(self):
        url = address("nature_news", FEED["nature_news"])
        for marker in ('<meta name="access" content="No">', '<div class="app-access-wall">Sign in</div>',
                       '<div data-test="access-teaser">Preview</div>', '<div class="article__teaser"></div>'):
            markup = ('<meta name="dc.type" content="News">' + marker
                      + f'<div class="c-article-body">{PARAGRAPHS * 4}</div>')
            fields, reason = articles.extract("nature_news", url, markup)
            self.assertEqual(reason, "restricted")
            self.assertNotIn("content", fields)

    async def test_nature_open_research_is_separate_from_news_and_not_a_preview(self):
        url = address("nature_research", FEED["nature_research"])
        page = ('<meta name="dc.type" content="OriginalPaper"><meta name="access" content="Yes">'
                '<meta name="dc.date" content="2026-12-09"><div class="c-article-body">'
                f'<section data-title="Main"><h2 id="Sec1">Main</h2>{PARAGRAPHS}</section>'
                '<section data-title="References"><h2 id="Bib1">References</h2><p>Reference</p></section></div>')
        fields, reason = articles.extract("nature_research", url, page)
        self.assertIsNone(reason)
        self.assertEqual(fields["access"], "free")
        self.assertEqual(fields["article_date"], "2026-12-09")
        self.assertNotIn("Reference", fields["content"])
        for markup in (page.replace('content="Yes"', 'content="No"'),
                       page.replace('name="access"', 'name="unknown"'),
                       page.replace("OriginalPaper", "Erratum"), page.replace("Sec1", "Abs1")):
            self.assertNotIn("content", articles.extract("nature_research", url, markup)[0])
        corrections = feed(url).replace("Headline", "Publisher Correction: Old paper").encode()
        self.assertEqual(list(articles.feed_items("nature_research", corrections)), [])

    async def test_nature_identity_redirect_keeps_public_address_and_stops(self):
        url = address("nature_news", FEED["nature_news"])
        other = url.replace("04090-z", "04068-x")
        xml = feed(url).replace("</channel>", f"<item><link>{other}</link><title>More</title></item></channel>")

        async def read(target, *args):
            if target == endpoints("nature_news")[0]:
                return transport.Response(xml.encode(), xml, target, 200, {})
            self.assertEqual(target, url)
            return transport._redirect(target, "https://idp.nature.com/authorize?code=sensitive", 303)

        with (patch.object(transport, "_read", side_effect=read) as request,
              patch.object(transport.RequestPacer, "__call__", return_value=None)):
            rows, stats = await expansion.collect("nature_news", limit=2)
        self.assertEqual((request.await_count, stats["lead"], stats["skipped_after_refusal"]), (2, 2, 1))
        self.assertEqual(stats["errors"], [
            {"stage": "detail", "reason": "identity_redirect", "url": url, "status": 303}
        ])
        self.assertNotIn("sensitive", repr((rows, stats)))

    async def test_mas_maintenance_wins_over_links_and_article_markup(self):
        index, = endpoints("mas")
        url = address("mas", HTML["mas"][0])
        interrupted = (f'<title> Maintenance </title><a href="{url}">News</a>'
                       f'<div class="mas-rich-text">{PARAGRAPHS}</div>')
        rows, stats = await self.run_source("mas", {index: interrupted})
        self.assertEqual(rows, [])
        self.assertEqual(stats["errors"], [
            {"stage": "index", "reason": "maintenance", "url": index, "status": 200}
        ])
        self.assertEqual(articles.extract("mas", url, interrupted), ({}, "maintenance"))

    async def test_cma_first_release_and_revision_are_separate(self):
        target = address("uk_cma", HTML["uk_cma"][0])
        html = ('<meta name="govuk:first-published-at" content="2026-04-23T07:30:54+01:00">'
                '<meta name="govuk:public-updated-at" content="2026-12-14T16:36:35Z">'
                '<main><h1>Case</h1><dl><dt class="gem-c-metadata__term">Case state:</dt>'
                '<dd>Open</dd></dl><div class="gem-c-govspeak">' + PARAGRAPHS + '</div></main>')
        rows, _ = await self.run_source("uk_cma", {target: html}, url=target)
        self.assertEqual(rows[0]["article_published_at"], "2026-04-23T07:30:54+01:00")
        self.assertEqual(rows[0]["article_updated_at"], "2026-12-14T16:36:35+00:00")
        self.assertEqual(rows[0]["case_details"]["Case state"], "Open")

    async def test_credentials_default_off_and_cna_stays_metadata_only(self):
        with patch.dict(os.environ, {"HOTDAY_CNA_RSS_AUTHORIZED": "", "ARTIFICIAL_ANALYSIS_API_KEY": "",
                                    "HOTDAY_ARTIFICIAL_ANALYSIS_AUTHORIZED": "1"}):
            for key in ("cna", "artificial_analysis"):
                rows, stats = await self.run_source(key, {})
                self.assertEqual((rows, stats["authorization_required"], self.requests), ([], 1, []))
        with patch.dict(os.environ, {"HOTDAY_CNA_RSS_AUTHORIZED": "1"}):
            link = address("cna", FEED["cna"])
            rows, stats = await self.run_source("cna", {u: feed(link) for u in endpoints("cna")}, url=link)
            self.assertEqual(stats["lead"], 1)
            self.assertEqual(rows[0]["content"], "")
            self.assertEqual(rows[0]["article_credit"], "")
            self.assertEqual({u for u, _ in self.requests}, set(endpoints("cna")))

    async def test_artificial_analysis_auth_is_fixed_to_one_endpoint(self):
        api, = endpoints("artificial_analysis")
        target = "https://artificialanalysis.ai/models/example-model"
        models = [{"slug": "other", "id": "b", "name": "Different"},
                  {"slug": "example-model", "id": "a", "name": "Example",
                   "model_creator": {"name": "Example lab"}, "pricing": {"price_1m_input_tokens": 0.01},
                   "median_output_tokens_per_second": 43.2, "evaluations": {"benchmark_v2": 0.73}}]
        env = {"HOTDAY_ARTIFICIAL_ANALYSIS_AUTHORIZED": "1", "ARTIFICIAL_ANALYSIS_API_KEY": "fixture-value"}
        with patch.dict(os.environ, env):
            rows, stats = await self.run_source("artificial_analysis", {api: {"data": models}}, url=target)
            self.assertEqual(self.requests[0][1]["headers"], {"x-api-key": "fixture-value"})
            self.assertEqual(stats["dataset"], 1)
            self.assertEqual(rows[0]["model"]["evaluations.benchmark_v2"], 0.73)
            self.assertIn("price_1m_input_tokens", rows[0]["content"])
            self.assertNotIn("fixture-value", json.dumps([rows, stats]))
            with patch.object(transport, "_read", return_value=target) as network:
                rows, stats = await expansion.collect("artificial_analysis")
                network.assert_awaited_once()
                self.assertEqual((rows, stats["route_rejected"]), ([], 1))

    async def test_bcb_matches_by_meeting_and_day_with_derived_basis_points(self):
        announcements, history = endpoints("bcb")
        releases = [{"titulo": f"Meeting {n}", "nro_reuniao": n, "dataReferencia": "2026-10-02"} for n in (14, 13)]
        rates = [{"NumeroReuniaoCopom": 13, "MetaSelic": 14, "DataReuniaoCopom": "2026-09-01T03:00:00Z"},
                 {"NumeroReuniaoCopom": 14, "MetaSelic": 13.75, "DataReuniaoCopom": "2026-10-02T03:00:00Z"}]
        rows, stats = await self.run_source("bcb", {announcements: {"conteudo": releases},
                                                    history: {"conteudo": rates}})
        self.assertEqual((stats["dataset"], stats["lead"]), (1, 1))
        self.assertEqual(len({r["event_key"] for r in rows}), 2)
        self.assertEqual(rows[0]["article_date"], "2026-10-02")
        self.assertIn("-25", rows[0]["content"])
        self.assertEqual(rows[1]["content"], "")
        self.assertEqual(stats["missing_matching_rate"], 1)

    async def test_hkex_english_disclosures_and_pdf_fallback(self):
        endpoint, = endpoints("hkexnews")
        index = {"newsInfoLst": [HK_ITEM, HK_ITEM, {**HK_ITEM, "webPath": HK_PATH.replace(".pdf", "_c.pdf")}]}
        rows, stats = await self.run_source("hkexnews", {endpoint: index})
        self.assertEqual(stats["dataset"], 1)
        self.assertEqual(rows[0]["article_published_at"], "2026-12-15T08:00:00+08:00")
        self.assertIn("01234", rows[0]["content"])
        self.assertEqual(len(self.requests), 1)
        rows, stats = await self.run_source("hkexnews", {endpoint: index, HK_URL: b"<html>blocked</html>"}, url=HK_URL)
        self.assertEqual(stats["invalid_pdf"], 1)
        self.assertEqual(rows[0]["article_kind"], "dataset")
        self.assertEqual(self.requests[-1][1]["types"], {"application/pdf"})
        self.assertEqual(self.requests[-1][1]["max_bytes"], 3 * 1024 * 1024)

    async def test_pdf_worker_limits_pages_and_preserves_units(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        pdf = PdfWriter()
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        for i in range(7):
            page = pdf.add_blank_page(width=300, height=300)
            stream = DecodedStreamObject()
            stream.set_data(f"BT /F1 14 Tf 20 250 Td (Amount {10+i} HKD million) Tj ET".encode())
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
            page[NameObject("/Contents")] = pdf._add_object(stream)
        raw = BytesIO()
        pdf.write(raw)
        endpoint, = endpoints("hkexnews")
        rows, stats = await self.run_source("hkexnews", {
            endpoint: {"newsInfoLst": [HK_ITEM]}, HK_URL: raw.getvalue()}, url=HK_URL)
        self.assertEqual(stats["errors"], [])
        self.assertEqual(rows[0]["attachments"][0]["pages"], [1, 2, 3, 4, 5])
        self.assertEqual(rows[0]["attachments"][0]["page_count"], 7)
        self.assertIn("Page 5\nAmount 14 HKD million", rows[0]["content"])
        self.assertNotIn("Page 6", rows[0]["content"])
        full = await pdf_sample.sample(raw.getvalue(), full=True)
        self.assertEqual(len(full["pages"]), 7)
        self.assertIn("Amount 16 HKD million", full["pages"][-1]["text"])
        pdf.add_blank_page(width=300, height=300)
        incomplete = BytesIO()
        pdf.write(incomplete)
        with self.assertRaisesRegex(ValueError, "pdf_incomplete"):
            await pdf_sample.sample(incomplete.getvalue(), full=True)
        with self.assertRaisesRegex(ValueError, "invalid_pdf"):
            await pdf_sample.sample(b"%PDF-" + b"x" * pdf_sample.MAX_BYTES)


class OfficialPageTests(unittest.TestCase):
    def test_mistral_article_takes_precedence_over_form(self):
        url = address("mistral", "/news/physics-model/")
        body = ('<main><article id="blogpost"><h1>Physics</h1><section><p>Evidence one</p>'
                '<p>Back to Blog</p></section><form><div class="prose"><p>Sign up</p></div></form>'
                '<mistral-section-blog-footer><p>More news</p></mistral-section-blog-footer></article></main>')
        data, reason = articles.extract("mistral", url, body)
        self.assertIsNone(reason)
        self.assertEqual(data["content"], "Evidence one")
        self.assertFalse(expansion.accepts("mistral", "https://mistral.ai/news/rss"))

    def test_meta_date_and_body_exclude_newsletter(self):
        url = address("meta_ai", "/blog/example-release/")
        markup = ('<div class="_7h8s"><span class="_amum">July 9, 2026</span>'
                  '<div class="_amgj"><p>Model report</p><div class="_amh_">'
                  '<p>Our latest updates delivered to your inbox</p></div></div></div>')
        data, reason = articles.extract("meta_ai", url, markup)
        self.assertIsNone(reason)
        self.assertEqual(data["article_date"], "2026-07-09")
        self.assertEqual(data["content"], "Model report")

    def test_rbi_release_header_and_tables(self):
        url = address("rbi", "/Scripts/BS_PressReleaseDisplay.aspx?prid=123")
        markup = ('<h1>Press Releases</h1><div id="doublescroll"><table class="brd-ptable1">'
                  '<tr><td class="tableheader"><b>Date : Dec 15, 2026</b></td></tr>'
                  '<tr><td class="tableheader"><b>Money Market Operations</b></td></tr>'
                  '<tr class="tablecontent1"><td><table class="MMO"><tr><td>'
                  '<table><tr><td>Rate</td><td>1.25</td></tr></table>'
                  '</td></tr></table></td></tr></table></div>')
        data, reason = articles.extract("rbi", url, markup)
        self.assertIsNone(reason)
        self.assertEqual(data["article_date"], "2026-12-15")
        self.assertEqual(data["hot_label"], "Money Market Operations")
        self.assertEqual(data["tables"][0]["rows"], [["Rate", "1.25"]])
        self.assertEqual(data["content"].count("1.25"), 1)

    def test_rbi_attachment_only_is_not_an_article(self):
        url = address("rbi", "/Scripts/AnnualReportPublications.aspx?Id=123")
        markup = ('<div id="doublescroll"><table class="tablebg"><tr><td>'
                  '<a href="https://rbidocs.rbi.org.in/report.PDF">PDF</a>'
                  '<p>Index</p></td></tr></table></div>')
        data, reason = articles.extract("rbi", url, markup)
        self.assertEqual(reason, "missing_text")
        self.assertEqual(data["article_kind"], "lead")
        self.assertEqual(data["attachments"][0]["type"], "pdf")

    def test_esa_official_advisories_only(self):
        base = {"category":"media", "contentType":"media-advisory", "title":"Invitation",
                "date":"07 Dec. 2026"}
        rows = [{**base, "cta":[{"url":u}]} for u in
                ("https://unknown.test/advisories", "/media-advisories/../../other",
                 "/media-advisories/news-media/mission-sample")]
        data = json.dumps({"hits":{"mediaAdvisory":{"results":rows}}})
        row, = articles.esa_items(data)
        self.assertEqual(row["article_date"], "2026-12-07")
        self.assertTrue(expansion.accepts("esa", address("esa", "/Newsroom/Press_Releases/Old_story")))
        markup = ('<main><span class="favorites-views__count">07 DEC. 2026</span>'
                  '<section class="articles-modules__text-only"><p>Mission news</p></section>'
                  '<section class="articles-modules__share"><p>Share button</p></section></main>')
        result, reason = articles.extract("esa", row["hot_url"], markup)
        self.assertIsNone(reason)
        self.assertEqual(result["content"], "Mission news")
        self.assertEqual(result["article_date"], row["article_date"])
