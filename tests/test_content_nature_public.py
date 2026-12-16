"""Synthetic public manuscripts. No live requests."""

import unittest
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from collector import nature, nature_backfill as review, nature_public as public, transport

DOI = "10.1038/s41586-026-12345-x"
ROW = dict(doi=DOI, hot_label="Published study of bright stars", article_credit="Ada Smith, B. Jones",
           hot_url="https://www.nature.com/articles/s41586-026-12345-x", summary="Published summary")
KEY = "2612.12345v1"
FEED = f"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:a="http://arxiv.org/schemas/atom">
<entry><id>http://arxiv.org/abs/{KEY}</id><title>A very different title</title>
<author><name>Ada Smith</name></author><a:doi>{DOI}</a:doi></entry></feed>"""
LANDING = f"""<meta name="citation_doi" content="{DOI}"><meta name="citation_arxiv_id" content="2612.12345">
<meta name="citation_title" content="A very different title">
<div class="abs-license"><a class="has_license" href="{public.BY}/"></a></div>"""


class PublicCopies(unittest.IsolatedAsyncioTestCase):
    async def lookup(self, feed=FEED, html=LANDING):
        self.calls = []

        async def fake(url, **kwargs):
            self.calls.append(url)
            if "export.arxiv" in url:
                return SimpleNamespace(body=feed.encode())
            if "/abs/" in url:
                return SimpleNamespace(body=html.encode())
            self.assertEqual(url, "https://arxiv.org/pdf/" + KEY)
            return SimpleNamespace(body=b"pdf")

        async def parse(raw, row, *, verify):
            front = f"A very different title\nAda Smith\narXiv:{KEY} "
            self.assertTrue(verify(front, ""))
            self.assertFalse(verify(front.replace("v1", "v2"), ""))
            self.assertFalse(verify(front.replace("Ada", "Another"), ""))
            return dict(content="body", pdf_pages=10)

        with (patch.object(public, "fetch", fake), patch.object(nature, "extract", parse),
              patch.object(public, "PACER", new=transport.RequestPacer(0))):
            return await public.arxiv(ROW, {"candidates": []})

    async def test_changed_title_exact_doi_version_and_cc_required(self):
        copy = await self.lookup()
        self.assertEqual(copy["fulltext_version"], "submittedVersion")
        self.assertEqual(copy["license_scope"], "https://arxiv.org/abs/" + KEY)
        self.assertNotIn("license", copy)
        for bad in [LANDING.replace("by/", "by-nc-nd/"), LANDING.replace(DOI, "different"),
                    LANDING.replace("different", "wrong"), LANDING + "Withdrawn"]:
            self.assertIsNone(await self.lookup(html=bad))
            self.assertEqual(len(self.calls), 2)
        for bad in [FEED.replace("arxiv.org", "other.invalid"), FEED.replace(DOI, "different")]:
            self.assertIsNone(await self.lookup(feed=bad))
            self.assertEqual(len(self.calls), 1)

    def test_pmc_requires_exact_identity_and_scoped_license(self):
        paragraphs = "".join("<p>" + "word " * 250 + "</p>" for _ in range(6))
        xml = f"""<article article-type="research-article" xmlns:xlink="http://www.w3.org/1999/xlink">
        <front><article-meta><article-id pub-id-type="doi">{DOI}</article-id>
        <article-id pub-id-type="pmc">55</article-id><article-id pub-id-type="manuscript">m</article-id>
        <title-group><article-title>{ROW['hot_label']}</article-title></title-group>
        <permissions><license xlink:href="{public.BY}/"/></permissions>
        </article-meta></front><body>{paragraphs}</body></article>"""
        self.assertEqual(public.jats(xml.encode(), ROW, "PMC55", DOI)["fulltext_status"], "accepted_manuscript")
        for bad in [xml.replace("by/", "by-nc-nd/"), xml.replace(DOI, "other"), xml.replace("55", "56"),
                    xml.replace(paragraphs, "<p>summary</p>")]:
            self.assertIsNone(public.jats(bad.encode(), ROW, "PMC55", DOI))
        with self.assertRaises(ValueError):
            public.xml(b'<!ENTITY example "a">')

    async def test_untrusted_repository_and_retraction_never_download(self):
        work = {"doi": "https://doi.org/" + DOI, "locations": [
            dict(source={"type": "repository"}, license="cc-by", is_oa=True, version="acceptedVersion",
                 pdf_url="https://dash.harvard.edu.other.invalid/a.pdf")]}
        with patch.object(public, "fetch") as fetch:
            self.assertIsNone(await public.repositories(ROW, {"candidates": []}, work))
            row = nature.lead(ROW, {})
            await public.supplement(row, {"is_retracted": True}, {}, {"url": ROW["hot_url"]}, {})
            self.assertEqual(row["fulltext_status"], "retracted")
            fetch.assert_not_called()

    def test_review_calendar_skips_missed_dates(self):
        start = date(2026, 1, 1)
        for age, due in zip((0, 3, 7, 15, 32, 91, 192, 365), (3, 7, 14, 30, 90, 180, 365, None)):
            now = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=age)
            nxt = review.next_review(start, now)
            self.assertEqual((nxt.date() - start).days if nxt else None, due)

    async def test_partial_europe_timeout_can_still_check_pmid(self):
        audit = {"linked": [], "checks": {}}
        responses = [transport.FetchError("timeout"), SimpleNamespace(text='{"resultList":{"result":[]}}')]
        with patch.object(public, "fetch", side_effect=responses) as call:
            work = {"ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/4321"}}
            self.assertIsNone(await public.europe(ROW, audit, work))
            self.assertIn("4321", call.await_args.args[0])
            self.assertEqual(audit["checks"]["Europe PMC discovery"], "timeout")

    async def test_crossref_rejects_unrelated_preprint_and_rxiv_rejects_restricted(self):
        import json
        audit = {"linked": []}
        response = {"message": {"items": [
            {"DOI": "10.21203/rs.3.rs-1234/v1", "relation": {
                "is-preprint-of": [{"id-type": "doi", "id": DOI}]}},
            {"DOI": "10.1101/123456", "relation": {
                "is-preprint-of": [{"id-type": "doi", "id": "other"}]}}]}}
        with patch.object(public, "fetch", return_value=SimpleNamespace(text=json.dumps(response))):
            await public.crossref(ROW, audit)
        self.assertEqual(audit["linked"], ["10.21203/rs.3.rs-1234/v1"])
        preprint = "10.1101/2025.01.01.12345"
        items = [{"preprint_doi": preprint, "published_doi": DOI},
                 {"doi": preprint, "version": "1", "license": "cc_by_nc", "title": "Draft", "published": DOI}]
        with patch.object(public, "fetch", side_effect=[
                SimpleNamespace(text=json.dumps({"collection": [item]})) for item in items]) as call:
            self.assertIsNone(await public.rxiv(ROW, audit, "medrxiv"))
            self.assertEqual(call.await_count, 2)
