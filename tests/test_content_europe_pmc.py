"""Offline route, deadline, cooldown and retry checks."""

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

from collector import europe_pmc as ep, nature_backfill, nature_public, network, transport

URL = ep.BASE + "search?query=test&format=json"


class EuropeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(ep, "_resume", 0))
        self.enterContext(patch.object(ep, "PACER", AsyncMock()))
        self.enterContext(patch.object(network, "subpool", return_value=True))
        self.sleep = self.enterContext(patch.object(asyncio, "sleep", new_callable=AsyncMock))
        self.activity = self.enterContext(network.using(network.Policy(client="aiohttp", route="subpool")))
        self.calls = []
        self.responses = []

        async def request(url, **options):
            self.assertTrue(options["allowed"](url))
            self.assertFalse(options["allowed"](URL + "&other=1"))
            self.assertEqual(options["retries"], 0)
            self.calls.append((url, *transport._options(url), options["timeout"]))
            response = self.responses.pop(0)
            if isinstance(response, BaseException):
                raise response
            if response == "ok":
                return transport.Response(b"", '{"hitCount":0,"resultList":{"result":[]}}', url, 200, {})
            return response

        self.enterContext(patch.object(transport, "fetch", request))

    async def test_success_uses_direct_only_and_resets_policy(self):
        self.responses = ["ok"]
        self.assertEqual((await nature_public.fetch(URL)).status, 200)
        self.assertEqual(self.calls, [(URL, "curl_cffi", "direct", 35)])
        self.assertEqual(transport._options(URL), ("aiohttp", "subpool"))
        self.sleep.assert_not_awaited()

    async def test_retry_same_query_or_xml_after_transient(self):
        for reason in ("timeout", "network", "http_502", "http_503", "http_504"):
            url = ep.BASE + "PMC123/fullTextXML" if reason == "network" else URL
            self.responses = [transport.FetchError(reason), "ok"]
            self.assertEqual((await ep.fetch(url)).status, 200)
            self.assertEqual(self.calls[-2:], [(url, "curl_cffi", "direct", 35),
                                               (url, "aiohttp", "subpool", 30)])
            self.assertTrue(3 <= self.sleep.await_args.args[0] <= 5)
            self.assertEqual(self.activity.retry_reasons[reason], 1)

    async def test_no_retry_after_refusal_cancellation_or_missing_proxy(self):
        for reason in ("tls_verification", "challenge", "access_denied", "http_403", "http_404", "too_large"):
            self.responses = [transport.FetchError(reason)]
            with self.assertRaises(transport.FetchError):
                await nature_public.europe({"doi": "d", "hot_label": "t"}, {"linked": [], "checks": {}},
                                            {"ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/123"}})
        self.responses = [asyncio.CancelledError(), transport.FetchError("timeout")]
        with self.assertRaises(asyncio.CancelledError):
            await ep.fetch(URL)
        with patch.object(network, "subpool", return_value=None), self.assertRaises(transport.FetchError):
            await ep.fetch(URL)
        self.sleep.assert_not_awaited()

    async def test_429_never_switches_and_cooldown_applies_across_queries(self):
        self.responses = [transport.FetchError("http_429", URL, 429, retry_after=123)]
        with self.assertRaises(transport.FetchError):
            await ep.fetch(URL)
        with self.assertRaises(transport.FetchError) as failure:
            await ep.fetch(ep.BASE + "PPR123/fullTextXML")
        self.assertEqual(failure.exception.reason, "epmc_cooldown")
        self.assertGreaterEqual(failure.exception.retry_after, 122)
        self.assertEqual(len(self.calls), 1)
        self.sleep.assert_not_awaited()

    async def test_long_retry_after_defers_and_blocks_pmid(self):
        self.responses = [transport.FetchError("http_503", URL, 503, retry_after=40)]
        with self.assertRaises(transport.FetchError):
            await nature_public.europe({"doi": "d", "hot_label": "t"}, {"linked": [], "checks": {}},
                                        {"ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/123"}})
        self.assertEqual(len(self.calls), 1)
        self.sleep.assert_not_awaited()

    async def test_unapproved_url_or_path_never_requested(self):
        for url in ["https://other.invalid/search?query=a", ep.BASE + "other", ep.BASE + "PMC12/fullTextXML?x"]:
            with self.assertRaises(transport.FetchError):
                await ep.fetch(url)
        self.assertFalse(self.calls)

    async def test_incomplete_200_retries_but_valid_empty_results_do_not(self):
        self.responses = [transport.Response(b"", '{"version":"6.9"}', URL, 200, {}), "ok"]
        self.assertEqual((await ep.fetch(URL)).status, 200)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.activity.retry_reasons, {"invalid_epmc_response": 1})

    async def test_proxy_exhaustion_does_not_loop(self):
        self.responses = [transport.FetchError("timeout"), transport.FetchError("http_503")]
        with self.assertRaises(transport.FetchError) as failure:
            await ep.fetch(URL)
        self.assertEqual(failure.exception.reason, "http_503")
        self.assertEqual(len(self.calls), 2)

    def test_next_check_backoff_and_server_deadline(self):
        cur = Mock()
        now = datetime(2026, 1, 1, tzinfo=UTC)
        for count, minutes in enumerate((30, 120, 360, 1440)):
            cur.fetchone.return_value = {"evidence": {"epmc_failures": count}}
            audit = {"checks": {"Europe PMC": "checked", "Europe PMC discovery": "timeout"}}
            due = nature_backfill.retry_europe(cur, "doi", audit, now, now + timedelta(days=1))
            self.assertEqual(due, now + timedelta(minutes=minutes))
            self.assertEqual(audit["epmc_failures"], count + 1)
        cur.fetchone.return_value = None
        audit = {"checks": {"Europe PMC": "http_429"}, "epmc_retry_after": 7200}
        self.assertEqual(nature_backfill.retry_europe(cur, "doi", audit, now, now + timedelta(days=1)),
                         now + timedelta(hours=2))
