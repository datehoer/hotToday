"""Read only visible, publisher-specific article containers and documented metadata."""

import json
import re
from datetime import date, datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from collector.article_cleanup import strip_ads

from .discovery import instant
from .sources import BOARD, PRESS, PUBLISHERS, SOURCES, target
from .statistics import fed_fields, tables_from, text

_DATES = {
    "openai": ("main p.text-meta", "%B %d, %Y"),
    "anthropic": ("main time, article time", "%Y-%m-%d"),
    "worldbank": ("main time", "%B %d, %Y"),
    "federalreserve": ("#article .article__time", "%B %d, %Y"),
    "stats_cn": (".detail-title-des p", "%Y/%m/%d %H:%M"),
    "destatis": ("main #content .h-no-margin-top", "%d %B %Y"),
    "ons": (".alert-bulletins__date", "%d %B %Y"),
    "abs_au": ("#release-date-section .field__item", "%d/%m/%Y"),
    "arxiv": ('meta[name="citation_date"]', "%Y/%m/%d"),
    "diyicaijing": (".title em.f-fl", "%Y-%m-%d %H:%M:%S"),
}
_ARTICLES = {"BlogPosting", "Article", "NewsArticle", "TechArticle", "SocialMediaPosting"}
_PAYWALL = (
    '.paywall, #paywall, [data-paywall], .subscription-wall, .piano-paywall, '
    '[itemprop="isAccessibleForFree"][content="false" i], .subscriber-only, .premium-content'
)
_NOISE = (
    'script, style, template, noscript, [hidden], [aria-hidden="true"], '
    'aside, nav, footer, figure, figcaption, .related, .caption, '
    '.newsletter, .image-blot, .shortcode-media, .article__time, .releaseTime, '
    '.chartImage, .abs-chart-footnotes, .wp-block-embed, .wp-block-pullquote, '
    '.uni-ai-summary, .uni-article-newsletter'
)


def _schema(soup):
    """Check nested restrictions too. Never read articleBody from a script."""
    article, denied = {}, False
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            stack = [json.loads(node.string or "")]
        except (ValueError, RecursionError):
            continue
        while stack:
            entry = stack.pop()
            if isinstance(entry, list):
                stack.extend(reversed(entry))
            elif isinstance(entry, dict):
                if str(entry.get("isAccessibleForFree")).rsplit("/", 1)[-1].casefold() == "false":
                    denied = True
                kind = entry.get("@type")
                if not article and isinstance(kind, str) and kind in _ARTICLES:
                    article = entry
                stack.extend(v for v in entry.values() if isinstance(v, (dict, list)))
    return article, denied


def _name(value):
    if isinstance(value, dict):
        value = value.get("name")
    return value.strip() if isinstance(value, str) else ""


def _content(soup, selector):
    node = soup.select_one(selector)
    return (node.get("content") or "").strip() if node else ""


def _credit(soup, source, meta):
    if source == "arxiv":
        return ", ".join(a.get("content", "") for a in soup.select('meta[name="citation_author"]'))
    selectors = {"globalnews": ".c-byline__attribution", "ifanr": ".c-card-author__name",
                 "diyicaijing": ".title .names", "dawn": ".story__byline .story__author, .story__byline > a"}
    if source in selectors and (credit := text(soup.select_one(selectors[source]))):
        return credit.split("责编")[0].strip() if source == "diyicaijing" else credit
    authors = meta.get("author")
    if not isinstance(authors, list):
        authors = [authors]
    credit = ", ".join(filter(None, map(_name, authors)))
    credit = credit or _content(soup, 'meta[name="author"], meta[name="article-author"]')
    return re.sub(r"\s*[^,\s]+@[^,\s]+", "", credit).strip()


def _publication(soup, source, meta, url):
    # A calendar date must not acquire a made-up timezone or time of day.
    day = None
    for value in (_content(soup, 'meta[property="article:published_time"]'),
                  _content(soup, 'meta[name="published_time"]'), meta.get("datePublished"),
                  _content(soup, 'meta[name="date"]') if source in BOARD else ""):
        if stamp := instant(value):
            return {"article_published_at": stamp}
        if isinstance(value, str) and not day:
            try:
                day = date.fromisoformat(value).isoformat()
            except ValueError:
                pass
    if (source == "dawn" and (published := soup.select_one(".story__time[datetime], .story__time time[datetime]"))
            and (stamp := instant(published.get("datetime")))):
        return {"article_published_at": stamp}
    if day:
        return {"article_date": day}
    if source not in _DATES:
        return {}
    selector, fmt = _DATES[source]
    node = soup.select_one(selector)
    if not node and source == "anthropic" and urlsplit(url).path.startswith("/claude-"):
        node = soup.select_one("main .landing p.eyebrow, main section p.eyebrow")
        fmt = "%B %d, %Y"
    if not node:
        return {}
    value = node.get("datetime") or node.get("content") or text(node)
    if source == "destatis":
        value = value.rsplit(" of ", 1)[-1]
    try:
        parsed = datetime.strptime(value, fmt)
    except ValueError:
        return {}
    if source in {"diyicaijing", "stats_cn"}:
        return {"article_published_at": parsed.isoformat() + "+08:00"}
    return {"article_date": parsed.date().isoformat()}


def _brasil_visible_time(soup):
    """Read the printed byline clock separately from the page metadata and RSS."""
    region = soup.select_one("main") or soup.select_one("article") or soup.body
    if not region:
        return None
    # Accept the explicit publication label only. An update or a related story
    # cannot settle the clock when the page shows multiple publication times.
    dates = set(re.findall(
        r"\bPublicad[oa]\s+em:?\s+(\d{2}/\d{2}/\d{4})\s*(?:[-–—]|às)\s*(\d{2}:\d{2})(?![:\d])",
        region.get_text(" ", strip=True), re.I))
    if len(dates) == 1:
        day, clock = dates.pop()
        try:
            stamp = datetime.strptime(f"{day} {clock}", "%d/%m/%Y %H:%M")
        except ValueError:
            return None
        return stamp.replace(tzinfo=ZoneInfo("America/Sao_Paulo")).isoformat(timespec="minutes")
    return None


def _metadata(soup, source, meta, url):
    fields = _publication(soup, source, meta, url)
    title = (_content(soup, 'meta[property="og:title"]') or _name(meta.get("headline"))
             or text(soup.select_one("main h1, article h1")) or text(soup.title))
    if title:
        fields["article_title"] = " ".join(title.split())[:400]
    credit = _credit(soup, source, meta)
    fields["article_credit"] = (credit or SOURCES[source]["name"])[:160]
    canonical = soup.select_one('link[rel="canonical"][href]')
    if canonical and (address := target(source, canonical["href"])):
        fields["original_url"] = address
    origin = _name(meta.get("sourceOrganization"))
    if origin:
        fields["original_publisher"] = origin[:160]
    elif source in PRESS or source in {"unnews", "yna"}:
        fields["original_publisher"] = SOURCES[source]["name"]
        fields.setdefault("original_url", url)
    return fields


def _parts(soup, source, url):
    if source in PUBLISHERS:
        yield from soup.select(PUBLISHERS[source].paragraphs)
    elif source in BOARD:
        body = soup.select_one(BOARD[source].body)
        if body:
            yield from body.find_all("p", recursive=False)
    elif source == "deepmind" and urlsplit(url).netloc == "blog.google":
        yield from soup.select("article .article-container .uni-article-paragraph .rich-text > p")
    else:
        site = PRESS[source]
        for body in soup.select(site.body):
            if source == "ons" and body.parent.get("id", "").startswith((
                "related-links", "cite-this", "glossary", "data-on-", "data-sources-"
            )):
                continue
            yield from body.select(site.parts)


def _paragraphs(soup, source, url):
    parts = []
    for node in _parts(soup, source, url):
        value = node.get_text(" ", strip=True) if source == "yna" and node.br else text(node)
        if source == "dawn":
            value = value.replace("\u00ad", "")
            if value.startswith("Published in Dawn, "):
                continue
        if not value or value.casefold().startswith((
            "sign up for ", "sign up to ", "sign up here ", "subscribe to ", "follow us ", "read more:",
            "also read:", "get our newsletter", "skip past newsletter promotion",
            "are you interested in this type of content?", "want to stay in the know?",
            "leia também:", "saiba mais:", "for media inquiries,", "implementation note issued",
            "source dataset:", "source datasets:", "figure ", "back to table of contents",
            "download this chart", "we will take appropriate actions in response to notice of copyright",
            "to participate in our polls, sign up", "— with files from ", "story continues below advertisement",
        )):
            continue
        if source in BOARD and re.fullmatch(r"(?:\S+@yna\.co\.kr\s*)?\(END\)|\(\s*[a-z]+\s*\)", value):
            continue
        if source == "destatis" and (" tel: " in value or value == "More information:"):
            continue
        if source == "federalreserve" and node.find("a") and not any(
                t.strip(" |\n\t") for t in node.find_all(string=True, recursive=False)):
            continue
        if source in PUBLISHERS and re.match(r"(?i)^find more .{1,100} coverage here,? and follow ", value):
            continue
        parts.append(value)
    if source in PUBLISHERS and parts and parts[-1].endswith(":"):
        parts.pop()
    return parts


def _yicai_appointment(soup, parts):
    # A complete appointment notice can consist of one attributed sentence.
    # Require the decision and the named appointment in the body, never just the intro.
    if len(parts) != 1:
        return False
    headline = text(soup.select_one(".title h1"))
    notice = re.fullmatch(r"据[^，。…]{2,25}，[^，。…]{2,25}(?:批准|决定|宣布)，([^。…]{6,})。", parts[0])
    return bool(notice and len(headline) >= 6 and "任" in headline
                and headline.replace("同志", "") == notice[1].replace("同志", ""))


def _yonhap_table(soup, title, parts):
    # Market and weather bulletins use short rows instead of prose paragraphs.
    body = soup.select_one(BOARD["yna"].body)
    paragraphs = body.find_all("p", recursive=False) if body else []
    if not paragraphs or not parts:
        return
    if re.fullmatch(r"KOSPI 200 Closing Price List-[1-5]", title) and len(paragraphs) == 1:
        # Five separately published sheets, each with 40 quotes separated by <br>.
        lines = list(paragraphs[0].stripped_strings)
        marker = "(END)" if title.endswith("-5") else "(MORE)"
        if (len(lines) == 41 and lines[-1] == marker and len(paragraphs[0].find_all("br")) >= 40
                and all(re.fullmatch(r".{1,80} [\d,]+ (?:(?:UP|DN) *[\d,]+|0)", line)
                        for line in lines[:-1])):
            return lines[:-1]
    if text(paragraphs[-1]) != "(END)" or "(Yonhap) --" not in parts[0]:
        return
    if ("KORIBOR" in title and len(parts) == 8 and parts[1] == "Term Today (%) Previous Session (%)"
            and all(re.fullmatch(rf"{term} -?\d+\.\d+ -?\d+\.\d+", row)
                    for term, row in zip(("1-W", "1-M", "2-M", "3-M", "6-M", "12-M"), parts[2:]))):
        return parts
    if ("weather forecast" in title and len(parts) == 15 and "12 major cities" in parts[0]
            and parts[1:3] == ["Temperature (C) Condition Possibility", "High/Low of Rain (%)"]
            and all(re.fullmatch(r".{1,32} -?\d{1,2}/-?\d{1,2} [A-Za-z ]+ \d{1,3}", row) for row in parts[3:])):
        return parts


def _worldbank_links(soup):
    urls = {}
    for link in soup.select("main .cmp-text a[href]"):
        try:
            parsed = urlsplit(link["href"])
        except ValueError:
            continue
        if parsed.scheme == "https" and parsed.netloc in {
            "data.worldbank.org", "datahelpdesk.worldbank.org", "databank.worldbank.org",
            "datacatalog.worldbank.org", "data360.worldbank.org", "openknowledge.worldbank.org",
        }:
            address = f"https://{parsed.netloc}{parsed.path}"
            urls[address] = {"url": address, "label": text(link), "type": "reference"}
    return list(urls.values())


def extract(source: str, markup: str, url: str, *, index_title: str = "") -> dict:
    """Return metadata with an explicit lead reason if there is no usable public body."""
    soup = BeautifulSoup(markup, "lxml")
    meta, denied = _schema(soup)
    fields = _metadata(soup, source, meta, url)
    if denied or soup.select_one(_PAYWALL):
        return dict(fields, article_kind="lead", lead_reason="restricted", access="restricted")
    if source == "indianexpress":
        if soup.select_one(".ie-premium-content-block, .container-wall-exclusive, [data-premium=true]"):
            return dict(fields, article_kind="lead", lead_reason="restricted", access="restricted")
        container = soup.select_one("#pcl-full-content, .story_details, .full-details")
        if container and re.search(r"\b(?:subscribe|sign in|log in|register) (?:now )?to (?:read|continue|unlock)"
                                   r"|\b(?:subscribers only|subscriber-only story)\b", text(container), re.I):
            return dict(fields, article_kind="lead", lead_reason="restricted", access="restricted")
        access = str(meta.get("isAccessibleForFree", "")).strip().lower()
        if access not in ("true", "https://schema.org/true", "http://schema.org/true"):
            return dict(fields, article_kind="lead", lead_reason="unconfirmed_access")
    titles = (fields.get("article_title", ""), index_title or "")
    if source == "unnews" and (soup.select_one(".live-blog, .liveblog, [data-live-blog]")
            or any(re.match(r"(?i)^(?:security council )?live(?: updates?| coverage)?\s*[:|–-]", t)
                   for t in titles)):
        return dict(fields, article_kind="lead", lead_reason="live_page")
    if source == "techcabal" and soup.select_one(".entry-content > #tc-newsletter-embed:only-child"):
        return dict(fields, article_kind="lead", lead_reason="newsletter")
    strip_ads(soup)
    if source == "guardian":
        # The Guardian wraps entire Q&A sections in a figure, including ordinary paragraphs.
        for block in soup.select('.article-body-commercial-selector > figure'
                                 '[data-spacefinder-type="model.dotcomrendering.pageElements.QAndAExplainerBlockElement"]'):
            block.name = "section"
            block["data-hotday-qa"] = ""
    for node in soup.select(_NOISE):
        node.decompose()
    if source == "agenciabrasil":
        # Null records a failed or ambiguous check. Older exports lack this key.
        fields["visible_published_at"] = _brasil_visible_time(soup)
    if source == "arxiv":
        abstract = re.sub(r"^Abstract:\s*", "", text(soup.select_one(PRESS[source].body)))
        if len(abstract) >= 160:
            return dict(fields, article_kind="abstract", content=abstract)
        return dict(fields, article_kind="lead", lead_reason="missing_text")

    if source == "federalreserve":
        fields.update(fed_fields(soup, url))
    if source == "stats_cn" and (region := soup.select_one(".txt-content .trs_editor_view")):
        fields["tables"] = tables_from(region, url)
    if source == "worldbank" and (links := _worldbank_links(soup)):
        fields["attachments"] = links

    parts = _paragraphs(soup, source, url)
    size = sum(map(len, parts))
    complete = size >= 200 and sum(len(p) >= 25 for p in parts) >= 3
    if source in PUBLISHERS:
        complete = size >= 500 and len(parts) >= 4 and sum(len(p) >= 45 for p in parts) >= 3
    elif (source == "openai" and re.fullmatch(r"/index/joint-statement-[a-z0-9-]+/?", urlsplit(url).path)
          and re.match(r"(?i)^joint statement\b", fields.get("article_title", ""))
          and len(parts) == 1 and size >= 300 and parts[0].endswith(".") and not parts[0].endswith("...")):
        fields["release_type"] = "short_statement"
        complete = True
    elif source == "anthropic":
        path = urlsplit(url).path
        fields["release_type"] = "product" if path.startswith("/claude-") else path.split("/")[1]
        if (path.startswith("/news/") and "statement" in path and len(parts) == 2
                and min(map(len, parts)) >= 25 and size >= 200):
            fields["release_type"] = "short_statement"
            complete = True
    elif source == "federalreserve" and fields.get("attachments") and size >= 80:
        # Official one-paragraph releases sometimes consist of a decision and its exhibits.
        complete = True
    elif source == "diyicaijing" and fields.get("article_published_at") and _yicai_appointment(soup, parts):
        complete = True
    elif source == "yna" and not complete:
        title = titles[0].split(" | ", 1)[0]
        if table := _yonhap_table(soup, title, parts):
            return dict(fields, article_kind="article", content="\n\n".join(table))
        if (not parts and re.fullmatch(r"KOS(?:PI|DAQ) [\d,.]+ (?:UP|DN) [\d,.]+ points \((?:open|close)\)", title)
                and text(soup.select_one(BOARD["yna"].body)) == "(END)"):
            return dict(fields, article_kind="lead", lead_reason="breaking_news")
    if not complete:
        if source == "yna" and any(re.match(r"(?i)^\(urgent\)\s", t) for t in titles):
            return dict(fields, article_kind="lead", lead_reason="breaking_news")
        return dict(fields, article_kind="lead", lead_reason="missing_text")
    if source == "indianexpress":
        fields["access"] = "free"
    return dict(fields, article_kind="article", content="\n\n".join(parts))
