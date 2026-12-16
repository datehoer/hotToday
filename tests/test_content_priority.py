"""End-to-end first-batch source tests with fictional HTTP responses only."""

import json
import os
import unittest
from base64 import b64encode
from io import BytesIO
from unittest.mock import patch

from openpyxl import Workbook

from collector import network, priority, transport
from collector.priority import articles, benchmarks, bls_data, economics


def feed(*urls):
    return '<rss xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>' + "".join(
        f"""<item><link>{url}</link><title>News {i}</title><dc:creator>Writer Example</dc:creator>
        <pubDate>Wed, 09 Dec 2026 16:00:00 GMT</pubDate>
        <description>Preview only</description></item>""" for i, url in enumerate(urls)
    ) + "</channel></rss>"


def workbook():
    book = Workbook()
    sheet = book.active
    sheet.title = "datacenter - closed"
    sheet.append([None, None, None, None, None, "Result"])
    sheet.append([None, None, None, None, "Model", "sample-99.9", None, "sample"])
    sheet.append([None, None, None, None, "Scenario", "Offline", "Server", "SingleStream"])
    sheet.append([None, None, None, None, "Units", "Samples/s", "Queries/s", "Latency (s)"])
    sheet.append(["ID", "Submitter", "System", "Accelerator", "Total Accelerators"])
    sheet.append(["6.1-0042", "Example Lab", "machine", "GPU", 8, 235.4, 0, 0.001])
    book.copy_worksheet(sheet).title = "edge - closed"
    out = BytesIO()
    book.save(out)
    book.close()
    return out.getvalue()


class Priority(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, HOTDAY_BLS_API_KEY="",
                                     HOTDAY_ARS_SUBPOOL_NODE="", HOTDAY_BLS_SUBPOOL_NODE=""))
        self.pages = {}
        self.calls = []

        async def fake(url, *, allowed, **kwargs):
            self.assertTrue(allowed(url), url)
            self.assertFalse(allowed("https://example.invalid/untrusted"))
            self.calls.append((url, kwargs))
            data = self.pages[url]
            if isinstance(data, transport.FetchError):
                raise data
            if isinstance(data, int):
                raise transport.FetchError(f"http_{data}", url, data)
            body = data if isinstance(data, bytes) else data.encode()
            return transport.Response(body, body.decode(errors="replace"), url, 200, {})

        self.enterContext(patch.object(transport, "fetch", fake))

    async def get(self, source, **kwargs):
        rows, stats = await priority.collect(source, **kwargs)
        json.dumps([rows, stats], allow_nan=False)
        for row in rows:
            self.assertTrue(priority.accepts(source, row["hot_url"]))
            self.assertTrue(row["hot_label"] and row["original_publisher"] and row["original_url"])
            self.assertTrue(all(isinstance(i, dict) for i in row["tables"] + row["attachments"]))
            self.assertEqual(bool(row["content"]), row["article_kind"] != "lead")
        return rows, stats

    async def test_routes_are_source_specific(self):
        self.assertEqual(set(priority.SOURCES), {
            "deepseek_updates", "qwen", "metr", "anthropic_engineering", "mlperf", "ars_ai",
            "tsmc_ir", "sec_edgar", "bls", "bls_data"})
        for source, url in {
            "qwen": "https://qwen.ai/blog?id=test&redirect=evil",
            "metr": "https://metr.org/assets/task_results_1_1.yaml",
            "mlperf": "https://github.com/example/inference_results_v6.1/raw/refs/heads/main/summary.xlsx",
            "bls": "https://www.bls.gov/news.release/other.nr0.htm",
            "bls_data": "https://api.bls.gov/publicAPI/v2/timeseries/data/LNS14000000?year=2026",
            "ars_ai": "https://arstechnica.com/ai/",
            "anthropic_engineering": "https://www.anthropic.com/news/feature",
            "deepseek_updates": "https://api-docs.deepseek.com/news/%2e%2e/",
            "tsmc_ir": "https://pr.tsmc.com/english/news/123?foo=bar",
            "sec_edgar": "https://www.sec.gov/Archives/edgar/data/42/000012345678901234/test.htm",
        }.items():
            rows, stats = await self.get(source, url=url)
            self.assertFalse(rows)
            self.assertEqual(stats["route_rejected"], 1)
        self.assertEqual(self.calls, [])

    async def test_engineering_image_then_title_and_article(self):
        address = "https://www.anthropic.com/research/engine"
        self.pages[articles.INDEX["anthropic_engineering"]] = """
            <a href="/research/engine"><img src="x"></a><a href="/research/engine">Engine</a>"""
        self.pages[address] = """
            <article><time datetime="2026-12-11"></time><div class="abc_body">
            <p>We evaluated Claude Opus 4.1.</p><ul><li>Constraint A</li></ul>
            <pre>if x:\n  y()</pre><figure><img src="/img/figure.png"><figcaption>A chart.</figcaption></figure>
            <table><tr><th>Unit</th></tr><tr><td>ms</td></tr></table></div></article>"""
        rows, stats = await self.get("anthropic_engineering")
        self.assertEqual((len(rows), stats["attempted"], rows[0]["hot_label"]), (1, 1, "Engine"))
        r = rows[0]
        self.assertEqual(r["original_publisher"], "Anthropic")
        self.assertEqual(r["article_date"], "2026-12-11")
        self.assertEqual(r["code_blocks"], ["if x:\n  y()"])
        self.assertEqual(r["model_versions"], ["Claude Opus 4.1"])
        self.assertIn("Constraint A", r["content"])
        self.assertIn("ms", r["content"])
        self.assertEqual(r["attachments"][0]["url"], "https://www.anthropic.com/img/figure.png")

    async def test_deepseek_one_event_per_change(self):
        direct = "https://api-docs.deepseek.com/news/news261205/"
        self.pages[articles.UPDATES] = """
          <a href="/news/news261205/">Read more</a>
          <article><div class="markdown"><h2>Date: 2026-12-05</h2>
          <h3>DeepSeek-V4.1</h3><p>Compared with DeepSeek-V4.0.</p>
          <a href="/quick_start/pricing/">Pricing</a>
          <h2>Date: 2026-11-30</h2><h3 id="first">Feature A</h3><p>Only A</p>
          <h3 id="second">Feature B</h3><p>Only B</p></div></article>"""
        self.pages[direct] = "<article><h1>Independent release</h1><p>New feature.</p></article>"
        rows, stats = await self.get("deepseek_updates")
        self.assertEqual(stats["article"], 3)
        self.assertEqual(rows[0]["hot_url"], direct)
        self.assertEqual(rows[0]["article_date"], "2026-12-05")
        self.assertIn("DeepSeek-V4.0", rows[0]["model_versions"])
        self.assertTrue(rows[0]["pricing_links"])
        self.assertEqual([r["content"] for r in rows[1:]], ["Only A", "Only B"])
        self.assertNotEqual(rows[1]["event_key"], rows[2]["event_key"])
        one, _ = await self.get("deepseek_updates", url=direct)
        self.assertEqual(one[0]["event_key"], rows[0]["event_key"])

    async def test_qwen_keeps_query_ids_and_never_promotes_summary(self):
        one, two = ["https://qwen.ai/blog?id=" + s for s in ("example-1.1", "example-2")]
        self.pages[articles.INDEX["qwen"]] = feed(one, two, one)
        self.pages[one] = "<title>Static shell</title>"
        self.pages[two] = """<article><p>Context window 64K. License: Example.</p>
            <p><a href="https://huggingface.co/Qwen/Example-2">Weights</a></p></article>"""
        rows, stats = await self.get("qwen")
        self.assertEqual(stats["missing_text"], 1)
        self.assertEqual([r["hot_url"] for r in rows], [one, two])
        self.assertEqual(rows[0]["article_kind"], "lead")
        self.assertEqual(rows[0]["summary"], "Preview only")
        self.assertEqual(rows[0]["feed_published_at"], "2026-12-09T16:00:00+00:00")
        self.assertEqual(rows[1]["model_ids"], ["Example-2"])
        self.assertIn("64K", rows[1]["context_window"][0])

    async def test_qwen_public_document_matches_requested_post(self):
        url = "https://qwen.ai/blog?id=model-1"
        api = "https://qwen.ai/api/v2/article/?language=en-US&path=model-1&type=qwen_ai"
        self.pages[articles.INDEX["qwen"]] = feed(url)
        self.pages[url] = '<script>{"renderMode":"CSR"}</script>'
        body = '<article class="post-single"><div class="post-content"><p>' + (
            "Technical discussion of an experiment. " * 10 + "</p><p>Results.</p></div></article>")
        data = {"path": "model-1", "type": "qwen_ai", "language": "en-US", "content": body}
        self.pages[api] = json.dumps({"success": True, "data": data})
        [result], stats = await self.get("qwen")
        self.assertEqual((result["hot_url"], stats["public_articles"]), (url, 1))
        self.assertIn("Results.", result["content"])
        for change in ({"path": "other"}, {"language": "zh-CN"}, {"type": "other"},
                       {"content": body.replace("post-content", "paywall")}, {"content": "Preview only"}):
            self.pages[api] = json.dumps({"success": True, "data": dict(data, **change)})
            [result], stats = await self.get("qwen")
            self.assertEqual((result["article_kind"], result["content"]), ("lead", ""))

    async def test_qwen_stops_on_public_endpoint_refusal(self):
        links = ["https://qwen.ai/blog?id=example-" + str(i) for i in range(2)]
        self.pages[articles.INDEX["qwen"]] = feed(*links)
        self.pages[links[0]] = '<script>{"renderMode":"CSR"}</script>'
        self.pages["https://qwen.ai/api/v2/article/?language=en-US&path=example-0&type=qwen_ai"] = 403
        rows, stats = await self.get("qwen")
        self.assertEqual([r["lead_reason"] for r in rows], ["http_403", "skipped_after_refusal"])
        self.assertEqual((stats["lead"], len(stats["errors"]), len(self.calls)), (2, 1, 3))

    async def test_qwen_archived_posts_are_only_loaded_by_explicit_url(self):
        archived = "https://qwenlm.github.io/blog/example-guard/"
        current = "https://qwen.ai/blog?id=example-guard"
        self.pages[articles.INDEX["qwen"]] = feed(archived, current)
        self.pages[current] = "<title>New post</title>"
        self.pages[archived] = """
          <meta property="article:published_time" content="2025-09-23T04:00:00+08:00">
          <h1>Old post</h1><article class="post-single"><div class="post-content">
          <p>Original remarks from last year.</p></div></article>"""
        rows, _ = await self.get("qwen")
        self.assertEqual([row["hot_url"] for row in rows], [current])
        self.assertEqual(rows[0]["article_kind"], "lead")
        rows, _ = await self.get("qwen", url=archived)
        self.assertTrue(rows[0]["archived"])
        self.assertEqual(rows[0]["article_kind"], "article")
        self.assertEqual(rows[0]["feed_channel"], "qwen_archive")
        self.assertEqual(rows[0]["article_published_at"], "2025-09-23T04:00:00+08:00")
        self.assertFalse(priority.accepts("qwen", archived + "?id=other"))

    async def test_ars_story_resumes_after_interlude_and_keeps_one_byline(self):
        url = "https://arstechnica.com/ai/2026/12/sample/"
        self.pages[url] = """<h1>Story</h1><div class="post-content"><p>Banner</p></div>
          <article><a href="https://arstechnica.com/author/a/">Example Writer</a>
          <div class="post-content"><div class="post-content"><p>First part.</p></div></div>
          <aside>Related</aside><div class="post-content"><div id="onetrust-banner-sdk"><p>Cookies</p></div>
          <div class="related-stories"><p>Recommendations</p></div>
          <div class="ars-interlude-container"><p>Get this product</p></div>
          <div class="ad-wrapper"><div class="ad"><p>Promo</p><a href="https://ads.invalid/">Buy</a>
          <img src="https://ads.invalid/banner.png"></div></div>
          <p>Advertisement</p><p class="lead">Second part.</p></div></article>
          <article><div class="post-content"><p>Next story.</p></div></article>"""
        rows, stats = await self.get("ars_ai", url=url)
        self.assertEqual(stats["article"], 1)
        self.assertEqual(rows[0]["content"], "First part.\n\nSecond part.")
        self.assertEqual(rows[0]["article_credit"], "Example Writer")
        self.assertEqual(rows[0]["references"], [])
        self.assertEqual(rows[0]["attachments"], [])

    async def test_ars_batch_uses_one_feed_and_keeps_clean_summaries(self):
        targets = ["https://arstechnica.com/ai/2026/12/" + x + "/" for x in ("one", "two", "three", "four")]
        index = articles.INDEX["ars_ai"]
        self.pages[index] = feed(*targets).replace(
            "<rss ", '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        ).replace("</item>", """<content:encoded><![CDATA[
            <p>Teaser from the public feed.</p><p class="ad">Buy now</p>
            <a href="https://example.invalid">Read full article</a> | <a>Comments</a>
            ]]></content:encoded></item>""", 1)
        rows, stats = await self.get("ars_ai")
        self.assertEqual([u for u, _ in self.calls], [index])
        self.assertIsInstance(self.calls[0][1]["before_request"], transport.RequestPacer)
        self.assertEqual((stats["lead"], stats["article"], stats["errors"]), (4, 0, []))
        self.assertTrue(all(not r["content"] and r["lead_reason"] == "rss_only" for r in rows))
        self.assertEqual(rows[0]["article_credit"], "Writer Example")
        self.assertEqual(rows[0]["summary"], "Teaser from the public feed.")
        self.assertEqual(rows[1]["summary"], "Preview only")

    async def test_ars_rss_direct_details_fixed_and_stop_on_verification(self):
        urls = [f"https://arstechnica.com/ai/2026/12/a{i}/" for i in range(3)]
        index = articles.INDEX["ars_ai"]
        self.pages[index] = feed(*urls)
        self.pages[urls[0]] = """<article><h1>Example</h1><div class="post-content">
            <p>Public news story</p><div class="ad"><p>Buy now</p></div></div></article>"""
        self.pages[urls[1]] = transport.FetchError("challenge", urls[1], 405)
        with patch.dict(os.environ, HOTDAY_ARS_SUBPOOL_NODE="abcd012345"):
            rows, stats = await self.get("ars_ai")
            self.assertEqual([u for u, _ in self.calls], [index, *urls[:2]])
            self.assertEqual((stats["article"], stats["lead"], stats["challenge"]), (1, 2, 1))
            self.assertEqual(rows[0]["content"], "Public news story")
            self.assertEqual(rows[0]["summary"], "Preview only")
            self.assertEqual([r["lead_reason"] for r in rows[1:]], ["challenge", "challenge"])
            self.assertTrue(all(r["summary"] and not r["content"] for r in rows[1:]))
            self.calls.clear()
            rows, stats = await self.get("ars_ai", include_details=False)
            self.assertEqual([u for u, _ in self.calls], [index])
            self.assertTrue(all(r["lead_reason"] == "rss_only" for r in rows))

    async def test_ars_fixed_proxy_failure_keeps_feed_and_stops_batch(self):
        urls = [f"https://arstechnica.com/ai/2026/12/a{i}/" for i in range(3)]
        index = articles.INDEX["ars_ai"]
        self.pages[index] = feed(*urls)
        self.pages[urls[0]] = transport.FetchError("subpool_auth", urls[0])
        with patch.dict(os.environ, HOTDAY_ARS_SUBPOOL_NODE="abcd012345"):
            rows, stats = await self.get("ars_ai")
        self.assertEqual([u for u, _ in self.calls], [index, urls[0]])
        self.assertEqual((stats["lead"], stats["subpool_auth"]), (3, 1))
        self.assertTrue(all(r["lead_reason"] == "subpool_auth" for r in rows))

    async def test_ars_explicit_reprint_paywall_and_access_error(self):
        target = "https://arstechnica.com/ai/2026/12/story/"
        self.pages[target] = """<h1>Story</h1><article><div class="post-content"><p>We used method A.</p>
          <p>Originally appeared at <a href="https://example.org/article">Example</a></p></div></article>"""
        rows, stats = await self.get("ars_ai", url=target)
        self.assertEqual(stats["article"], 1)
        self.assertEqual(rows[0]["original_publisher"], "example.org")
        self.assertEqual(rows[0]["report_type"], "reprint")
        self.pages[target] = """<h1>Story</h1><div class="paywall"></div><div class="post-content"><p>Partial.</p></div>"""
        rows, stats = await self.get("ars_ai", url=target)
        self.assertEqual(stats["restricted"], 1)
        self.assertEqual(rows[0]["lead_reason"], "restricted")
        self.pages[target] = 405
        rows, stats = await self.get("ars_ai", url=target)
        self.assertFalse(rows)
        self.assertEqual(stats["errors"][0]["status"], 405)
        self.assertEqual([u for u, _ in self.calls], [target] * 3)

    async def test_metr_dataset_and_invalid_yaml(self):
        file = "https://metr.org/assets/benchmark_results_1_1.yaml"
        self.pages[benchmarks.METR] = f"""<span class="post-date">May 8, 2026</span>
            <p>Task distribution: Short tasks.</p><a href="{file}">Data</a>"""
        self.pages[file] = """benchmark_name: example-v1.1
long_tasks_version: abcd123
results:
  model-1.0:
    release_date: 2025-08-03
    metrics:
      p50_horizon_length: {estimate: 12.3, ci_low: 8.5, ci_high: 13.0}
      p80_horizon_length: {estimate: 3, ci_low: 2, ci_high: 4}
"""
        rows, _ = await self.get("metr")
        r = rows[0]
        self.assertEqual(r["article_date"], "2026-05-08")
        self.assertEqual(r["tables"][0]["rows"][1]["success_percent"], 80)
        self.assertIn("12.3 minutes", r["content"])
        self.assertEqual(r["tables"][0]["rows"][0]["release_date"], "2025-08-03")
        self.assertEqual(r["long_tasks_version"], "abcd123")
        self.pages[file] = "a: &a [*a]"
        rows, stats = await self.get("metr")
        self.assertFalse(rows)
        self.assertEqual(stats["invalid_yaml"], 1)

    async def test_mlperf_multiple_scenarios_no_edge_or_fabricated_units(self):
        file = "https://github.com/mlcommons/inference_results_v6.1/raw/refs/heads/main/summary.xlsx"
        self.pages[benchmarks.ML] = f'<a href="{file}">Download</a>'
        self.pages[file] = workbook()
        history = "https://api.github.com/repos/mlcommons/inference_results_v6.1/commits?path=summary.xlsx&per_page=1"
        self.pages[history] = '[{"sha":"abc","commit":{"committer":{"date":"2026-12-10T10:08:00Z"}}}]'
        rows, _ = await self.get("mlperf")
        self.assertEqual(dict(self.calls)[file]["timeout"], 30)
        self.assertFalse(rows[0]["independent_retest"])
        self.assertEqual(rows[0]["revision"], "abc")
        self.assertEqual(len(rows[0]["tables"]), 1)
        results = rows[0]["tables"][0]["rows"]
        self.assertEqual([r["value"] for r in results], [235.4, 0, 0.001])
        self.assertEqual(results[1]["accuracy_tier"], "99.9")
        self.assertEqual(results[1]["unit"], "Queries/s")
        self.assertEqual(results[2]["metric"], "latency")
        self.pages[file] = b"not an xlsx"
        rows, stats = await self.get("mlperf")
        self.assertFalse(rows)
        self.assertEqual(stats["invalid_workbook"], 1)

    async def test_mlperf_fallback_only_on_transport_failure(self):
        file = "https://github.com/mlcommons/inference_results_v6.1/raw/refs/heads/main/summary.xlsx"
        api = "https://api.github.com/repos/mlcommons/inference_results_v6.1/contents/summary.xlsx?ref=main"
        history = "https://api.github.com/repos/mlcommons/inference_results_v6.1/commits?path=summary.xlsx&per_page=1"
        self.pages[file] = 403
        rows, stats = await self.get("mlperf", url=file)
        self.assertFalse(rows)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(stats["http_403"], 1)
        self.pages[file] = transport.FetchError("timeout", file)
        self.pages[api] = '{"type":"dir"}'
        rows, stats = await self.get("mlperf", url=file)
        self.assertFalse(rows)
        self.assertEqual(stats["invalid_workbook_response"], 1)
        data = workbook()
        self.pages[api] = json.dumps({"path": "summary.xlsx", "type": "file", "encoding": "base64",
                                      "content": b64encode(data).decode(), "size": len(data)})
        self.pages[history] = '[{"sha":"abc","commit":{"committer":{"date":"2026-12-10T10:08:00Z"}}}]'
        rows, stats = await self.get("mlperf", url=file)
        self.assertEqual(stats["workbook_fallback"], 1)
        self.assertEqual(stats["timeout"], 1)
        self.assertEqual(rows[0]["article_kind"], "dataset")
        self.assertEqual(rows[0]["attachments"][0]["url"], file)

    async def test_tsmc_distinct_units_and_comparison_periods(self):
        address = "https://pr.tsmc.com/english/news/1234"
        self.pages[economics.TSMC] = f'<a href="{address}">2026/03/10 TSMC February 2026 Revenue Report</a>'
        self.pages[address] = """
          <h1>TSMC February 2026 Revenue Report</h1><div class="entry-date"><time>2026/03/10</time></div>
          <div class="file-download"><a href="/report.pdf">Report</a></div>
          <div class="field--name-body"><p>Revenue was NT$20.10 billion, a decrease of 3.2 percent
          from January 2026 and an increase of 9.7 percent from February 2025.
          Revenue for January through February totaled NT$40 billion.</p></div>"""
        self.pages[economics.IR + "/2026"] = """
           <p>(In Millions of New Taiwan Dollars)</p><table><tr><th>Month</th>
           <th>Net Revenue</th><th>YoY Change</th></tr><tr><td>Feb.</td><td>20,103</td><td>9.7%</td></tr>
           <tr><td>Total</td><td>40,000</td><td>10.0%</td></tr></table>"""
        rows, stats = await self.get("tsmc_ir")
        self.assertEqual((stats["release_ok"], stats["revenue_table_ok"]), (1, 1))
        self.assertEqual(rows[0]["article_kind"], "article")
        self.assertEqual(rows[0]["article_date"], "2026-03-10")
        report, annual = [t["rows"][0] for t in rows[0]["tables"]]
        self.assertEqual(report["revenue"]["unit"], "billion")
        self.assertEqual(report["mom"], "-3.2%")
        self.assertEqual(report["yoy"], "9.7%")
        self.assertEqual(report["year_to_date"]["value"], "40")
        self.assertEqual(annual["net_revenue_millions"], "20,103")
        self.assertIn("20,103 (In Millions", rows[0]["content"])
        self.assertEqual(rows[0]["attachments"][0]["url"], "https://pr.tsmc.com/report.pdf")

    async def test_tsmc_unavailable_release_keeps_index_metadata_only(self):
        address = "https://pr.tsmc.com/english/news/1234"
        self.pages[economics.TSMC] = f'<a href="{address}">2026/03/10 TSMC February 2026 Revenue Report</a>'
        self.pages[address] = 403
        [row], stats = await self.get("tsmc_ir")
        self.assertEqual((row["article_kind"], row["lead_reason"], row["content"]), ("lead", "http_403", ""))
        self.assertEqual((stats["release_unavailable"], stats.get("revenue_table_requests", 0)), (1, 0))

    async def test_tsmc_table_without_release_text_is_dataset(self):
        address = "https://pr.tsmc.com/english/news/1234"
        self.pages[address] = """
          <h1>TSMC February 2026 Revenue Report</h1>
          <div class="field--name-body"><p>Download PDF</p>
          <table><tr><th>Revenue</th><td>NT$20.10 billion</td></tr></table></div>"""
        self.pages[economics.IR + "/2026"] = 503
        rows, stats = await self.get("tsmc_ir", url=address)
        self.assertEqual(stats["dataset"], 1)
        self.assertEqual((stats["release_unavailable"], stats["revenue_table_unavailable"]), (1, 1))
        self.assertEqual(rows[0]["article_kind"], "dataset")
        self.assertIn("NT$20.10 billion", rows[0]["content"])
        self.assertNotIn("Download PDF", rows[0]["content"])
        self.pages[address] = "<h1>TSMC February 2026 Revenue Report</h1>"
        rows, _ = await self.get("tsmc_ir", url=address)
        self.assertEqual(rows[0]["article_kind"], "lead")

    async def test_bls_api_keeps_period_precision_units_gaps_and_revisions(self):
        for url, key in bls_data.URLS.items():
            data = [{"year": "2025", "period": "M13", "value": "1"},
                    {"year": "2025", "period": "M10", "value": "-",
                     "footnotes": [{"code": "X", "text": "Unavailable"}]},
                    {"year": "2026", "period": "M11", "value": "1.230",
                     "footnotes": [{"code": "P", "text": "preliminary"}]}]
            self.pages[url] = json.dumps({"status": "REQUEST_SUCCEEDED",
                                          "Results": {"series": [{"seriesID": key, "data": data}]}})
        rows, stats = await self.get("bls_data")
        self.assertEqual(stats["dataset"], 3)
        self.assertEqual([r["seasonally_adjusted"] for r in rows], [False, True, True])
        self.assertTrue(all(r["period"] == "2026-11" and r["event_key"] == r["period"]
                            and "article_date" not in r for r in rows))
        latest, gap = rows[0]["tables"][0]["rows"]
        self.assertEqual(latest["value"], "1.230")
        self.assertIn("preliminary", rows[0]["content"])
        self.assertIsNone(gap["value"])
        self.assertEqual(gap["footnotes"][0]["code"], "X")
        self.assertEqual(self.calls[0][1]["retries"], 0)

    async def test_bls_api_http_200_errors_never_become_observations(self):
        url = next(iter(bls_data.URLS))
        self.pages[url] = '{"status":"REQUEST_NOT_PROCESSED","message":["daily threshold exceeded"]}'
        rows, stats = await self.get("bls_data")
        self.assertEqual((rows, stats["api_limit"], len(self.calls)), ([], 1, 1))
        for wrong in ({"seriesID": "OTHER", "data": []},
                      {"seriesID": "CUUR0000SA0", "data": [{"year": "2026", "period": "M11", "value": "NaN"}]}):
            self.pages[url] = json.dumps({"status": "REQUEST_SUCCEEDED", "Results": {"series": [wrong]}})
            rows, stats = await self.get("bls_data", url=url)
            self.assertEqual((rows, stats["invalid_series"]), ([], 1))

    async def test_bls_batch_matches_by_id_and_limits_the_requested_series(self):
        os.environ["HOTDAY_BLS_API_KEY"] = "a" * 32
        urls = list(bls_data.URLS)
        entries = [{"seriesID": key, "catalog": {"series_title": "Example"},
                    "data": [{"year": "2026", "period": "M09", "value": str(i)}]}
                   for i, key in enumerate(bls_data.SERIES)]
        for selected, options in ((urls, {}), (urls[:2], {"limit": 2}), (urls[-1:], {"url": urls[-1]})):
            self.calls.clear()
            series = [entries[urls.index(u)] for u in reversed(selected)]
            self.pages[transport.BLS_API] = json.dumps({"status": "REQUEST_SUCCEEDED",
                                                        "Results": {"series": series}})
            rows, stats = await self.get("bls_data", **options)
            self.assertEqual(len(self.calls), 1)
            endpoint, kwargs = self.calls[0]
            self.assertEqual(endpoint, transport.BLS_API)
            self.assertEqual(kwargs["bls_series"], tuple(bls_data.URLS[u] for u in selected))
            self.assertEqual((stats["attempted"], stats["catalog_series"]), (len(selected), len(selected)))
            self.assertEqual([r["hot_url"] for r in rows], selected)
            self.assertEqual([r["tables"][0]["rows"][0]["value"] for r in rows],
                             [str(urls.index(u)) for u in selected])
            self.assertNotIn("a" * 32, repr((rows, stats, self.calls)))
        self.assertFalse(priority.accepts("bls_data", transport.BLS_API))

    async def test_bls_batch_keeps_good_series_but_rejects_duplicates_and_unknown_ids(self):
        os.environ["HOTDAY_BLS_API_KEY"] = "b" * 32
        valid = {"seriesID": "LNS14000000", "data": [{"year": "2025", "period": "M11", "value": "4.0"}]}
        invalid = {"seriesID": "CUUR0000SA0", "data": []}
        self.pages[transport.BLS_API] = json.dumps({"status": "REQUEST_SUCCEEDED",
                                                    "Results": {"series": [valid, invalid]}})
        rows, stats = await self.get("bls_data", include_details=False)
        self.assertEqual([r["series_id"] for r in rows], ["LNS14000000"])
        self.assertEqual((stats["lead"], stats["missing_series"], stats["invalid_series"]), (1, 1, 1))
        for other in (valid, {"seriesID": "UNKNOWN"}):
            self.pages[transport.BLS_API] = json.dumps({"status": "REQUEST_SUCCEEDED",
                                                        "Results": {"series": [valid, other]}})
            rows, stats = await self.get("bls_data")
            self.assertEqual((rows, stats["invalid_series"]), ([], 1))

    async def test_bls_registration_errors_are_sanitized_and_do_not_start_anonymous_requests(self):
        key = os.environ["HOTDAY_BLS_API_KEY"] = "c" * 32
        for reason, message in (("api_registration", "Invalid registration key " + key),
                                ("api_limit", "Daily threshold reached for registrationkey " + key),
                                ("api_rejected", "Unknown rejection " + key)):
            self.calls.clear()
            self.pages[transport.BLS_API] = json.dumps({"status": "REQUEST_NOT_PROCESSED",
                                                        "message": [message]})
            rows, stats = await self.get("bls_data")
            self.assertEqual((rows, stats[reason], len(self.calls)), ([], 1, 1))
            self.assertNotIn(key, repr((rows, stats, self.calls)))
        self.pages[transport.BLS_API] = 403
        rows, stats = await self.get("bls_data")
        self.assertEqual((rows, stats["http_403"]), ([], 1))
        self.assertTrue(all(url == transport.BLS_API for url, _ in self.calls))

    async def test_bls_network_probe_with_credentials_uses_one_anonymous_get(self):
        os.environ["HOTDAY_BLS_API_KEY"] = "d" * 32
        url = next(iter(bls_data.URLS))
        self.pages[url] = 403
        with network.using(network.Policy(), probe=True):
            await self.get("bls_data")
        self.assertEqual([u for u, _ in self.calls], [url])
        self.assertNotIn("bls_series", self.calls[0][1])
        self.assertNotIn("d" * 32, repr(self.calls))

    async def test_bls_explicit_pdf_requires_the_right_complete_report(self):
        from collector.expansion import pdf_sample

        url = "https://www.bls.gov/news.release/pdf/empsit.pdf"
        for bad in [url + "?id=1", url.replace("empsit", "other"), url.replace("pdf/", "archives/")]:
            self.assertFalse(priority.accepts("bls", bad))
        self.pages[url] = b"<html>Not a PDF</html>"
        rows, stats = await self.get("bls", url=url)
        self.assertEqual((rows, stats["invalid_pdf"]), ([], 1))
        self.assertEqual(self.calls[0][1]["types"], {"application/pdf"})
        self.assertNotIn("bls_series", self.calls[0][1])
        first = "THE EMPLOYMENT SITUATION — NOVEMBER 2026 " + "Employment rose. " * 15
        pdf = {"page_count": 2, "pages": [{"page": 1, "text": first}, {"page": 2, "text": "Final page."}]}
        with patch.object(pdf_sample, "sample", return_value=pdf) as parse:
            rows, stats = await self.get("bls", url=url)
            parse.assert_awaited_once_with(self.pages[url], full=True)
            self.assertEqual((stats["article"], rows[0]["period"]), (1, "2026-11"))
            self.assertTrue(rows[0]["content"].endswith("Final page."))
            self.assertEqual(rows[0]["attachments"][0]["page_count"], 2)
            pdf["pages"][0]["text"] = first.replace("THE EMPLOYMENT SITUATION", "CONSUMER PRICE INDEX")
            rows, stats = await self.get("bls", url=url)
            self.assertEqual((rows, stats["unexpected_report"]), ([], 1))

    async def test_bls_directory_follows_only_published_same_series_links(self):
        root = "https://www.bls.gov/news.release/"
        toc, cpi, emp = (root + k for k in ("cpi.toc.htm", "cpi.nr0.htm", "empsit.nr0.htm"))
        self.pages[economics.BLS_DIRECTORY] = """
            <a href="/news.release/cpi.toc.htm">CPI</a>
            <a href="https://example.invalid/news.release/cpi.nr0.htm">Bad</a>
            <a href="/news.release/pdf/cpi.pdf">PDF</a>
            <a href="/news.release/cpi.toc.htm">Duplicate</a>
            <a href="/news.release/empsit.nr0.htm">Jobs</a>
            <a href="/news.release/ppi.nr0.htm">Unrelated</a>"""
        self.pages[toc] = """<a href="cpi.t01.htm">Table</a><a href="empsit.nr0.htm">Other</a>
            <a href="cpi.nr0.htm?key=never">Wrong</a><a href="cpi.nr0.htm">Summary</a>"""
        self.pages[cpi] = """<div id="bodytext"><pre>8:30 a.m. (ET) Thursday, December 10, 2026
            CONSUMER PRICE INDEX - NOVEMBER 2026</pre><table><tr><td>November</td><td>42</td></tr></table>
            <a href="pdf/cpi.pdf">PDF</a></div>"""
        self.pages[emp] = """<div id="bodytext"><pre>8:30 a.m. (ET) Friday, December 4, 2026
            THE EMPLOYMENT SITUATION - NOVEMBER 2026</pre></div>"""
        rows, stats = await self.get("bls", limit=2)
        self.assertEqual([u for u, _ in self.calls], [economics.BLS_DIRECTORY, toc, cpi, emp])
        self.assertEqual([r["period"] for r in rows], ["2026-11"] * 2)
        self.assertEqual([r["feed_channel"] for r in rows], ["bls_cpi", "bls_empsit"])
        self.assertEqual((stats["article"], stats["errors"]), (2, []))
        self.assertEqual(len(rows[0]["attachments"]), 1)
        self.assertEqual(rows[0]["tables"][0]["rows"], [["November", "42"]])
        self.assertFalse(priority.accepts("bls", toc))
        self.assertFalse(priority.accepts("bls", economics.BLS_DIRECTORY))
        # A moving current URL and a dated archive can identify the same event.
        old = root + "archives/cpi_11102026.htm"
        self.pages[old] = '<div id="bodytext"><pre>CONSUMER PRICE INDEX - OCTOBER 2026</pre></div>'
        self.pages[economics.BLS_FEEDS["cpi"]] = feed(root + "archives/cpi_12102026.htm", old)
        self.pages[economics.BLS_FEEDS["empsit"]] = feed(root + "archives/empsit_12042026.htm")
        rows, stats = await self.get("bls", limit=3)
        self.assertEqual([r["hot_url"] for r in rows], [cpi, emp, old])
        self.assertEqual(stats["attempted"], 3)
        self.assertEqual(rows[-1]["attachments"], [])

    async def test_bls_one_item_uses_latest_link_in_directory_order(self):
        root = "https://www.bls.gov/news.release/"
        self.pages[economics.BLS_DIRECTORY] = """
            <a href="/news.release/empsit.nr0.htm">Latest release</a>
            <a href="/news.release/cpi.nr0.htm">Other report</a>"""
        self.pages[root + "empsit.nr0.htm"] = (
            '<div id="bodytext"><pre>THE EMPLOYMENT SITUATION - NOVEMBER 2026</pre></div>')
        rows, stats = await self.get("bls", limit=1)
        self.assertEqual([r["feed_channel"] for r in rows], ["bls_empsit"])
        self.assertEqual(stats["errors"], [])
        self.assertEqual([u for u, _ in self.calls], [economics.BLS_DIRECTORY, root + "empsit.nr0.htm"])

    async def test_bls_missing_directory_target_uses_feed_without_guessing(self):
        root = "https://www.bls.gov/news.release/"
        self.pages[economics.BLS_DIRECTORY] = '<a href="/news.release/cpi.toc.htm">CPI</a>'
        self.pages[root + "cpi.toc.htm"] = '<a href="empsit.nr0.htm">Wrong series</a>'
        for key, url in economics.BLS_FEEDS.items():
            self.pages[url] = feed(root + "archives/" + key + "_12102026.htm")
        rows, stats = await self.get("bls", include_details=False)
        self.assertEqual(stats["missing_cpi"], 1)
        self.assertEqual(stats["missing_empsit"], 1)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["article_kind"] == "lead" for r in rows))
        self.assertFalse(any(u.endswith(".nr0.htm") for u, _ in self.calls))

    async def test_bls_rss_reports_and_blocked_channel(self):
        self.pages[economics.BLS_DIRECTORY] = 503
        address = "https://www.bls.gov/news.release/cpi.nr0.htm"
        self.pages[economics.BLS_FEEDS["cpi"]] = feed(address)
        self.pages[economics.BLS_FEEDS["empsit"]] = 403
        self.pages[address] = """<div id="bodytext"><pre>EMBARGOED until 8:30 a.m. (ET) Thursday, December 10, 2026
         CONSUMER PRICE INDEX - NOVEMBER 2026
         The seasonally adjusted index rose 0.4 percent over the month. September was revised.</pre>
         <table><caption>Seasonally adjusted, percent</caption><tr><td>November</td><td>0.4</td></tr></table>
         <a href="/news.release/cpi.t01.htm">Table 1</a></div>"""
        rows, stats = await self.get("bls")
        self.assertEqual(stats["http_403"], 1)
        self.assertEqual(rows[0]["article_published_at"], "2026-12-10T08:30:00-05:00")
        self.assertEqual(rows[0]["period"], "2026-11")
        self.assertTrue(rows[0]["revisions"])
        self.assertEqual(rows[0]["tables"][0]["rows"][0], ["November", "0.4"])
        self.assertTrue(rows[0]["attachments"])

    async def test_sec_requires_contact_and_only_reads_matching_filing(self):
        with patch.dict(os.environ, {"HOTDAY_SEC_USER_AGENT": ""}):
            rows, stats = await self.get("sec_edgar")
        self.assertFalse(rows)
        self.assertEqual(stats["missing_sec_user_agent"], 1)
        self.assertFalse(self.calls)
        address = "https://www.sec.gov/Archives/edgar/data/320193/000032019326000004/main.htm"
        self.pages["https://data.sec.gov/submissions/CIK0000320193.json"] = json.dumps({
            "name": "Example", "cik": "320193", "filings": {"recent": {
                "form": ["10-Q"], "accessionNumber": ["0000320193-26-000004"],
                "primaryDocument": ["main.htm"], "fileNumber": ["001-002"],
                "reportDate": ["2026-09-30"], "filingDate": ["2026-11-01"],
                "acceptanceDateTime": ["2026-11-01T15:00:00Z"]}}})
        self.pages[address] = """<html><body><ix:header>
          <xbrli:unit id="u1"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
          <xbrli:context id="c1"><xbrli:period>2026-09-30</xbrli:period></xbrli:context></ix:header>
          <p>Income <ix:nonfraction contextref="c1" unitref="u1" name="us-gaap:NetIncomeLoss" scale="6">
          15</ix:nonfraction></p><a href="exhibit.htm">Appendix</a></body></html>"""
        ua = "Example Test contact@example.invalid"
        with patch.dict(os.environ, {"HOTDAY_SEC_USER_AGENT": ua}), patch("asyncio.sleep"):
            rows, _ = await self.get("sec_edgar", url=address)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(rows[0]["accession"], "0000320193-26-000004")
        self.assertEqual(rows[0]["tables"][0]["rows"][0]["unit"], "iso4217:USD")
        self.assertEqual(rows[0]["tables"][0]["rows"][0]["scale"], "6")
        self.assertEqual(len(rows[0]["attachments"]), 3)
        self.assertNotIn(ua, json.dumps(rows))

    async def test_bls_atom_keeps_alternate_link_and_does_not_retry_refusal(self):
        self.pages[economics.BLS_DIRECTORY] = 503
        for name, url in economics.BLS_FEEDS.items():
            stamp = "2026-12-10T08:00:44.161-05:00"
            detail = f"https://www.bls.gov/news.release/archives/{name}_12102026.htm"
            self.pages[url] = f"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
              <title>{name} index</title><link href="https://www.example.org/log"/>
              <link rel="alternate" href="{detail}"/><published>{stamp}</published>
              <updated>2026-12-11T12:00:00Z</updated><content>Only an abstract</content>
              </entry></feed>"""
            self.pages[detail] = 403
        rows, stats = await self.get("bls")
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(stats["skipped_after_refusal"], 1)
        self.assertEqual({r["feed_channel"] for r in rows}, {"bls_cpi", "bls_empsit"})
        self.assertEqual(rows[0]["feed_published_at"], "2026-12-10T08:00:44.161000-05:00")
        self.assertTrue(all(r["article_kind"] == "lead" and not r["content"] for r in rows))
        self.assertTrue(all(r["summary"] == "Only an abstract" for r in rows))
