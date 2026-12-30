"""DC Inside's public realtime-best list; heat is the displayed view count."""
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from curl_cffi import requests
from lxml import html

URL = "https://www.dcinside.com/"
BOARD = "https://gall.dcinside.com/board/view/"


def _posts(doc):
    # The homepage splits the list into two sections. Its featured thumbnails
    # have no views, and its other rankings do not use realtime-best order.
    for anchor in doc.cssselect('#rtb10 a.row[section_code="realtime_best_p"], '
                                '#rtb10-more a.row[section_code="realtime_best_p"]'):
        titles = anchor.cssselect(".tit > span")
        if titles:
            views = anchor.xpath('.//span[@class="m-stat"][em[normalize-space()="조회"]]/text()')
            yield anchor, titles[0].text_content(), "".join(views)

    # Also accept the table layout with pinned notices, ads and replies.
    for row in doc.cssselect(".gall_list tbody tr"):
        numbers = row.cssselect(".gall_num")
        if not numbers or not numbers[0].text_content().strip().isdigit():
            continue
        anchors = row.cssselect(".gall_tit a:not(.reply_numbox)")
        if anchors:
            counts = row.cssselect(".gall_count")
            yield anchors[0], anchors[0].text_content(), counts[0].text_content() if counts else ""


def parse_page(text):
    rows, seen = [], set()
    for anchor, title, views in _posts(html.fromstring(text)):
        title = " ".join(title.split())
        parsed = urlsplit(urljoin(BOARD, anchor.get("href", "")))
        query = parse_qs(parsed.query)
        post_id = query.get("no", [""])[0]
        if (not title or parsed.scheme != "https" or parsed.netloc != "gall.dcinside.com"
                or parsed.path != "/board/view/" or query.get("id") != ["dcbest"]
                or not post_id.isdecimal() or post_id in seen):
            continue
        count = views.strip().replace(",", "")
        if not count.isdecimal():
            raise ValueError("DC Inside: missing view count")
        seen.add(post_id)
        link = BOARD + "?" + urlencode({"id": "dcbest", "no": post_id})
        rows.append({"title": title, "url": link, "hotScore": int(count)})
        if len(rows) == 30:
            break
    if not rows:
        raise ValueError("DC Inside: no realtime-best posts found")
    return rows


def get_data():
    response = requests.get(URL, timeout=25, headers={"User-Agent": "HotToday/1.0"})
    response.raise_for_status()
    return parse_page(response.content.decode("utf-8"))
