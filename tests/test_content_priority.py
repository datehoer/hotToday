"""End-to-end first-batch source tests with fictional HTTP responses only."""

import json
import os
import unittest
from base64 import b64encode
from io import BytesIO
from unittest.mock import patch

from openpyxl import Workbook

from collector import priority, transport
from collector.priority import articles, benchmarks, economics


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
            "tsmc_ir", "sec_edgar", "bls"})
        for source, url in {
            "qwen": "https://qwen.ai/blog?id=test&redirect=evil",
            "metr": "https://metr.org/assets/task_results_1_1.yaml",
            "mlperf": "https://github.com/example/inference_results_v6.1/raw/refs/heads/main/summary.xlsx",
            "bls": "https://www.bls.gov/news.release/other.nr0.htm",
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

    async def test_ars_reprint_paywall_and_access_error(self):
        targets = ["https://arstechnica.com/ai/2026/12/" + x + "/" for x in ("one", "two", "three", "four")]
        self.pages[articles.INDEX["ars_ai"]] = feed(*targets)
        self.pages[targets[0]] = """<article><div class="post-content"><p>We used method A.</p>
          <p>Originally appeared at <a href="https://example.org/article">Example</a></p></div></article>"""
        self.pages[targets[1]] = """<div class="paywall"></div><div class="post-content"><p>Partial.</p></div>"""
        self.pages[targets[2]] = 405
        rows, stats = await self.get("ars_ai")
        self.assertEqual(stats["article"], 1)
        self.assertEqual(stats["lead"], 3)
        self.assertEqual(stats["restricted"], 1)
        self.assertEqual(rows[0]["article_credit"], "Writer Example")
        self.assertEqual(rows[0]["original_publisher"], "example.org")
        self.assertEqual(rows[0]["report_type"], "reprint")
        self.assertEqual(stats["errors"][-1]["status"], 405)
        self.assertNotIn(targets[3], [url for url, _ in self.calls])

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
        rows, _ = await self.get("tsmc_ir")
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

    async def test_tsmc_table_without_release_text_is_dataset(self):
        address = "https://pr.tsmc.com/english/news/1234"
        self.pages[address] = """
          <h1>TSMC February 2026 Revenue Report</h1>
          <div class="field--name-body"><p>Download PDF</p>
          <table><tr><th>Revenue</th><td>NT$20.10 billion</td></tr></table></div>"""
        self.pages[economics.IR + "/2026"] = 503
        rows, stats = await self.get("tsmc_ir", url=address)
        self.assertEqual(stats["dataset"], 1)
        self.assertEqual(rows[0]["article_kind"], "dataset")
        self.assertIn("NT$20.10 billion", rows[0]["content"])
        self.assertNotIn("Download PDF", rows[0]["content"])
        self.pages[address] = "<h1>TSMC February 2026 Revenue Report</h1>"
        rows, _ = await self.get("tsmc_ir", url=address)
        self.assertEqual(rows[0]["article_kind"], "lead")

    async def test_bls_rss_reports_and_blocked_channel(self):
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
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(stats["skipped_after_refusal"], 1)
        self.assertEqual({r["feed_channel"] for r in rows}, {"bls_cpi", "bls_empsit"})
        self.assertEqual(rows[0]["feed_published_at"], "2026-12-10T08:00:44.161000-05:00")
        self.assertTrue(all(r["article_kind"] == "lead" and not r["content"] for r in rows))
        self.assertTrue(all(r["summary"] == "Only an abstract" for r in rows))
