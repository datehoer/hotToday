"""Independent collection of public articles from existing HotDay publishers."""

import asyncio
import os
from collections import Counter
from itertools import zip_longest
from urllib.parse import urlsplit

from lxml import etree

from collector import news_reader, transport
from collector.article_cleanup import EDITORIAL_LEADS

from .detail import extract
from .discovery import board_items, feed_items, html_items, non_news, ons_releases
from .sources import BOARD, PRESS, PUBLISHERS, SOURCES, accepts, target
from .statistics import fed_supplement

__all__ = ["SOURCES", "accepts", "collect"]


class _Run:
    def __init__(self, source, limit):
        self.source = source
        self.limit = limit
        self.slots = asyncio.Semaphore(1 if source in ("dawn", "indianexpress") else 2)
        self.stop_details = False
        self.slow_channels = set()
        self.reader = news_reader.NewsReader(source)
        # Leave headroom for partial successes before the worker cancels the whole source.
        budget = int(os.getenv("HOTDAY_SOURCE_TIMEOUT", "240"))
        self.deadline = asyncio.get_running_loop().time() + max(budget * 0.9, budget - 3)
        self.stats = Counter(attempted=0, article=0, abstract=0, lead=0, missing_text=0)
        self.errors = []

    def error(self, stage, reason, url, *, channel=None, page=None, failure=None):
        # Keep the original, retryable URL, even if a redirect went to a disallowed host.
        self.stats[reason] += 1
        data = {"stage": stage, "reason": reason, "url": url.partition("?")[0],
                "status": getattr(failure or page, "status", None)}
        if channel:
            data["channel"] = channel
        if page:
            data["content_type"] = page.headers.get("content-type", "").partition(";")[0]
        try:
            data["host"] = urlsplit(getattr(failure or page, "url", "") or url).hostname
        except ValueError:
            pass
        self.errors.append(data)

    async def read(self, url, stage, channel=None):
        if stage == "detail":
            def allowed(value):
                return accepts(self.source, value)
        else:
            # Index, release and attachment endpoints are independently fixed before I/O.
            def allowed(value):
                return value == url
        try:
            async with asyncio.timeout_at(self.deadline), self.slots:
                if self.reader.stopped or (stage == "detail" and (self.stop_details or channel in self.slow_channels)):
                    self.stats["skipped_after_refusal"] += 1
                    return None
                if asyncio.get_running_loop().time() >= self.deadline:
                    raise TimeoutError
                if self.source == "indianexpress":
                    return await self.reader.fetch(url, allowed=allowed, stage=stage,
                                                   timeout=50 if stage == "index" else 30)
                return await self.reader.fetch(url, allowed=allowed, stage=stage)
        except TimeoutError:
            self.error(stage, "source_timeout", url, channel=channel)
            return None
        except transport.FetchError as exc:
            if self.source == "indianexpress" and stage == "detail":
                if exc.status in (401, 403, 405, 429, 451) or exc.reason == "challenge":
                    self.stop_details = True
                elif exc.reason in ("timeout", "network", "dns_temporary", "subpool_connect"):
                    self.slow_channels.add(channel)
            self.error(stage, exc.reason, url, channel=channel, failure=exc)
            return None

    async def index(self, url, channel=None):
        page = await self.read(url, "index", channel)
        if not page:
            return []
        try:
            if channel or PRESS[self.source].rss:
                items = list(feed_items(self.source, page.body, channel))
            elif self.source == "ons":
                items = []
                for release in ons_releases(page.text, self.limit):
                    if sub := await self.read(release, "release"):
                        items.extend(html_items(self.source, sub.text, sub.url))
                    if len({r["hot_url"] for r in items}) >= self.limit:
                        break
            else:
                items = html_items(self.source, page.text, page.url)
        except (etree.XMLSyntaxError, ValueError, RecursionError):
            self.error("index_parse", "malformed_index", url, channel=channel, page=page)
            return []
        if not items:
            self.error("index_parse", "no_candidates", url, channel=channel, page=page)
        if channel:
            self.stats[f"{channel}_discovered"] = len(items)
        return items

    async def candidates(self, board, url):
        if url is not None:
            link = target(self.source, url)
            if not link:
                self.error("detail", "route_rejected", "")
                return []
            return [{"source": self.source, "hot_url": link, "hot_label": ""}]
        if self.source in BOARD:
            items = list(board_items(self.source, board or []))
            if not items:
                self.error("board", "no_candidates", "")
            groups = [items]
        elif self.source in PUBLISHERS:
            groups = await asyncio.gather(*(
                self.index(endpoint, f"{self.source}_{name}")
                for name, endpoint in PUBLISHERS[self.source].indexes.items()
            ))
        else:
            site = PRESS[self.source]
            groups = [await self.index(f"https://{site.host}{site.index}")]
        queue, seen = [], set()
        for group in groups:
            self.stats["discovered"] += len(group)
            count = 0
            for row in group:
                key = row["hot_url"].rstrip("/")
                if non_news(row):
                    self.stats["non_news"] += 1
                elif key in seen:
                    self.stats["duplicate"] += 1
                else:
                    seen.add(key)
                    queue.append(row)
                    count += 1
                    if count == self.limit:
                        break
        if self.source == "indianexpress" and url is None:
            # Keep technology in the sample even when business exhausts the time budget.
            channels = [self.source + "_" + name for name in PUBLISHERS[self.source].indexes]
            streams = [[r for r in queue if r.get("feed_channel") == key] for key in channels]
            return [row for batch in zip_longest(*streams) for row in batch if row]
        return queue

    async def supplements(self, row):
        for attachment in row.get("attachments", ()):
            kind, url = attachment["type"], attachment["url"]
            if kind not in {"html_table", "implementation_note"}:
                continue
            page = await self.read(url, "attachment")
            if page:
                fields = fed_supplement(kind, page.text, url)
                if not fields:
                    self.error("attachment_parse", "missing_supplement", url, page=page)
                if "implementation_note" in fields:
                    attachment["content"] = fields.pop("implementation_note")
                row.update(fields)

    @staticmethod
    def record(row):
        # Keep the publisher's index fields before detail extraction changes the title or URL.
        return {k:v for k,v in row.items() if k in (
            "hot_label","hot_url","feed_channel","feed_published_at","article_date","article_credit"
        )}

    async def detail(self, row, include_details):
        url, channel = row["hot_url"], row.get("feed_channel")
        page = None
        if include_details:
            page = await self.read(url, "detail", channel)
            if not page:
                if self.source in ("dawn", "indianexpress") and channel and row["hot_label"]:
                    reason = "detail_unavailable" if any(
                        e["stage"] == "detail" and e["url"] == url for e in self.errors
                    ) else "skipped_after_refusal"
                    row.update(article_kind="lead", lead_reason=reason)
                    return row
                return None
            final_url = target(self.source, page.url)
            if not final_url:
                self.error("detail", "route_rejected", url, channel=channel, page=page)
                return None
            try:
                row.update(extract(self.source, page.text, final_url, index_title=row["hot_label"]))
            except (ValueError, RecursionError):
                self.error("parse", "malformed_detail", url, channel=channel, page=page)
                return None
            if url != final_url:
                row.update(hot_url=final_url, discovery_url=url)
            if self.source == "federalreserve":
                await self.supplements(row)
            if row.get("article_title") and (not row["hot_label"] or self.source in PRESS):
                row["hot_label"] = row["article_title"]
            if reason := row.get("lead_reason"):
                if reason in EDITORIAL_LEADS:
                    self.stats[reason] += 1
                else:
                    self.error("parse", reason, url, channel=channel, page=page)
        else:
            row.update(article_kind="lead", lead_reason="index_only")
        if not row["hot_label"]:
            self.error("parse", "missing_title", url, channel=channel, page=page)
            return None
        if non_news(row):
            self.stats["non_news"] += 1
            return None
        if not any(row.get(key) for key in ("article_date", "article_published_at", "feed_published_at")):
            self.stats["missing_date"] += 1
        return row


async def collect(source: str, *, limit: int = 25, url: str | None = None,
                  board: list[dict] | None = None, include_details: bool = True, recent=None) -> tuple[list[dict], dict]:
    """Preserve source and channel order. A failed index cannot suppress a sibling channel."""
    if source not in SOURCES or type(limit) is not int or not 1 <= limit <= 25:
        raise ValueError("Unknown press source or invalid limit (1–25)")
    run = _Run(source, limit)
    if url or not include_details:
        recent = None
    queue = await run.candidates(board, url)
    run.stats["attempted"] = len(queue)
    results = [None] * len(queue)
    pending = {}
    for i, row in enumerate(queue):
        row["source_record"] = run.record(row)
        if recent is not None:
            results[i] = recent.lookup(row["source_record"], run.stats)
        if results[i] is None:
            pending[row["hot_url"]] = i
    selected = recent.select(pending) if recent is not None else list(pending)
    for link in pending.keys() - set(selected):
        i = pending[link]
        results[i] = dict(queue[i], article_kind="lead", lead_reason="deferred")
        run.stats["deferred"] += 1
    fetched = await asyncio.gather(*(run.detail(queue[pending[u]], include_details) for u in selected))
    for link, result in zip(selected, fetched):
        results[pending[link]] = result
    accepted = {}
    for row in results:
        if not row:
            continue
        key = row["hot_url"].rstrip("/")
        if key in accepted:
            run.stats["duplicate"] += 1
        else:
            run.stats[row["article_kind"]] += 1
            accepted[key] = row
    if not accepted and not run.errors:
        run.error("collection", "no_results", "")
    return list(accepted.values()), {**run.stats, "errors": run.errors}
