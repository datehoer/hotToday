"""Deterministic network policy, proxy tunnel and source diagnostics tests."""

import asyncio
import os
import socket
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote, urlsplit

import plugins
from collector import (
    board_http,
    boards,
    diagnostics,
    index_cache,
    network,
    news_reader,
    registry,
    transport,
    tunnel,
)


def page(url, text):
    return transport.Response(text.encode(), text, url, 200, {"content-type": "text/html"})


class NetworkTests(unittest.IsolatedAsyncioTestCase):
    async def test_publisher_routes_isolate_fixed_details_from_feed_api_and_other_tasks(self):
        from urllib.parse import unquote
        from collector.priority import articles, economics

        rss = articles.INDEX["ars_ai"]
        article = "https://arstechnica.com/ai/2026/12/sample/"
        config = dict(HOT_PROXY_URL="http://worker:p%40ss@127.0.0.1:6666",
                      HOTDAY_ARS_SUBPOOL_NODE="1234abcdef", HOTDAY_BLS_SUBPOOL_NODE="abcd012345")
        seen = {}

        async def read(url, *args, **kwargs):
            await asyncio.sleep(0)
            route = transport._options(url)[1]
            proxy = network.subpool() if route == "subpool" else None
            seen[url] = (route, unquote(proxy.username) if proxy else None)
            if proxy:
                self.assertEqual((proxy.password, proxy.port), ("p%40ss", 6666))
            return page(url, "<p>Available</p>")

        async def fetch(source, url, stage, route="default", probe=False):
            with network.using(network.Policy(route=route), probe=probe) as activity:
                reader = news_reader.NewsReader(source)
                await reader.fetch(url, allowed=lambda u: u == url, stage=stage)
                self.assertEqual(activity.attempts[0]["route"], seen[url][0])
                self.assertNotIn("abcdef", repr(activity.summary()))
                self.assertNotIn("p%40ss", repr(activity.summary()))
                self.assertEqual(network.subpool().username, "worker")

        with patch.dict(os.environ, config), patch.object(transport, "_read", side_effect=read):
            await asyncio.gather(fetch("ars_ai", rss, "index", "subpool"),
                                 fetch("ars_ai", article, "detail"),
                                 fetch("bls", economics.BLS_DIRECTORY, "index"),
                                 fetch("bls_data", transport.BLS_API + "LNS14000000", "dataset"))
            self.assertEqual(seen[rss], ("direct", None))
            self.assertEqual(seen[article], ("subpool", "worker+1234abcdef"))
            self.assertEqual(seen[economics.BLS_DIRECTORY], ("subpool", "worker+abcd012345"))
            self.assertEqual(seen[transport.BLS_API + "LNS14000000"], ("subpool", "worker"))
            await fetch("bls", economics.BLS_DIRECTORY, "index", "direct")
            self.assertEqual(seen[economics.BLS_DIRECTORY], ("direct", None))
            await fetch("ars_ai", rss, "index", "subpool", probe=True)
            self.assertEqual(seen[rss], ("subpool", "worker"))

    async def test_invalid_fixed_node_fails_without_falling_back_or_exposing_credentials(self):
        url = "https://arstechnica.com/ai/2026/12/sample/"
        with (
            patch.dict(os.environ, HOT_PROXY_URL="http://worker:p%40ss@127.0.0.1:6666",
                       HOTDAY_ARS_SUBPOOL_NODE="invalid/node"),
            patch.object(transport, "_addresses", return_value={("8.8.8.8", socket.AF_INET)}),
            patch.object(transport, "_read_curl") as read,
            network.using(network.Policy()) as activity,
        ):
            with self.assertRaisesRegex(transport.FetchError, "subpool_unconfigured"):
                await news_reader.NewsReader("ars_ai").fetch(url, allowed=lambda u: u == url)
            read.assert_not_called()
            self.assertEqual(network.subpool().username, "worker")
            self.assertEqual(len(activity.attempts), 1)
            self.assertNotIn("invalid/node", str(activity.summary()))
            self.assertEqual(transport._options(url), ("curl_cffi", "direct"))

    def test_bls_catalog_transport_does_not_change_api_profile(self):
        for path in ("bls/newsrels.htm", "news.release/cpi.toc.htm", "news.release/empsit.nr0.htm",
                     "news.release/pdf/empsit.pdf", "feed/cpi.rss"):
            url = "https://www.bls.gov/" + path
            self.assertEqual(transport._options(url), ("curl_cffi", "direct"))
            self.assertEqual(transport._profile(url, "curl_cffi"), ("chrome", True))
        self.assertEqual(transport._profile(transport.BLS_API, "curl_cffi"), (None, False))
        self.assertEqual(transport._options("https://www.bls.gov/bls/newsrels.htm?other=1")[0], "aiohttp")

    def test_ars_human_check_is_distinct_from_generic_method_error(self):
        url = "https://arstechnica.com/ai/2026/12/sample/"
        self.assertEqual(transport._http_error(url, 405, {}).reason, "http_405")
        flagged = transport._http_error(url, 405, {}, prefix=b"<title>Let's confirm you are human</title>")
        self.assertEqual((flagged.reason, flagged.status), ("challenge", 405))

    def test_only_bls_series_get_configured_pool_by_default(self):
        url = transport.BLS_API + "LNS14000000"
        with patch.object(network, "subpool", return_value=object()):
            self.assertEqual(transport._options(url), ("aiohttp", "subpool"))
            self.assertEqual(transport._options("https://www.bls.gov/feed/cpi.rss"), ("curl_cffi", "direct"))
            self.assertEqual(diagnostics.capabilities("bls_data")["default_route"], "subpool")
            with network.using(network.Policy(route="direct")):
                self.assertEqual(transport._options(url), ("aiohttp", "direct"))
        with patch.object(network, "subpool", return_value=None):
            self.assertEqual(transport._options(url), ("aiohttp", "direct"))

    async def test_registered_bls_posts_only_to_fixed_route_and_never_follows_redirects(self):
        key, ids = "a" * 32, ("CUUR0000SA0", "LNS14000000")
        for engine in ("aiohttp", "curl_cffi"):
            with (
                self.subTest(engine=engine),
                patch.dict(os.environ, HOTDAY_BLS_API_KEY=key),
                network.using(network.Policy(engine, "direct", retries=2)) as activity,
                patch.object(transport, "_addresses", return_value={("8.8.8.8", 2)}),
                patch.object(transport, "_Connector"),
                patch("collector.transport.aiohttp.ClientSession") as aio,
                patch("curl_cffi.requests.Session") as curl,
            ):
                if engine == "aiohttp":
                    client = aio.return_value.__aenter__.return_value = MagicMock()
                    response = client.post.return_value.__aenter__.return_value
                    response.status = 307
                    response.headers = {"Location": "https://example.org/other"}
                else:
                    client = curl.return_value.__enter__.return_value
                    response = client.post.return_value
                    response.primary_ip = "8.8.8.8"
                    response.status_code = 307
                    response.headers = {"location": "https://example.org/other"}
                with self.assertRaisesRegex(transport.FetchError, "http_307"):
                    await transport.fetch(transport.BLS_API, allowed=lambda u: True, bls_series=ids)
                client.get.assert_not_called()
                client.post.assert_called_once()
                args, opts = client.post.call_args
                kwargs = opts.copy()
                self.assertEqual(args, (transport.BLS_API,))
                self.assertFalse(kwargs["allow_redirects"])
                payload = kwargs.pop("json")
                self.assertEqual(payload["registrationkey"], key)
                self.assertEqual(payload["seriesid"], list(ids))
                self.assertIs(payload["catalog"], True)
                self.assertEqual(int(payload["endyear"]) - int(payload["startyear"]), 2)
                self.assertEqual(activity.requests, 1)
                self.assertNotIn(key, repr((args, kwargs, activity.summary())))

    async def test_bls_credentials_are_not_available_to_other_routes_or_probes(self):
        with patch.object(transport, "_read") as read:
            for dest, probe in ((transport.BLS_API, True), (transport.BLS_API + "LNS14000000", False),
                                ("https://www.bls.gov/news.release/cpi.nr0.htm", False),
                                ("https://example.org/", False)):
                with (network.using(network.Policy(), probe=probe),
                      self.assertRaisesRegex(transport.FetchError, "route_rejected")):
                    await transport.fetch(dest, allowed=lambda u: True, bls_series=("LNS14000000",))
            read.assert_not_awaited()
        for ids in ((), ("UNKNOWN",), ("LNS14000000", "LNS14000000")):
            with self.assertRaisesRegex(transport.FetchError, "route_rejected"):
                transport._bls_post(transport.BLS_API, ids)
        with (patch.dict(os.environ, HOTDAY_BLS_API_KEY="malformed"),
              self.assertRaisesRegex(transport.FetchError, "invalid_bls_key")):
            transport._bls_post(transport.BLS_API, ("LNS14000000",))

    async def test_nature_anonymous_cookie_hops_are_limited_to_one_public_article(self):
        news, research = (news_reader.NewsReader(k) for k in ("nature_news", "nature_research"))
        self.assertIs(news._pace, research._pace)
        entry = "https://www.nature.com/articles/d41586-026-04090-z"
        base = "https://idp.nature.com/"
        query = "redirect_uri=" + quote(entry, safe="")
        auth = base + "authorize?response_type=cookie&client_id=grover&" + query
        transit = base + "transit?code=private&" + query
        seen = []

        async def read(url, headers, types, size, timeout, guest):
            seen.append((url, guest[1]))
            if len(seen) == 4:
                return page(url, "Article")
            return transport._redirect(url, [auth, transit, entry][len(seen)-1], 302, guest[0])

        with (network.using(network.Policy()) as activity, patch.object(transport, "_read", read),
              patch.object(transport.RequestPacer, "__call__", new_callable=AsyncMock)):
            result = await news.fetch(entry, allowed=lambda u: u == entry)
        self.assertEqual(result.url, entry)
        self.assertEqual(activity.requests, 4)
        self.assertIsNot(news._guest_jar, research._guest_jar)
        self.assertTrue(all(jar is seen[0][1] for _, jar in seen))
        self.assertNotIn("private", repr(activity.summary()))
        for target in (auth.replace("cookie", "token"), auth.replace("grover", "other"), transit,
                       auth.replace("idp.nature.com", "idp.nature.com.example.org"), auth + "&" + query,
                       auth.replace("04090-z", "04091-x"), base + "login", auth + "#other"):
            with self.subTest(target=target), self.assertRaises(transport.FetchError) as failure:
                transport._redirect(entry, target, 303, entry)
            self.assertEqual(failure.exception.url, entry)
        with (
            patch.object(transport, "_read", side_effect=[auth, transport.FetchError("http_403", transit, 403)]),
            patch.object(transport.RequestPacer, "__call__", new_callable=AsyncMock),
            self.assertRaises(transport.FetchError) as failure,
        ):
            await news_reader.NewsReader("nature_news").fetch(entry, allowed=lambda u: u == entry)
        self.assertEqual(failure.exception.url, entry)

    async def test_news_transient_retry_preserves_route_and_records_recovery(self):
        url = "https://www.meti.go.jp/press/index.html"
        for failure, delay in [
            (transport.FetchError("timeout", url), 5),
            (transport.FetchError("network", url), 5),
            (transport._http_error(url, 202, {}, empty=True), 5),
            (transport._http_error(url, 503, {"retry-after": "12"}), 12),
            (transport._http_error(url, 429, {"retry-after": "15"}), 15),
            (transport.FetchError("dns_temporary", url), 5),
        ]:
            with (
                self.subTest(reason=failure.reason),
                network.using(network.Policy(route="subpool")) as activity,
                patch.object(transport, "_read", side_effect=[failure, page(url, "Recovered")]) as read,
                patch.object(transport.RequestPacer, "__call__", new_callable=AsyncMock) as pace,
                patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep,
            ):
                result = await news_reader.NewsReader("meti").fetch(url, allowed=lambda u: u == url)
            self.assertEqual(result.text, "Recovered")
            self.assertEqual([call.args[0] for call in read.await_args_list], [url, url])
            self.assertEqual((pace.await_count, activity.requests), (2, 2))
            self.assertEqual(activity.paths, {"curl_cffi/subpool"})
            self.assertIsNone(activity.reason)
            self.assertEqual(activity.summary()["retry_reasons"], {failure.reason: 1})
            sleep.assert_awaited_once()
            self.assertGreaterEqual(sleep.await_args.args[0], delay)
            self.assertLessEqual(sleep.await_args.args[0], delay + 1)
            self.assertEqual([r["attempt"] for r in activity.attempts], [1, 2])
            self.assertEqual([r["reason"] for r in activity.attempts], [failure.reason, None])
            self.assertTrue(all(r["profile"] == "chrome" and r["header_mode"] == "browser"
                                and r["route"] == "subpool" for r in activity.attempts))

    async def test_news_refusals_challenges_and_long_backoffs_do_not_retry(self):
        url = "https://www.meti.go.jp/press/index.html"
        for failure in [
            *(transport._http_error(url, code, {}) for code in (202, 401, 403, 405, 429, 451)),
            transport._http_error(url, 503, {"cf-mitigated": "challenge"}),
            transport._http_error(url, 503, {}, prefix=b"<html><title>Just a moment...</title>"),
            transport._http_error(url, 202, {"x-amzn-waf-action": "challenge"}, empty=True),
            transport._http_error(url, 503, {"retry-after": "120"}),
            transport._http_error(url, 429, {"retry-after": "120"}),
            transport._http_error(url, 429, {"retry-after": "bad"}),
            transport.FetchError("tls_verification", url),
            transport.FetchError("identity_redirect", url, 303),
            transport.FetchError("non_public_address", url),
        ]:
            with (
                self.subTest(reason=failure.reason),
                network.using(network.Policy(retries=2)) as activity,
                patch.object(transport, "_read", side_effect=failure) as read,
                patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep,
                self.assertRaises(transport.FetchError),
            ):
                await news_reader.NewsReader("meti").fetch(url, allowed=lambda u: u == url)
            read.assert_awaited_once()
            sleep.assert_not_awaited()
            self.assertEqual(activity.retry_reasons, {})

    async def test_retries_are_bounded_by_policy_and_probe_has_one_attempt(self):
        url = "https://indianexpress.com/section/business/feed/"
        for retries, probe, waits in [(None, False, [5, 10]), (0, False, []), (1, False, [5]),
                                      (2, False, [5, 10]), (2, True, [])]:
            with (
                self.subTest(retries=retries, probe=probe),
                network.using(network.Policy(retries=retries), probe=probe) as activity,
                patch.object(transport, "_read", side_effect=TimeoutError()) as read,
                patch.object(transport.random, "uniform", return_value=0),
                patch.object(transport.RequestPacer, "__call__", new_callable=AsyncMock),
                patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep,
                self.assertRaisesRegex(transport.FetchError, "timeout"),
            ):
                await news_reader.NewsReader("indianexpress").fetch(url, allowed=lambda u: u == url)
            self.assertEqual(read.await_count, 1 + len(waits))
            self.assertEqual([call.args[0] for call in sleep.await_args_list], waits)
            self.assertEqual(activity.reason, "timeout")

    async def test_only_temporary_dns_errors_are_retried(self):
        url = "https://example.org/"
        for code, reason, n in [(socket.EAI_AGAIN, "dns_temporary", 3), (socket.EAI_NONAME, "dns", 1)]:
            with (
                patch.object(asyncio.get_running_loop(), "getaddrinfo", side_effect=socket.gaierror(code, "")) as dns,
                patch.object(asyncio, "sleep", new_callable=AsyncMock),
                self.assertRaisesRegex(transport.FetchError, reason),
            ):
                await transport.fetch(url, allowed=lambda u: u == url)
            self.assertEqual(dns.await_count, n)

    async def test_interstitial_with_http_200_is_not_a_success_or_retried(self):
        url = "https://example.org/?token=private"
        for title, reason in (("Maintenance", "maintenance"), ("Access Denied", "access_denied"),
                              ("Just a moment...", "challenge"), ("Sign in | News", "login_required")):
            with (
                network.using(network.Policy()) as activity,
                patch.object(transport, "_read", return_value=page(url, f"<title>{title}</title>")) as read,
                self.assertRaisesRegex(transport.FetchError, reason),
            ):
                await transport.fetch(url, allowed=lambda u: u == url, headers={"Authorization": "private"})
            self.assertEqual(activity.attempts[0]["status"], 200)
            self.assertEqual(activity.attempts[0]["reason"], reason)
            self.assertNotIn("private", repr(activity.summary()))
            read.assert_awaited_once()
        with patch.object(transport, "_read", return_value=page(url, "<title>Maintenance costs</title>")):
            self.assertEqual((await transport.fetch(url, allowed=lambda u: True)).status, 200)

    async def test_public_index_revalidation_is_isolated_by_route_and_skips_probes(self):
        url = "https://www.bls.gov/feed/empsit.rss"
        original = transport.Response(b"<feed/>", "<feed/>", url, 200, {
            "content-type": "application/atom+xml", "etag": '"rev1"', "last-modified": "Wed, 09 Dec 2026 11:10:00 GMT",
        })
        unchanged = transport.Response(b"", "", url, 304, {"etag": '"rev2"'})
        private = transport.Response(b"private", "", url, 200, {"cache-control": "no-store", "etag": '"secret"'})
        with (
            patch.dict(index_cache._entries, clear=True),
            patch.object(transport, "_read", side_effect=[original, unchanged, private, private,
                                                          private, private]) as read,
            patch.object(transport.RequestPacer, "__call__", new_callable=AsyncMock),
        ):
            for i, (route, probe) in enumerate([("direct", False), ("direct", False), ("subpool", False),
                                                ("direct", True), ("direct", False), ("direct", False)]):
                with network.using(network.Policy(route=route), probe=probe) as activity:
                    result = await news_reader.NewsReader("bls").fetch(url, allowed=lambda u: u == url, stage="index")
                headers = read.await_args.args[1]
                if i == 1:
                    self.assertEqual(headers["If-None-Match"], '"rev1"')
                    self.assertIn("If-Modified-Since", headers)
                    self.assertEqual((result.body, result.status, activity.size), (b"<feed/>", 200, 0))
                    self.assertEqual(activity.attempts[0]["status"], 304)
                elif i == 4:
                    self.assertEqual(headers["If-None-Match"], '"rev2"')
                else:
                    self.assertNotIn("If-None-Match", headers)
                self.assertNotIn("secret", repr(activity.summary()))
                self.assertEqual(activity.attempts[0]["resource"], "/feed/empsit.rss")
            self.assertFalse(index_cache._entries)

    async def test_registered_post_is_not_replayed_after_a_timeout(self):
        with (network.using(network.Policy(retries=2)), patch.object(transport, "_read", side_effect=TimeoutError) as read,
              self.assertRaisesRegex(transport.FetchError, "timeout")):
            await transport.fetch(transport.BLS_API, allowed=lambda u: True, bls_series=("LNS14000000",))
        read.assert_awaited_once()

    async def test_indianexpress_reuses_only_one_verified_direct_connection_scope(self):
        url = "https://indianexpress.com/section/business/feed/"
        with patch("curl_cffi.requests.Session") as factory:
            first, second = MagicMock(), MagicMock()
            factory.side_effect = [first, second]
            for client, ip in ((first, "8.8.8.8"), (second, "1.1.1.1")):
                client.get.return_value.primary_ip = ip
                client.get.return_value.status_code = 200
                client.get.return_value.headers = {"content-type": "text/html"}
                client.get.return_value.charset = "utf-8"
            with network.using(network.Policy()):
                with patch.object(transport, "_addresses", return_value={("8.8.8.8", 2)}):
                    for i in range(2):
                        await transport.fetch(url, allowed=lambda u: u == url, timeout=10+i)
                self.assertEqual((factory.call_count, first.get.call_count, first.cookies.clear.call_count),
                                 (1, 2, 2))
                first.close.assert_not_called()
                with patch.object(transport, "_addresses", return_value={("1.1.1.1", 2)}):
                    await transport.fetch(url, allowed=lambda u: u == url)
                first.close.assert_called_once()
                second.get.assert_called_once()
            second.close.assert_called_once()

    async def test_nature_news_and_research_do_not_overlap_even_when_io_is_slow(self):
        readers = [news_reader.NewsReader(source) for source in ("nature_news", "nature_research")]
        url = "https://www.nature.com/nature.rss"
        running = 0

        async def slow(*args, **kwargs):
            nonlocal running
            running += 1
            self.assertEqual(running, 1)
            await asyncio.sleep(0.01)
            running -= 1
            return page(url, "<rss/>")

        with patch.object(transport, "fetch", side_effect=slow) as read:
            await asyncio.gather(*(reader.fetch(url, allowed=lambda u: u == url) for reader in readers))
        self.assertEqual(read.await_count, 2)

    async def test_mas_maintenance_with_navigation_is_an_application_failure(self):
        url = "https://www.mas.gov.sg/"
        markup = "<title>MAS</title><main>Sorry, this service is currently unavailable.</main>"
        with (network.using(network.Policy()) as activity,
              patch.object(transport, "_read", return_value=page(url, markup)) as read,
              self.assertRaisesRegex(transport.FetchError, "maintenance")):
            await news_reader.NewsReader("mas").fetch(url, allowed=lambda u: u == url, stage="index")
        self.assertEqual(activity.attempts[0]["reason"], "maintenance")
        self.assertEqual(activity.status, 200)
        read.assert_awaited_once()

    def test_retry_after_http_date(self):
        with patch.object(transport.time, "time", return_value=0):
            self.assertEqual(transport._retry_after("Thu, 01 Jan 1970 00:00:15 GMT"), 15)
        self.assertGreater(transport._retry_after("invalid"), transport.MAX_RETRY_WAIT)

    def test_publisher_clients_keep_routes_and_explicit_overrides_separate(self):
        for key, host in transport.CURL_NEWS_HOSTS.items():
            url = f"https://{host}/"
            self.assertEqual(transport._options(url), ("curl_cffi", "direct"))
            self.assertEqual(diagnostics.capabilities(key)["default_client"], "curl_cffi")
            with network.using(network.Policy("aiohttp", "subpool")):
                self.assertEqual(transport._options(url), ("aiohttp", "subpool"))
        for host in ("www.nature.com", "www.bls.gov", "www.meti.go.jp.example.org"):
            self.assertEqual(transport._options(f"https://{host}/"), ("aiohttp", "direct"))

    def test_chrome_navigation_headers_are_scoped_and_preserve_user_headers(self):
        for host, browser in (("www.meti.go.jp", True), ("www.mas.gov.sg", True),
                              ("arstechnica.com", False), ("indianexpress.com", False)):
            with self.subTest(host=host), patch("curl_cffi.requests.Session") as session:
                get = session.return_value.__enter__.return_value.get
                get.return_value.primary_ip = "8.8.8.8"
                get.return_value.status_code = 200
                get.return_value.headers = {"content-type": "text/html"}
                get.return_value.charset = "utf-8"
                url = f"https://{host}/"
                for agent in ("HotDay-Agent/1.0", "Custom-Agent"):
                    transport._read_curl(url, {("8.8.8.8", 2)}, transport.DEFAULT_TYPES, 4096, 10,
                                         {"User-Agent": agent, "Accept-Language": "en"}, None)
                    opts = get.call_args.kwargs
                    self.assertEqual(opts["impersonate"], "chrome")
                    self.assertIs(opts["default_headers"], browser)
                    self.assertFalse(opts["allow_redirects"])
                    self.assertTrue(opts["verify"])
                    self.assertEqual(opts["headers"]["Accept-Language"], "en")
                    expected = None if browser and agent == "HotDay-Agent/1.0" else agent
                    self.assertEqual(opts["headers"].get("User-Agent"), expected)

    async def test_concurrent_settings_do_not_leak_and_refusal_is_final(self):
        seen = []

        async def read(url, headers, types, size, timeout):
            await asyncio.sleep(0)
            seen.append((transport._options(url), timeout))
            if timeout == 4:
                raise transport.FetchError("http_403", url, 403)
            return page(url, "ok")

        async def run(client, route, timeout):
            with network.using(network.Policy(client, route, timeout, 2)) as activity:
                try:
                    await transport.fetch("https://example.org/", allowed=lambda u: True)
                except transport.FetchError as exc:
                    self.assertEqual(exc.status, 403)
                return activity.summary()

        with patch.object(transport, "_read", read):
            a, b = await asyncio.gather(run("aiohttp", "direct", 4), run("curl_cffi", "subpool", 6))
        self.assertCountEqual(seen, [(("aiohttp", "direct"), 4), (("curl_cffi", "subpool"), 6)])
        self.assertEqual((a["status"], b["status"]), (403, 200))
        self.assertIsNone(network.current())

    async def test_pinned_connect_sends_only_numeric_target_and_configured_auth(self):
        observed = []

        async def upstream(reader, writer):
            observed.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 OK\r\nX-Local: ignored\r\n\r\n")
            await writer.drain()
            data = await reader.readexactly(4)
            writer.write(data)
            await writer.drain()
            writer.close()

        async with await asyncio.start_server(upstream, "127.0.0.1", 0) as server:
            addr = "http://fake:p%40ss@127.0.0.1:" + str(server.sockets[0].getsockname()[1])
            with patch.dict(os.environ, HOT_PROXY_URL=addr):
                async with tunnel.pinned_proxy("example.org", {("8.8.8.8", 2)}) as bridge:
                    host = urlsplit(bridge)
                    r, w = await asyncio.open_connection(host.hostname, host.port)
                    w.write(b"CONNECT example.org:443 HTTP/1.1\r\nX-Drop: secret\r\n\r\n")
                    self.assertEqual(
                        await r.readuntil(b"\r\n\r\n"), b"HTTP/1.1 200 Connection established\r\n\r\n"
                    )
                    w.write(b"test")
                    self.assertEqual(await r.readexactly(4), b"test")
                    w.close()
                    await w.wait_closed()
                with self.assertRaises(OSError):
                    await asyncio.open_connection(host.hostname, host.port)
        self.assertIn(b"CONNECT 8.8.8.8:443 HTTP/1.1", observed[0])
        self.assertIn(b"Proxy-Authorization: Basic ZmFrZTpwQHNz", observed[0])
        self.assertNotIn(b"secret", observed[0])

    async def test_both_clients_reject_private_dns_before_proxy(self):
        info = [(2, 1, 6, "", ("127.0.0.1", 443))]
        with (
            patch.object(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=info)),
            patch.object(transport, "pinned_proxy") as proxy,
        ):
            for client in ("aiohttp", "curl_cffi"):
                with (
                    network.using(network.Policy(client, "subpool")),
                    self.assertRaisesRegex(transport.FetchError, "non_public_address"),
                ):
                    await transport.fetch("https://example.org/", allowed=lambda u: True)
            proxy.assert_not_called()

    async def test_no_direct_fallback_with_missing_subpool(self):
        info = [(2, 1, 6, "", ("8.8.8.8", 443))]
        with (
            patch.object(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=info)),
            patch.object(network, "subpool", return_value=None),
            network.using(network.Policy("curl_cffi", "subpool")),
            self.assertRaisesRegex(transport.FetchError, "subpool_unconfigured"),
        ):
            await transport.fetch("https://example.org/", allowed=lambda u: True)


class BoardTests(unittest.TestCase):
    def test_huxiu_stops_after_complete_board_only(self):
        spec = plugins._load(plugins.SOURCES_DIR / "huxiu", True)
        mod = spec["func"].__globals__
        start = b'<html><body><div class="top hot-article-wrap">'
        entry = '<div class="article-wrap__info"><a href="/article/1.html"><h3>测试新闻</h3></a></div>'.encode()

        def stream():
            yield start + entry[:-8]
            yield entry[-8:] + b"</div>"
            raise AssertionError("unrelated page tail was read")

        rows = mod["_parse"](mod["_read_board"](stream()))
        self.assertEqual([(r["title"], r["url"]) for r in rows],
                         [("测试新闻", "https://www.huxiu.com/article/1.html")])
        with self.assertRaises(RuntimeError):
            mod["_read_board"]([start + entry])
        with self.assertRaises(RuntimeError):
            mod["_read_board"]([start + b"</div>"])


    def test_yiche_refreshes_time_and_rejects_business_errors(self):
        spec = plugins._load(plugins.SOURCES_DIR / "yiche", True)
        mod = spec["func"].__globals__
        row = {"title": "New story", "pcLinkUrl": "https://www.yiche.com/1",
               "shareData": {"title": "New story", "link": "https://www.yiche.com/1"}}
        with (patch.object(mod["requests"], "get") as call,
              patch.dict(mod, time=MagicMock()) as env):
            env["time"].time.side_effect = [10, 10, 3610, 3610]
            call.return_value.json.return_value = {"status": "1", "data": [row]}
            self.assertEqual(boards.fetch(spec), [row])
            self.assertEqual(boards.fetch(spec), [row])
            self.assertEqual([r.kwargs["headers"]["x-timestamp"] for r in call.call_args_list],
                             ["10000", "3610000"])
        with patch.object(mod["requests"], "get") as call:
            for bad in ({"status": "11006"}, {"status": "0", "data": [row]},
                        {"status": "1", "data": []}, {"status": "1", "data": [{}]}):
                call.return_value.json.return_value = bad
                with self.assertRaises(mod["YicheResponseError"]):
                    boards.fetch({**spec, "retries": 0})


    def test_get_board_does_not_change_default_plugin(self):
        spec = plugins._load(plugins.SOURCES_DIR / "yna", True)
        original = spec["func"].__globals__["requests"]
        html = (
            '<ul class="smain-list-type01"><li><div class="tit"><a href="/test">News</a></div></li></ul>'
        )

        async def read(url, *args):
            self.assertEqual(transport._options(url), ("curl_cffi", "subpool"))
            self.assertEqual(args[-1], 5)
            return page(url, html)

        with (
            patch.object(transport, "_read", read),
            network.using(network.Policy("curl_cffi", "subpool", 5, 0)) as activity,
        ):
            self.assertEqual(boards.fetch(spec)[0]["title"], "News")
        self.assertEqual(activity.requests, 1)
        self.assertIs(spec["func"].__globals__["requests"], original)
        self.assertIsNone(network.current())

    def test_rss_and_json_use_the_same_bounded_transport(self):
        async def read(url, *args):
            if "cbc.ca" in url:
                return page(
                    url,
                    "<rss><channel><item><title>News</title><link>https://www.cbc.ca/a</link></item></channel></rss>",
                )
            return page(url, '{"data":[{"title":"News"}]}')

        with (
            patch.object(transport, "_read", read),
            network.using(network.Policy("aiohttp", "direct")) as activity,
        ):
            for key in ("cbc", "juejin_hot"):
                spec = plugins._load(plugins.SOURCES_DIR / key, False)
                self.assertTrue(board_http.fetch(spec, plugins)["data"])
        self.assertEqual(activity.requests, 2)

    def test_non_get_plugin_is_never_executed_by_comparison(self):
        with (
            patch.object(plugins, "_entry", side_effect=AssertionError),
            patch.object(network, "subpool", return_value=None),
            patch.object(
                transport, "_read", AsyncMock(return_value=page("https://www.douyin.com/", "ok"))
            ) as read,
        ):
            rows = diagnostics.compare("douyin_hot")
        self.assertEqual(read.await_count, 2)
        self.assertEqual([r["outcome"] for r in rows], ["reachable", "reachable", "skipped", "skipped"])
        self.assertFalse(diagnostics.capabilities("douyin_hot")["switchable"])

    def test_redirect_reports_original_status_and_never_follows(self):
        async def redirect(url, *args):
            return transport._redirect(url, "https://login.example.org/?token=private", 303)

        with (
            patch.object(transport, "_read", AsyncMock(side_effect=redirect)) as read,
            patch.object(network, "subpool", return_value=None),
        ):
            results = diagnostics.compare("mistral")
        self.assertEqual(read.await_count, 2)
        self.assertEqual([(row["status"], row["reason"]) for row in results[:2]], [(303, "redirect")] * 2)
        self.assertNotIn("private", str(results))

    def test_plugins_cannot_repeat_a_managed_refusal(self):
        for key in ("baidu_hot_search", "bilibili_hot"):
            with (
                self.subTest(key=key),
                patch.object(
                    transport, "_read", AsyncMock(side_effect=transport.FetchError("http_403", "", 403))
                ) as read,
                network.using(network.Policy("aiohttp", "direct", 3, 2)),
            ):
                spec = plugins._load(plugins.SOURCES_DIR / key, True)
                with self.assertRaisesRegex(transport.FetchError, "http_403"):
                    boards.fetch(spec)
                self.assertEqual(read.await_count, 1)

    def test_first_refusal_or_verification_stops_the_rest(self):
        for result in (
            transport.FetchError("http_429", "", 429),
            transport.FetchError("http_403", "", 403),
            page("https://mistral.ai/news/rss", "<title>Just a moment...</title>"),
        ):
            with patch.object(transport, "_read", AsyncMock(side_effect=[result])) as read:
                rows = diagnostics.compare("mistral")
            self.assertEqual(read.await_count, 1)
            self.assertEqual(rows[0]["outcome"], "failed")
            self.assertEqual([x["reason"] for x in rows[1:]], ["stopped"] * 3)

    def test_no_additional_requests_for_multi_channel_feed(self):
        with (
            patch.object(
                transport,
                "_read",
                AsyncMock(return_value=page("https://www.bls.gov/feed/cpi.rss", "<feed/>")),
            ) as read,
            patch.object(network, "subpool", return_value=True),
        ):
            results = diagnostics.compare("bls")
        self.assertEqual(read.await_count, 4)
        self.assertEqual(len({c.args[0] for c in read.await_args_list}), 1)
        self.assertTrue(all(r["outcome"] == "failed" and r["status"] == 200 for r in results))

    def test_credentialed_publishers_are_not_test_targets(self):
        for key in diagnostics.PRIVATE:
            self.assertIn(key, registry.catalog())
            with self.assertRaises(ValueError):
                diagnostics.compare(key)
