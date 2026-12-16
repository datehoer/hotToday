"""No live publisher calls or copyrighted fixtures."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from collector import nature, network, transport

DOI = "10.1038/s41586-026-12345-x"
URL = "https://www.nature.com/articles/s41586-026-12345-x"
ROW = {"hot_url": URL, "doi": DOI, "hot_label": "Study of stars", "summary": "Abstract"}
PDF = dict(content="test " * 1200, pdf_parser="pypdfium2", pdf_pages=2, pdf_sha256="a" * 64)


def evidence(key="cc-by"):
    location = dict(is_oa=True, pdf_url=URL + ".pdf", license=key, version="publishedVersion")
    work = dict(doi="https://doi.org/" + DOI, is_retracted=False,
                open_access={"is_oa": True}, locations=[location])
    record = {"DOI": DOI, "title": ["Study of stars"],
              "license": [{"content-version": "vor", "start": {"timestamp": 0}, "URL": nature.LICENSES[key]}],
              "link": [{"content-version": "vor", "content-type": "application/pdf", "URL": URL + ".pdf"}]}
    return work, record


class TestNature(unittest.IsolatedAsyncioTestCase):
    def test_license_must_match_publisher_version(self):
        work, record = evidence()
        self.assertEqual(nature.permission(work, record, ROW), "cc-by")
        for field in (dict(is_retracted=True), dict(doi="other"), dict(locations=[]),
                      dict(open_access={"is_oa": False})):
            self.assertIsNone(nature.permission({**work, **field}, record, ROW))
        for field in (dict(license="cc-by-nc-nd"), dict(version="acceptedVersion"),
                      dict(pdf_url=URL + ".pdf?other"), dict(is_oa=False)):
            altered = dict(work, locations=[{**work["locations"][0], **field}])
            self.assertIsNone(nature.permission(altered, record, ROW))
        for field in (dict(title=["Different"]), dict(DOI="wrong"), dict(license=[]), dict(link=[]),
                      {"update-to": [{"type": "retraction"}]}):
            self.assertIsNone(nature.permission(work, {**record, **field}, ROW))
        record["license"][0]["start"]["timestamp"] = 10**15
        self.assertIsNone(nature.permission(work, record, ROW))
        self.assertIsNone(nature.identifier(dict(ROW, doi="wrong")))
        self.assertIsNone(nature.identifier(dict(ROW, hot_url=URL + "?x")))

    async def test_single_url_requires_a_matching_publication(self):
        _, record = evidence()
        record.update(type="journal-article", published={"date-parts": [[2026, 12, 1]]})
        with patch.object(nature, "metadata", return_value={"message": record}):
            row, _ = await nature.by_url(URL)
            self.assertEqual((row["doi"], row["article_date"]), (DOI, "2026-12-01"))
            record["DOI"] = "other"
            with self.assertRaises(ValueError):
                await nature.by_url(URL)

    async def test_restricted_and_closed_never_emit_html_or_cached_body(self):
        for key in ("cc-by", "cc-by-nc-nd", None):
            work, record = evidence(key or "cc-by")
            work["open_access"]["is_oa"] = bool(key)
            row = nature.lead(dict(ROW, content="unguarded", attachments=["unexpected"]), {})
            with (patch.object(nature, "locations", return_value={work["doi"]: work}),
                  patch.object(nature, "metadata", return_value={"message": record}),
                  patch.object(nature, "cached", return_value=PDF) as cache,
                  patch.object(nature, "download") as download):
                await nature.enrich([row], {"errors": []}, {})
                self.assertEqual(row["content"], PDF["content"] if key == "cc-by" else "")
                self.assertEqual(row["summary"], "Abstract")
                self.assertEqual(row["attachments"], [])
                self.assertEqual(cache.call_count, int(bool(key)))
                download.assert_not_called()

    async def test_failure_keeps_lead_and_does_not_log_cookie_or_content(self):
        work, record = evidence()
        stats, pending = {"errors": []}, {}
        row = nature.lead(ROW, {})
        with (patch.object(nature, "locations", return_value={work["doi"]: work}),
              patch.object(nature, "metadata", return_value={"message": record}),
              patch.object(nature, "cached", return_value=None),
              patch.object(nature, "download", side_effect=transport.FetchError("http_403", "private"))):
            await nature.enrich([row], stats, pending)
        self.assertFalse(pending)
        self.assertNotIn("private", json.dumps(stats))
        self.assertEqual((row["article_kind"], row["summary"], row["fulltext_status"]),
                         ("lead", "Abstract", "pdf_failed"))

    async def test_new_guest_per_pdf_and_only_direct(self):
        jars = []

        async def fetch(url, **options):
            self.assertEqual(transport._options(url), ("curl_cffi", "direct"))
            self.assertFalse(options["allowed"](url + "?tracking"))
            self.assertEqual(options["types"], {"application/pdf"})
            jars.append(options["guest_jar"])
            return SimpleNamespace(body=b"invalid")

        with network.using(network.Policy(route="subpool")), patch.object(transport, "fetch", fetch):
            for _ in range(2):
                with self.assertRaises(ValueError):
                    await nature.download({"pdf_url": URL + ".pdf"})
        self.assertIsNot(jars[0], jars[1])
        with self.assertRaises(transport.FetchError):
            transport._redirect(URL + ".pdf", "https://other.invalid", 302, URL + ".pdf")

    async def test_fallback_verifies_every_page_identity_and_license(self):
        row = dict(ROW, license_url=nature.LICENSES["cc-by"])
        good = [DOI + "\nStudy of stars\n" + "a" * 6000, row["license_url"]]
        raw = b"%PDF-1.7\n%%EOF"

        def process(pages):
            return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(json.dumps(pages), None)))

        for bad in ([good[0], ""], ["wrong", good[1]], [good[0], "wrong"], [good[0], "", good[1]]):
            with patch.object(asyncio, "create_subprocess_exec", side_effect=[process(bad), process(good)]):
                self.assertEqual((await nature.extract(raw, row))["pdf_parser"], "pypdfium2")
        with self.assertRaises(ValueError):
            await nature.extract(b"%PDF-1.7 truncated", row)
        with self.assertRaises(ValueError):
            await nature.extract(b"%PDF-1.7\ninvalid\n%%EOF", row)
