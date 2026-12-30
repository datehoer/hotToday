"""Pace publisher requests. Only Dawn and Science have an optional worker-only reader."""

import asyncio
import json
import os
import threading
from contextlib import asynccontextmanager, nullcontext
from urllib.parse import urlsplit

import aiohttp

from . import network, transport
from .transport import FetchError, Response, checked_url

API = "https://cf-scraper.765418.xyz/cf-clearance-scraper"
INTERVAL = 5
REQUEST_TIMEOUT = 110
NATURE_SOURCES = frozenset({"nature_news", "nature_research"})
_NATURE_PACE = transport.RequestPacer(INTERVAL, shared=True)
_NATURE_SLOT = threading.Lock()
PACED_SOURCES = frozenset({"ars_ai", "bls", "bls_data", "indianexpress", "mas", "meti"}) | NATURE_SOURCES


@asynccontextmanager
async def _nature_slot():
    # Worker threads run distinct event loops. Never block one loop on another's I/O.
    while not _NATURE_SLOT.acquire(blocking=False):
        await asyncio.sleep(0.1)
    try:
        yield
    finally:
        _NATURE_SLOT.release()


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
        probe = activity and activity.probe
        self.managed = source in ("dawn", "science_news") and not probe
        self.paced = source in PACED_SOURCES and not probe
        if not self.managed and not self.paced:
            return
        if self.managed and network.effective().route == "default":
            self.key = os.getenv("HOTDAY_CF_SCRAPER_KEY", "").strip()
        self._pace = _NATURE_PACE if source in NATURE_SOURCES else transport.RequestPacer(INTERVAL)
        self._guest_jar = None
        self.use_service = False
        # Leave time for parsing and returning partial results before the worker cancels the job.
        budget = int(os.getenv("HOTDAY_SOURCE_TIMEOUT", "240"))
        self.deadline = asyncio.get_running_loop().time() + max(budget * 0.9, budget - 5)

    async def fetch(self, url, *, allowed, stage="detail", **options):
        options["stage"] = stage
        # Long research posts include several MiB of inline figures and page data.
        # Keep RSS, other providers and explicit smaller limits unchanged.
        if self.source == "openai" and stage == "detail" and url.startswith("https://openai.com/index/"):
            options.setdefault("max_bytes", 5 * 1024 * 1024)
        if self.paced and stage == "index":
            options["cache_index"] = True
        if not self.managed and not self.paced:
            return await transport.fetch(url, allowed=allowed, **options)
        max_bytes = options.pop("max_bytes", 2097152)
        try:
            slot = _nature_slot() if self.source in NATURE_SOURCES else nullcontext()
            async with asyncio.timeout_at(self.deadline), slot:
                if asyncio.get_running_loop().time() >= self.deadline:
                    raise TimeoutError
                if self.paced:
                    options.setdefault("retries", transport.DEFAULT_RETRIES)
                    if (self.source in NATURE_SOURCES and url.startswith("https://www.nature.com/articles/")
                            and transport._options(url)[0] == "aiohttp"):
                        if self._guest_jar is None:
                            self._guest_jar = aiohttp.CookieJar(quote_cookie=False)
                        options["guest_jar"] = self._guest_jar
                    with network.publisher_route(self.source, stage):
                        return await transport.fetch(url, allowed=allowed, max_bytes=max_bytes,
                                                     before_request=self._pace, **options)
                return await self._read(url, allowed, max_bytes, options)
        except TimeoutError:
            self.stopped = True
            if activity := network.current():
                activity.status, activity.reason = None, "source_timeout"
            raise FetchError("source_timeout", url) from None
        except FetchError as exc:
            if (exc.status in (401, 429, 451) or exc.reason in (
                    "challenge", "route_rejected", "access_denied", "login_required", "maintenance",
                    "tls_verification")
                    or (exc.status == 403 and self.source not in ("bls", "indianexpress"))
                    or (exc.status == 202 and self.source in ("meti", "mas"))
                    or exc.retry_after > transport.MAX_RETRY_WAIT):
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
                if not self.key or exc.reason != "challenge" or exc.status == 200 or not eligible(exc.url):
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
