"""Small, bounded HTTPS reader for registered publishers, including every redirect."""

import asyncio
import ipaddress
import socket
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from yarl import URL

from . import network
from .tunnel import ProxyError, pinned_proxy

DEFAULT_TYPES = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "text/plain",
        "application/json",
        "application/xml",
        "text/xml",
        "application/rss+xml",
        "application/atom+xml",
    }
)


class FetchError(Exception):
    def __init__(self, reason: str, url: str = "", status: int | None = None):
        self.reason, self.url, self.status = reason, url, status
        super().__init__(reason)


@dataclass(frozen=True)
class Response:
    body: bytes
    text: str
    url: str
    status: int
    headers: dict[str, str]


class RequestPacer:
    """Minimum start interval for one publisher's serial requests, including retries."""

    def __init__(self, seconds):
        self.seconds = seconds
        self.next_start = 0

    async def __call__(self):
        clock = asyncio.get_running_loop().time
        delay = self.next_start - clock()
        if delay > 0:
            await asyncio.sleep(delay)
        self.next_start = clock() + self.seconds


def checked_url(url: str, allowed: Callable[[str], bool]) -> str:
    """Check both the declared route and the representation sent by aiohttp."""
    try:
        if (
            not isinstance(url, str)
            or len(url) > 4096
            or "\\" in url
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)
        ):
            raise ValueError
        parsed = urlsplit(url)
        actual = URL(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.hostname != actual.raw_host
            or parsed.fragment
            or any(p in (".", "..") for p in parsed.path.split("/"))
            or not allowed(url)
            or not allowed(str(actual))
        ):
            raise ValueError
        return str(actual)
    except (TypeError, ValueError, UnicodeError) as exc:
        raise FetchError("route_rejected", url) from exc


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


class _Pinned(AbstractResolver):
    def __init__(self, host, addresses):
        self.host, self.addresses = host, addresses

    async def resolve(self, host, port=0, family=socket.AF_INET):
        if host != self.host or port != 443:
            raise FetchError("unexpected_host")
        return [
            {
                "hostname": host,
                "host": ip,
                "port": port,
                "family": af,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
            for ip, af in self.addresses
        ]

    async def close(self):
        pass


class _Connector(aiohttp.TCPConnector):
    def __init__(self, host, addresses):
        self.addresses = {ipaddress.ip_address(ip) for ip, _ in addresses}
        super().__init__(resolver=_Pinned(host, addresses), use_dns_cache=False, limit=1)

    async def connect(self, req, traces, timeout):
        conn = await super().connect(req, traces, timeout)
        peer = conn.transport.get_extra_info("peername") if conn.transport else None
        if not peer or ipaddress.ip_address(peer[0]) not in self.addresses:
            conn.close()
            raise FetchError("unexpected_peer", str(req.url))
        return conn


# Retain the existing default only for the two registered Atom feeds.
BLS_TYPES = frozenset({"application/atom+xml", "application/rss+xml", "application/xml", "text/xml"})
BLS_INDEXES = frozenset({"https://www.bls.gov/feed/cpi.rss", "https://www.bls.gov/feed/empsit.rss"})


def _redirect(url, location, status):
    activity = network.current()
    if activity and activity.probe:
        raise FetchError("redirect", url, status)
    target = urljoin(url, location)
    # Keep the public article address in diagnostics. Never follow or record IDP parameters.
    if url.startswith("https://www.nature.com/articles/") and urlsplit(target).hostname == "idp.nature.com":
        raise FetchError("identity_redirect", url, status)
    return target


def _http_error(url, status, headers):
    # A CDN verification page is distinct from a publisher's access refusal.
    if status in (403, 503) and headers.get("cf-mitigated") == "challenge":
        return FetchError("challenge", url, status)
    return FetchError(f"http_{status}", url, status)


def _read_bls_index(url, addresses, types, max_bytes, timeout, proxy=None):
    if url not in BLS_INDEXES:
        raise FetchError("route_rejected", url)
    return _read_curl(url, addresses, BLS_TYPES.intersection(types), max_bytes, timeout, {}, proxy)


def _read_curl(url, addresses, types, max_bytes, timeout, headers, proxy):
    from curl_cffi import CurlOpt, requests
    from curl_cffi.curl import CURL_WRITEFUNC_ERROR

    host = urlsplit(url).hostname
    # libcurl must use the exact addresses checked by _read (including IPv6).
    ips = {ipaddress.ip_address(addr) for addr, _ in addresses}
    targets = ",".join(
        str(ip) if ip.version == 4 else f"[{ip}]" for ip in sorted(ips, key=lambda ip: ip.version)
    )
    opts = {
        CurlOpt.RESOLVE: [f"{host}:443:{targets}".encode()],
        CurlOpt.PROXY: (proxy or "").encode(),
        CurlOpt.NOPROXY: b"",
        CurlOpt.MAXFILESIZE: max_bytes,
    }
    body = bytearray()
    overflow = False

    def receive(chunk):
        nonlocal overflow
        if len(body) + len(chunk) > max_bytes:
            overflow = True
            return CURL_WRITEFUNC_ERROR
        body.extend(chunk)
        return len(chunk)

    try:
        with requests.Session(trust_env=False, curl_options=opts) as client:
            response = client.get(
                url,
                impersonate="chrome" if url in BLS_INDEXES else None,
                default_headers=False,
                headers={
                    "User-Agent": "HotDay-Agent/1.0",
                    "Accept": "*/*",
                    "Accept-Encoding": "gzip, deflate",
                    **headers,
                },
                timeout=timeout,
                verify=True,
                allow_redirects=False,
                content_callback=receive,
            )
    except requests.exceptions.RequestException as exc:
        if overflow or exc.code == 63:
            raise FetchError("too_large", url) from exc
        raise FetchError("timeout" if exc.code == 28 else "network", url) from exc
    if overflow:
        raise FetchError("too_large", url)
    if proxy:
        ips = {ipaddress.ip_address("127.0.0.1")}
    if not response.primary_ip or ipaddress.ip_address(response.primary_ip) not in ips:
        raise FetchError("unexpected_peer", url)
    status = response.status_code
    if (
        status in {301, 302, 303, 307, 308}
        and response.headers.get("location")
        and url not in BLS_INDEXES
    ):
        return _redirect(url, response.headers["location"], status)
    if status != 200:
        raise _http_error(url, status, response.headers)
    mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if mime not in types:
        raise FetchError("content_type", url, status)
    try:
        text = body.decode(getattr(response, "charset", None) or "utf-8-sig", errors="replace")
    except (LookupError, UnicodeError):
        text = body.decode("utf-8-sig", errors="replace")
    return Response(bytes(body), text, url, status, {k.lower(): v for k, v in response.headers.items()})


def _options(url):
    policy = network.effective()
    client = policy.client
    if client == "default":
        client = "curl_cffi" if url in BLS_INDEXES else "aiohttp"
    return client, "subpool" if policy.route == "subpool" else "direct"


async def _addresses(url):
    host = urlsplit(url).hostname
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise FetchError("dns", url) from exc
    addresses = {(info[4][0], info[0]) for info in infos}
    if not addresses or not all(_public(ip) for ip, _ in addresses):
        raise FetchError("non_public_address", url)
    return addresses


async def _read(url, headers, types, max_bytes, timeout):
    host = urlsplit(url).hostname
    addresses = await _addresses(url)
    engine, route = _options(url)
    try:
        async with pinned_proxy(host, addresses) if route == "subpool" else nullcontext() as proxy:
            if engine == "curl_cffi" and url in BLS_INDEXES:
                return await asyncio.to_thread(
                    _read_bls_index, url, addresses, types, max_bytes, timeout, proxy
                )
            if engine == "curl_cffi":
                return await asyncio.to_thread(
                    _read_curl, url, addresses, types, max_bytes, timeout, headers, proxy
                )
            return await _read_aio(url, host, addresses, types, max_bytes, timeout, headers, proxy)
    except ProxyError as exc:
        raise FetchError(str(exc), url) from None


async def _bounded_body(response, max_bytes, url):
    if (response.content_length or 0) > max_bytes:
        raise FetchError("too_large", url, response.status)
    body = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        if len(body) + len(chunk) > max_bytes:
            raise FetchError("too_large", url, response.status)
        body.extend(chunk)
    return bytes(body)


async def _read_aio(url, host, addresses, types, max_bytes, timeout, headers, proxy):
    async with (
        aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=1) if proxy else _Connector(host, addresses),
            trust_env=False,
            headers=headers,
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as client,
        client.get(url, proxy=proxy, allow_redirects=False) as response,
    ):
        status = response.status
        if status in {301, 302, 303, 307, 308} and response.headers.get("Location"):
            return _redirect(url, response.headers["Location"], status)
        if status != 200:
            raise _http_error(url, status, response.headers)
        if response.content_type not in types:
            raise FetchError("content_type", url, status)
        body = await _bounded_body(response, max_bytes, url)
        try:
            text = body.decode(response.charset or "utf-8", errors="replace")
        except (LookupError, UnicodeError):
            text = body.decode("utf-8", errors="replace")
        return Response(
            body, text, url, status, {k.lower(): v for k, v in response.headers.items()}
        )


async def _attempt(url, *, allowed, max_bytes, timeout, types, headers, before_request=None):
    headers = {"User-Agent": "HotDay-Agent/1.0", **(headers or {})}
    try:
        # Publisher pacing counts against the collection deadline, not the HTTP timeout.
        async with asyncio.timeout(timeout) as timer:
            for hop in range(4):
                url = checked_url(url, allowed)
                if before_request:
                    remaining = timer.when() - asyncio.get_running_loop().time()
                    timer.reschedule(None)
                    await before_request()
                    timer.reschedule(asyncio.get_running_loop().time() + remaining)
                activity = network.current()
                if activity:
                    if activity.probe and activity.requests:
                        raise FetchError("probe_limit", url)
                    activity.requests += 1
                    activity.host = urlsplit(url).hostname
                    activity.paths.add("/".join(_options(url)))
                accepted = types or DEFAULT_TYPES
                if url in BLS_INDEXES:
                    accepted = BLS_TYPES.intersection(accepted)
                result = await _read(url, headers, accepted, max_bytes, timeout)
                if isinstance(result, Response):
                    return result
                if urlsplit(url).hostname != urlsplit(result).hostname:
                    headers = {"User-Agent": "HotDay-Agent/1.0"}
                url = result
            raise FetchError("too_many_redirects", url)
    except TimeoutError as exc:
        raise FetchError("timeout", url) from exc
    except (aiohttp.ClientError, OSError, ValueError) as exc:
        raise FetchError("network", url) from exc


async def fetch(url, *, allowed, max_bytes=2097152, timeout=12, types=None, headers=None, retries=0,
                before_request=None):
    """Bound retries at the original registered endpoint. Never repeat access refusals."""
    activity = network.current()
    if activity:
        policy = network.effective()
        if policy.timeout_seconds is not None:
            timeout = policy.timeout_seconds
        if policy.retries is not None:
            retries = policy.retries
    for attempt in range(retries + 1):
        try:
            response = await _attempt(
                url, allowed=allowed, max_bytes=max_bytes, timeout=timeout, types=types, headers=headers,
                before_request=before_request,
            )
            if activity:
                activity.status = response.status
                activity.size += len(response.body)
                activity.reason = None
                if activity.probe and (
                    response.headers.get("cf-mitigated") == "challenge"
                    or b"<title>just a moment..." in response.body[:8192].lower()
                ):
                    raise FetchError("challenge", url, response.status)
            return response
        except FetchError as exc:
            if activity and exc.reason != "probe_limit":
                activity.reason, activity.status = exc.reason, exc.status
            if attempt >= retries or exc.reason not in (
                "network",
                "timeout",
                "http_502",
                "http_503",
                "http_504",
            ):
                raise
            await asyncio.sleep(1 + attempt)
