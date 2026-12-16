import httpx
import pyquery
from lxml import etree
from urllib.parse import urljoin

PAGE_URL = "https://www.huxiu.com/"
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 18.0

HEADERS = {
    'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
    'accept-language': 'zh-CN,zh;q=0.9,en;q=0.8',
    'cache-control': 'no-cache',
    'pragma': 'no-cache',
    'sec-fetch-dest': 'document',
    'sec-fetch-mode': 'navigate',
    'sec-fetch-site': 'none',
    'sec-fetch-user': '?1',
    'upgrade-insecure-requests': '1',
    'user-agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36',
}


def _read_board(chunks):
    """Stop only after the ranking container closes, never accept a truncated list."""
    parser = etree.HTMLPullParser(events=("end",), encoding="utf-8", no_network=True)
    size = 0
    for part in chunks:
        size += len(part)
        if size > 4 * 1024 * 1024:
            raise RuntimeError("虎嗅首页超过读取上限")
        parser.feed(part)
        for _, node in parser.read_events():
            if "hot-article-wrap" in node.get("class", "").split():
                # Preserve a parent for PyQuery's descendant selector.
                board = etree.tostring(node, encoding="unicode", method="html", with_tail=False)
                markup = "<main>" + board + "</main>"
                if _parse(markup):
                    return markup
    # Closing an HTML parser can synthesize missing end tags after a disconnect.
    raise RuntimeError("虎嗅首页未返回完整热榜")


def _fetch_html():
    with httpx.Client(
        headers=HEADERS,
        timeout=httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT),
        follow_redirects=True,
    ) as client, client.stream("GET", PAGE_URL) as res:
        res.raise_for_status()
        return _read_board(res.iter_bytes())


def _parse(html):
    doc = pyquery.PyQuery(html)

    data = []
    seen = set()
    for tab in doc(".hot-article-wrap .article-wrap__info").items():
        href = tab.find("a[href]").attr("href") or tab.parents("a[href]").attr("href")
        title = tab.find("h3").text() or tab.find(".title-wrap__title").text()
        if not href or not title:
            continue
        url = urljoin(PAGE_URL, href.strip())
        title = " ".join(title.split())
        if not title or url in seen:
            continue
        seen.add(url)
        data.append({
            "title": title,
            "url": url,
            "hotScore": 0,
        })
    return data


def get_huxiu_data():
    html = _fetch_html()
    data = _parse(html)
    if not data:
        raise RuntimeError("虎嗅首页没有解析到热文条目, 页面结构可能变了")
    return {"data": data}
