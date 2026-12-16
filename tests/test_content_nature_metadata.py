"""Offline checks for bibliographic fallback. All records are fictional."""

import json
import unittest
from unittest.mock import patch

from collector import expansion, network, quality, transport
from collector.expansion import nature_metadata as metadata
from collector.expansion.sources import endpoints


def entry(slug, kind, **fields):
    return {"doi": "10.1038/" + slug, "title": "Example headline", "source": "MED",
            "journalInfo": {"journal": {"issn": "0028-0836"}},
            "pubTypeList": {"pubType": [kind]}, "firstPublicationDate": "2026-12-14",
            "abstractText": "<p>Public abstract.</p>", "authorString": "Author",
            "fullTextUrlList": [{"url": "https://other.invalid/"}], **fields}


NEWS = entry("d41586-026-12345-z", "News")
PAPER = entry("s41586-026-12345-x", "Journal Article")


class MetadataTests(unittest.IsolatedAsyncioTestCase):
    async def sample(self, key, results, *, xml=None, **options):
        calls = []
        index, = endpoints(key)
        api = metadata.endpoint(key)

        async def fetch(url, *, allowed, **kwargs):
            calls.append(url)
            self.assertTrue(allowed(url))
            self.assertFalse(allowed("https://other.invalid/"))
            if url == api:
                self.assertFalse(allowed(url + "&target=other"))
                if isinstance(results, Exception):
                    raise results
                text = json.dumps({"resultList": {"result": results}})
            elif url.startswith(metadata.PUBMED + "esearch.fcgi?"):
                self.assertIn("s41586-026-12345-x", url)
                self.assertFalse(allowed(url + "&other=1"))
                if isinstance(results, Exception):
                    raise results
                ids = ["42"] if results is not None else ["invalid&target=other"]
                text = json.dumps({"esearchresult": {"idlist": ids}})
            elif url.startswith(metadata.PUBMED + "efetch.fcgi?"):
                self.assertIn("id=42", url)
                self.assertFalse(allowed(url + "&other=1"))
                text = results
            elif url == index and xml:
                text = xml
            else:
                raise transport.FetchError("challenge", url, 200)
            return transport.Response(text.encode(), text, url, 200, {})

        with patch.object(transport, "fetch", fetch):
            rows, stats = await expansion.collect(key, **options)
        return rows, stats, calls

    async def test_failed_index_preserves_primary_error_and_returns_only_valid_records(self):
        for key, record in (("nature_news", NEWS), ("nature_research", PAPER)):
            bad = [None, {}, dict(record, source="OTHER"), dict(record, journalInfo={}),
                   dict(record, title="Publisher Correction: Example"), dict(record, doi="10.1111/bad"),
                   dict(record, doi=record["doi"] + "?tracking=1"),
                   dict(record, pubTypeList={"pubType": ["Journal Article", "Retraction Notice"]}),
                   dict(record, firstPublicationDate="not a date")]
            [row], stats, calls = await self.sample(key, bad + [NEWS, PAPER, record])
            self.assertEqual(len(calls), 2)
            self.assertEqual(row["doi"], record["doi"])
            self.assertEqual(row["metadata_source"], "Europe PMC")
            self.assertEqual((row["article_kind"], row["content"]), ("lead", ""))
            self.assertEqual("summary" in row, key == "nature_research")
            self.assertEqual(stats["metadata_leads"], 1)
            self.assertEqual(stats["errors"][0]["reason"], "challenge")
            info = quality.describe({"source": key, "url": "", "details": True}, [row], None, stats["errors"])
            self.assertEqual((info["index"], info["detail"]), ("partial", "not_requested"))

    async def test_match_by_identifier_only_keep_feed_order_and_refusal(self):
        url = "https://www.nature.com/articles/s41586-026-12345-x"
        xml = f"<rss><channel><item><link>{url}</link><title>Original</title></item></channel></rss>"
        paper = """<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>42</PMID>
                 <Article><Journal><Title>Nature</Title></Journal>
                 <Abstract><AbstractText>Public <i>abstract</i>.</AbstractText></Abstract>
                 <PublicationTypeList><PublicationType>Journal Article</PublicationType></PublicationTypeList>
                 </Article></MedlineCitation><PubmedData><ArticleIdList>
                 <ArticleId IdType="doi">10.1038/s41586-026-12345-x</ArticleId>
                 </ArticleIdList></PubmedData></PubmedArticle></PubmedArticleSet>"""
        [row], stats, calls = await self.sample("nature_research", paper, xml=xml)
        self.assertEqual((len(calls), row["summary"], stats["metadata_summaries"]), (4, "Public abstract.", 1))
        self.assertEqual(row["metadata_source"], "PubMed")
        self.assertEqual((row["lead_reason"], row["hot_label"], row["content"]), ("challenge", "Original", ""))
        for data in (paper.replace("12345-x", "12345-b"), paper.replace("Nature", "Other"),
                     paper.replace("42", "41"), paper.replace("Journal Article", "Retracted Publication"),
                     "<!ENTITY", "<bad", transport.FetchError("timeout"), None):
            [row], _, _ = await self.sample("nature_research", data, xml=xml)
            self.assertNotIn("summary", row)
            self.assertEqual(row["hot_url"], url)

    async def test_short_deadline_keeps_original_feed_rows(self):
        run = expansion._Run("nature_research", 5, True)
        run.reader.deadline = 0
        run.error("detail", "challenge", "https://www.nature.com/articles/s41586-026-12345-x", 200)
        run.add({"hot_url": "https://www.nature.com/articles/s41586-026-12345-x", "hot_label": "Original"})
        with patch.object(transport, "fetch") as fetch:
            await metadata.supplement(run)
            fetch.assert_not_called()
        self.assertEqual((run.rows[0]["hot_label"], run.stats["metadata_skipped_deadline"]), ("Original", 1))

    async def test_no_fallback_for_probe_single_url_or_index_only(self):
        with network.using(network.Policy(), probe=True):
            self.assertEqual(len((await self.sample("nature_news", [NEWS]))[2]), 1)
        for opts in ({"url": "https://www.nature.com/articles/d41586-026-12345-z"}, {"include_details": False}):
            rows, _, calls = await self.sample("nature_news", [NEWS], **opts)
            self.assertEqual((rows, len(calls)), ([], 1))
