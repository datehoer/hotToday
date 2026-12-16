"""Remove marked ad placements before extracting article text, tables and links."""

import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

EDITORIAL_LEADS = frozenset({"live_page", "newsletter", "breaking_news"})

# Match complete class names and known slot IDs. In particular, never match "ad"
# as a substring of an editorial class such as "lead" or "headline".
_AD_SLOTS = (
    '.ad, .ads, .advert, .advertisement, .ad-wrapper, .ad-wrapper-inner, .ad-slot, '
    '.ad-container, .ad-unit, .ad-banner, .ad-label, .advertising-slot, .adsbygoogle, '
    '.ars-interlude-container, .ie-mobile-ad-carousel-wrapper, .ie-mobile-ad-carousel, '
    '.sponsored-links, .sponsored-content, .outbrain, .OUTBRAIN, [data-ad-slot], '
    '#onetrust-banner-sdk, #onetrust-consent-sdk, .cookie-banner, .cookie-notice, '
    '.cookie-consent, .newsletter-signup, .newsletter-promo, .subscription-popup, '
    '.related-stories, .related-articles, .recommended-articles, .article-recommendations, '
    '.social-share, .share-buttons, [data-component="ad-slot" i], '
    '[data-ad-unit], [id^="gpt_ad_"], [id^="div-gpt-ad-"], [id^="taboola-"], '
    '[aria-label="advertisement" i], [data-component="advertisement" i], a[rel~="sponsored"]'
)
_LABEL = re.compile(
    r"(?:advertisement|advertising|sponsored links|story continues below advertisement|"
    r"continue reading (?:below|after) (?:the )?advertisement|广告|廣告|広告)\s*[:：]?",
    re.IGNORECASE,
)


def strip_ads(root):
    """Run only after checking publisher access and preview markers."""
    for slot in root.select(_AD_SLOTS):
        # Some publishers configure ad inventory on the document itself.
        if slot.parent is None or slot.name in ("html", "body") or (slot.has_attr("data-ad-unit")
                and (slot.name in ("main", "article") or slot.select_one("article#meldung .article-content"))):
            continue
        slot.decompose()
    for node in root.select("p, span, h2, h3, figcaption"):
        if node.parent is not None and _LABEL.fullmatch(node.get_text(" ", strip=True)):
            node.decompose()


def feed_summary(fragment):
    """Public feed metadata only. Never turn a teaser into a verified body."""
    if not fragment:
        return ""
    doc = BeautifulSoup(fragment[:65536], "lxml")
    strip_ads(doc)
    for node in doc.select("script, style, nav, aside, footer, form, template, noscript, [hidden], "
                           '[aria-hidden="true"], .comments, .read-more, .more-link'):
        node.decompose()
    for link in doc.select("a"):
        if re.fullmatch(r"(?:read (?:the )?(?:full article|more)|(?:\d+\s+)?comments?)\s*[»→…]*",
                        link.get_text(" ", strip=True), re.I):
            link.decompose()
    value = " ".join(doc.get_text(" ", strip=True).split())
    value = re.split(r"\bread (?:the )?full article\b", value, maxsplit=1, flags=re.I)[0]
    return value.strip(" \t\n|·»→")[:1500]


def mas_maintenance(html):
    # The service-unavailable template can include normal navigation and footer links.
    return bool(re.search(r"<title\b[^>]*>\s*maintenance\s*</title\s*>", html, re.I)
                or "Sorry, this service is currently unavailable." in html)


def document_issue(page):
    """Identify interstitials from response signals or the HTML page title, never article text."""
    if (page.headers.get("cf-mitigated") == "challenge"
            or page.headers.get("x-amzn-waf-action") in ("captcha", "challenge")):
        return "challenge"
    content_type = page.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type and content_type not in ("text/html", "application/xhtml+xml", "text/plain"):
        return None
    if urlsplit(page.url).hostname == "www.mas.gov.sg" and mas_maintenance(page.text):
        return "maintenance"
    start = page.text[:32768].lstrip("\ufeff \r\n\t")
    if not start.startswith("<") or re.match(r"<(?:\?xml|feed\b|rss\b|rdf:)", start, re.I):
        return None
    title = re.search(r"<title\b[^>]*>([^<]{1,240})</title\s*>", start, re.I)
    if not title:
        return None
    text = " ".join(title[1].strip().lower().split())
    if re.fullmatch(r"just a moment[.…]*|client challenge|captcha|verify (?:that )?you are human|"
                    r"let(?:'|&#39;|&apos;|’)s confirm you are human", text):
        return "challenge"
    if re.fullmatch(r"(?:(?:site|scheduled|system) )?(?:under )?maintenance|"
                    r"(?:service |temporarily )?unavailable|503 service unavailable", text):
        return "maintenance"
    if re.fullmatch(r"(?:403 )?(?:access denied|forbidden)", text):
        return "access_denied"
    if re.fullmatch(r"(?:sign in|log in|login|institutional login|authentication required)"
                    r"(?:\s+[|–-]\s+.{1,90})?", text):
        return "login_required"
    return None
