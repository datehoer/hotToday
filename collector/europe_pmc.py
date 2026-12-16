"""Europe PMC only. One direct request and at most one serial proxy retry."""

import asyncio
import json
import math
import random
import re
import threading
import time

from . import network, transport

BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest/"
TRANSIENT = frozenset({"invalid_epmc_response", "timeout", "network", "dns_temporary", "http_408", "http_500",
                       "http_502", "http_503", "http_504", "subpool_connect"})
PACER = transport.RequestPacer(0.5, shared=True)
_lock = threading.Lock()
_resume = 0.0


def _cooldown(seconds=0):
    # The feed and article workers run on separate event loops in this process.
    global _resume
    with _lock:
        now = time.monotonic()
        _resume = max(_resume, now + min(seconds, 10**10))
        return math.ceil(_resume - now)


def _validate_search(page):
    # HTTP 200 without a result list is not evidence of zero matches.
    try:
        data = json.loads(page.text)
        records = data["resultList"]["result"]
        hits = data.get("hitCount", len(records))
        if (not isinstance(records, list)
                or not isinstance(hits, int) or hits < len(records) or (hits and not records)):
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError):
        raise transport.FetchError("invalid_epmc_response", page.url, page.status) from None


async def fetch(url, *, stage="public_metadata", max_bytes=8 << 20):
    if not url.startswith(BASE):
        raise transport.FetchError("route_rejected")
    path = url[len(BASE):]
    search = path.startswith("search?")
    if not search and not re.fullmatch(r"(PMC|PPR)[0-9]+/fullTextXML", path):
        raise transport.FetchError("route_rejected")
    activity = network.current()
    for client, route, timeout in (("curl_cffi", "direct", 35), ("aiohttp", "subpool", 30)):
        await PACER()
        if remaining := _cooldown():
            raise transport.FetchError("epmc_cooldown", url, retry_after=remaining)
        try:
            with network.board_policy(network.Policy(client=client, route=route, retries=0)):
                page = await transport.fetch(
                    url, allowed=lambda target: target == url, stage=stage, timeout=timeout,
                    retries=0, max_bytes=max_bytes,
                    types={"application/json"} if search else {"application/xml", "text/xml"})
            if search:
                _validate_search(page)
            return page
        except transport.FetchError as exc:
            if exc.status == 429 or exc.reason == "http_429":
                _cooldown(exc.retry_after or 60)
                raise
            if exc.retry_after:
                _cooldown(exc.retry_after)
            if (route != "direct" or exc.reason not in TRANSIENT or exc.retry_after > 10
                    or (activity and activity.probe) or not network.subpool()):
                raise
            await asyncio.sleep(max(exc.retry_after, random.uniform(3, 5)))
            if activity:
                counts = activity.retry_reasons
                counts[exc.reason] = counts.get(exc.reason, 0) + 1
