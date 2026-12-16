"""Small, bounded HTTPS reader for registered publishers, including every redirect."""

import asyncio
import ipaddress
import math
import random
import re
import socket
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from yarl import URL

from . import index_cache, network
from .article_cleanup import document_issue
from .tunnel import ProxyError, pinned_proxy

MAX_RETRY_WAIT = 30
DEFAULT_TIMEOUT = 45
DEFAULT_RETRIES = 2
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 30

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
    def __init__(self, reason: str, url: str = "", status: int | None = None, *,
                 retry_after: int = 0, empty: bool = False):
        self.reason, self.url, self.status = reason, url, status
        self.retry_after, self.empty = retry_after, empty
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

    def __init__(self, seconds, *, shared=False):
        self.seconds = seconds
        self.next_start = 0
        self._lock = threading.Lock() if shared else None

    async def __call__(self):
        if self._lock:
            # Two feeds for the same publisher can run in different worker threads.
            while True:
                with self._lock:
                    now = time.monotonic()
                    delay = self.next_start - now
                    if delay <= 0:
                        self.next_start = now + self.seconds
                        return
                await asyncio.sleep(delay)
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


# The BLS API is a separate host with its own registered POST and routing policy.
BLS_NEWS = re.compile(
    r"https://www\.bls\.gov/(?:bls/newsrels\.htm|feed/(?:cpi|empsit)\.rss|news\.release/"
    r"(?:pdf/(?:cpi|empsit)\.pdf|(?:archives/(?:cpi|empsit)_\d{8}|(?:cpi|empsit)\.(?:nr0|toc))\.htm))"
)
BLS_TYPES = frozenset({"application/atom+xml", "application/rss+xml", "application/xml", "text/xml"})
BLS_INDEXES = frozenset({"https://www.bls.gov/feed/cpi.rss", "https://www.bls.gov/feed/empsit.rss"})
BLS_API = "https://api.bls.gov/publicAPI/v2/timeseries/data/"

# These are transport defaults only. The individual collectors still validate every URL.
CURL_NEWS_HOSTS = {
    "meti": "www.meti.go.jp", "mas": "www.mas.gov.sg",
    "indianexpress": "indianexpress.com", "ars_ai": "arstechnica.com",
}
CHROME_HEADERS = frozenset({CURL_NEWS_HOSTS["meti"], CURL_NEWS_HOSTS["mas"]})


def _profile(url, client):
    host = urlsplit(url).hostname
    if client == "curl_cffi" and BLS_NEWS.fullmatch(url):
        return "chrome", True
    chrome = client == "curl_cffi" and host in CURL_NEWS_HOSTS.values()
    return ("chrome" if chrome else None), bool(chrome and host in CHROME_HEADERS)


def _nature_guest_hop(entry, current, target):
    """Allow only the publisher's anonymous cookie round trip to the very same article."""
    try:
        origin, dest = urlsplit(current), urlsplit(target)
        if origin.netloc == "idp.nature.com" and target == entry:
            return origin.path in ("/authorize", "/transit")
        if dest.netloc != "idp.nature.com" or dest.scheme != "https" or dest.fragment:
            return False
        params = parse_qs(dest.query, strict_parsing=True, keep_blank_values=True, max_num_fields=3)
        if params.get("redirect_uri") != [entry]:
            return False
        if current == entry and dest.path == "/authorize":
            return params.get("response_type") == ["cookie"] and params.get("client_id") == ["grover"]
        return (origin.netloc == "idp.nature.com" and origin.path == "/authorize"
                and dest.path == "/transit" and set(params) == {"redirect_uri", "code"}
                and len(params["code"]) == 1 and bool(params["code"][0]))
    except ValueError:
        return False


def _redirect(url, location, status, guest_entry=None):
    activity = network.current()
    if activity and activity.probe:
        raise FetchError("redirect", url, status)
    target = urljoin(url, location)
    if guest_entry:
        try:
            return checked_url(target, lambda u: _nature_guest_hop(guest_entry, url, u))
        except FetchError:
            raise FetchError("identity_redirect", guest_entry, status) from None
    # Other readers never follow identity redirects or record their parameters.
    if url.startswith("https://www.nature.com/articles/") and urlsplit(target).hostname == "idp.nature.com":
        raise FetchError("identity_redirect", url, status)
    return target


def _retry_after(value):
    if not value:
        return 0
    try:
        if value.strip().isdigit():
            return int(value)
        stamp = parsedate_to_datetime(value)
        if stamp.tzinfo:
            return max(0, math.ceil(stamp.timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    # Do not retry sooner than a server may have requested.
    return MAX_RETRY_WAIT + 1


def _http_error(url, status, headers, *, empty=False, prefix=b""):
    # A CDN verification page is distinct from a publisher's access refusal.
    if (headers.get("cf-mitigated") == "challenge"
            or headers.get("x-amzn-waf-action") in ("challenge", "captcha")):
        return FetchError("challenge", url, status)
    if (status == 405 and urlsplit(url).hostname == "arstechnica.com"
            and re.search(rb"<title[^>]*>\s*let(?:'|&#39;|&apos;)s confirm you are human\s*</title>",
                          prefix, re.I)):
        return FetchError("challenge", url, status)
    if status in (408, 429, 500, 502, 503, 504) and prefix:
        sample = Response(bytes(prefix), prefix.decode("utf-8", errors="replace"), url, status, {})
        issue = document_issue(sample)
        if issue in ("challenge", "login_required", "access_denied"):
            return FetchError(issue, url, status)
    return FetchError(f"http_{status}", url, status, retry_after=_retry_after(headers.get("retry-after")),
                      empty=empty)


def _read_bls_index(url, addresses, types, max_bytes, timeout, proxy=None, headers=None):
    if url not in BLS_INDEXES:
        raise FetchError("route_rejected", url)
    validators = {k: v for k, v in (headers or {}).items() if k in ("If-None-Match", "If-Modified-Since")}
    return _read_curl(url, addresses, BLS_TYPES.intersection(types), max_bytes, timeout, validators, proxy)


def _read_curl(url, addresses, types, max_bytes, timeout, headers, proxy, *, bls_series=None, guest=None):
    from curl_cffi import CurlOpt, requests
    from curl_cffi.curl import CURL_WRITEFUNC_ERROR

    host = urlsplit(url).hostname
    profile, browser_headers = _profile(url, "curl_cffi")
    request_headers = {
        "User-Agent": "HotDay-Agent/1.0", "Accept": "*/*", "Accept-Encoding": "gzip, deflate", **headers
    }
    if browser_headers:
        # curl_cffi supplies a consistent set of navigation headers for its Chrome profile.
        request_headers = dict(headers)
        if request_headers.get("User-Agent") == "HotDay-Agent/1.0":
            del request_headers["User-Agent"]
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
        CurlOpt.CONNECTTIMEOUT_MS: int(1000 * min(timeout, CONNECT_TIMEOUT)),
        CurlOpt.LOW_SPEED_LIMIT: 1,
        # Slow Europe PMC queries may spend the entire direct budget waiting for the first byte.
        CurlOpt.LOW_SPEED_TIME: timeout if host == "www.ebi.ac.uk" else min(timeout, READ_TIMEOUT),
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
        activity = network.current()
        reuse = (activity and not activity.probe and not proxy and host == CURL_NEWS_HOSTS["indianexpress"]
                 and bls_series is None and not any(k.lower() in ("authorization", "cookie", "x-api-key")
                                                    for k in headers))
        session = (activity.session.borrow(requests.Session, host, addresses, opts) if reuse
                   else requests.Session(trust_env=False, curl_options=opts))
        with session as client:
            if guest:
                client.cookies.update(guest[1])
            post = _bls_post(url, bls_series)
            send = client.post if post else client.get
            response = send(
                url,
                impersonate=profile,
                default_headers=browser_headers,
                headers=request_headers,
                timeout=timeout,
                verify=True,
                allow_redirects=False,
                content_callback=receive,
                **post,
            )
            if overflow:
                raise FetchError("too_large", url)
            if guest:
                guest[1].update(client.cookies)
            peers = {ipaddress.ip_address("127.0.0.1")} if proxy else ips
            if not response.primary_ip or ipaddress.ip_address(response.primary_ip) not in peers:
                raise FetchError("unexpected_peer", url)
    except requests.exceptions.RequestException as exc:
        if overflow or exc.code == 63:
            raise FetchError("too_large", url) from exc
        if exc.code in (51, 58, 60, 77, 83, 90, 91):
            raise FetchError("tls_verification", url) from exc
        raise FetchError("timeout" if exc.code == 28 else "network", url) from exc
    status = response.status_code
    if status == 304:
        return Response(b"", "", url, status, {k.lower(): v for k, v in response.headers.items()})
    if (
        status in {301, 302, 303, 307, 308}
        and response.headers.get("location")
        and url not in BLS_INDEXES
        and bls_series is None
    ):
        return _redirect(url, response.headers["location"], status, guest[0] if guest else None)
    if status != 200:
        raise _http_error(url, status, response.headers, empty=not body, prefix=body[:8192])
    mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if mime not in types:
        raise FetchError("content_type", url, status)
    if mime == "application/pdf":
        return Response(bytes(body), "", url, status, {k.lower(): v for k, v in response.headers.items()})
    try:
        text = body.decode(getattr(response, "charset", None) or "utf-8-sig", errors="replace")
    except (LookupError, UnicodeError):
        text = body.decode("utf-8-sig", errors="replace")
    return Response(bytes(body), text, url, status, {k.lower(): v for k, v in response.headers.items()})


def _options(url):
    policy = network.effective()
    client = policy.client
    if client == "default":
        curl = BLS_NEWS.fullmatch(url) or urlsplit(url).hostname in CURL_NEWS_HOSTS.values()
        client = "curl_cffi" if curl else "aiohttp"
    route = policy.route
    if route == "default" and url.startswith(BLS_API) and network.subpool():
        route = "subpool"
    return client, "subpool" if route == "subpool" else "direct"


async def _addresses(url):
    host = urlsplit(url).hostname
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        reason = "dns_temporary" if exc.errno == socket.EAI_AGAIN else "dns"
        raise FetchError(reason, url) from exc
    addresses = {(info[4][0], info[0]) for info in infos}
    if not addresses or not all(_public(ip) for ip, _ in addresses):
        raise FetchError("non_public_address", url)
    return addresses


def _bls_post(url, series):
    """Only materialize the worker credential at the fixed HTTPS destination."""
    if series is None:
        return {}
    from .priority.bls_data import registered_payload

    activity = network.current()
    if url != BLS_API or (activity and activity.probe):
        raise FetchError("route_rejected", url)
    return {"json": registered_payload(series)}


async def _read(url, headers, types, max_bytes, timeout, guest=None, *, bls_series=None):
    host = urlsplit(url).hostname
    addresses = await _addresses(url)
    engine, route = _options(url)
    try:
        async with pinned_proxy(host, addresses) if route == "subpool" else nullcontext() as proxy:
            if engine == "curl_cffi" and url in BLS_INDEXES:
                return await asyncio.to_thread(
                    _read_bls_index, url, addresses, types, max_bytes, timeout, proxy, headers
                )
            if engine == "curl_cffi":
                return await asyncio.to_thread(
                    _read_curl, url, addresses, types, max_bytes, timeout, headers, proxy,
                    bls_series=bls_series, **({"guest": guest} if guest else {}),
                )
            return await _read_aio(url, host, addresses, types, max_bytes, timeout, headers, proxy,
                                   guest, bls_series=bls_series)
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


async def _read_aio(url, host, addresses, types, max_bytes, timeout, headers, proxy, guest=None, *,
                    bls_series=None):
    post = _bls_post(url, bls_series)
    async with (
        aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=1) if proxy else _Connector(host, addresses),
            trust_env=False,
            headers=headers,
            cookie_jar=guest[1] if guest else aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=timeout, connect=min(timeout, CONNECT_TIMEOUT),
                                          sock_read=min(timeout, READ_TIMEOUT)),
        ) as client,
        (client.post if post else client.get)(url, proxy=proxy, allow_redirects=False, **post) as response,
    ):
        status = response.status
        if status == 304:
            return Response(b"", "", url, status, {k.lower(): v for k, v in response.headers.items()})
        if bls_series is None and status in {301, 302, 303, 307, 308} and response.headers.get("Location"):
            return _redirect(url, response.headers["Location"], status, guest[0] if guest else None)
        if guest and url != guest[0]:
            raise FetchError("identity_redirect", guest[0], status)
        if status != 200:
            prefix = b""
            if status == 405 and host == "arstechnica.com":
                prefix = await response.content.read(8192)
            elif status in (408, 429, 500, 502, 503, 504):
                # Do not lose an already received status or Retry-After to a stalled body.
                prefix = response.content.read_nowait(8192)
            empty = response.content_length == 0
            if status == 202 and host == "www.meti.go.jp" and response.content_length is None:
                empty = not await response.content.read(1)
            raise _http_error(url, status, response.headers, empty=empty, prefix=prefix)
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


async def _request(url, headers, types, max_bytes, timeout, guest, bls_series, *,
                   stage, attempt, cache_index):
    """Trace a single hop with a fixed field list. No URLs, headers, credentials or response text."""
    activity = network.current()
    engine, route = _options(url)
    profile, defaults = _profile(url, engine)
    host = urlsplit(url).hostname
    cache_key = (url, engine, route, max_bytes, frozenset(types)) if cache_index else None
    cached, validators = index_cache.lookup(cache_key) if cache_key else (None, {})
    start = time.monotonic()
    status = reason = None
    size = 0
    if activity:
        activity.requests += 1
        activity.host = host
        activity.paths.add(f"{engine}/{route}")
    try:
        args = (url, {**headers, **validators}, types, max_bytes, timeout)
        if bls_series is not None:
            result = await _read(*args, bls_series=bls_series)
        elif guest:
            result = await _read(*args, guest)
        else:
            result = await _read(*args)
        if not isinstance(result, Response):
            reason = "redirect"
            return result
        status, size = result.status, len(result.body)
        if issue := document_issue(result):
            raise FetchError(issue, url, status)
        if status == 304:
            if not cached:
                raise FetchError("unexpected_304", url, status)
            result = Response(cached.body, cached.text, url, 200, {**cached.headers, **result.headers})
        if cache_key:
            index_cache.update(cache_key, result)
        if activity:
            activity.size += size
            activity.status = status
        return result
    except FetchError as exc:
        status, reason = exc.status, exc.reason
        raise
    except (asyncio.CancelledError, TimeoutError):
        reason = "timeout"
        raise
    except aiohttp.ClientSSLError as exc:
        reason = "tls_verification"
        raise FetchError(reason, url) from exc
    except (aiohttp.ClientError, OSError, ValueError):
        reason = "network"
        raise
    finally:
        if activity:
            mode = "browser" if defaults else "hotday"
            if headers.get("User-Agent") != "HotDay-Agent/1.0" and not (url in BLS_INDEXES and engine == "curl_cffi"):
                mode = "custom"
            # Only BLS's fixed public paths are useful for distinguishing CPI and employment.
            resource = None
            if BLS_NEWS.fullmatch(url):
                resource = urlsplit(url).path
            activity.record(stage=stage, host=host, resource=resource, client=engine, route=route, profile=profile,
                            default_headers=defaults if engine == "curl_cffi" else None,
                            header_mode=mode, method="POST" if bls_series is not None else "GET",
                            timeout=timeout, attempt=attempt, status=status, reason=reason, bytes=size,
                            ms=round((time.monotonic() - start) * 1000))


async def _attempt(url, *, allowed, max_bytes, timeout, types, headers, before_request=None, guest_jar=None,
                   bls_series=None, stage="detail", attempt=1, cache_index=False):
    cache_index = cache_index and stage == "index" and not headers and guest_jar is None and bls_series is None
    headers = {"User-Agent": "HotDay-Agent/1.0", **(headers or {})}
    entry = url
    guest = guest_jar is not None
    pdf = (stage == "nature_pdf" and _options(url) == ("curl_cffi", "direct")
           and re.fullmatch(r"https://www\.nature\.com/articles/s41586-[0-9]{3}-[0-9]{5}-[a-z0-9]\.pdf", url))
    if guest and not (url.startswith("https://www.nature.com/articles/") and (_options(url)[0] == "aiohttp" or pdf)):
        raise FetchError("route_rejected", url)
    try:
        # Publisher pacing counts against the collection deadline, not the HTTP timeout.
        async with asyncio.timeout(timeout) as timer:
            previous = None
            for hop in range(4):
                if guest and previous:
                    url = checked_url(url, lambda target: _nature_guest_hop(entry, previous, target))
                else:
                    url = checked_url(url, allowed)
                activity = network.current()
                if activity and activity.probe and activity.requests:
                    raise FetchError("probe_limit", url)
                if before_request:
                    remaining = timer.when() - asyncio.get_running_loop().time()
                    timer.reschedule(None)
                    await before_request()
                    timer.reschedule(asyncio.get_running_loop().time() + remaining)
                accepted = types or DEFAULT_TYPES
                if url in BLS_INDEXES:
                    accepted = BLS_TYPES.intersection(accepted)
                result = await _request(
                    url, headers, accepted, max_bytes, timeout, (entry, guest_jar) if guest else None,
                    bls_series, stage=stage, attempt=attempt,
                    cache_index=cache_index and hop == 0 and not (activity and activity.probe),
                )
                if isinstance(result, Response):
                    if guest and result.url != entry:
                        raise FetchError("identity_redirect", entry, result.status)
                    return result
                if bls_series is not None:
                    raise FetchError("redirect", entry)
                if urlsplit(url).hostname != urlsplit(result).hostname:
                    headers = {"User-Agent": "HotDay-Agent/1.0"}
                previous, url = url, result
            raise FetchError("too_many_redirects", entry if guest else url)
    except FetchError as exc:
        if guest and exc.url != entry:
            raise FetchError(exc.reason, entry, exc.status, retry_after=exc.retry_after) from None
        raise
    except TimeoutError as exc:
        raise FetchError("timeout", entry if guest else url) from exc
    except (aiohttp.ClientError, OSError, ValueError) as exc:
        raise FetchError("network", entry if guest else url) from exc


def _retry_delay(exc, attempt, pacer):
    transient = exc.reason in ("network", "timeout", "dns_temporary", "subpool_connect",
                               "http_408", "http_500", "http_502", "http_503", "http_504")
    if exc.reason == "http_429":
        # Never guess when the publisher will reopen a rate-limited endpoint.
        transient = exc.retry_after > 0
    if exc.reason == "http_202" and exc.empty and urlsplit(exc.url).hostname == "www.meti.go.jp":
        transient = True
    if not transient or exc.retry_after > MAX_RETRY_WAIT:
        return None
    base = (3, 10)[min(attempt, 1)]
    if isinstance(pacer, RequestPacer):
        base = max(base, pacer.seconds)
    return max(exc.retry_after, base + random.uniform(0, 1))


async def fetch(url, *, allowed, max_bytes=2097152, timeout=DEFAULT_TIMEOUT, types=None, headers=None,
                retries=DEFAULT_RETRIES, before_request=None, guest_jar=None, bls_series=None,
                stage="detail", cache_index=False):
    """Bound retries at the original registered endpoint. Never repeat access refusals."""
    activity = network.current()
    if bls_series is not None and (url != BLS_API or guest_jar is not None or (activity and activity.probe)):
        raise FetchError("route_rejected", url)
    if activity:
        policy = network.effective()
        if policy.timeout_seconds is not None:
            timeout = policy.timeout_seconds
        if policy.retries is not None:
            retries = policy.retries
    if bls_series is not None or (activity and activity.probe):
        retries = 0
    retries = min(2, max(0, retries))
    for attempt in range(retries + 1):
        try:
            response = await _attempt(
                url, allowed=allowed, max_bytes=max_bytes, timeout=timeout, types=types, headers=headers,
                before_request=before_request, guest_jar=guest_jar, bls_series=bls_series,
                stage=stage, attempt=attempt + 1, cache_index=cache_index,
            )
            if activity:
                activity.reason = None
            return response
        except FetchError as exc:
            if activity and exc.reason != "probe_limit":
                activity.reason, activity.status = exc.reason, exc.status
            if attempt >= retries or (delay := _retry_delay(exc, attempt, before_request)) is None:
                raise
            await asyncio.sleep(delay)
            if activity:
                reasons = activity.retry_reasons
                reasons[exc.reason] = reasons.get(exc.reason, 0) + 1
