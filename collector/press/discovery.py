"""Discover candidates. No feed body, board content or timestamp is treated as article text."""

import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from lxml import etree

from collector.article_cleanup import feed_summary

from .sources import target


def instant(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    return when.isoformat() if when.tzinfo else None


def non_news(row):
    """Exclude solicitations, opinion columns, digests and paid placements."""
    title = row["hot_label"].casefold()
    credit = row.get("article_credit", "").casefold()
    if re.search(r"\b(?:sponsored (?:post|content)|advertorial|paid content|partner content)\b", credit):
        return True
    if re.search(r"\[(?:sponsored|advertorial|partner content)\]|^(?:tell us:|share your story:)", title):
        return True
    if row["source"] == "guardian":
        slug = urlsplit(row["hot_url"]).path.rstrip("/").rsplit("/", 1)[-1]
        return " | " in title or "-briefing-" in slug or "community team" in credit
    return False


def _row(source, url, title):
    label = " ".join(title.split())[:500] if isinstance(title, str) else ""
    return {"source": source, "hot_url": url, "hot_label": label}


def board_items(source, board):
    for item in board:
        if not isinstance(item, dict) or not (url := target(source, item.get("hot_url"))):
            continue
        row = _row(source, url, item.get("hot_label"))
        rank = item.get("board_rank")
        if type(rank) is int and rank > 0:
            row["board_rank"] = rank
        yield row


def feed_items(source, raw, channel=None):
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    root = etree.fromstring(raw, parser)
    if root.getroottree().docinfo.doctype:
        raise ValueError("Feed DTD")
    for item in root.iter("{*}item", "{*}entry"):
        # Atom may include a self link, enclosure and alternate, in any order.
        links = [(link.get("href") or link.text or "").strip()
                 for link in item.findall("{*}link") if link.get("rel", "alternate") == "alternate"]
        if source == "unnews":
            # /feed/view/... is a feed viewer. Only use a validated /en/story/... URL.
            links.append((item.findtext("{*}guid") or "").strip())
        url = next((u for href in links if (u := target(source, href))), None)
        if not url:
            continue
        row = _row(source, url, item.findtext("{*}title"))
        if source == "indianexpress":
            if summary := feed_summary(item.findtext("{*}description")):
                row["summary"] = summary
            author = item.findtext("{http://purl.org/dc/elements/1.1/}creator")
            if author and author.strip():
                row["article_credit"] = " ".join(author.split())[:160]
        if channel:
            row["feed_channel"] = channel
        stamp = instant(item.findtext("{*}pubDate") or item.findtext("{*}published")
                        or item.findtext("{http://purl.org/dc/elements/1.1/}date"))
        if stamp:
            row["feed_published_at"] = stamp
        yield row


def html_items(source, markup, base):
    soup = BeautifulSoup(markup, "lxml")
    items = {}
    # The World Bank home page also pins many years of older releases in carousels.
    links = soup.select(".blog_teaser a[href]") if source == "worldbank" else []
    for link in links or soup.select("a[href]"):
        href = link["href"].strip()
        if not href or href.startswith("#"):
            continue
        try:
            url = target(source, urljoin(base, href))
        except ValueError:
            continue
        if not url:
            continue
        key = url.rstrip("/")
        if key not in items or not items[key]["hot_label"]:
            items[key] = _row(source, url, link.get_text(" ", strip=True))
    return list(items.values())


def ons_releases(markup, limit):
    soup = BeautifulSoup(markup, "lxml")
    paths = dict.fromkeys(a["href"] for a in soup.select("a[href]")
                          if re.fullmatch(r"/releases/[a-z0-9]+", a["href"]))
    return ["https://www.ons.gov.uk" + path for path in list(paths)[:limit * 3]]
