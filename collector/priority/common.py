"""Shared I/O, provenance and HTML helpers for priority sources."""

import asyncio
import os
from collections import Counter
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from collector import news_reader, transport


def clean(node):
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""


def html(text):
    return BeautifulSoup(text, "lxml")


def published(value):
    """A date without a trustworthy timezone is only a calendar date."""
    value = str(value or "").strip()
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        try:
            stamp = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y/%m/%d"):
                try:
                    return {"article_date": datetime.strptime(value, fmt).date().isoformat()}
                except ValueError:
                    continue
            return {}
    if stamp.tzinfo is not None:
        return {"article_published_at": stamp.isoformat()}
    return {"article_date": stamp.date().isoformat()}


def links(node, url, selector="a[href]"):
    """Keep public references for the reader. No arbitrary reference is fetched."""
    seen = set()
    for a in node.select(selector):
        href = a.get("href") or a.get("src") or ""
        if not href or href.startswith("#"):
            continue
        try:
            target = urljoin(url, href)
            parsed = urlsplit(target)
        except ValueError:
            continue
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or target in seen:
            continue
        seen.add(target)
        yield {"url": target, "label": clean(a) or a.get("alt", "")}


def tables_of(body):
    result = []
    for table in body.select("table"):
        rows = [[clean(cell) for cell in tr.find_all(["th", "td"], recursive=False)]
                for tr in table.select("tr")]
        if any(rows):
            result.append({"caption": clean(table.caption), "rows": [r for r in rows if r]})
    return result


def paragraphs(body):
    parts = []
    for tag in body.select("p, h2, h3, h4, li, pre, figcaption, blockquote"):
        if tag.find_parent(["li", "pre", "blockquote", "table"]) is not None:
            continue
        part = tag.get_text().strip() if tag.name == "pre" else clean(tag)
        if part:
            parts.append(part)
    return "\n\n".join(parts)


def table_text(tables):
    return "\n".join(line for t in tables for line in
                     [t.get("caption"), *(" | ".join(row) for row in t["rows"])] if line)


class Run:
    def __init__(self, source, limit, details, allowed):
        self.source, self.limit, self.details = source, limit, details
        self.recent = None
        self.deadline = None
        self.reader = news_reader.NewsReader(source)
        self.allowed = allowed
        self.rows = []
        self.stats = Counter(attempted=0, article=0, dataset=0, lead=0, missing_text=0)
        self.errors = []

    def error(self, stage, reason, url, status=None):
        if not self.allowed(url):
            url = url.partition("?")[0] if isinstance(url, str) else ""
        self.stats[reason] += 1
        self.errors.append({"stage": stage, "reason": reason, "url": url, "status": status})

    async def fetch(self, url, stage="detail", *, allowed=None, **kwargs):
        try:
            if self.source == "qwen":
                if self.deadline is None:
                    budget = int(os.getenv("HOTDAY_SOURCE_TIMEOUT", "240"))
                    self.deadline = asyncio.get_running_loop().time() + max(budget * .9, budget - 5)
                async with asyncio.timeout_at(self.deadline):
                    return await self.reader.fetch(url, allowed=allowed or self.allowed, stage=stage, **kwargs)
            return await self.reader.fetch(url, allowed=allowed or self.allowed, stage=stage, **kwargs)
        except TimeoutError:
            self.reader.stopped = True
            self.error(stage, "source_timeout", url)
            return None
        except transport.FetchError as error:
            self.error(stage, error.reason, error.url or url, error.status)
            return None

    def add(self, url, title, content="", *, kind="article", credit="", publisher=None,
            **extra):
        if not title:
            self.error("parse", "missing_title", url)
            return
        if not content and kind != "lead":
            self.error("parse", "missing_text", url)
            kind = "lead"
        if not (extra.get("article_date") or extra.get("article_published_at")):
            self.stats["missing_date"] += 1
        self.stats[kind] += 1
        self.rows.append({
            "source": self.source, "hot_url": url, "hot_label": title,
            "content": content, "article_kind": kind, "article_credit": credit,
            "original_publisher": publisher or self.source, "original_url": url,
            "tables": [], "attachments": [], **extra,
        })
