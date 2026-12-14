"""Optional worker-only reader for the Dawn business feed and two public news sections."""

import asyncio
import json
import os
from urllib.parse import urlsplit

import aiohttp

from . import network, transport
from .transport import FetchError, Response, checked_url

API = "https://cf-scraper.765418.xyz/cf-clearance-scraper"
INTERVAL = 5
REQUEST_TIMEOUT = 110


def _eligible(source, url, feed):
    # Reuse the registered paths, independent of any caller-supplied predicate.
    if source == "dawn":
        from .press.sources import PUBLISHERS, target

        if feed:
            return url == PUBLISHERS["dawn"].indexes["business"]
        return target("dawn", url) == url
    from .expansion.sources import accepts

    return source == "science_news" and not feed and accepts("science_news", url)


async def _post(url, key, max_bytes):
    addresses = await transport._addresses(API)
    async with (
        aiohttp.ClientSession(
            connector=transport._Connector(urlsplit(API).hostname, addresses),
            trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
        ) as client,
        client.post(
            API, headers={"x-client-key": key}, allow_redirects=False,
            json={"mode": "source", "engine": "cfsolve", "url": url},
        ) as response,
    ):
        if response.status != 200:
            raise FetchError(f"scraper_http_{response.status}", url, response.status)
        if response.content_type != "application/json":
            raise FetchError("scraper_content_type", url)
        # Bound the JSON envelope as well as the decoded document.
        raw = await transport._bounded_body(response, max_bytes * 2 + 65536, url)
        return json.loads(raw)


def _document(data, url, allowed, feed, max_bytes):
    if not isinstance(data, dict) or data.get("code") != 200:
        raise FetchError("scraper_invalid_response", url)
    status = data.get("status")
    if type(status) is not int or not 100 <= status <= 599:
        raise FetchError("scraper_invalid_response", url)
    if status != 200:
        raise FetchError(f"http_{status}", url, status)
    final = checked_url(data.get("finalUrl"), allowed)
    source = data.get("source")
    if not isinstance(source, str) or not source.strip():
        raise FetchError("scraper_invalid_response", url)
    raw = source.encode("utf-8")
    if len(raw) > max_bytes:
        raise FetchError("too_large", url, status)
    prefix = raw[:8192].lower()
    if b"<title>just a moment..." in prefix or b"/cdn-cgi/challenge-platform/" in prefix:
        raise FetchError("challenge", url, status)
    if (feed and b"<rss" not in prefix) or (not feed and b"<html" not in prefix):
        raise FetchError("scraper_content_type", url, status)
    mime = "application/rss+xml" if feed else "text/html"
    return Response(raw, source, final, status, {"content-type": mime})


class NewsReader:
    """One per collection. The worker holds a database lock for this source."""

    def __init__(self, source):
        self.source = source
        self.stopped = False
        self.key = None
        activity = network.current()
        self.managed = source in ("dawn", "science_news") and not (activity and activity.probe)
        if not self.managed:
            return
        if network.effective().route == "default":
            self.key = os.getenv("HOTDAY_CF_SCRAPER_KEY", "").strip()
        self._pace = transport.RequestPacer(INTERVAL)
        self.use_service = False
        # Leave time for parsing and returning partial results before the worker cancels the job.
        budget = int(os.getenv("HOTDAY_SOURCE_TIMEOUT", "240"))
        self.deadline = asyncio.get_running_loop().time() + max(budget * 0.9, budget - 5)

    async def fetch(self, url, *, allowed, **options):
        if not self.managed:
            return await transport.fetch(url, allowed=allowed, **options)
        max_bytes = options.pop("max_bytes", 2097152)
        try:
            async with asyncio.timeout_at(self.deadline):
                if asyncio.get_running_loop().time() >= self.deadline:
                    raise TimeoutError
                return await self._read(url, allowed, max_bytes, options)
        except TimeoutError:
            self.stopped = True
            if activity := network.current():
                activity.status, activity.reason = None, "source_timeout"
            raise FetchError("source_timeout", url) from None
        except FetchError as exc:
            if exc.status in (401, 403, 429, 451) or exc.reason in ("challenge", "route_rejected"):
                self.stopped = True
            raise

    async def _read(self, url, allowed, max_bytes, options):
        feed = not _eligible(self.source, url, False)

        def eligible(value):
            return allowed(value) and _eligible(self.source, value, feed)

        if feed or not self.use_service:
            try:
                page = await transport.fetch(url, allowed=allowed, max_bytes=max_bytes,
                                             before_request=self._pace, **options)
                if page.headers.get("cf-mitigated") != "challenge":
                    return page
                raise FetchError("challenge", page.url, page.status)
            except FetchError as exc:
                if not self.key or exc.reason != "challenge" or not eligible(exc.url):
                    raise
                url = exc.url
        checked_url(url, eligible)
        await self._pace()
        activity = network.current()
        if activity:
            activity.requests += 1
            activity.paths.add("cfsolve/source")
            activity.host = urlsplit(url).hostname
        try:
            page = await self._service(url, eligible, feed, max_bytes)
        except FetchError as exc:
            # A failed service, refusal or unexpected landing page ends this batch.
            self.stopped = True
            if activity:
                activity.status, activity.reason = exc.status, exc.reason
            raise
        if activity:
            activity.status, activity.reason = page.status, None
            activity.size += len(page.body)
        # Do not repeat a failed direct request for each article in the same batch.
        if not feed:
            self.use_service = True
        return page

    async def _service(self, url, allowed, feed, max_bytes):
        try:
            timeout = min(REQUEST_TIMEOUT, network.effective().timeout_seconds or REQUEST_TIMEOUT)
            async with asyncio.timeout(timeout):
                data = await _post(url, self.key, max_bytes)
                return _document(data, url, allowed, feed, max_bytes)
        except FetchError as exc:
            # Never expose URLs or diagnostic fields supplied by the service.
            raise FetchError(exc.reason, url, exc.status) from None
        except TimeoutError:
            raise FetchError("scraper_timeout", url) from None
        except (aiohttp.ClientError, OSError):
            raise FetchError("scraper_network", url) from None
        except (ValueError, TypeError, RecursionError):
            raise FetchError("scraper_invalid_response", url) from None
