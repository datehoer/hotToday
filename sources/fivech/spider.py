from curl_cffi import requests
import pyquery
import re
from urllib.parse import urljoin

# 5ch 的 topics 排行榜页每页只列出 10 条左右, 合并几个榜单页凑条数
TOPIC_URLS = [
    "https://itest.5ch.io/topics/live",
    "https://itest.5ch.io/topics/popular",
    "https://itest.5ch.io/topics/news",
    "https://itest.5ch.io/topics/new",
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36"
}


def _parse_list(html, base_url):
    doc = pyquery.PyQuery(html)
    rows = []
    for item in doc("ul.newslist > li.news").items():
        title = (item.find(".news_title").text() or "").strip()
        if not title:
            continue
        link = item.find("a").attr("href")
        if not link:
            continue
        link = urljoin(base_url, link)
        hot = (item.find(".news_detail_child-ikioi .highlight span").text() or "").strip()
        if not hot.isdigit():
            m = re.search(r"\d+", item.find(".highlight").text() or "")
            hot = m.group(0) if m else ""
        rows.append({"title": title, "url": link, "hotScore": hot})
    return rows


def get_5ch_data():
    data = []
    seen = set()
    errors = []
    for url in TOPIC_URLS:
        try:
            res = requests.get(url, headers=HEADERS, timeout=30, verify=False, impersonate="chrome99")
        except Exception as exc:
            errors.append("%s: %r" % (url, exc))
            continue
        if res.status_code != 200:
            errors.append("%s: HTTP %s" % (url, res.status_code))
            continue
        for row in _parse_list(res.content, url):
            if row["url"] in seen:
                continue
            seen.add(row["url"])
            data.append(row)
    if not data:
        raise RuntimeError("5ch: 榜单页都没有抓到条目: " + "; ".join(errors))
    return {"data": data}
