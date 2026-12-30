"""Geekzone's most recent discussions, in last-post order."""
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from lxml import html

URL = "https://www.geekzone.co.nz/"
# Direct Forums feed listed at https://www.geekzone.co.nz/content.asp?contentid=258
FEED = "https://gadget.geekzone.co.nz/geekzone_forums_rss_all.asp"


def _topics(entries):
    rows, seen = [], set()
    for title, href in entries:
        title = " ".join(title.split())
        parsed = urlsplit(urljoin(URL, href.strip()))
        query = parse_qs(parsed.query)
        forum_id, topic_id = query.get("forumid", [""])[0], query.get("topicid", [""])[0]
        if (not title or parsed.scheme != "https" or parsed.netloc != "www.geekzone.co.nz"
                or parsed.path != "/forums.asp" or not forum_id.isdecimal() or not topic_id.isdecimal()
                or "page_no" in query or topic_id in seen):
            continue
        seen.add(topic_id)
        link = URL + "forums.asp?" + urlencode({"forumid": forum_id, "topicid": topic_id})
        rows.append({"title": title, "url": link, "hotScore": 0})
        if len(rows) == 20:
            break
    if not rows:
        raise ValueError("Geekzone: no recent discussions found")
    return rows


def parse_page(text):
    anchors = html.fromstring(text).cssselect('.boxGreen a[href*="topicid="]')
    return _topics((anchor.text_content(), anchor.get("href")) for anchor in anchors)


def parse_feed(body):
    root = ElementTree.fromstring(body)
    return _topics((item.findtext("title", ""), item.findtext("link", ""))
                   for item in root.findall("channel/item"))


def get_data():
    request = Request(FEED, headers={"User-Agent": "HotToday/1.0"})
    with urlopen(request, timeout=25) as response:
        body = response.read(3_000_001)
    if len(body) > 3_000_000:
        raise ValueError("Geekzone: response exceeds size limit")
    return parse_feed(body)
