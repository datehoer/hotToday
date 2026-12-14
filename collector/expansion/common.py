"""Keep dates, provenance and public evidence separate from discovery hints."""

import json
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit


def text(node):
    return " ".join(node.get_text(" ", strip=True).split()) if node else ""


def published(value):
    """Only retain an instant if the publisher supplied a zone."""
    if not isinstance(value, str) or not value.strip():
        return {}
    value = value.strip()
    try:
        date = datetime.fromisoformat(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            for fmt in ("%d %B %Y", "%d %b %Y", "%B %d, %Y", "%b %d, %Y", "%d/%m/%Y", "%Y/%m/%d"):
                try:
                    date = datetime.strptime(value, fmt)
                    break
                except ValueError:
                    continue
            else:
                return {}
    if date.tzinfo is not None:
        return {"article_published_at": date.isoformat()}
    return {"article_date": date.date().isoformat()}


def schemas(soup):
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.string or "")
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict):
            data = data.get("@graph", [data])
        if not isinstance(data, list):
            continue
        for entry in data:
            if not isinstance(entry, dict):
                continue
            types = entry.get("@type", [])
            if isinstance(types, str):
                types = [types]
            if isinstance(types, list) and any(t in (
                "Article", "ScholarlyArticle", "Report", "BlogPosting", "NewsArticle",
                "TechArticle", "AnalysisNewsArticle", "PressRelease", "WebPage"
            ) for t in types):
                yield entry


def meta(soup, selector):
    elem = soup.select_one(selector)
    if not elem:
        return ""
    return elem.get("content") or elem.get("datetime") or text(elem)


def byline(soup, schema):
    authors = schema.get("author") or []
    if not isinstance(authors, list):
        authors = [authors]
    names = [a.get("name") if isinstance(a, dict) else a for a in authors]
    value = ", ".join(a.strip() for a in names if isinstance(a, str) and a.strip())
    if not value:
        value = ", ".join(a["content"] for a in soup.select('meta[name="citation_author"][content]'))
    return (value or meta(soup, 'meta[name="author"], [rel="author"]'))[:500]


def attachment_url(base, href):
    """Attachment references are metadata. They never become fetch targets."""
    if not isinstance(href, str) or not href or href.startswith("#"):
        return None
    try:
        url = urljoin(base, href)
        parts = urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or parts.netloc != parts.hostname
                or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", parts.hostname)
                or re.search(r"[\x00-\x20\\]", url)):
            return None
    except ValueError:
        return None
    return url


def attachments(body, base):
    seen = set()
    for link in body.select("a[href]"):
        url = attachment_url(base, link["href"])
        if not url or url in seen or url == base:
            continue
        seen.add(url)
        parts = urlsplit(url)
        ext = re.search(r"\.(pdf|docx?|xlsx?|csv|ods|zip|pptx?)$", parts.path, re.IGNORECASE)
        kind = ext[1].lower() if ext else "link"
        if parts.hostname in ("doi.org", "dx.doi.org"):
            kind = "doi"
        elif parts.hostname == "arxiv.org" and parts.path.startswith(("/abs/", "/pdf/")):
            kind = "paper"
        elif parts.hostname in ("huggingface.co", "github.com"):
            kind = "repository"
        yield {"url": url, "label": text(link)[:350], "type": kind}
        if len(seen) >= 100:
            break


def table_data(table):
    """Preserve multi-line headings, raw cell units and notes in reading order."""
    rows, spans = [], []
    for tr in table.find_all("tr", limit=500):
        raw = tr.find_all(["th", "td"], recursive=False, limit=100)
        cells = [text(td) for td in raw]
        if any(cells):
            for col, cell in enumerate(raw):
                if cell.has_attr("colspan") or cell.has_attr("rowspan"):
                    spans.append([len(rows), col, cell.get("rowspan", "1"), cell.get("colspan", "1")])
            rows.append(cells)
    if not rows:
        return None
    caption = table.find("caption")
    if not caption:
        caption = table.find_previous_sibling(["h2", "h3", "h4", "h5"])
    result = {"caption": text(caption), "rows": rows}
    if spans:
        result["spans"] = spans
    return result


def evidence(body, base):
    links = list(attachments(body, base))
    paragraphs, tables = [], []
    for node in body.select("p, h2, h3, li, table, blockquote"):
        # RBI layouts can wrap the entire report in a presentation table.
        # Only suppress duplicate descendants of evidence inside the body.
        parent = node.parent
        while parent is not body and parent is not None and parent.name not in ("table", "li", "blockquote"):
            parent = parent.parent
        if parent is not body:
            continue
        if node.name == "table":
            table = table_data(node)
            if table:
                tables.append(table)
                lines = [" | ".join(row) for row in table["rows"]]
                paragraphs.append("\n".join(filter(None, [table["caption"], *lines])))
            continue
        line = text(node)
        if not line or line.lower().startswith((
            "download the tom's hardware app", "share this", "subscribe to ", "sign up for ", "follow us on ", "read more:",
            "related stories", "advertisement", "get the latest", "join the experts",
        )):
            continue
        if line not in paragraphs[-1:]:
            paragraphs.append(line)
    return {"content": "\n\n".join(paragraphs), "tables": tables, "attachments": links}
