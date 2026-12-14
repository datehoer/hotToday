"""Deterministic network policy, proxy tunnel and source diagnostics tests."""

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import plugins
from collector import (
    board_http,
    boards,
    diagnostics,
    network,
    registry,
    transport,
    tunnel,
)


def page(url, text):
    return transport.Response(text.encode(), text, url, 200, {"content-type": "text/html"})


class NetworkTests(unittest.IsolatedAsyncioTestCase):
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
