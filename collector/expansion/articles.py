"""Keep public summaries separate from verified full text."""

import json
import re
from datetime import datetime
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from lxml import etree

from collector.article_cleanup import feed_summary, mas_maintenance, strip_ads
from collector.news_reader import NATURE_SOURCES

from .common import attachments, byline, evidence, meta, published, schemas, text
from .sources import SITES, accepts


def _syndicated_article(item, url):
    """Tom's Hardware marks paid and sponsored entries in its official feed."""
    flags = "{https://www.futureplc.com/rss/content-flags}"
    if any((item.findtext(flags + k) or "").strip() != "false" for k in ("isPaid", "isSponsored")):
        return {}
    full_text = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded")
    if not full_text:
        return {}
    soup = BeautifulSoup(full_text, "lxml")
    if _restricted(soup, list(schemas(soup)), soup.body):
        return {}
    strip_ads(soup)
    for node in soup.select('script, style, nav, aside, [hidden], [aria-hidden="true"]'):
        node.decompose()
    data = evidence(soup, url)
    if (sum(len(p) >= 50 for p in data["content"].split("\n\n")) < 3 or
            re.search(r"subscribe to (?:read|continue)|to continue reading|read more\s*$",
                      data["content"], re.IGNORECASE)):
        return {}
    return {**data, "article_kind": "article", "article_format": "rss_content_encoded"}


def feed_items(source, raw, *, details=False):
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    root = etree.fromstring(raw, parser)
    if root.getroottree().docinfo.doctype:
        raise ValueError("Unexpected DTD")
    for item in root.iter("{*}item"):
        href = (item.findtext("{*}link") or "").strip()
        if not accepts(source, href):
            continue
        title = " ".join((item.findtext("{*}title") or "").split())
        if not title:
            continue
        if source in NATURE_SOURCES and "<" in title:
            title = text(BeautifulSoup(title, "lxml"))
        if source == "nature_research" and re.match(
                r"(?i)^(?:(?:author|publisher) )?correction\b|^retraction\b|^addendum\b", title):
            continue
        date = item.findtext("{*}pubDate") or item.findtext("{*}date") or ""
        # Science splits its RFC 3339 timestamp across lines.
        row = {"hot_url": href, "hot_label": title, **published("".join(date.splitlines()))}
        if source in NATURE_SOURCES and (summary := feed_summary(item.findtext("{*}description"))):
            row["summary"] = summary
        if source != "cna":
            creators = [e.text.strip() for e in item.findall("{*}creator") if e.text]
            row["article_credit"] = ", ".join(creators)[:500]
            doi = item.findtext("{*}doi")
            if doi and re.fullmatch(r"10\.\d{4,9}/[\w.()/:-]+", doi):
                row["doi"] = doi
        if source == "tomshardware" and details:
            row.update(_syndicated_article(item, href))
            if any((item.findtext("{*}" + flag) or "").strip() == "true"
                   for flag in ("isPaid", "isSponsored")):
                row["restricted_feed_item"] = True
        yield row


def esa_items(raw):
    """The agency's media page is a JS shell. Accept only the published media advisory list."""
    data = json.loads(raw)
    try:
        records = data["hits"]["mediaAdvisory"]["results"]
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid ESA response") from exc
    if not isinstance(records, list):
        raise TypeError("invalid ESA result list")
    for entry in records[:20]:
        if (not isinstance(entry, dict) or entry.get("category") != "media"
                or entry.get("contentType") != "media-advisory"):
            continue
        title, actions = entry.get("title"), entry.get("cta")
        if not isinstance(title, str) or not title.strip() or not isinstance(actions, list):
            continue
        for action in actions:
            path = action.get("url") if isinstance(action, dict) else ""
            if not isinstance(path, str) or not path.startswith("/media-advisories/"):
                continue
            url = "https://www.esa.int" + path
            if accepts("esa", url):
                stamp = str(entry.get("date", "")).replace(".", "")
                yield {"hot_url": url, "hot_label": title.strip()[:600], **published(stamp)}
                break


def _meti_date(value):
    for fmt in ("%b %d, %Y", "%Y年%m月%d日"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    return value


def html_items(source, base, body):
    soup = BeautifulSoup(body, "lxml")
    # MAS /news renders search results in JS. The homepage has dated, server-rendered news cards.
    selector = "main .mas-card-news__body a[href]" if source == "mas" else "a[href]"
    for link in soup.select(selector):
        try:
            url = urljoin(base, link["href"])
        except ValueError:
            continue
        if not accepts(source, url):
            continue
        headline = link.select_one("h2, h3, h4, .js-gt-item-id, .title, .headline")
        title = text(headline or link)
        if not title or title.casefold() in ("read more", "read press release", "learn more", "pdf"):
            continue
        if source == "meti" and link.parent.name == "dd":
            # Each dt is paired with one dd in a long archive. Do not read the first date in the dl.
            stamp = text(link.parent.find_previous_sibling("dt"))
            yield {"hot_url": url, "hot_label": title[:600], **published(_meti_date(stamp))}
            continue
        card = link.find_parent(["li", "article", "tr"]) or link.parent.parent
        if source in ("nvidia_news", "uk_nao", "anthropic_research"):
            card = link.parent.parent
        date = meta(card, "time, .index-item-text-info-date, .glue-card__eyebrow, .date") if card else ""
        if source == "meti" and link.parent.name == "div" and "txt_box" in link.parent.get("class", []):
            date = _meti_date(text(link.parent.find("p")))
        elif source == "mas" and (news := link.find_parent(class_="mas-card-news__body")):
            date = text(news.select_one(".mas-ancillaries > div:last-child")) or date
        yield {"hot_url": url, "hot_label": title[:600], **published(date)}


def _bea_time(soup):
    raw = meta(soup, ".field--name-field-release-date")
    match = re.search(
        r"(\d{1,2}:\d{2}) ([ap])\.m\. (E[SD]T), [A-Za-z]+, ([A-Za-z]+ \d+, \d{4})", raw, re.IGNORECASE,
    )
    if match:
        zone = "-0500" if match[3].upper() == "EST" else "-0400"
        try:
            stamp = datetime.strptime(f"{match[4]} {match[1]} {match[2]}m {zone}", "%B %d, %Y %I:%M %p %z")
            return stamp.isoformat()
        except ValueError:
            pass
    return ""


def _metadata(source, soup, schema):
    headline = text(soup.select_one("h1"))
    if source == "bea":
        headline = next((text(h) for h in soup.select("article h1") if text(h) != "News Release"), "")
    headline = headline or schema.get("headline") or meta(soup, 'meta[property="og:title"]')
    result = {}
    if isinstance(headline, str) and headline.strip():
        result["hot_label"] = " ".join(headline.split())[:600]
    if source == "mistral":
        category = meta(soup, 'meta[property="article:section"], .post-category, .article-category')
        if category:
            result["release_type"] = category
    stamp = meta(soup, 'meta[property="article:published_time"]') or schema.get("datePublished")
    if source == "bea":
        stamp = _bea_time(soup)
    elif source == "meti":
        stamp = _meti_date(meta(soup, "#main .float_box p.b-g")) or stamp
    elif source == "mas":
        headline = text(soup.select_one("main h1"))
        if headline:
            result["hot_label"] = headline[:600]
        value = meta(soup, "main .mas-ancillaries > span:last-child")
        if value.startswith("Published Date:"):
            stamp = value.partition(":")[2].strip()
    elif source == "anthropic_research":
        # The date-only byline is more accurate than generated midnight metadata.
        stamp = meta(soup, "article time") or stamp
    elif source == "science_news":
        stamp = stamp or meta(soup, ".news-article__hero__date")
    elif source == "uk_cma":
        stamp = meta(soup, 'meta[name="govuk:first-published-at"]') or stamp
        revised = meta(soup, 'meta[name="govuk:public-updated-at"]') or schema.get("dateModified")
        updated = published(revised).get("article_published_at")
        if updated:
            result["article_updated_at"] = updated
        result["case_details"] = {
            text(term).rstrip(":"): text(term.find_next_sibling("dd"))
            for term in soup.select("main .gem-c-metadata__term")
            if text(term).rstrip(":") in ("Case type", "Case state", "Market sector", "Opened", "Closed")
        }
    elif source == "google_research":
        stamp = meta(soup, ".basic-hero--blog-detail__description p") or stamp
    elif source == "meta_ai":
        stamp = stamp or meta(soup, "._7h8s ._amum")
    elif source == "rbi":
        # The page-level h1 is just "Press Releases". Use the date and title of this notice.
        headers = [text(tag) for tag in soup.select("#doublescroll td.tableheader b")]
        if len(headers) >= 2 and re.match(r"^Date\s*:", headers[0], re.IGNORECASE):
            stamp = headers[0].split(":", 1)[1].strip()
            if headers[1]:
                result["hot_label"] = headers[1][:600]
    elif source == "esa":
        if date := meta(soup, ".favorites-views__count"):
            stamp = date.replace(".", "")
        else:
            value = meta(soup, ".article__date, .article__meta .date")
            stamp = (value.split() or [stamp])[0]
    if not stamp:
        stamp = meta(soup, 'meta[name="citation_date"], .article-date, .press-date, .article__date, '
                           '.release-date, .date, time[datetime], .publish-date')
    result.update(published(stamp))
    credit = byline(soup, schema)
    if source == "science_news" and not credit:
        credit = ", ".join(text(a) for a in soup.select(
            'a.news-article__hero__bottom-meta-link[href^="/content/author/"]'
        ))
    if source == "google_research":
        credit = meta(soup, ".basic-hero--blog-detail__description p:nth-of-type(2)") or credit
    if credit:
        result["article_credit"] = credit[:500]
    return result


def _restricted(soup, entries, body):
    if any(str(e.get("isAccessibleForFree")).rsplit("/", 1)[-1].lower() == "false" for e in entries):
        return True
    if soup.select_one(
        '.paywall, .subscription-wall, .piano-paywall, .article-paywall, .c-article-access-provider, '
        '[data-paywall], [data-test="paywall"], [data-test="article-restricted"]'
    ):
        return True
    if body and "paywall-locker" in body.get("class", []):
        # This wrapper is present on Tom's free stories too. Require the site's explicit free marker.
        return not any(re.search(r"\bFUTR\.Kiosq\.isPremium\s*=\s*false\s*;", tag.string or "")
                       for tag in soup.select("script"))
    return False


def extract(source, url, html):
    """Return partial metadata and a failure reason if the page only provides a lead."""
    if source == "mas" and mas_maintenance(html):
        return {}, "maintenance"
    soup = BeautifulSoup(html, "lxml")
    entries = list(schemas(soup))
    schema = next((e for e in entries if e.get("@type") != "WebPage"), entries[0] if entries else {})
    details = _metadata(source, soup, schema)
    if source == "mas":
        details["release_type"] = url.split("/news/")[1].split("/")[0]
    if source == "rbi":
        details["release_type"] = "annual_report" if "AnnualReport" in url else "press_release"
    body = next((node for selector in SITES[source].body.split(", ")
                 if (node := soup.select_one(selector)) is not None), None)
    if _restricted(soup, entries, body):
        return details, "restricted"
    if source in NATURE_SOURCES and soup.select_one(
        'meta[name="access" i][content="no" i], [data-test="main-access-wall"], '
        '[data-test="access-wall"], [data-test="access-teaser"], .article__teaser, .app-access-wall'
    ):
        # A Nature preview can contain many substantial paragraphs and a references list.
        return details, "restricted"
    if re.search(r"maintenance|access denied|just a moment|captcha|service unavailable|client challenge",
                 text(soup.title) + " " + text(soup.h1), re.IGNORECASE):
        return {}, "unavailable"
    if not body:
        return details, "missing_text"
    if source == "meti" and (blocks := body.select(":scope > .border_box, :scope > .textArea")):
        # Keep the release and its introductory box, excluding contacts and navigation.
        release = soup.new_tag("div")
        for block in blocks:
            if not block.find(["p", "table", "li"]) and text(block):
                block.name = "p"
            release.append(block.extract())
        body = release
    if source == "mas":
        for paragraph in body.select("p"):
            if re.fullmatch(r"\*{3,}", text(paragraph)):
                paragraph.decompose()
    if source in NATURE_SOURCES:
        if meta(soup, 'meta[name="access" i]').strip().casefold() != "yes":
            return details, "unconfirmed_access"
        # d41586 also covers editorials and obituaries. Require a news byline for full texts.
        section = meta(soup, 'meta[name="dc.type"], meta[name="article_type"], '
                             '[data-test="article-category"], .c-article-identifiers__item')
        if source == "nature_news" and not re.search(r"\bnews\b", section, re.IGNORECASE):
            return details, "unconfirmed_section"
        if source == "nature_research":
            if section.casefold() != "originalpaper":
                return details, "unconfirmed_section"
            # The container also includes references, author bios and recommendations.
            main = soup.new_tag("div")
            for block in body.select("section[data-title]"):
                heading = block.select_one("h2[id]")
                if heading and re.fullmatch(r"(?:Sec|Abs)\d+", heading["id"]):
                    main.append(block.extract())
            if not main.select_one("h2[id^=Sec]"):
                return details, "missing_text"
            body = main
        details.update(access="free", release_type=section)
        if doi := meta(soup, 'meta[name="citation_doi"]'):
            details["doi"] = doi
        if rights := meta(soup, 'meta[name="dc.rights"]'):
            details["rights"] = rights
        if "article_published_at" not in details:
            details.update(published(meta(soup, 'meta[name="dc.date"]')))
    if source == "mistral":
        for block in body.select("mistral-section-blog-footer, mistral-block-form"):
            block.decompose()
        for tag in body.select("p, li"):
            if re.fullmatch(r"Back to Blog|Copy url to clipboard|\d+ min read", text(tag), re.IGNORECASE):
                tag.decompose()
    if source == "meta_ai":
        for box in body.select("._amh_"):
            if "our latest updates delivered to your inbox" in text(box).lower():
                box.decompose()
    if source == "rbi":
        # Money-market releases wrap independent tables in a presentation table.
        for layout in body.select("table.MMO"):
            if layout.find("table"):
                layout.unwrap()
    if source == "tomshardware":
        for block in body.select(":scope > div, :scope > aside"):
            block.decompose()
    if source == "esa" and "articles-modules__text-only" in body.get("class", []):
        blocks = soup.select("main .hero-banner-small-image__information p, main .articles-modules__text-only")
        body = BeautifulSoup("".join(str(b) for b in blocks), "lxml")
        details["release_type"] = "media_advisory"
    if source == "esa" and "article__block" in body.get("class", []):
        # ESA splits prose into blocks interspersed with image galleries.
        blocks = soup.select(".article__block")
        body = BeautifulSoup("".join(str(b) for b in blocks), "lxml")
    strip_ads(body)
    for node in body.select(
        'nav, aside, footer, form, script, style, template, noscript, [hidden], [aria-hidden="true"], '
        '.newsletter, .related, .nao-related-topics, .nao-related-topics-title, '
        '.nao-related-works, .social-share, .related-articles, .article-recommendations, .article__related'
    ):
        node.decompose()
    data = evidence(body, url)
    if source == "rbi":
        files = [a for a in attachments(soup.select_one("#doublescroll") or body, url) if a["type"] == "pdf"]
        data["attachments"] = list({a["url"]:a for a in files+data["attachments"]}.values())
        # Some annual-report chapters only contain a PDF and an "Index" link.
        if not data["tables"] and (not data["content"] or data["content"].strip().casefold() == "index"):
            details.update(article_kind="lead", attachments=files)
            return details, "missing_text"
    if source == "bea":
        # The release tables and original PDF sit in a separate downloads panel.
        files = [link for link in attachments(soup.select_one("article") or body, url)
                 if link["type"] != "link"]
        data["attachments"] = list({a["url"]: a for a in files + data["attachments"]}.values())
    elif source == "uk_cma":
        lead = text(soup.select_one(".gem-c-lead-paragraph"))
        if lead and data["content"]:
            data["content"] = lead + "\n\n" + data["content"]
    # A teaser or a subscription prompt must not appear as article prose.
    if (source in NATURE_SOURCES or source in ("science_news", "tomshardware")) and (
            sum(len(p) >= 50 for p in data["content"].split("\n\n")) < 3 or
            re.search(r"subscribe to (?:read|continue)|access this article|purchase this article|"
                      r"sign in to (?:read|continue)|to continue reading", text(body), re.IGNORECASE)):
        return details, "restricted_or_teaser"
    if not data["content"] or not (body.find("p") or data["tables"]):
        return details, "missing_text"
    details.update(article_kind="article", **data)
    return details, None
